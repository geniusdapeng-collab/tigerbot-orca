"""Scheduler contract checks with a fake authenticated native transport."""
from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from trading_system.admission_guards import TIGERBOT_NATIVE_PREPARATION_ENV
from tigerbot.scheduler import (
    BEIJING, PROFILE, Native, morning, read_session, tick, tick_lock,
)

RUN = "run-" + "2" * 32
SESSION = "2026-11-27"
DUE = datetime(2026, 11, 28, 7, tzinfo=BEIJING)


class NativeFixture:
    def __init__(self, root):
        self.state = root / "paper"
        self.available = True
        self.status = "running"
        self.active = False
        self.unknown = False
        self.calls = []
        self.benchmark_date = SESSION
        self.mismatch = False
        self.model_mode = "enabled"
        self.corrupt_artifact = False

    def doctor(self):
        self.calls.append(("doctor", {}))
        return {"ready": self.available, "model_key_configured": self.available}

    def call(self, operation, request, *, paper=False):
        self.calls.append((operation, request))
        if operation == "run":
            assert paper
            if self.unknown:
                return {"operation_ok": False, "error": {"code": "RUNNER_TRANSPORT"}}
            return {"operation_ok": True, "run_id": RUN, "status": "accepted"}
        assert not paper
        if operation == "status":
            assert request == {"run_id": RUN, "detail": "cards", "limit": 1}
            return {"operation_ok": True, "run_id": RUN, "status": self.status,
                    "data": {"active": self.active, "error": {"code": "MODEL_REQUIRED_FAILED"}}}
        assert operation in {"receipt", "verify"} and request == {"run_id": RUN}
        run = self.state / "runs" / RUN
        paths = {"receipt.json": b"{}", "work/reports/\u65e5\u62a5_20261127.html": b"<html>fixture</html>",
                 "work/reports/\u65e5\u62a5_20261127.md": b"# fixture"}
        refs = []
        for relative, body in paths.items():
            path = run / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body + b"changed" if relative.endswith(".html") and self.corrupt_artifact else body)
            refs.append({"path": relative, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(),
                         "schema": "fixture"})
        receipt_digest = refs[0]["sha256"]
        return {"operation_ok": True, "run_id": RUN, "status": "completed",
                "verification": {"ok": True, "receipt_sha256": "0" * 64 if operation == "verify" and self.mismatch else receipt_digest},
                "summary": {"action": "WAIT",
                            "as_of": {"market_date": SESSION, "benchmark_last_bar": self.benchmark_date,
                                      "admitted_at_utc": "2026-11-27T23:00:00+00:00"},
                            "disclosures": {"synthetic": False, "execution_mode": "paper", "model_mode": self.model_mode}},
                "evidence_refs": refs}


def at(minutes):
    return lambda: DUE + timedelta(minutes=minutes)


@pytest.mark.parametrize(("date_time", "session"), [
    (datetime(2026, 11, 28, 7), SESSION),  # shortened Black Friday session
    (datetime(2026, 11, 27, 7), "2026-11-26"),  # Thanksgiving closure
    (datetime(2026, 11, 30, 7), "2026-11-29"),  # Beijing Monday
    (datetime(2026, 12, 1, 7), "2026-11-30"),
    (datetime(2026, 7, 15, 7), "2026-07-14"),  # Eastern daylight time
])
def test_morning_is_the_exchange_session(date_time, session):
    plan = morning(date_time.replace(tzinfo=BEIJING))
    assert (plan[0] if plan else None) == session
    if plan:
        assert (plan[1].hour, plan[2].hour) == (7, 9)


def test_before_window_and_same_machine_overlap_do_not_submit(tmp_path):
    native = NativeFixture(tmp_path)
    assert tick(tmp_path, native, clock=at(-1))["status"] == "no_due_session"
    with tick_lock(tmp_path):
        assert tick(tmp_path, native, clock=at(0))["status"] == "busy"
    assert native.calls == []


def test_missing_key_and_missed_window_never_start_paper(tmp_path):
    native = NativeFixture(tmp_path)
    native.available = False
    waiting = tick(tmp_path, native, clock=at(0))
    assert waiting["status"] == "waiting" and waiting["error"]["code"] == "MODEL_KEY_MISSING"
    missed = tick(tmp_path, native, clock=at(20))
    assert missed["status"] == "missed" and missed["error"]["code"] == "MODEL_KEY_MISSING"
    assert native.calls == [("doctor", {})]
    assert not (tmp_path / "paper").exists()


