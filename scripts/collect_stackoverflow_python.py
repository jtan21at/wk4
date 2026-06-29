"""Collect a starter TakeMeter dataset from public Stack Overflow Python posts.

This script uses the public Stack Exchange API, no API key required. It creates a
weakly-labeled CSV that must be manually reviewed before final submission.

Output: data/labeled_examples.csv
"""

from __future__ import annotations

import csv
import html
import json
import re
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path

API = "https://api.stackexchange.com/2.3"
SITE = "stackoverflow"
TAG = "python"
OUT = Path("data/labeled_examples.csv")
TARGET_PER_LABEL = 55
LABEL_ORDER = [
    "diagnostic_request",
    "explanatory_answer",
    "direct_fix",
    "low_context_reaction",
]


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.in_code = False

    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: ANN001
        if tag in {"code", "pre"}:
            self.in_code = True
            self.parts.append(" `")
        elif tag in {"p", "br", "li"}:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"code", "pre"}:
            self.in_code = False
            self.parts.append("` ")
        elif tag in {"p", "li"}:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        value = html.unescape("".join(self.parts))
        value = re.sub(r"\s+", " ", value).strip()
        return value


def clean_html(raw: str) -> str:
    parser = TextExtractor()
    parser.feed(raw or "")
    return parser.text()


def get_json(path: str, params: dict[str, str | int]) -> dict:
    params = dict(params)
    params["site"] = SITE
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "takemeter-course-project/0.1"},
    )
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}") from last_error


def truncate(text: str, limit: int = 1200) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


@dataclass
class Example:
    text: str
    label: str
    notes: str
    source_url: str


def add_example(buckets: dict[str, list[Example]], example: Example) -> None:
    if example.label not in buckets:
        return
    if len(buckets[example.label]) >= TARGET_PER_LABEL:
        return
    if len(example.text) < 20:
        return
    existing = {item.text for values in buckets.values() for item in values}
    if example.text in existing:
        return
    buckets[example.label].append(example)


def question_to_example(item: dict) -> Example:
    title = clean_html(item.get("title", ""))
    body = clean_html(item.get("body", ""))
    text = truncate(f"{title} {body}")
    url = item.get("link", "")
    return Example(
        text=text,
        label="diagnostic_request",
        notes="Weak label: Stack Overflow Python question with title/body; manually verify diagnostic detail.",
        source_url=url,
    )


def answer_to_example(item: dict) -> Example:
    text = truncate(clean_html(item.get("body", "")))
    url = f"https://stackoverflow.com/a/{item.get('answer_id', '')}"
    word_count = len(text.split())
    has_explanation = bool(
        re.search(
            r"\b(because|since|therefore|means|the reason|this happens|works because|instead|however|so that|for example)\b",
            text,
            flags=re.IGNORECASE,
        )
    )
    label = (
        "explanatory_answer" if word_count >= 55 or has_explanation else "direct_fix"
    )
    return Example(
        text=text,
        label=label,
        notes=f"Weak label: Stack Overflow answer; word_count={word_count}; has_explanation_cue={has_explanation}.",
        source_url=url,
    )


def comment_to_example(item: dict) -> Example:
    text = truncate(clean_html(item.get("body", "")), limit=500)
    url = f"https://stackoverflow.com/questions/{item.get('post_id', '')}#comment{item.get('comment_id', '')}_{item.get('post_id', '')}"
    return Example(
        text=text,
        label="low_context_reaction",
        notes="Weak label: Stack Overflow comment; manually verify because some comments contain diagnostic or explanatory content.",
        source_url=url,
    )


def collect_questions(buckets: dict[str, list[Example]]) -> None:
    for page in range(1, 5):
        data = get_json(
            "/questions",
            {
                "page": page,
                "pagesize": 100,
                "order": "desc",
                "sort": "activity",
                "tagged": TAG,
                "filter": "withbody",
            },
        )
        for item in data.get("items", []):
            add_example(buckets, question_to_example(item))
        if (
            not data.get("has_more")
            or len(buckets["diagnostic_request"]) >= TARGET_PER_LABEL
        ):
            break
        time.sleep(0.2)


