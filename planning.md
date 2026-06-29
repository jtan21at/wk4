# Provenance Guard Planning

## Project purpose

Provenance Guard is a plug-in backend for creative sharing platforms that need to give readers context about whether submitted text appears human-written, AI-generated, or uncertain. The goal is not to punish creators or claim perfect detection. The system combines multiple imperfect signals, exposes uncertainty, records decisions in an audit log, and gives creators an appeal path when a label feels wrong.

## Architecture

```text
Submission flow

POST /submit
  | raw text + creator_id
  v
Input validation
  | normalized text
  v
Detection pipeline
  |--> Signal 1: Groq LLM assessment, or local fallback when no API key is configured
  |--> Signal 2: stylometric uniformity metrics
  |--> Signal 3: vocabulary diversity metrics
  v
Confidence scorer
  | weighted signal scores -> confidence from 0.0 human-leaning to 1.0 AI-leaning
  v
Transparency label generator
  | attribution + exact reader-facing label text
  v
SQLite storage + structured audit log
  | classification entry with content_id, scores, signals, status
  v
JSON response to platform

Appeal flow

POST /appeal
  | content_id + creator_reasoning
  v
Content lookup
  | original classification and signal details
  v
Status update
  | status = under_review
  v
Structured audit log
  | appeal entry tied to original content_id and decision
  v
JSON confirmation
```

A submitted piece of text enters through `POST /submit` with `text` and `creator_id`. The API validates the payload, runs three detection signals, combines the individual signal outputs into one confidence score, maps that score to an attribution category and transparency label, stores the decision, writes a structured audit event, and returns the result to the platform. If a creator contests the label, `POST /appeal` records their reasoning, changes the content status to `under_review`, and writes an appeal event alongside the original decision.

## API surface

### `POST /submit`

Request:

```json
{
  "creator_id": "creator-123",
  "text": "A poem, short story excerpt, blog post, or other text content..."
}
```

Response:

```json
{
  "content_id": "uuid",
  "creator_id": "creator-123",
  "attribution": "likely_ai | likely_human | uncertain",
  "confidence": 0.64,
  "label": "reader-facing transparency text",
  "status": "classified",
  "signals": []
}
```

### `POST /appeal`

Request:

```json
{
  "content_id": "uuid-from-submit",
  "creator_reasoning": "I wrote this myself and can provide drafts."
}
```

Response confirms that the content status is now `under_review`.

### `GET /log`

Returns recent structured audit log entries. This endpoint is intentionally unauthenticated for local grading visibility; a production version would require platform-admin authentication.

## Detection signals

This implementation uses the stretch-feature ensemble approach with three signals. Every signal returns a score from `0.0` to `1.0`, where lower means more human-leaning and higher means more AI-leaning.

### Signal 1: LLM assessment

- **What it measures:** A Groq-hosted `llama-3.3-70b-versatile` prompt estimates whether the full text reads like AI-generated prose, considering semantic flow, generic phrasing, and stylistic coherence.
- **Why it can differ between human and AI writing:** LLMs can notice broad discourse patterns that simple statistics miss, such as overly balanced paragraph structure or generic transitions.
- **Output:** JSON-like score between `0.0` and `1.0`, plus a short rationale when Groq is available.
- **Fallback:** If `GROQ_API_KEY` is not configured, a transparent local marker-based fallback runs so the rest of the project remains testable.
- **Blind spots:** LLM judgment can be overconfident, biased toward polished formal writing, and inconsistent across models. It should not be the only decision maker.

### Signal 2: Stylometric uniformity

- **What it measures:** Sentence count, average sentence length, sentence-length variation, and punctuation density.
- **Why it can differ between human and AI writing:** Generic AI prose often has smoother, more uniform sentence lengths and less idiosyncratic punctuation than casual human writing.
- **Output:** Score between `0.0` and `1.0`; high scores mean more uniform and therefore more AI-leaning.
- **Blind spots:** Poems, formal essays, and edited professional writing may be intentionally uniform. Casual AI text can also be made irregular.

### Signal 3: Vocabulary diversity

- **What it measures:** Type-token ratio and long-word ratio.
- **Why it can differ between human and AI writing:** Some AI prose repeats abstract vocabulary and polished phrasing, reducing vocabulary diversity while keeping a formal tone.
- **Output:** Score between `0.0` and `1.0`; high scores mean lower diversity and more polished vocabulary in a way that leans AI.
- **Blind spots:** Short texts make type-token ratio unstable. Genre, language background, and topic vocabulary can strongly affect the metric.

## Confidence scoring and uncertainty

The combined confidence score is a weighted ensemble:

- LLM assessment or fallback: `50%`
- Stylometric uniformity: `30%`
- Vocabulary diversity: `20%`

The score is not a probability of guilt or a proof of origin. It is an AI-leaning confidence score: `0.0` means strongly human-leaning signals, `1.0` means strongly AI-leaning signals, and values near `0.5` mean mixed evidence. A score of `0.6` means the system sees some AI-leaning evidence but not enough to make a high-confidence public claim.