def test_unknown_admission_reattaches_then_publishes_on_original_identity(tmp_path):
    native = NativeFixture(tmp_path)
    native.unknown = True
    incomplete = tick(tmp_path, native, clock=at(0))
    assert incomplete["status"] == "needs_reconcile" and incomplete["run_id"] is None
    native.unknown = False
    accepted = tick(tmp_path, native, clock=at(2))
    assert accepted["status"] == "running" and accepted["run_id"] == RUN
    requested = [payload for operation, payload in native.calls if operation == "run"]
    assert requested == [{"schema_version": "tiger.agent-request/v1", "profile": PROFILE,
                          "paper_account": "public-usd", "idempotency_key": "tigerbot-us-" + SESSION}] * 2
    # A fresh scheduler instance reads the original identity from disk.
    restarted = NativeFixture(tmp_path)
    restarted.status = "completed"
    done = tick(tmp_path, restarted, clock=at(88))
    assert done["status"] == "succeeded" and done["delivered_before_deadline"]
    assert list(done["artifacts"]) == ["report.html", "report.md", "receipt.json"]
    assert [operation for operation, _ in restarted.calls] == ["status", "receipt", "verify"]
    for name, ref in done["artifacts"].items():
        data = (tmp_path / "artifacts" / SESSION / name).read_bytes()
        assert len(data) == ref["bytes"] and hashlib.sha256(data).hexdigest() == ref["sha256"]
    assert tick(tmp_path, restarted, clock=at(120))["status"] == "succeeded"
    assert len(restarted.calls) == 3


def test_completed_commit_waits_for_native_closeout_before_proof(tmp_path):
    native = NativeFixture(tmp_path)
    tick(tmp_path, native, clock=at(0))
    native.calls.clear()
    native.status = "completed"
    native.active = True

    pending = tick(tmp_path, native, clock=at(88))
    assert pending["status"] == "running" and pending["proof"] is None
    assert pending["artifacts"] == {}
    assert native.calls == [("status", {"run_id": RUN, "detail": "cards", "limit": 1})]

    native.active = False
    done = tick(tmp_path, native, clock=at(89))
    assert done["status"] == "succeeded" and done["run_id"] == RUN
    assert done["delivered_before_deadline"] is True
    assert [operation for operation, _ in native.calls] == ["status", "status", "receipt", "verify"]


def test_unknown_admission_is_never_replayed_outside_start_window(tmp_path):
    native = NativeFixture(tmp_path)
    native.unknown = True
    tick(tmp_path, native, clock=at(0))
    assert tick(tmp_path, native, clock=at(21))["error"]["code"] == "ADMISSION_UNKNOWN"
    tick(tmp_path, native, clock=at(1500))
    assert len([op for op, _ in native.calls if op == "run"]) == 1


@pytest.mark.parametrize(("field", "value"), [
    ("benchmark_date", "2026-11-25"), ("mismatch", True),
    ("model_mode", "disabled"), ("corrupt_artifact", True),
])
def test_market_date_independent_proof_and_artifact_integrity_gate(tmp_path, field, value):
    native = NativeFixture(tmp_path)
    tick(tmp_path, native, clock=at(0))
    native.status = "completed"
    setattr(native, field, value)
    failed = tick(tmp_path, native, clock=at(82))
    assert failed["status"] == "needs_reconcile" and failed["artifacts"] == {}
    assert failed["summary"] is None and failed["proof"] is None


def test_late_verified_result_remains_late(tmp_path):
    native = NativeFixture(tmp_path)
    tick(tmp_path, native, clock=at(0))
    native.status = "completed"
    run = tick(tmp_path, native, clock=at(120))
    assert run["status"] == "succeeded" and run["delivered_before_deadline"] is False


def test_corrupt_prior_session_does_not_block_today(tmp_path, caplog):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "2026-11-25.json").write_text("{}")
    native = NativeFixture(tmp_path)
    result = tick(tmp_path, native, clock=at(0))
    assert result["status"] == "running" and result["session"] == SESSION
    native.status = "failed"
    assert tick(tmp_path, native, clock=at(10))["status"] == "failed"
    assert "Cannot reconcile a damaged prior TigerBot session record" in caplog.text


