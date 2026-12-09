"""Test website scheduling apart from original research execution."""
from datetime import datetime, timezone
import fcntl
from pathlib import Path

from trading_system.agent_evidence import atomic_json, read_json
from tigerbot.scheduler import BEIJING, new_session, record
from tigerbot.site_delivery import publish_next


NOW = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)


def set_session(root, day, status, run_digit):
    due = datetime.fromisoformat(day + "T07:00").replace(tzinfo=BEIJING)
    item = new_session(day, due, due.replace(hour=9))
    item.update(run_id="run-" + run_digit * 32, proof={"ok": True, "receipt_sha256": run_digit * 64})
    record(root, item, NOW, status)


def test_oldest_verified_report_first_and_daily_id_is_not_replayed(tmp_path):
    set_session(tmp_path, "2026-11-26", "failed", "1")
    set_session(tmp_path, "2026-11-27", "succeeded", "2")
    set_session(tmp_path, "2026-11-28", "succeeded", "3")
    calls = []

    def publish(_, item, token):
        assert token == "fixture"
        calls.append(item["session"])
        if len(calls) == 1:
            return {"status": "needs_reconcile", "code": "UNKNOWN"}
        return {"status": "published_and_verified", "record_sha256": "a" * 64}

    def tick():
        return publish_next(tmp_path, "fixture", clock=lambda: NOW, publisher=publish)

    assert tick()["status"] == "needs_reconcile"
    assert tick()["status"] == "published_and_verified"
    assert tick()["status"] == "published_and_verified"
    assert tick()["status"] == "no_verified_report_pending"
    assert calls == ["2026-11-27", "2026-11-27", "2026-11-28"]
    first = read_json(tmp_path, "website/2026-11-27.json")
    assert first["record_sha256"] == "a" * 64 and first["run_id"] == "run-" + "2" * 32
    assert "fixture" not in (tmp_path / "website/2026-11-27.json").read_text()


def test_unconfigured_and_overlapping_invocations_do_not_publish(tmp_path):
    def no_publication(*_):
        raise AssertionError("Unexpected publication attempt")

    assert publish_next(tmp_path, "", publisher=no_publication)["code"] == "SITE_TOKEN_MISSING"
    with (tmp_path / "website.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert publish_next(tmp_path, "fixture", publisher=no_publication)["status"] == "busy"


def test_skips_old_incomplete_and_corrupt_session_records(tmp_path, caplog):
    set_session(tmp_path, "2026-11-01", "succeeded", "1")
    set_session(tmp_path, "2026-11-29", "running", "2")
    atomic_json(tmp_path, "sessions/2026-11-28.json", {"schema_version": None})
    assert publish_next(tmp_path, "fixture", clock=lambda: NOW)["status"] == "no_verified_report_pending"
    assert "Cannot read a TigerBot session" in caplog.text


def test_failed_daily_notice_has_only_date_and_public_code_and_ack_is_reused(tmp_path):
    from tigerbot.site_delivery import publish_daily_status
    import json
    due = NOW.astimezone(BEIJING).replace(hour=7)
    item = new_session('2026-11-29', due, due.replace(hour=9))
    record(tmp_path, item, NOW, 'failed', 'MODEL_OUTPUT_TRUNCATED', 'private message')
    expected = {'reportDate':'2026-11-30','code':'MODEL_OUTPUT_TRUNCATED'}
    dispatched = []
    def transport(method, url, headers, body):
        dispatched.append(json.loads(body))
        assert method == 'PUT' and url.endswith('/daily-status')
        return 200, expected
    assert publish_daily_status(tmp_path,'fixture',clock=lambda: NOW,transport=transport)['status'] == 'daily_failure_visible'
    assert publish_daily_status(tmp_path,'fixture',clock=lambda: NOW,transport=transport) is None
    assert dispatched == [expected]
