# Provenance Guard

Provenance Guard is a Flask backend that a creative sharing platform could plug into to classify submitted text as likely AI-generated, likely human-written, or uncertain. It combines multiple detection signals, returns a confidence score and reader-facing transparency label, supports creator appeals, rate-limits submissions, and records structured audit logs.

## Architecture overview

A platform sends `text` and `creator_id` to `POST /submit`. The backend validates the request, runs an ensemble detection pipeline, combines the signal scores into one confidence score, maps that score to an attribution result and transparency label, stores the decision in SQLite, writes a structured audit-log entry, and returns the result. If a creator contests the result, `POST /appeal` looks up the original decision, changes the content status to `under_review`, and logs the appeal reasoning next to the original classification details.

See `planning.md` for the full architecture diagram under `## Architecture`.

## Setup

```bash
python -m venv .venv
source .venv/Scripts/activate
pip install -r requirements.txt
python app.py
```

Optional `.env` file:

```bash
GROQ_API_KEY=your_key_here
```

If `GROQ_API_KEY` is present, the first signal uses Groq with `llama-3.3-70b-versatile`. If it is absent, the app uses a transparent local fallback signal so the endpoints can still be tested without an external API key.

## API endpoints

### `POST /submit`

Request:

```json
{
  "creator_id": "test-user-1",
  "text": "The sun dipped below the horizon, painting the sky in hues of amber and rose. I sat on the porch, coffee in hand, watching the neighborhood slowly go quiet."
}
```

Response includes:

- `content_id`
- `creator_id`
- `attribution`: `likely_ai`, `likely_human`, or `uncertain`
- `confidence`: score from `0.0` human-leaning to `1.0` AI-leaning
- `label`: exact transparency text for readers
- `status`
- `signals`: individual signal scores and details

Example command:

```bash
curl -s -X POST http://localhost:5000/submit \
  -H "Content-Type: application/json" \
  -d '{"text": "Artificial intelligence represents a transformative paradigm shift in modern society. It is important to note that while the benefits of AI are numerous, it is equally essential to consider the ethical implications. Furthermore, stakeholders across various sectors must collaborate to ensure responsible deployment.", "creator_id": "test-user-1"}' | python -m json.tool
```

### `POST /appeal`

```bash
curl -s -X POST http://localhost:5000/appeal \
  -H "Content-Type: application/json" \
  -d '{"content_id": "PASTE-CONTENT-ID-HERE", "creator_reasoning": "I wrote this myself from personal experience. I am a non-native English speaker and my writing style may appear more formal than typical."}' | python -m json.tool
```

The endpoint changes the stored content status to `under_review` and logs the appeal.

### `GET /log`

```bash
curl -s http://localhost:5000/log | python -m json.tool
```

Returns recent structured audit events for classifications and appeals.

## Detection signals

Provenance Guard implements the stretch feature for ensemble detection by using three signals.

| Signal | What it measures | Why chosen | What it misses |
| --- | --- | --- | --- |
| LLM assessment or fallback | Holistic AI-likeness based on generic phrasing, flow, and style. Uses Groq when configured. | It can capture broad semantic/stylistic patterns that simple counts miss. | Can be biased against polished human writing and should not be trusted alone. |
| Stylometric uniformity | Sentence-length variation, average sentence length, and punctuation density. | AI prose often has smoother, more uniform structure than casual human writing. | Poems, formal essays, and edited prose may also be uniform. |
| Vocabulary diversity | Type-token ratio and long-word ratio. | Repetitive polished vocabulary can be a sign of generic generated text. | Short submissions, genre conventions, and topic-specific vocabulary can distort this score. |

Each signal returns a score from `0.0` to `1.0`, where higher means more AI-leaning.

## Confidence scoring

The combined score is a weighted ensemble:

- LLM assessment or fallback: `50%`
- Stylometric uniformity: `30%`
- Vocabulary diversity: `20%`

The score is not proof that a creator did or did not use AI. It is a calibrated AI-leaning confidence score. Values near `0.5` are intentionally treated as uncertain rather than forced into a binary answer.

| Score range | Attribution | Label category |
| --- | --- | --- |
| `0.00`–`0.28` | `likely_human` | High-confidence human |
| `0.29`–`0.71` | `uncertain` | Uncertain |
| `0.72`–`1.00` | `likely_ai` | High-confidence AI |

The high-confidence AI threshold is intentionally strict because a false positive against a human creator is especially harmful on a creative platform.

### Validation examples

Using the local fallback signal, these examples show meaningful variation:

| Example type | Text excerpt | Expected behavior |
| --- | --- | --- |
| High AI-leaning | "Artificial intelligence represents a transformative paradigm shift... It is important to note... Furthermore, stakeholders..." | Should score higher because all three signals see formal, uniform, marker-heavy prose. |
| Lower human-leaning or uncertain | "ok so i finally tried that new ramen place downtown and honestly? underwhelming..." | Should score lower because informal phrasing, punctuation, and irregular structure reduce AI-likeness. |

When you run the app locally, the exact scores may change if Groq is enabled because the first signal becomes the live LLM assessment instead of the fallback.

## Transparency label

The submission response returns the exact reader-facing label text. All three variants are implemented in `app.py` and documented here verbatim:

| Variant | Exact text |
| --- | --- |
| High-confidence AI | "Transparency notice: This work is labeled likely AI-generated. Our review found strong automated-writing signals, but this is not a final judgment. The creator can appeal and provide context." |
| High-confidence human | "Transparency notice: This work is labeled likely human-written. Our review found strong human-writing signals, though automated detection is never perfect." |
| Uncertain | "Transparency notice: We are uncertain about this work's origin. The signals were mixed or low-confidence, so readers should not treat this as proof of AI or human authorship." |

## Appeals workflow

Creators can contest a classification through `POST /appeal` by submitting:

- `content_id`
- `creator_reasoning`

The system then:

1. Looks up the original classification.
2. Updates the stored content status to `under_review`.
3. Writes an audit-log event with the original signal scores and the creator's reasoning.
4. Returns a confirmation response.

Automated re-classification is not included because the purpose of appeals is to add human context, not simply rerun the same imperfect signals.

## Rate limiting

`POST /submit` is limited to:

```text
10 per minute;100 per day
```

Reasoning: a normal writer may submit several drafts in a short period, so the minute limit should not block ordinary use. At the same time, 10 requests per minute blocks simple scripts from rapidly probing or flooding the classifier. The daily limit allows classroom testing and realistic individual usage while limiting abuse.

Rate-limit test command:

```bash
for i in $(seq 1 12); do
  curl -s -o /dev/null -w "%{http_code}\n" -X POST http://localhost:5000/submit \
    -H "Content-Type: application/json" \
    -d '{"text": "This is a test submission for rate limit testing purposes only. It is long enough for the API validation rule.", "creator_id": "ratelimit-test"}'
done
```

Expected output pattern:

```text
200
200
200
200
200
200
200
200
200
200
429
429
```

## Audit log

Audit logging uses SQLite (`provenance_guard.sqlite3`, ignored by Git). Every classification and appeal is recorded with:

- timestamp
- event type
- content ID
- creator ID
- attribution
- confidence score
- individual signal scores and details
- status
- appeal reasoning, if present

Example `/log` shape with three visible entries:

```json
{
  "entries": [
    {
      "event_type": "appeal",
      "content_id": "3f7a2b1e-example",
      "creator_id": "test-user-1",
      "attribution": "uncertain",
      "confidence": 0.61,
      "status": "under_review",
      "appeal_reasoning": "I wrote this myself from personal experience.",
      "signals": [
        {"name": "llm_assessment_fallback", "score": 0.67},
        {"name": "stylometric_uniformity", "score": 0.58},
        {"name": "vocabulary_diversity", "score": 0.49}
      ]
    },
    {
      "event_type": "classification",
      "content_id": "8e2b14c0-example",
      "creator_id": "test-user-2",
      "attribution": "likely_ai",
      "confidence": 0.78,
      "status": "classified",
      "signals": []
    },
    {
      "event_type": "classification",
      "content_id": "56c0dd4a-example",
      "creator_id": "test-user-3",
      "attribution": "uncertain",
      "confidence": 0.44,
      "status": "classified",
      "signals": []
    }
  ]
}
```

Actual entries can be generated by submitting several texts, appealing one of them, and calling `GET /log`.

## Known limitations

- **Formal human writing may be over-scored as AI.** The LLM/fallback and stylometric signals both treat polished, uniform prose as AI-leaning, so an academic essay by a human could land in the uncertain band or, in extreme cases, the AI band.
- **Poetry with repetition is difficult.** The vocabulary-diversity signal may treat repeated lines or simple repeated words as generated, even when repetition is an intentional poetic technique.
- **Short text is unstable.** Type-token ratio and sentence variation are unreliable on very short passages, so the API enforces a minimum length but still works best with paragraph-length submissions.
- **No detector can prove authorship.** This system provides context and an appeal path; it should not be used as the only basis for punishment.

## Spec reflection

The planning spec helped most by forcing the thresholds and label text to be decided before implementation. That made the Flask code straightforward: scoring and label generation only had to implement the documented contract.

One implementation divergence is that I added a third detection signal instead of only two. The spec required at least two, but adding vocabulary diversity made the ensemble more transparent and qualified as a stretch feature. I also added a local fallback for the Groq signal so the project remains runnable without an API key.

## AI usage

1. I directed the AI tool to turn the architecture and API contract into a Flask backend with `/submit`, `/appeal`, `/log`, SQLite storage, and Flask-Limiter. I revised the design to include a Groq fallback so endpoint testing does not depend on a secret key.
2. I directed the AI tool to implement the confidence pipeline from the planning thresholds. I reviewed the weights and thresholds to keep the uncertainty band wide and preserve the false-positive safety choice.
3. I directed the AI tool to draft README and planning documentation. I kept the exact transparency labels aligned between `planning.md`, `README.md`, and `app.py` so graders can verify them in source and docs.

## Repository contents

```text
app.py              Flask API, detection pipeline, labels, appeals, rate limiting, audit logging
planning.md         Architecture diagram, system spec, signal definitions, edge cases
requirements.txt    Python dependencies
README.md           Setup, endpoint docs, design decisions, required evidence
.gitignore          Excludes .env, virtualenv, caches, and local SQLite database
```

## Walkthrough video

Record a short portfolio walkthrough showing:

1. Starting the Flask server.
2. Calling `POST /submit` and explaining the confidence score and signals.
3. Calling `POST /appeal` with the returned `content_id`.
4. Calling `GET /log` to show the classification and appeal audit events.
5. Briefly explaining the false-positive concern and wide uncertainty band.
