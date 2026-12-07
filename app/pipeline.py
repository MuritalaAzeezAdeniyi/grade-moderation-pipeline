import json
import os
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any

from sqlalchemy import and_, IntegrityError, update
from sqlalchemy.orm import Session

from app.alerts import build_alerts
from app.audit import record_event
from app.engine import compute_adjustments, compute_stats
from app.models import Adjustment, Alert, Batch, MarkerStat, Score, StageRun
from app.rules import Rules, load_rules


STAGES = ("MODERATE", "ALERTS")
_moderate_before_run = None


def _canonical_adjustments(adjustments: list[dict[str, Any]]) -> str:
    canonical = []
    for item in sorted(adjustments, key=lambda row: (row["subject"], row["student_id"])):
        canonical.append({
            "student_id": item["student_id"],
            "marker_id": item["marker_id"],
            "subject": item["subject"],
            "raw_score": str(item["raw_score"]),
            "delta": item["delta"],
            "adjusted_score": item["adjusted_score"],
            "grade_before": item["grade_before"],
            "grade_after": item["grade_after"],
            "rule_id": item["rule_id"],
            "facts": item["facts"],
            "status": item["status"],
        })
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _resolve_session_and_batch(batch_or_session: Any, session_or_batch: Any) -> tuple[Session, int]:
    if isinstance(batch_or_session, Session):
        return batch_or_session, int(session_or_batch)
    if isinstance(session_or_batch, Session):
        return session_or_batch, int(batch_or_session)
    raise TypeError("run_pipeline requires a batch_id and SQLAlchemy Session")


def ensure_stages(session: Session, batch_id: int) -> None:
    for stage in STAGES:
        if session.query(StageRun).filter_by(batch_id=batch_id, stage=stage).one_or_none() is None:
            session.add(StageRun(batch_id=batch_id, stage=stage, status="pending"))
            try:
                session.commit()
            except IntegrityError:
                session.rollback()


def _claim_stage(session: Session, batch_id: int, stage: str) -> bool:
    # Conditional UPDATE is the atomic claim: exactly one caller can change
    # pending -> in_progress.
    result = session.execute(
        update(StageRun)
        .where(and_(
            StageRun.batch_id == batch_id,
            StageRun.stage == stage,
            StageRun.status == "pending",
        ))
        .values(status="in_progress", error=None, started_at=datetime.now(timezone.utc))
    )
    if result.rowcount != 1:
        session.rollback()
        return False

    record_event(
        session,
        batch_id=batch_id,
        actor="system",
        event_type="STAGE_STARTED",
        details={"stage": stage},
    )
    session.commit()
    return True


def _rules_for_batch(batch: Batch) -> Rules:
    if batch.rules_snapshot_json:
        snapshot = json.loads(batch.rules_snapshot_json)
        return Rules.model_validate(snapshot)
    rules, _ = load_rules()
    return rules


def _store_batch_rules(session: Session, batch: Batch) -> Rules:
    rules, rules_hash = load_rules()
    import json as _json
    from pathlib import Path

    rules_path = Path(__file__).resolve().parent.parent / "rules" / "rules_v1.json"
    snapshot = rules_path.read_text(encoding="utf-8")
    batch.rules_snapshot_json = snapshot
    batch.rules_sha256 = rules_hash
    return rules


def _fail_stage(session: Session, batch_id: int, stage: str, error: BaseException) -> None:
    session.rollback()
    run = session.query(StageRun).filter_by(batch_id=batch_id, stage=stage).one()
    run.status = "failed"
    run.error = str(error)
    record_event(
        session,
        batch_id=batch_id,
        actor="system",
        event_type="STAGE_FAILED",
        details={"stage": stage, "error": str(error)},
    )
    session.commit()


def _run_moderate(session: Session, batch_id: int) -> None:
    batch = session.query(Batch).filter_by(id=batch_id).one()
    rules = _store_batch_rules(session, batch)

    scores = session.query(Score).filter_by(batch_id=batch_id).all()
    stats = compute_stats(scores, rules)
    adjustments = compute_adjustments(scores, stats, rules)

    session.query(MarkerStat).filter_by(batch_id=batch_id).delete(synchronize_session=False)
    session.query(Adjustment).filter_by(batch_id=batch_id).delete(synchronize_session=False)

    for stat in stats:
        session.add(MarkerStat(
            batch_id=batch_id,
            marker_id=stat["marker_id"],
            subject=stat["subject"],
            n=stat["n"],
            mean=stat["mean"],
            stdev=stat["stdev"],
            cohort_mean=stat["cohort_mean"],
            deviation=stat["deviation"],
        ))

    for item in adjustments:
        session.add(Adjustment(
            batch_id=batch_id,
            student_id=item["student_id"],
            marker_id=item["marker_id"],
            subject=item["subject"],
            raw_score=item["raw_score"],
            delta=item["delta"],
            adjusted_score=item["adjusted_score"],
            grade_before=item["grade_before"],
            grade_after=item["grade_after"],
            rule_id=item["rule_id"],
            facts_json=json.dumps(item["facts"], sort_keys=True, separators=(",", ":")),
            status=item["status"],
        ))

    batch.output_hash = sha256(_canonical_adjustments(adjustments).encode("utf-8")).hexdigest()


