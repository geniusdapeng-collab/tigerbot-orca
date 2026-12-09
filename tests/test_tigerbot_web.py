"""Exercise the workbench through loopback HTTP with synthetic test records."""

from base64 import b64encode
from datetime import date, timedelta
from hashlib import sha256
from http.client import HTTPConnection
from threading import Thread
import json
import os

import pytest

from tigerbot.web import API, ARTIFACTS, _Server

OLDER = "2026-11-25"
LATEST = "2026-11-27"
AUTH = {"Authorization": "Basic " + b64encode(b"fixture:fixture-workbench").decode()}


def _store(root, session, status="succeeded", *, with_proof=True, events=None):
    job = {
        "schema_version": "tigerbot.session/v1", "session": session, "status": status,
        "updated_at": "2026-11-28T00:05:00Z", "due_at": "2026-11-27T23:00:00Z",
        "deadline_at": "2026-11-28T01:00:00Z", "run_id": "run-fixture", "events": events or [],
        "error": None, "summary": None, "proof": None, "artifacts": {},
    }
    if status == "succeeded":
        job.update(summary={"action": "WAIT", "action_summary": '<script>fixture</script>',
                            "positions": {}, "picks": [], "equity_usd": 100_000.0,
                            "as_of": {"market_date": "2026-11-28", "benchmark_last_bar": session}}, proof={"ok": with_proof},
                   delivered_before_deadline=True)
        artifacts = root / "artifacts" / session
        artifacts.mkdir(parents=True, exist_ok=True)
        for name in ARTIFACTS:
            body = f"fixture {name}".encode()
            (artifacts / name).write_bytes(body)
            job["artifacts"][name] = {"sha256": sha256(body).hexdigest(), "bytes": len(body)}
    if status == "failed":
        job["error"] = {"code": "DATA_MISSING", "message": "收盘行情未齐。", "internal": "fixture-private"}
    sessions = root / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{session}.json").write_text(json.dumps(job), encoding="utf-8")


@pytest.fixture
def workbench(tmp_path):
    with _Server(tmp_path, "127.0.0.1", 0, "fixture", "fixture-workbench") as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        worker.start()

        def fetch(path, auth=AUTH, method="GET"):
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                connection.request(method, path, headers=auth)
                response = connection.getresponse()
                return response.status, response.headers, response.read()
            finally:
                connection.close()

        try:
            yield fetch
        finally:
            server.shutdown()
            worker.join(timeout=3)
            assert not worker.is_alive()


def test_private_and_read_only(workbench, tmp_path):
    _store(tmp_path, LATEST)
    for path in ("/", API, f"{API}/{LATEST}/events", f"{API}/{LATEST}/artifacts/receipt.json"):
        status, headers, body = workbench(path, auth={})
        assert status == 401 and headers["WWW-Authenticate"].startswith("Basic ")
        assert headers["Cache-Control"] == "private, no-store"
        assert json.loads(body) == {"error": "AUTH_REQUIRED"}
    for invalid in ("Basic ", "Basic ###", "Bearer foo", "Basic Zm9vOmJhcg=="):
        assert workbench(API, auth={"Authorization": invalid})[0] == 401
    assert workbench(API, method="POST")[0] == workbench(API, method="DELETE")[0] == 405
    status, headers, body = workbench(API, method="HEAD")
    assert status == 200 and int(headers["Content-Length"]) > 0 and body == b""
    assert workbench("/bot/v1/projects/tigerbot/capabilities")[0] == 200
    with pytest.raises(ValueError, match="loopback"):
        _Server(tmp_path, "0.0.0.0", 0, "fixture", "fixture-workbench")
    with pytest.raises(ValueError, match="required"):
        _Server(tmp_path, "127.0.0.1", 0, "fixture", "")


