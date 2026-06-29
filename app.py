import json
import os
import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, pstdev
from typing import Any

from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

try:
    from groq import Groq
except ImportError:  # pragma: no cover - dependency is in requirements.txt
    Groq = None

load_dotenv()

APP_DIR = Path(__file__).resolve().parent
DB_PATH = APP_DIR / "provenance_guard.sqlite3"

LABEL_AI = (
    "Transparency notice: This work is labeled likely AI-generated. "
    "Our review found strong automated-writing signals, but this is not a final judgment. "
    "The creator can appeal and provide context."
)
LABEL_HUMAN = (
    "Transparency notice: This work is labeled likely human-written. "
    "Our review found strong human-writing signals, though automated detection is never perfect."
)
LABEL_UNCERTAIN = (
    "Transparency notice: We are uncertain about this work's origin. "
    "The signals were mixed or low-confidence, so readers should not treat this as proof of AI or human authorship."
)

AI_THRESHOLD = 0.72
HUMAN_THRESHOLD = 0.28
Signal = dict[str, Any]

app = Flask(__name__)
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=[],
    storage_uri="memory://",
)


def now_iso():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS content (
                content_id TEXT PRIMARY KEY,
                creator_id TEXT NOT NULL,
                text TEXT NOT NULL,
                attribution TEXT NOT NULL,
                confidence REAL NOT NULL,
                label TEXT NOT NULL,
                status TEXT NOT NULL,
                signals_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                event_type TEXT NOT NULL,
                content_id TEXT NOT NULL,
                creator_id TEXT,
                attribution TEXT,
                confidence REAL,
                status TEXT NOT NULL,
                signals_json TEXT,
                appeal_reasoning TEXT,
                message TEXT
            )
            """
        )


def split_sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s.strip()]


def tokenize(text: str) -> list[str]:
    return re.findall(r"\b[\w'-]+\b", text.lower())


def clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def local_llm_fallback_signal(text: str) -> Signal:
    """Rule-based fallback that approximates an LLM signal when GROQ_API_KEY is absent."""
    lower = text.lower()
    ai_markers = [
        "it is important to note",
        "furthermore",
        "moreover",
        "in conclusion",
        "stakeholders",
        "paradigm shift",
        "responsible deployment",
        "ethical implications",
    ]
    human_markers = [
        "honestly",
        "ok so",
        "way too",
        "i was",
        "my friend",
        "probably",
        "?",
        "!",
    ]
    ai_hits = sum(1 for marker in ai_markers if marker in lower)
    human_hits = sum(1 for marker in human_markers if marker in lower)
    sentences = split_sentences(text)
    words = tokenize(text)
    avg_sentence_len = len(words) / max(1, len(sentences))
    formality = clamp((avg_sentence_len - 10) / 18)
    score = 0.5 + (0.08 * ai_hits) - (0.07 * human_hits) + (0.18 * (formality - 0.5))
    return {
        "name": "llm_assessment_fallback",
        "score": round(clamp(score), 3),
        "details": {
            "provider": "local_fallback",
            "reason": "GROQ_API_KEY not configured; used transparent marker-based approximation.",
            "ai_marker_hits": ai_hits,
            "human_marker_hits": human_hits,
        },
    }


def groq_llm_signal(text: str) -> Signal:
    api_key = os.getenv("GROQ_API_KEY")
    if not api_key or Groq is None:
        return local_llm_fallback_signal(text)

    client = Groq(api_key=api_key)
    prompt = f"""