def _run_alerts(session: Session, batch_id: int) -> None:
    batch = session.query(Batch).filter_by(id=batch_id).one()
    rules = _rules_for_batch(batch)

    stat_rows = session.query(MarkerStat).filter_by(batch_id=batch_id).all()
    stats = [{
        "marker_id": row.marker_id,
        "subject": row.subject,
        "n": row.n,
        "mean": row.mean,
        "stdev": row.stdev,
        "cohort_mean": row.cohort_mean,
        "deviation": row.deviation,
    } for row in stat_rows]

    adjustment_rows = session.query(Adjustment).filter_by(batch_id=batch_id).all()
    adjustments = [{
        "marker_id": row.marker_id,
        "subject": row.subject,
        "raw_score": row.raw_score,
        "adjusted_score": row.adjusted_score,
        "grade_before": row.grade_before,
        "grade_after": row.grade_after,
    } for row in adjustment_rows]

    alert_rows = build_alerts(stats, adjustments, rules)
    session.query(Alert).filter_by(batch_id=batch_id).delete(synchronize_session=False)
    for item in alert_rows:
        session.add(Alert(
            batch_id=batch_id,
            marker_id=item["marker_id"],
            subject=item["subject"],
            alert_type=item["alert_type"],
            severity=item["severity"],
            details_json=json.dumps(item["details"], sort_keys=True, separators=(",", ":")),
        ))


def resume(session: Session, batch_id: int) -> dict[str, Any]:
    runs = session.query(StageRun).filter_by(batch_id=batch_id).all()
    for run in runs:
        if run.status == "in_progress" and not _is_stale_in_progress(run):
            raise RuntimeError("a stage is already running for this batch")

    for run in runs:
        if run.status == "failed" or _is_stale_in_progress(run):
            run.status = "pending"
            run.error = None
            run.started_at = None
            run.finished_at = None
    session.commit()
    return run_pipeline(batch_id, session)


def get_stale_seconds() -> int:
    try:
        return max(0, int(os.getenv("STAGE_STALE_SECONDS", "300")))
    except ValueError:
        return 300


def _is_stale_in_progress(run: StageRun) -> bool:
    if run.status != "in_progress":
        return False
    if run.started_at is None:
        return True
    started = run.started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - started).total_seconds() >= get_stale_seconds()


def run_pipeline(batch_or_session: Any, session_or_batch: Any = None) -> dict[str, Any]:
    if isinstance(batch_or_session, Session):
        session, batch_id = _resolve_session_and_batch(batch_or_session, session_or_batch)
    else:
        batch_id = int(batch_or_session)
        if session_or_batch is None:
            raise TypeError("A SQLAlchemy Session is required")
        session = session_or_batch

    batch = session.query(Batch).filter_by(id=batch_id).one_or_none()
    if batch is None:
        raise LookupError(f"Batch {batch_id} not found")

    ensure_stages(session, batch_id)

    stages_run: list[str] = []
    stages_skipped: list[str] = []
    stages_in_progress_elsewhere: list[str] = []

    for stage in STAGES:
        run = session.query(StageRun).filter_by(batch_id=batch_id, stage=stage).one()
        if stage == "ALERTS":
            moderate = session.query(StageRun).filter_by(
                batch_id=batch_id, stage="MODERATE"
            ).one()
            if moderate.status != "completed":
                break
        if run.status == "completed":
            stages_skipped.append(stage)
            continue
        if run.status == "failed":
            continue
        if run.status == "in_progress":
            stages_in_progress_elsewhere.append(stage)
            continue

        claimed = _claim_stage(session, batch_id, stage)
        if not claimed:
            current = session.query(StageRun).filter_by(batch_id=batch_id, stage=stage).one()
            if current.status == "in_progress":
                stages_in_progress_elsewhere.append(stage)
            else:
                stages_skipped.append(stage)
            continue

        try:
            if stage == "MODERATE":
                if _moderate_before_run is not None:
                    _moderate_before_run()
                _run_moderate(session, batch_id)
            else:
                _run_alerts(session, batch_id)

            run = session.query(StageRun).filter_by(batch_id=batch_id, stage=stage).one()
            run.status = "completed"
            run.finished_at = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
            run.error = None
            record_event(
                session,
                batch_id=batch_id,
                actor="system",
                event_type="STAGE_COMPLETED",
                details={"stage": stage},
            )
            session.commit()
            stages_run.append(stage)
        except BaseException as exc:
            _fail_stage(session, batch_id, stage, exc)

    session.expire_all()
    batch = session.query(Batch).filter_by(id=batch_id).one()
    output_hash = batch.output_hash if batch.output_hash else None

    if "MODERATE" not in stages_run and "MODERATE" not in stages_skipped:
        output_hash = None

    return {
        "stages_run": stages_run,
        "stages_skipped": stages_skipped,
        "stages_in_progress_elsewhere": stages_in_progress_elsewhere,
        "output_hash": output_hash,
    }