def test_latest_failure_stays_distinct_from_verified_report(workbench, tmp_path):
    assert "尚无运行记录" in workbench("/")[2].decode()
    _store(tmp_path, OLDER)
    _store(tmp_path, LATEST, "failed")
    status, headers, body = workbench("/")
    html = body.decode()
    assert status == 200 and "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "运行失败" in html and "收盘行情未齐。" in html and "最近已核验日报" in html
    assert f"{API}/{OLDER}/artifacts/report.html" in html
    assert f"{API}/{LATEST}/artifacts/report.html" not in html
    assert "&lt;script&gt;fixture&lt;/script&gt;" in html and "<script>fixture</script>" not in html
    older = workbench(f"/?session={OLDER}")[2].decode()
    assert "本次研究结果" in older and "按时交付" in older
    assert f"美股交易日 {OLDER}" in older and "美股交易日 2026-11-28" not in older
    latest = json.loads(workbench(f"{API}/{LATEST}")[2])
    assert not latest["verified"] and latest["summary"] is None and not latest["artifacts"]
    assert latest["error"] == {"code": "DATA_MISSING", "message": "收盘行情未齐。"}


def test_success_flag_without_proof_is_not_report(workbench, tmp_path):
    _store(tmp_path, LATEST, with_proof=False)
    detail = json.loads(workbench(f"{API}/{LATEST}")[2])
    assert detail["status"] == "needs_reconcile" and not detail["verified"]
    assert "暂无已核验日报" in workbench("/")[2].decode()
    assert workbench(f"{API}/{LATEST}/artifacts/report.html")[0] == 404


def test_archive_and_event_pagination(workbench, tmp_path):
    dates = [str(date(2026, 11, 30) - timedelta(days=i)) for i in range(23)]
    events = [{"at": "2026-11-27T23:00:00Z", "status": "waiting"}] * 24
    for day in dates:
        _store(tmp_path, day, "waiting", events=events)
    first = json.loads(workbench(API)[2])
    assert [item["session"] for item in first["tasks"]] == dates[:20]
    second = json.loads(workbench(f"{API}?before={first['next_before']}")[2])
    assert [item["session"] for item in second["tasks"]] == dates[20:]
    assert second["next_before"] is None
    path = f"{API}/{dates[0]}/events"
    first_events = json.loads(workbench(path)[2])
    assert first_events["next_after"] == 20 and first_events["has_more"]
    next_events = json.loads(workbench(f"{path}?after=20")[2])
    assert [event["sequence"] for event in next_events["events"]] == [21, 22, 23, 24]
    assert next_events["next_after"] == 24 and not next_events["has_more"]
    assert workbench(f"{path}?after=-1")[0] == workbench(f"{path}?after=0&after=1")[0] == 400
    assert workbench("/?session=2026-02-29")[0] == 400


def test_attachment_readback_checks_digest_and_path(workbench, tmp_path):
    _store(tmp_path, LATEST)
    path = f"{API}/{LATEST}/artifacts/report.html"
    status, headers, body = workbench(path)
    assert (status, body) == (200, b"fixture report.html")
    assert headers["Content-Type"] == "application/octet-stream"
    assert headers["Content-Disposition"] == f'attachment; filename="TigerBot-{LATEST}-report.html"'
    assert workbench(f"{API}/{LATEST}/artifacts/%2e%2e")[0] == 404
    assert workbench(f"{API}/%2e%2e/artifacts/report.html")[0] == 404
    artifact = tmp_path / "artifacts" / LATEST / "report.html"
    artifact.write_bytes(b"x" * len(body))
    assert workbench(path)[0] == 503
    artifact.unlink()
    outside = tmp_path / "outside.html"
    outside.write_bytes(body)
    artifact.symlink_to(outside)
    assert workbench(path)[0] == 503
    artifact.unlink()
    os.link(outside, artifact)
    assert workbench(path)[0] == 503
    artifact.unlink()
    os.mkfifo(artifact)
    assert workbench(path)[0] == 503


def test_corrupt_current_surfaces_error_and_history_keeps_older(workbench, tmp_path):
    _store(tmp_path, OLDER)
    _store(tmp_path, LATEST)
    (tmp_path / "sessions" / f"{LATEST}.json").write_text('{"schema_version": NaN}')
    status, _headers, body = workbench("/")
    assert status == 503 and "运行记录暂不可用" in body.decode()
    assert workbench(f"/?session={OLDER}")[0] == 200
    history = json.loads(workbench(API)[2])["tasks"]
    assert [item["status"] for item in history] == ["unreadable", "succeeded"]
    assert workbench(f"{API}/{LATEST}")[0] == 503
