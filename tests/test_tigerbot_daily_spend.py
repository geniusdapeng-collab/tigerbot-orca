"""Budget checks use local SQLite and no paid transport."""
from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3

import pytest

from trading_system.llm import daily_spend as spend
from trading_system.redline.model_diagnostics import RequiredModelUnavailable


@pytest.fixture
def budget(tmp_path, monkeypatch):
    db = tmp_path / "spend.db"
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"daily_cny": 50, "valid_through": "2099-12-31"}))
    monkeypatch.setenv("TIGERBOT_SPEND_DB", str(db))
    monkeypatch.setenv("TIGERBOT_SPEND_POLICY", str(policy))
    monkeypatch.setattr(spend, "check_tariff", lambda: None)
    return db, policy


def test_worst_case_concurrent_attempts_then_settlement(budget):
    path = "/chat/completions"
    request = {"max_tokens": spend.MAX_OUTPUT_TOKENS}
    def attempt(_):
        try:
            return spend.reserve(path, request)
        except RequiredModelUnavailable as exc:
            assert exc.diagnostic["code"] == "DAILY_SPEND_LIMIT"
            return None
    with ThreadPoolExecutor(max_workers=12) as pool:
        tickets = [v for v in pool.map(attempt, range(20)) if v is not None]
    assert len(tickets) == 9
    # Invalid or absent usage leaves the full reservation on the original date.
    spend.settle(tickets[0], {"usage": {}}, chat=True)
    assert attempt(None) is None
    spend.settle(tickets[1], {"usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}}, chat=True)
    assert attempt(None) is not None
    with sqlite3.connect(budget[0]) as db:
        assert db.execute("SELECT settled FROM charges WHERE id=?", (tickets[1][1],)).fetchone() == (280,)
        assert db.execute("SELECT SUM(COALESCE(settled,reserved)) FROM charges").fetchone()[0] <= 50_000_000


@pytest.mark.parametrize("policy", [
    {"daily_cny": 50, "valid_through": "2000-01-01"},
    {"daily_cny": True, "valid_through": "2099-12-31"},
    {}, {"daily_cny": 50, "valid_through": "invalid"},
])
def test_bad_or_expired_policy_blocks_before_dispatch(budget, policy):
    budget[1].write_text(json.dumps(policy))
    with pytest.raises(RequiredModelUnavailable) as exc:
        spend.reserve("/v1/tools/search", {})
    assert exc.value.diagnostic["code"] == "SPEND_AUTHORIZATION_BLOCKED"
    assert not budget[0].exists()


def test_tariff_failure_stops_both_tools(budget, monkeypatch):
    def unavailable():
        raise OSError("pricing unavailable")
    monkeypatch.setattr(spend, "check_tariff", unavailable)
    with pytest.raises(RequiredModelUnavailable):
        spend.reserve("/v1/tools/fetch", {})
    monkeypatch.setattr(spend, "check_tariff", lambda: None)
    for path in ("/v1/tools/search", "/v1/tools/fetch"):
        assert spend.reserve(path, {})[2] == 5000


def test_resume_reloads_original_budget_without_shell_variables(tmp_path, monkeypatch):
    from trading_system.agent_runtime import run_environment
    work = tmp_path / "work"
    work.mkdir()
    for key in ("TIGERBOT_SPEND_DB", "TIGERBOT_SPEND_POLICY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TIGER_INTEL_BRAVE_API_KEY", "fixture")
    ledger = str(tmp_path / "ledger")
    policy = str(tmp_path / "policy")
    (tmp_path / "scheduled-spend.json").write_text(json.dumps({"ledger": ledger, "policy": policy}))
    env = run_environment(work, model_required=True)
    assert env["TIGERBOT_SPEND_DB"] == ledger and env["TIGERBOT_SPEND_POLICY"] == policy
    assert "TIGER_INTEL_BRAVE_API_KEY" not in env
    assert "TIGERBOT_SPEND_DB" not in run_environment(work)


def test_waiter_admits_only_after_settlement_releases_capacity(budget, monkeypatch):
    from threading import Event
    import time

    day_budget = {"daily_cny": 6, "valid_through": "2099-12-31"}
    budget[1].write_text(json.dumps(day_budget))
    path = "/chat/completions"
    request = {"max_tokens": spend.MAX_OUTPUT_TOKENS}
    first = spend.reserve(path, request)
    waiting = Event()
    observed = spend._try_reserve

    def observe(*args):
        result = observed(*args)
        if result is None:
            waiting.set()
        return result

    monkeypatch.setattr(spend, "_try_reserve", observe)
    with ThreadPoolExecutor(max_workers=1) as pool:
        second = pool.submit(spend.reserve, path, request, deadline=time.monotonic() + 5)
        assert waiting.wait(2)
        assert not second.done()
        with sqlite3.connect(budget[0]) as db:
            assert db.execute("SELECT count(*) FROM charges").fetchone() == (1,)
        spend.settle(first, {"usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}, chat=True)
        assert second.result(timeout=3)[1] != first[1]
    with sqlite3.connect(budget[0]) as db:
        assert db.execute("SELECT SUM(COALESCE(settled,reserved)) FROM charges").fetchone()[0] <= 6_000_000


def test_wait_preserves_unknown_charge_and_does_not_dispatch_after_deadline(budget):
    import time
    budget[1].write_text(json.dumps({"daily_cny": 6, "valid_through": "2099-12-31"}))
    path, request = "/chat/completions", {"max_tokens": spend.MAX_OUTPUT_TOKENS}
    first = spend.reserve(path, request)
    spend.settle(first, {"usage": {}}, chat=True)
    with pytest.raises(RequiredModelUnavailable) as exc:
        spend.reserve(path, request, deadline=time.monotonic() + 0.05)
    assert exc.value.diagnostic["code"] == "RESPONSE_DEADLINE"
    with sqlite3.connect(budget[0]) as db:
        assert db.execute("SELECT reserved,settled FROM charges").fetchall() == [(first[2], None)]
    with pytest.raises(RequiredModelUnavailable) as exc:
        spend.reserve("/v1/tools/fetch", {}, deadline=time.monotonic() - 1)
    assert exc.value.diagnostic["code"] == "RESPONSE_DEADLINE"


def test_genuine_daily_exhaustion_is_immediate_even_with_a_deadline(budget):
    import time
    budget[1].write_text(json.dumps({"daily_cny": 6, "valid_through": "2099-12-31"}))
    path, request = "/chat/completions", {"max_tokens": spend.MAX_OUTPUT_TOKENS}
    first = spend.reserve(path, request)
    spend.settle(first, {"usage": {"prompt_tokens": 500_000, "completion_tokens": 0,
                                   "total_tokens": 500_000}}, chat=True)
    with pytest.raises(RequiredModelUnavailable) as exc:
        spend.reserve(path, request, deadline=time.monotonic() + 1)
    assert exc.value.diagnostic["code"] == "DAILY_SPEND_LIMIT"
