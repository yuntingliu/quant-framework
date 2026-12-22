"""Durable trading-session schedules for approved Python recipe revisions."""

import hashlib
import json
from datetime import date, datetime, time, timezone
from functools import lru_cache
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, model_validator

from alphalab.dataio.recipes import inspect_data_recipe_source, update_recipe_parameters


class TradingSchedule(BaseModel):
    sessions: list[date] = Field(min_length=1, max_length=5000)
    timezone: str = "Asia/Shanghai"
    opens: time = time(16)
    closes: time = time(23, 59)
    catch_up: bool = False

    @model_validator(mode="after")
    def validate_window(self):
        try:
            ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError) as exc:
            raise ValueError("Unknown IANA time zone") from exc
        if self.opens.tzinfo or self.closes.tzinfo or self.opens >= self.closes:
            raise ValueError("Use an increasing, same-day local execution window")
        self.sessions = sorted(set(self.sessions))
        return self

    def next_session(self, consumed, now):
        local = now.astimezone(ZoneInfo(self.timezone))
        # A missed session can run only inside a listed market session.
        window_day = next(
            (
                day
                for day in self.sessions
                if day > local.date() or (day == local.date() and local.time() < self.closes)
            ),
            None,
        )
        if window_day is None:
            return None
        for day in self.sessions:
            if day in consumed or (not self.catch_up and day < window_day):
                continue
            opens_at = datetime.combine(max(day, window_day), self.opens, local.tzinfo)
            return day, max(now, opens_at)
        return None


def recipe_request(source, project, provider="rq"):
    return {
        "source": provider,
        "kind": "python_recipe",
        "project_id": project,
        "recipe_source": source,
        "recipe_source_sha256": hashlib.sha256(source.encode()).hexdigest(),
    }


@lru_cache(maxsize=32)
def _recipe_metadata(source):
    return inspect_data_recipe_source(source)


def session_source(source, session):
    inspection = _recipe_metadata(source)
    dates = {
        p.name: session for p in inspection.parameters if p.editable and p.name in {"start", "end"}
    }
    if dates and len(dates) != 2:
        raise ValueError(
            "Expose both start and end as literal parameters to schedule a daily range"
        )
    if all(p.default == session for p in inspection.parameters if p.name in dates):
        return source
    return update_recipe_parameters(source, dates)[0]


def enqueue(db, request, session=None):
    """Caller holds BEGIN IMMEDIATE, including occurrence insertion for plans."""
    raw = json.dumps(request, sort_keys=True)
    identity = dict(request)
    identity.pop("project_id", None)
    for field in ("datasets", "symbols", "daily_factors", "index_symbols"):
        if isinstance(identity.get(field), list):
            identity[field] = sorted(identity[field])
    key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    row = db.execute(
        "SELECT j.id FROM sync_work w JOIN sync_jobs j ON j.id=w.job_id "
        "WHERE w.work_key=? AND j.status IN ('queued','running') AND j.cancel_requested=0",
        (key,),
    ).fetchone()
    if row:
        return row[0]
    if session is not None:
        completed = db.execute(
            "SELECT j.id FROM sync_occurrences r JOIN sync_jobs j ON j.id=r.job_id "
            "JOIN sync_work w ON w.job_id=j.id WHERE r.session=? AND w.work_key=? "
            "AND j.status='succeeded' LIMIT 1",
            (session, key),
        ).fetchone()
        if completed:
            return completed[0]
    job_id = uuid4().hex[:16]
    db.execute(
        "INSERT INTO sync_jobs(id,source,status,request_json,created_at) VALUES(?,?,'queued',?,?)",
        (job_id, request["source"], raw, datetime.now(timezone.utc).isoformat()),
    )
    db.execute("INSERT INTO sync_work VALUES(?,?)", (job_id, key))
    return job_id


def public_failure(error):
    # Expose a stable remedy, without reflecting arbitrary vendor/recipe text.
    text = error.lower()
    if any(word in text for word in ("credentials", "authentication", "permission")):
        return "Check provider credentials and permissions."
    if "rate limit" in text:
        return "Provider rate limit reached."
    if any(word in text for word in ("network", "timeout", "connection")):
        return "Provider connection failed."
    return "Check recipe parameters and data validation."