def collect_python_question_ids(limit: int = 400) -> list[str]:
    question_ids: list[str] = []
    for page in range(1, 8):
        data = get_json(
            "/questions",
            {
                "page": page,
                "pagesize": 100,
                "order": "desc",
                "sort": "activity",
                "tagged": TAG,
                "filter": "default",
            },
        )
        question_ids.extend(str(item["question_id"]) for item in data.get("items", []))
        if len(question_ids) >= limit or not data.get("has_more"):
            break
        time.sleep(0.2)
    return question_ids[:limit]


def collect_answers(buckets: dict[str, list[Example]]) -> None:
    question_ids = collect_python_question_ids(limit=500)
    for start in range(0, len(question_ids), 50):
        ids = ";".join(question_ids[start : start + 50])
        data = get_json(
            f"/questions/{ids}/answers",
            {
                "pagesize": 100,
                "order": "desc",
                "sort": "activity",
                "filter": "withbody",
            },
        )
        for item in data.get("items", []):
            ex = answer_to_example(item)
            add_example(buckets, ex)
        if (
            len(buckets["explanatory_answer"]) >= TARGET_PER_LABEL
            and len(buckets["direct_fix"]) >= TARGET_PER_LABEL
        ):
            break
        time.sleep(0.2)


def collect_comments(buckets: dict[str, list[Example]]) -> None:
    question_ids = collect_python_question_ids(limit=500)

    for start in range(0, len(question_ids), 50):
        ids = ";".join(question_ids[start : start + 50])
        data = get_json(
            f"/questions/{ids}/comments",
            {
                "pagesize": 100,
                "order": "desc",
                "sort": "creation",
                "filter": "withbody",
            },
        )
        for item in data.get("items", []):
            text = clean_html(item.get("body", ""))
            word_count = len(text.split())
            low_context_cue = bool(
                re.search(
                    r"\b(thanks|thank you|fixed it|same problem|works|doesn't work|not working|please help|what do you mean|sorry|ok|okay)\b",
                    text,
                    re.IGNORECASE,
                )
            )
            if word_count <= 35 or low_context_cue:
                add_example(buckets, comment_to_example(item))
        if len(buckets["low_context_reaction"]) >= TARGET_PER_LABEL:
            break
        time.sleep(0.2)


def rebalance_direct_fixes(buckets: dict[str, list[Example]]) -> None:
    """If direct fixes are scarce, convert very short explanation bucket items."""
    if len(buckets["direct_fix"]) >= 40:
        return
    candidates = sorted(
        buckets["explanatory_answer"],
        key=lambda ex: len(ex.text.split()),
    )
    moved: list[Example] = []
    for ex in candidates:
        if len(buckets["direct_fix"]) >= TARGET_PER_LABEL:
            break
        if len(ex.text.split()) <= 45:
            buckets["explanatory_answer"].remove(ex)
            moved.append(
                Example(
                    text=ex.text,
                    label="direct_fix",
                    notes=ex.notes
                    + " Rebalanced weak label: short answer treated as direct_fix; manually verify.",
                    source_url=ex.source_url,
                )
            )
    buckets["direct_fix"].extend(moved)


def main() -> None:
    buckets: dict[str, list[Example]] = {label: [] for label in LABEL_ORDER}
    collect_questions(buckets)
    collect_answers(buckets)
    collect_comments(buckets)
    rebalance_direct_fixes(buckets)

    rows: list[Example] = []
    for label in LABEL_ORDER:
        rows.extend(buckets[label][:TARGET_PER_LABEL])

    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["text", "label", "notes", "source_url"])
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "text": row.text,
                    "label": row.label,
                    "notes": row.notes,
                    "source_url": row.source_url,
                }
            )

    print(f"Wrote {len(rows)} examples to {OUT}")
    for label in LABEL_ORDER:
        print(f"{label}: {len([row for row in rows if row.label == label])}")
    print(
        "IMPORTANT: labels are weak/heuristic. Manually review before final submission."
    )


if __name__ == "__main__":
    main()
