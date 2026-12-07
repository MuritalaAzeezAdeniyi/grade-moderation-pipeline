# Grade Moderation Pipeline

A small local tool for reviewing score differences between markers. It checks uploaded score CSVs against versioned rules, proposes marker-level adjustments, raises review alerts, and exports adjusted scores only after a human approves them.

## The problem, in plain language

Different markers can be consistently stricter or more generous than the overall cohort. This tool highlights sizeable differences and calculates a proposed score adjustment. It does **not** make the final decision: a reviewer must approve or reject each affected marker-and-subject pair before export.

### Worked example

Suppose a subject has 20 scores of 61 from marker HIGH and 20 scores of 50 from marker LOW. The cohort mean is 55.5; HIGH's mean is 61, so its deviation is +5.5. With the current rules, deviations must be greater than 5 to trigger moderation. The proposed delta is -6 (the deviation is rounded half up to a whole-number adjustment), making a HIGH score of 61 become 55. A score of 61 is in grade band B and 55 is in band C. These are proposals only: the exported score changes only if a reviewer approves HIGH for that subject. If rejected, the export retains the raw score.

## Architecture

- **Streamlit dashboard** provides local upload, batch inspection, reviewer decisions, and export controls. It talks to the service over HTTP and does not access the database directly.
- **FastAPI service** handles ingestion, pipeline execution, adjustment and alert reads, reviews, audit reads, and exports.
- **SQLAlchemy models and SQLite** store batches, valid scores, rejected rows, marker statistics, adjustments, alerts, stage runs, reviews, exports, and audit events. The default database is `grade_moderation.db` in the working directory; `DATABASE_URL` can override it.
- **Deterministic engine** computes statistics and proposals using the rules snapshot associated with each batch.
- **Rules file** is [rules/rules_v1.json](rules/rules_v1.json); the batch stores its JSON snapshot and hash when moderation runs.

## Pipeline and review flow

The product flow is **INGEST → MODERATE → ALERTS → REVIEW → EXPORT**. MODERATE and ALERTS are restartable pipeline stages; review and export are separate API actions guarded by approval checks.

1. **INGEST** accepts CSV columns `student_id,marker_id,subject,raw_score`. It trims fields, validates rows, stores rejected rows and reasons, and identifies duplicate uploads by the SHA-256 hash of the original file bytes.
2. **MODERATE** calculates per-subject cohort and marker statistics, then proposes adjustments for markers with enough scripts and deviation beyond the configured threshold.
3. **ALERTS** produces deterministic human-facing alerts. Alerts do not change scores.
4. **REVIEW** records one APPROVED or REJECTED decision per batch, marker, and subject with a reviewer name and optional note. A decision cannot be changed.
5. **EXPORT** is blocked until every marker-and-subject pair with proposed adjustments has a decision. Approved proposals affect final scores; rejected and unadjusted scores remain raw. Repeated export requests return the existing export.

## Moderation rules and design choices

The current v1 rules set a maximum score of 100, a minimum of 20 scripts per marker, a deviation threshold of 5, a maximum adjustment magnitude of 8, and a minimum standard deviation of 3. Grade bands are A ≥ 70, B ≥ 60, C ≥ 50, D ≥ 40, and F ≥ 0.

- Statistics are computed independently for each subject. A marker with fewer than 20 scripts is not adjusted.
- The comparison is marker mean minus subject cohort mean. Only an absolute deviation **greater than** 5 triggers an adjustment; exactly 5 does not.
- **Decimal arithmetic** avoids binary floating-point representation surprises in score calculations. Means, standard deviations, and deviations are quantized to four decimal places; rounding uses deterministic **round-half-up**. The delta and adjusted score are rounded to whole points, and scores are clamped to 0–100.
- **Atomic stages** claim a stage and record `STAGE_STARTED`; stage outputs, its completed status, and `STAGE_COMPLETED` are committed together. A failed stage rolls back its outputs, preventing partially written moderation results.
- **Append-only audit** records important operations and uses SQLite triggers to reject audit-event updates and deletes. This preserves an operation history rather than silently rewriting it.
- **Review gating** keeps proposed adjustments separate from final scores. A proposal does not enter the export as an adjusted score unless a reviewer explicitly approves it.

## Restart and reproducibility