class PlanStore:
    def __init__(self, operations):
        self.operations = operations

    def save(self, project, source, revision, schedule, provider="rq"):
        actual = inspect_data_recipe_source(source)
        if revision != actual.source_sha256:
            raise ValueError("Saved recipe revision changed. Reload the recipe.")
        # Use the original CST parameter editor to change only literal dates.
        session_source(source, str(schedule.sessions[0]))
        key = uuid4().hex
        with self.operations._connect() as db:
            db.execute(
                "INSERT INTO sync_plans(id,project,source,revision,schedule,provider) VALUES(?,?,?,?,?,?)",
                (key, project, source, revision, schedule.model_dump_json(), provider),
            )
        return key

    def enable(self, plan_id, enabled):
        with self.operations._connect() as db:
            if not db.execute(
                "UPDATE sync_plans SET enabled=? WHERE id=?", (enabled, plan_id)
            ).rowcount:
                raise KeyError(plan_id)

    def list(self, project=None, now=None):
        now = now or datetime.now(timezone.utc)
        with self.operations._connect() as db:
            plans = db.execute(
                "SELECT * FROM sync_plans WHERE (? IS NULL OR project=?) ORDER BY rowid",
                (project, project),
            ).fetchall()
            result = []
            for plan in plans:
                runs = [
                    dict(r)
                    for r in db.execute(
                        "SELECT r.session,r.job_id,j.status,j.progress,j.total,j.finished_at,j.error FROM "
                        "(SELECT * FROM sync_occurrences UNION ALL SELECT * FROM sync_previous_attempts) r "
                        "JOIN sync_jobs j ON j.id=r.job_id WHERE r.plan_id=? ORDER BY r.session DESC,j.created_at DESC",
                        (plan["id"],),
                    )
                ]
                for run in runs:
                    error = run.pop("error")
                    if error:
                        run["failure"] = public_failure(error)
                schedule = TradingSchedule.model_validate_json(plan["schedule"])
                upcoming = (
                    schedule.next_session({date.fromisoformat(r["session"]) for r in runs}, now)
                    if plan["enabled"]
                    else None
                )
                inspection = _recipe_metadata(plan["source"])
                result.append(
                    {
                        "recipe_id": inspection.recipe_id,
                        "id": plan["id"],
                        "project_id": plan["project"],
                        "source_revision": plan["revision"],
                        "provider": plan["provider"],
                        "enabled": bool(plan["enabled"]),
                        "schedule": schedule.model_dump(mode="json"),
                        "next_execution": upcoming[1].isoformat() if upcoming else None,
                        "last_success": max(
                            (r["finished_at"] for r in runs if r["status"] == "succeeded"),
                            default=None,
                        ),
                        "history": runs,
                    }
                )
        return result

    def resume(self, manager, plan_id, previous_id):
        with self.operations._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT r.session,j.status,j.request_json FROM sync_occurrences r "
                "JOIN sync_jobs j ON j.id=r.job_id WHERE r.plan_id=? AND j.id=?",
                (plan_id, previous_id),
            ).fetchone()
            if row is None:
                raise KeyError(previous_id)
            if row["status"] not in {"failed", "cancelled", "interrupted"}:
                raise ValueError("Only a stopped attempt can be resumed")
            prior = json.loads(row["request_json"])
            request = recipe_request(prior["recipe_source"], prior["project_id"], prior["source"])
            new_id = enqueue(db, request)
            db.execute(
                "INSERT INTO sync_previous_attempts VALUES(?,?,?)",
                (plan_id, row["session"], previous_id),
            )
            db.execute(
                "UPDATE sync_occurrences SET job_id=? WHERE plan_id=? AND job_id=?",
                (new_id, plan_id, previous_id),
            )
            db.execute(
                "INSERT OR IGNORE INTO sync_batch_journal SELECT ?,batch_key,payload "
                "FROM sync_batch_journal WHERE job_id=?",
                (new_id, previous_id),
            )
            db.execute(
                "INSERT OR IGNORE INTO sync_checkpoints SELECT ?,dataset_id,checkpoint,updated_at "
                "FROM sync_checkpoints WHERE job_id=?",
                (new_id, previous_id),
            )
        manager._schedule(new_id, request)
        return new_id

    def tick(self, manager, now=None):
        now = now or datetime.now(timezone.utc)
        with self.operations._connect() as db:
            ids = [r[0] for r in db.execute("SELECT id FROM sync_plans WHERE enabled=1")]
        for plan_id in ids:
            with self.operations._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                plan = db.execute(
                    "SELECT * FROM sync_plans WHERE id=? AND enabled=1", (plan_id,)
                ).fetchone()
                if not plan:
                    continue
                runs = db.execute(
                    "SELECT r.session,j.status FROM sync_occurrences r JOIN sync_jobs j ON r.job_id=j.id "
                    "WHERE plan_id=?",
                    (plan_id,),
                ).fetchall()
                if any(r["status"] in {"queued", "running"} for r in runs):
                    continue
                schedule = TradingSchedule.model_validate_json(plan["schedule"])
                due = schedule.next_session({date.fromisoformat(r["session"]) for r in runs}, now)
                if not due or due[1] > now:
                    continue
                session = due[0].isoformat()
                source = session_source(plan["source"], session)
                request = recipe_request(source, plan["project"], plan["provider"])
                job_id = enqueue(db, request, session)
                db.execute("INSERT INTO sync_occurrences VALUES(?,?,?)", (plan_id, session, job_id))
            manager._schedule(job_id, request)