You are one signal in a provenance system for creative writing. Estimate whether the text was AI-generated.
Return only JSON with keys: score (0.0 human-written to 1.0 AI-generated) and rationale (short string).
Do not claim certainty. Text:
{text[:4000]}
"""
    try:
        response = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            max_tokens=160,
        )
        content = response.choices[0].message.content or "{}"
        parsed = json.loads(content.strip())
        return {
            "name": "llm_assessment",
            "score": round(clamp(float(parsed.get("score", 0.5))), 3),
            "details": {"provider": "groq", "rationale": parsed.get("rationale", "")},
        }
    except Exception as exc:  # Keep endpoint usable if the external signal fails.
        fallback = local_llm_fallback_signal(text)
        fallback["details"]["groq_error"] = str(exc)
        return fallback


def stylometric_uniformity_signal(text: str) -> Signal:
    sentences = split_sentences(text)
    words = tokenize(text)
    sentence_lengths = [len(tokenize(sentence)) for sentence in sentences] or [0]
    avg_len = mean(sentence_lengths)
    variation = pstdev(sentence_lengths) if len(sentence_lengths) > 1 else 0.0
    variation_ratio = variation / max(1.0, avg_len)
    punctuation_count = len(re.findall(r"[!?;:—-]", text))
    punctuation_density = punctuation_count / max(1, len(words))

    uniformity_score = 1 - clamp(variation_ratio / 0.9)
    low_punctuation_score = 1 - clamp(punctuation_density / 0.12)
    score = (0.7 * uniformity_score) + (0.3 * low_punctuation_score)
    return {
        "name": "stylometric_uniformity",
        "score": round(clamp(score), 3),
        "details": {
            "sentence_count": len(sentences),
            "avg_sentence_length": round(avg_len, 2),
            "sentence_length_variation": round(variation, 2),
            "punctuation_density": round(punctuation_density, 3),
        },
    }


def vocabulary_diversity_signal(text: str) -> Signal:
    words = tokenize(text)
    if not words:
        return {
            "name": "vocabulary_diversity",
            "score": 0.5,
            "details": {"type_token_ratio": 0, "word_count": 0},
        }
    unique_ratio = len(set(words)) / len(words)
    long_word_ratio = sum(1 for word in words if len(word) >= 9) / len(words)
    # Lower diversity with a moderate-to-high polished vocabulary can indicate generic AI prose.
    diversity_ai_score = clamp((0.82 - unique_ratio) / 0.45)
    polished_vocab_score = clamp(long_word_ratio / 0.18)
    score = (0.75 * diversity_ai_score) + (0.25 * polished_vocab_score)
    return {
        "name": "vocabulary_diversity",
        "score": round(clamp(score), 3),
        "details": {
            "type_token_ratio": round(unique_ratio, 3),
            "long_word_ratio": round(long_word_ratio, 3),
            "word_count": len(words),
        },
    }


def run_detection_pipeline(text: str) -> tuple[list[Signal], float]:
    signals: list[Signal] = [
        groq_llm_signal(text),
        stylometric_uniformity_signal(text),
        vocabulary_diversity_signal(text),
    ]
    weights = {
        "llm_assessment": 0.5,
        "llm_assessment_fallback": 0.5,
        "stylometric_uniformity": 0.3,
        "vocabulary_diversity": 0.2,
    }
    weighted_sum = sum(
        float(signal["score"]) * weights[str(signal["name"])] for signal in signals
    )
    confidence = round(clamp(weighted_sum), 3)
    return signals, confidence


def attribution_from_confidence(confidence: float) -> str:
    if confidence >= AI_THRESHOLD:
        return "likely_ai"
    if confidence <= HUMAN_THRESHOLD:
        return "likely_human"
    return "uncertain"


def label_for_attribution(attribution: str) -> str:
    if attribution == "likely_ai":
        return LABEL_AI
    if attribution == "likely_human":
        return LABEL_HUMAN
    return LABEL_UNCERTAIN


def log_event(
    event_type,
    content_id,
    status,
    creator_id=None,
    attribution=None,
    confidence=None,
    signals=None,
    appeal_reasoning=None,
    message=None,
):
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO audit_log (
                timestamp, event_type, content_id, creator_id, attribution, confidence,
                status, signals_json, appeal_reasoning, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso(),
                event_type,
                content_id,
                creator_id,
                attribution,
                confidence,
                status,
                json.dumps(signals or []),
                appeal_reasoning,
                message,
            ),
        )


def row_to_log_entry(row):
    return {
        "id": row["id"],
        "timestamp": row["timestamp"],
        "event_type": row["event_type"],
        "content_id": row["content_id"],
        "creator_id": row["creator_id"],
        "attribution": row["attribution"],
        "confidence": row["confidence"],
        "status": row["status"],
        "signals": json.loads(row["signals_json"] or "[]"),
        "appeal_reasoning": row["appeal_reasoning"],
        "message": row["message"],
    }


@app.route("/submit", methods=["POST"])
@limiter.limit("10 per minute;100 per day")
def submit():
    data = request.get_json(silent=True) or {}
    text = str(data.get("text", "")).strip()
    creator_id = str(data.get("creator_id", "")).strip()
    if not text or not creator_id:
        return jsonify({"error": "Both 'text' and 'creator_id' are required."}), 400
    if len(text) < 40:
        return jsonify(
            {"error": "Text must be at least 40 characters for meaningful analysis."}
        ), 400

    content_id = str(uuid.uuid4())
    signals, confidence = run_detection_pipeline(text)
    attribution = attribution_from_confidence(confidence)
    label = label_for_attribution(attribution)
    timestamp = now_iso()

    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO content (
                content_id, creator_id, text, attribution, confidence, label,
                status, signals_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                content_id,
                creator_id,
                text,
                attribution,
                confidence,
                label,
                "classified",
                json.dumps(signals),
                timestamp,
                timestamp,
            ),
        )
    log_event(
        "classification",
        content_id,
        "classified",
        creator_id,
        attribution,
        confidence,
        signals,
    )

    return jsonify(
        {
            "content_id": content_id,
            "creator_id": creator_id,
            "attribution": attribution,
            "confidence": confidence,
            "label": label,
            "status": "classified",
            "signals": signals,
        }
    )


@app.route("/appeal", methods=["POST"])
def appeal():
    data = request.get_json(silent=True) or {}
    content_id = str(data.get("content_id", "")).strip()
    creator_reasoning = str(data.get("creator_reasoning", "")).strip()
    if not content_id or not creator_reasoning:
        return jsonify(
            {"error": "Both 'content_id' and 'creator_reasoning' are required."}
        ), 400

    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM content WHERE content_id = ?", (content_id,)
        ).fetchone()
        if row is None:
            return jsonify({"error": "No content found for that content_id."}), 404
        conn.execute(
            "UPDATE content SET status = ?, updated_at = ? WHERE content_id = ?",
            ("under_review", now_iso(), content_id),
        )

    signals = json.loads(row["signals_json"])
    log_event(
        "appeal",
        content_id,
        "under_review",
        row["creator_id"],
        row["attribution"],
        row["confidence"],
        signals,
        creator_reasoning,
        "Creator appealed the classification; status changed to under_review.",
    )
    return jsonify(
        {
            "content_id": content_id,
            "status": "under_review",
            "message": "Appeal received. A human reviewer should inspect the creator reasoning and original decision.",
            "appeal_reasoning": creator_reasoning,
        }
    )


@app.route("/log", methods=["GET"])
def log():
    limit = request.args.get("limit", default=20, type=int)
    limit = min(max(limit, 1), 100)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    entries = [row_to_log_entry(row) for row in rows]
    return jsonify({"entries": entries})


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


init_db()

if __name__ == "__main__":
    app.run(debug=True)