def test_prior_reconciliation_waits_until_current_session_is_processed(tmp_path):
    native = NativeFixture(tmp_path)
    prior = tick(tmp_path, native, clock=at(-2 * 24 * 60))
    assert prior["status"] == "running" and prior["session"] == "2026-11-25"
    native.calls.clear()
    assert tick(tmp_path, native, clock=at(-5))["status"] == "no_due_session"
    assert native.calls == []
    assert tick(tmp_path, native, clock=at(0))["status"] == "running"
    assert [operation for operation, _ in native.calls] == ["doctor", "run", "status"]
    native.calls.clear()
    native.status = "failed"
    assert tick(tmp_path, native, clock=at(10))["status"] == "failed"
    assert [operation for operation, _ in native.calls] == ["status", "status"]


@pytest.mark.parametrize(("native_state", "bot_state"), [
    ("failed", "failed"), ("completed_degraded", "failed"),
    ("interrupted", "needs_reconcile"), ("cancelled", "cancelled"),
])
def test_native_noncompletion_never_gets_artifact(tmp_path, native_state, bot_state):
    native = NativeFixture(tmp_path)
    tick(tmp_path, native, clock=at(0))
    native.status = native_state
    assert tick(tmp_path, native, clock=at(20))["status"] == bot_state
    row = read_session(tmp_path, Path(SESSION + ".json"))
    assert row["artifacts"] == {} and row["run_id"] == RUN


@pytest.mark.parametrize(("operation", "profile", "paper", "seconds", "preparation"), [
    ("receipt", None, False, 900, None),
    ("verify", None, False, 900, None),
    ("run", PROFILE, True, 1275, "1200"),
    ("run", PROFILE, False, 675, None),
    ("run", "us-public-paper-v1", True, 675, None),
    ("status", None, False, 70, None),
])
def test_native_calls_keep_operation_specific_timeout(
        tmp_path, monkeypatch, operation, profile, paper, seconds, preparation):
    spawn = MagicMock()
    child = spawn.return_value.__enter__.return_value
    child.returncode = 0
    child.communicate.return_value = (json.dumps({
        "schema_version": "tiger.agent-result/v1", "operation": operation,
        "operation_ok": True, "status": "accepted",
    }).encode(), None)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    payload = {"profile": profile} if operation == "run" else {"run_id": RUN}
    monkeypatch.setenv(TIGERBOT_NATIVE_PREPARATION_ENV, "1200")

    assert Native(tmp_path).call(operation, payload, paper=paper)["operation_ok"] is True
    child.communicate.assert_called_once()
    assert child.communicate.call_args.kwargs == {"timeout": seconds}
    assert spawn.call_args.kwargs["env"].get(TIGERBOT_NATIVE_PREPARATION_ENV) == preparation


def test_cli_doctor_uses_actual_tiger_without_a_key(tmp_path, monkeypatch):
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.setenv("TIGERBOT_STATE_DIR", str(tmp_path / "state"))
    result = subprocess.run([sys.executable, "-m", "tigerbot", "doctor"],
                            capture_output=True, text=True, timeout=40, check=False)
    report = json.loads(result.stdout)
    assert result.returncode == 2
    assert report["native_ready"] is True and report["model_key_configured"] is False
    assert report["business_deadline_seconds"] == 5400
    assert not (tmp_path / "state").exists()


def test_weekend_research_uses_daily_identity_and_last_cash_close(tmp_path):
    fixture = NativeFixture(tmp_path)
    for day, expected in [(5, '2026-12-04'), (6, '2026-12-05'), (7, '2026-12-06')]:
        now = datetime(2026, 12, day, 7, tzinfo=BEIJING)
        result = tick(tmp_path, fixture, clock=lambda: now)
        assert result['report_date'] == now.date().isoformat()
        assert result['market_close_date'] == '2026-12-04'
        assert result['session'] == expected
        assert result['status'] == 'running'
    assert len({payload['idempotency_key'] for op,payload in fixture.calls if op == 'run'}) == 3