Stage claims use a conditional database update so two callers cannot both run the same pending stage. A completed stage is skipped on subsequent runs. The resume helper retries failed stages and can classify an in-progress claim as stale using `STAGE_STALE_SECONDS` (default 300 seconds); stage timestamps are used for stale detection/metadata, not score calculations. **Current API limitation:** the HTTP resume endpoint rejects any in-progress claim with 409 before stale detection, so stale recovery is not currently reachable through the API. A fresh in-progress claim is not reclaimed.

The batch `output_hash` is a SHA-256 hash of canonicalized adjustment data ordered deterministically. The same input and rules should produce the same hash. The test suite includes deterministic calculations, golden outputs, rollback/resume, completed-stage skipping, and concurrency checks; see [tests](tests). At the time this README was written, the complete suite could not be collected because `app/pipeline.py` imports `IntegrityError` from `sqlalchemy` instead of `sqlalchemy.exc`; the full `pytest` run is therefore **not green or verified in this workspace**.

## Setup and run (PowerShell)

From the repository root, create and activate a virtual environment and install dependencies:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

Generate the deterministic sample CSV (the script writes `sample/scores_sample.csv`):

```powershell
python scripts/make_sample_data.py
```

Start the API in one PowerShell terminal:

```powershell
.\.venv\Scripts\Activate.ps1
uvicorn app.main:app --reload
```

Start the dashboard in another PowerShell terminal:

```powershell
.\.venv\Scripts\Activate.ps1
streamlit run dashboard.py
```

The dashboard defaults to `http://127.0.0.1:8000`. To use another API address, set `STREAMLIT_BACKEND_URL` before starting Streamlit, for example:

```powershell
$env:STREAMLIT_BACKEND_URL = "http://127.0.0.1:8000"
streamlit run dashboard.py
```

Run the tests from the repository root:

```powershell
python -m pytest -q
```

## Three-minute demo

1. **0:00–0:30 — Prepare data.** Run the sample-data command above. Open the dashboard and confirm that the API is available.
2. **0:30–1:00 — Upload.** On Upload, choose `sample/scores_sample.csv` and submit it. Open the new batch in Batch detail.
3. **1:00–1:30 — Run and inspect.** Run pending stages. Review the marker/subject alerts and proposed adjustments. Point out the small-sample marker: it has an informational alert and no proposed adjustment.
4. **1:30–2:15 — Make a human decision.** For each proposed marker/subject pair, enter a reviewer name, confirm the decision, and approve or reject. The pipeline requires decisions before export.
5. **2:15–3:00 — Export and audit.** Create the export, download the CSV, and compare `raw_score`, `final_score`, and `adjusted`. Open the Audit log to show stage, review, and export events.

## API endpoints

The implemented service endpoints are:

- `GET /health`
- `POST /batches` (multipart CSV), `GET /batches`, `GET /batches/{id}`
- `POST /batches/{id}/run`, `POST /batches/{id}/resume`
- `GET /batches/{id}/adjustments` (optional `marker_id` and `subject` filters)
- `GET /batches/{id}/alerts`, `GET /batches/{id}/rejected-rows`, `GET /batches/{id}/audit`
- `POST /batches/{id}/review`
- `POST /batches/{id}/export`, `GET /batches/{id}/export/download`
- `POST /batches/{id}/explanations`, `GET /batches/{id}/explanations` (optional explanations)

Errors use a JSON object with an `error` message. Batch/run endpoints return 409 for conflicting state, including fresh stage claims and unresolved review decisions. The optional explanation API provider is not called by ordinary pipeline runs; configure it explicitly with `EXPLANATION_PROVIDER=api` and `EXPLANATION_API_KEY` to enable it.

## Known limitations and verification boundaries

- There is **no authentication** or role-based access control. This is a **single-user** local demo, not a multi-user service or production deployment.
- Local SQLite is the default storage setup. Backups, deployment hardening, authorization, and concurrent multi-user operations have not been established here.
- Moderation and alert calculations are deterministic for the implemented rules; they do not establish that the rules are appropriate for a particular institution or course.
- The optional API explanation provider is tested with mocked responses only. No live text-generation service was called or verified. Its output is a draft and still requires human review.
- Test coverage verifies the behaviors named above, but this README does not claim external, production, or institutional validation beyond those tests.
