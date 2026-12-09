"""Keep website delivery state separate from the original paper study."""
from datetime import date, datetime, timedelta
import fcntl
import logging
import os
from pathlib import Path

from trading_system.agent_evidence import EvidenceInvalid, atomic_json, checked_root, read_json, safe_path

from .scheduler import BEIJING, NEW_YORK, read_session, utc_now
from .website import publish_session, _call, _request
from trading_system.agent_evidence import json_bytes

LOGGER = logging.getLogger(__name__)
SCHEMA = "tigerbot.website-delivery/v1"


def publish_daily_status(root, token, *, clock=utc_now, transport=_request):
    """Send only today's terminal notice. Successful research uses the verified ledger."""
    now = clock()
    session_day = (now.astimezone(BEIJING).date() - timedelta(days=1)).isoformat()
    path = safe_path(root, f"sessions/{session_day}.json", must_exist=False)
    if not path.is_file():
        return
    item = read_session(root, path)
    if item["status"] not in {"failed", "missed", "cancelled"}:
        return
    day = datetime.fromisoformat(item["due_at"]).astimezone(BEIJING).date().isoformat()
    if day != now.astimezone(BEIJING).date().isoformat():
        return
    code = (item["error"] or {}).get("code")
    if code not in {"MODEL_BALANCE_INSUFFICIENT", "DAILY_SPEND_LIMIT", "SPEND_AUTHORIZATION_BLOCKED", "MODEL_OUTPUT_TRUNCATED"}:
        code = {"failed": "RESEARCH_INCOMPLETE", "missed": "WINDOW_MISSED",
                "cancelled": "CANCELLED"}[item["status"]]
    notice = {"reportDate": day, "code": code}
    saved = safe_path(root, f"website/status/{day}.json", must_exist=False)
    if saved.exists() and read_json(root, f"website/status/{day}.json") == notice:
        return
    status, ack = _call(transport, "PUT", "/api/v1/research/daily-status",
                        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}, json_bytes(notice))
    if status != 200 or ack != notice:
        return {"status": "needs_reconcile", "code": "DAILY_STATUS_UNACKNOWLEDGED"}
    atomic_json(root, f"website/status/{day}.json", notice)
    return {"status": "daily_failure_visible", **notice}


def publish_next(root: Path, token: str, *, clock=utc_now, publisher=publish_session):
    """Publish one session at a time in oldest-first order on a separate timer."""
    if not token or not token.strip():
        return {"status": "blocked", "code": "SITE_TOKEN_MISSING"}
    checked_root(root, create=True)
    path = safe_path(root, "website.lock", must_exist=False)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy"}
        return _publish_next(root, token, clock, publisher)
    finally:
        os.close(fd)


def _publish_next(root, token, clock, publisher):
    cutoff = (clock().astimezone(NEW_YORK).date() - timedelta(days=7)).isoformat()
    sessions = checked_root(root / "sessions")
    for path in sorted(sessions.glob("????-??-??.json")):
        if path.stem < cutoff:
            continue
        try:
            session = date.fromisoformat(path.stem).isoformat()
            if session != path.stem:
                continue
            item = read_session(root, path)
        except (OSError, ValueError):
            LOGGER.warning("Cannot read a TigerBot session for website delivery")
            continue
        if item["status"] != "succeeded":
            continue
        relative = f"website/{session}.json"
        receipt_path = safe_path(root, relative, must_exist=False)
        if receipt_path.exists():
            saved = read_json(root, relative)
            if (not isinstance(saved, dict) or saved.get("schema_version") != SCHEMA
                    or saved.get("session") != session or saved.get("run_id") != item["run_id"]
                    or saved.get("receipt_sha256") != (item.get("proof") or {}).get("receipt_sha256")):
                raise EvidenceInvalid("RESULT_INVALID", "Stored Tiger website delivery differs from its original native run")
            if saved.get("status") == "published_and_verified":
                continue
        outcome = publisher(root, item, token)
        if (not isinstance(outcome, dict) or outcome.get("status")
                not in {"published_and_verified", "needs_reconcile", "blocked"}):
            raise EvidenceInvalid("RESULT_INVALID", "Invalid Tiger website publication outcome")
        state = {**outcome, "schema_version": SCHEMA, "session": session, "run_id": item["run_id"],
                 "receipt_sha256": (item.get("proof") or {}).get("receipt_sha256"), "checked_at": clock().isoformat()}
        atomic_json(root, relative, state)
        return {key: state[key] for key in ("session", "run_id", "status", "code", "report_status") if key in state}
    return {"status": "no_verified_report_pending"}