Thresholds:

| Score range | Attribution | Reasoning |
| --- | --- | --- |
| `0.00`–`0.28` | `likely_human` | Strong human-leaning signals. The threshold is intentionally strict because false positives against human creators are harmful. |
| `0.29`–`0.71` | `uncertain` | Mixed or moderate evidence. The label avoids overstating detection. |
| `0.72`–`1.00` | `likely_ai` | Strong AI-leaning evidence across the ensemble. |

The uncertainty band is wide on purpose. A false positive, where a human creator is labeled AI-generated, is worse for this platform than a false negative. Because of that asymmetry, the system only uses the high-confidence AI label when the combined score reaches `0.72` or above.

## Transparency label design

The exact label variants are:

| Variant | Exact displayed text |
| --- | --- |
| High-confidence AI | "Transparency notice: This work is labeled likely AI-generated. Our review found strong automated-writing signals, but this is not a final judgment. The creator can appeal and provide context." |
| High-confidence human | "Transparency notice: This work is labeled likely human-written. Our review found strong human-writing signals, though automated detection is never perfect." |
| Uncertain | "Transparency notice: We are uncertain about this work's origin. The signals were mixed or low-confidence, so readers should not treat this as proof of AI or human authorship." |

## Appeals workflow

Any creator with a valid `content_id` can submit an appeal. The appeal request must include creator reasoning, such as personal context, drafting history, or an explanation that their style is formal, translated, repetitive, or otherwise likely to confuse the detector.

When an appeal is received, the system:

1. Looks up the original content decision by `content_id`.
2. Updates that content's status from `classified` to `under_review`.
3. Writes a structured audit-log event with the original attribution, confidence, signals, and `appeal_reasoning`.
4. Returns a confirmation response.

A human reviewer opening the appeal queue would need to see the original text, creator ID, classification label, confidence, all signal scores, the appeal reasoning, and timestamps. Automated re-classification is intentionally out of scope for the first version because the appeal is meant to add human context rather than rerun the same imperfect detector.

## Rate limiting plan

`POST /submit` uses Flask-Limiter with `10 per minute;100 per day` per remote address. Ten per minute allows a creator or platform integration to submit several drafts without friction, while blocking simple flood scripts. One hundred per day is high enough for classroom testing and realistic individual creator use, but low enough to make large-scale automated probing inconvenient.

## Audit log design

The audit log is stored in SQLite in `audit_log`. Each classification or appeal event includes:

- timestamp
- event type (`classification` or `appeal`)
- content ID
- creator ID
- attribution
- combined confidence score
- status (`classified` or `under_review`)
- full signal list with individual scores and details
- appeal reasoning, when present

`GET /log` exposes recent entries for grading and README evidence.

## Anticipated edge cases

1. **Formal human essays:** A careful human essay with balanced sentences and academic vocabulary may score too AI-leaning because both stylometric uniformity and vocabulary signals reward irregularity.
2. **Poetry with repetition:** A poem that intentionally repeats phrases and uses short, uniform lines may look like low-diversity generated text even though repetition is an artistic choice.
3. **Non-native English writing:** A creator using formal learned phrases may trigger the LLM or fallback markers unfairly. The wide uncertainty band and appeal workflow are meant to reduce harm here.
4. **Very short submissions:** Short texts have unstable type-token ratio and sentence variation. The API requires at least 40 characters, but longer text is still more reliable.

## AI Tool Plan

### M3: Submission endpoint + first signal

- **Spec sections to provide:** Architecture, API surface, Signal 1.
- **Ask:** Generate a Flask skeleton with `POST /submit`, `GET /log`, SQLite audit logging, and a Groq LLM signal function with a safe fallback when no API key is present.
- **Verification:** Start with `/health`, submit a few texts, confirm responses contain `content_id`, attribution, confidence, placeholder or real label, and a structured audit entry.

### M4: Second signal + confidence scoring

- **Spec sections to provide:** Detection signals, Confidence scoring and uncertainty, Architecture.
- **Ask:** Add stylometric and vocabulary signal functions, then combine scores with the specified weights and thresholds.
- **Verification:** Test at least four inputs: clearly AI-like, clearly casual human, formal borderline, and lightly edited AI-like. Confirm that signal details are visible and scores vary meaningfully.

### M5: Production layer

- **Spec sections to provide:** Transparency labels, Appeals workflow, Rate limiting plan, Audit log design.
- **Ask:** Implement exact label text, `POST /appeal`, status updates, rate limiting, and complete audit events.
- **Verification:** Confirm all three label variants can be reached, submit an appeal and verify `under_review` in `/log`, then send more than 10 rapid submit requests and verify HTTP `429` responses.

## Stretch features considered

Implemented stretch feature: **ensemble detection**. Instead of the required two signals, the system uses three signals with documented weights. I am not implementing provenance certificates, a dashboard, or multi-modal input in this version.
