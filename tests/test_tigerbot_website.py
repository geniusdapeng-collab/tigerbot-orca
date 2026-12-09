"""Public publisher checks using original receipt fixtures and an in-memory transport."""
from contextlib import closing
from copy import deepcopy
import hashlib
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import select
import subprocess

import pytest

from tigerbot import SESSION_SCHEMA
from tigerbot import website
from trading_system.agent_evidence import atomic_bytes, atomic_json, json_bytes

RUN_ID = "run-" + "7" * 32
SESSION = "2026-11-27"
KEY = f"tigerbot-us-public-research-{SESSION}"
REPORT_PATH = f"/api/v1/research/decision-report/{KEY}"
REPORT_META = "/api/public/decision-report/meta"
REPORT = ("<!doctype html><html><head><meta charset='utf-8'><title>晨报</title>"
          "<style>.card{padding:1rem}</style></head><body><div id='tab-daily'>"
          "<div id='daily-pane-today'>当日研究报告</div><div id='daily-pane-stock'>逐证券</div>"
          "<div id='daily-pane-history'>历史研究</div></div>"
          "<div id='tab-sim' style='display:none'>模拟盘</div>"
          "<div id='tab-philosophy' style='display:none'>交易理念</div></body></html>").encode()
REPORT_HASH = hashlib.sha256(REPORT).hexdigest()
TEST_RESEARCH_CREDENTIAL = secrets.token_urlsafe(36)
ACCEPTED = "2026-11-28T00:10:00.000Z"
STAGES = ("clean.llm_semantic", "tech.sentiment", "tech.risk", "sector.narrative", "decision.debate")


@pytest.fixture
def verified_session(tmp_path):
    series = "b" * 64
    summary = {
        "as_of": {"benchmark_last_bar": SESSION, "market_date": SESSION},
        "action_summary": "等待下一交易日的市场数据。",
        "cash_usd": 100000,
        "positions": [{"symbol": "FIXTURE", "quantity": 3}],
        "disclosures": {"synthetic": False, "execution_mode": "paper", "model_mode": "enabled",
                        "model_required": True, "scan_stats": {"universe_size": 231}},
        "model": {
            "provider": "deepseek", "model": "deepseek-flash", "release": "DeepSeek-V4.1-Flash-1017",
            "required": True, "all_required_completed": True, "required_stages": list(STAGES),
            "response_ids": [f"response-{i}" for i in range(len(STAGES))],
            "call_count": len(STAGES), "stage_counts": dict.fromkeys(STAGES, 1),
            "search_count": 10, "fetch_count": 2, "source_requests": 17,
            "search_mode": "intelligence_source_registry",
            "acquisition_contract": "tiger.intelligence-acquisition.v2", "bundle_id": "bundle_" + "1" * 32,
        },
        "execution_decisions": [{
            "symbol": "SPY", "action": "watch", "target_weight": 0, "action_summary": "继续观察",
            "why_this": "公开行情快照", "why_now": "收盘后复核", "entry_condition": "等待数据",
            "invalidation": "无法复核时停止", "risk_note": "没有执行计划", "sources": [],
            "market_evidence": [{"id": f"md_SPY_20261127_{series[:24]}", "symbol": "SPY",
                                 "as_of": SESSION, "close": 1e-6, "series_sha256": series}],
            "entry_price": None, "stop_price": None, "shares": None, "risk_usd": None,
            "time_stop_days": None, "valid_for": "2026-11-30T21:00:00Z", "reference_capital_usd": None,
        }],
    }
    original = {"schema": "tiger.receipt.v1", "run_id": RUN_ID, "status": "completed",
                "profile": "us-public-intelligence-paper-v2", "paper_account": "public-usd",
                "sealed_at_utc": "2026-11-27T23:58:30.123456+00:00", "summary": summary,
                "artifacts": [{"path": "work/reports/日报_20261127.html", "schema": "text/html",
                               "bytes": len(REPORT), "sha256": REPORT_HASH}]}
    artifact = atomic_json(tmp_path, f"artifacts/{SESSION}/receipt.json", original)
    atomic_bytes(tmp_path, f"artifacts/{SESSION}/report.html", REPORT)
    contents = artifact.read_bytes()
    receipt_hash = hashlib.sha256(contents).hexdigest()
    item = {"schema_version": SESSION_SCHEMA, "status": "succeeded", "session": SESSION,
            "run_id": RUN_ID, "summary": deepcopy(summary),
            "proof": {"ok": True, "receipt_sha256": receipt_hash},
            "artifacts": {"receipt.json": {"bytes": len(contents), "sha256": receipt_hash},
                          "report.html": {"bytes": len(REPORT), "sha256": REPORT_HASH}}}
    return tmp_path, item, original, artifact


class Site:
    def __init__(self):
        self.calls = []
        self.record = None
        self.receipt = None
        self.bodies = []
        self.dashboard_visible = True
        self.dashboard_mutation = {}
        self.private_status = 200
        self.drop_post = False
        self.commit_post = True
        self.post_status = 201
        self.report = None
        self.report_bodies = []
        self.drop_report_put = False
        self.commit_report_put = True
        self.report_public = True
        self.report_public_override = None

    def summary_methods(self):
        return [method for method, path, _ in self.calls if path not in {REPORT_PATH, REPORT_META}]

    def __call__(self, method, path, headers, body):
        self.calls.append((method, path, headers))
        if path == "/api/public/dashboard":
            assert method == "GET" and "Authorization" not in headers and body is None
            if not self.dashboard_visible:
                return 200, {"research": {"latest": None, "history": []}}
            public = deepcopy({k: v for k, v in self.record.items() if k not in {"idempotencyKey", "reportSha256"}})
            public["model"]["response_count"] = len(set(public["model"].pop("response_ids")))
            public.update(sequence=1, hash=self.receipt["hash"])
            public.update(self.dashboard_mutation)
            return 200, {"research": {"latest": None, "history": [public]}}
        if path == REPORT_META:
            assert method == "GET" and "Authorization" not in headers and body is None
            metadata = self.report_public_override or self.report
            return 200, {"report": ({key: metadata[key] for key in ("runId", "marketDate", "sha256")}
                                   if self.report_public else None)}
        assert headers["Authorization"] == f"Bearer {TEST_RESEARCH_CREDENTIAL}"
        if path == REPORT_PATH:
            if method == "GET":
                assert body is None
                return (200, deepcopy(self.report)) if self.report else (404, {})
            assert method == "PUT" and headers["Content-Type"] == "text/html; charset=utf-8"
            assert self.record["reportSha256"] == hashlib.sha256(body).hexdigest()
            self.report_bodies.append(body)
            if self.commit_report_put:
                self.report = {"status": "published", "runId": RUN_ID, "marketDate": SESSION, "sha256": REPORT_HASH}
            if self.drop_report_put:
                raise TimeoutError("fixture lost report upload response")
            return 201, deepcopy(self.report)
        if method == "GET":
            assert path == f"/api/v1/research/receipts/{KEY}" and body is None
            if self.private_status != 200:
                return self.private_status, {"error": {"code": "FIXTURE_REMOTE_ERROR"}}
            if self.receipt is None:
                return 404, {"error": {"code": "RECEIPT_NOT_FOUND"}}
            return 200, {"receipt": {**self.receipt, "unexpected": "must not reach state"}}
        assert method == "POST" and path == "/api/v1/research"
        assert headers["Idempotency-Key"] == KEY and headers["Content-Type"] == "application/json"
        record = json.loads(body)
        self.bodies.append(body)
        if self.commit_post:
            self.record = record
            payload_hash = hashlib.sha256(body).hexdigest()
            ledger = {"sequence": 1, "acceptedAt": ACCEPTED, "previousHash": "0" * 64,
                      "payloadHash": payload_hash}
            # Independent ledger hash using the exact already-canonical record body.
            rest = json_bytes(ledger).rstrip()
            prefix, separator, suffix = rest.partition(b',"sequence":')
            assert separator
            canonical = prefix + b',"record":' + body + separator + suffix
            self.receipt = {"schemaVersion": 1, "idempotencyKey": KEY, "asOf": record["asOf"],
                            "hash": hashlib.sha256(canonical).hexdigest(), "replayed": False, **ledger}
        if self.drop_post:
            raise TimeoutError("fixture lost write response")
        return self.post_status, {"receipt": deepcopy(self.receipt)}


def test_publishes_only_verified_v3_fields_with_private_and_anonymous_readbacks(verified_session, monkeypatch):
    monkeypatch.setenv("TIGERBOT_PNL_ORIGIN", "https://pnl.example.test")
    root, item, _, _ = verified_session
    site = Site()
    result = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert [(method, path) for method, path, _ in site.calls] == [
        ("GET", f"/api/v1/research/receipts/{KEY}"), ("POST", "/api/v1/research"),
        ("GET", f"/api/v1/research/receipts/{KEY}"), ("GET", "/api/public/dashboard"),
        ("GET", REPORT_PATH), ("PUT", REPORT_PATH), ("GET", REPORT_PATH), ("GET", REPORT_META),
    ]
    assert result["status"] == "published_and_verified"
    assert result["run_id"] == RUN_ID and result["public_url"] == "https://pnl.example.test"
    assert result["receipt_sha256"] == item["proof"]["receipt_sha256"]
    assert result["record_sha256"] == site.receipt["hash"]
    assert result["receipt"] == site.receipt
    assert result["report_status"] == "published" and result["report"] == site.report
    assert site.report_bodies == [REPORT]
    assert site.record["schemaVersion"] == 3
    assert site.record["reportSha256"] == REPORT_HASH
    assert site.record["asOf"] == "2026-11-27T23:58:30.123Z"
    assert site.record["dataAsOf"] == SESSION
    assert site.record["model"] == item["summary"]["model"]
    assert site.record["executionDecisions"] == item["summary"]["execution_decisions"]
    assert b'"close":0.000001' in site.bodies[0]
    assert b"cash_usd" not in site.bodies[0] and b"FIXTURE" not in site.bodies[0]
    assert TEST_RESEARCH_CREDENTIAL.encode() not in site.bodies[0]


def test_native_summary_survives_node_numbers_and_keeps_private_accounting_off_wire(verified_session):
    root, item, original, artifact = verified_session
    summary = original["summary"]
    summary["cash_usd"] = 100000.0
    summary["market_value_usd"] = -0.0
    summary["execution_decisions"][0]["target_weight"] = 0.0
    summary["model"]["chat_accounting"] = {"observed_attempts": [{"note": "private accounting fixture"}]}
    contents = json_bytes(original)
    artifact.write_bytes(contents)
    receipt_hash = hashlib.sha256(contents).hexdigest()
    item["proof"]["receipt_sha256"] = receipt_hash
    item["artifacts"]["receipt.json"] = {"bytes": len(contents), "sha256": receipt_hash}
    round_trip = subprocess.run(
        ["node", "-e", "process.stdout.write(JSON.stringify(JSON.parse(require('node:fs').readFileSync(0, 'utf8'))))"],
        input=json_bytes(summary), capture_output=True, check=True, timeout=10,
    )
    item["summary"] = json.loads(round_trip.stdout)
    assert json_bytes(item["summary"]) != json_bytes(summary)
    assert type(item["summary"]["cash_usd"]) is int
    assert type(item["summary"]["market_value_usd"]) is int

    site = Site()
    result = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert result["status"] == "published_and_verified"
    assert result["receipt_sha256"] == receipt_hash
    assert artifact.read_bytes() == contents
    assert site.record["model"] == {key: value for key, value in summary["model"].items()
                                    if key != "chat_accounting"}
    assert b"chat_accounting" not in site.bodies[0] and b"private accounting fixture" not in site.bodies[0]


@pytest.mark.parametrize("tamper", [
    "state", "proof", "summary", "numeric_value", "numeric_boolean", "numeric_string",
    "missing_nested", "artifact", "profile", "model", "link", "credential", "report", "report_proof",
    "report_missing",
])
def test_local_tampering_never_contacts_the_site(verified_session, tamper):
    root, item, original, artifact = verified_session
    if tamper == "state":
        item["status"] = "running"
    elif tamper == "proof":
        item["proof"]["ok"] = False
    elif tamper == "summary":
        item["summary"]["action_summary"] = "unbound"
    elif tamper == "numeric_value":
        item["summary"]["execution_decisions"][0]["target_weight"] = 0.001
    elif tamper == "numeric_boolean":
        item["summary"]["execution_decisions"][0]["target_weight"] = False
    elif tamper == "numeric_string":
        item["summary"]["execution_decisions"][0]["target_weight"] = "0"
    elif tamper == "missing_nested":
        del item["summary"]["execution_decisions"][0]["target_weight"]
    elif tamper == "artifact":
        artifact.write_bytes(b"changed")
    elif tamper == "report":
        artifact.with_name("report.html").write_bytes(REPORT + b"tampered")
    elif tamper == "report_missing":
        artifact.with_name("report.html").unlink()
    elif tamper == "report_proof":
        changed = REPORT + b"replacement report with matching workbench digest"
        artifact.with_name("report.html").write_bytes(changed)
        item["artifacts"]["report.html"] = {"bytes": len(changed), "sha256": hashlib.sha256(changed).hexdigest()}
    elif tamper == "link":
        replacement = artifact.with_name("danger.json")
        artifact.rename(replacement)
        artifact.symlink_to(replacement)
    else:
        if tamper == "profile":
            original["profile"] = "us-public-paper-v1"
        elif tamper == "model":
            original["summary"]["model"]["all_required_completed"] = False
        else:
            original["summary"]["action_summary"] = TEST_RESEARCH_CREDENTIAL
        contents = json_bytes(original)
        artifact.write_bytes(contents)
        receipt_hash = hashlib.sha256(contents).hexdigest()
        item["summary"] = deepcopy(original["summary"])
        item["proof"]["receipt_sha256"] = receipt_hash
        item["artifacts"]["receipt.json"] = {"bytes": len(contents), "sha256": receipt_hash}
    site = Site()
    assert website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site) == {
        "status": "blocked", "code": "PUBLICATION_EVIDENCE_INVALID"}
    assert site.calls == []


def test_missing_token_and_refused_or_redirected_read_never_post(verified_session):
    root, item, _, _ = verified_session
    site = Site()
    assert website.publish_session(root, item, "", transport=site)["code"] == "PUBLICATION_AUTHORITY_REQUIRED"
    assert site.calls == []
    site.private_status = 403
    assert website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)["code"] == "PUBLICATION_AUTHORITY_REJECTED"
    site.private_status = 307
    assert website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)["code"] == "PUBLICATION_REDIRECT"
    assert [call[0] for call in site.calls] == ["GET", "GET"]


def test_lost_write_and_delayed_dashboard_reconcile_without_repost(verified_session):
    root, item, _, _ = verified_session
    site = Site()
    site.drop_post = True
    site.dashboard_visible = False
    pending = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert pending == {"status": "needs_reconcile", "code": "PUBLICATION_PUBLIC_READBACK_MISSING"}
    site.dashboard_visible = True
    recovered = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert recovered["status"] == "published_and_verified"
    assert site.summary_methods() == ["GET", "POST", "GET", "GET", "GET", "GET"]


def test_unknown_absent_write_retries_exact_body_and_key(verified_session):
    root, item, _, _ = verified_session
    site = Site()
    site.drop_post = True
    site.commit_post = False
    pending = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert pending == {"status": "needs_reconcile", "code": "PUBLICATION_OUTCOME_UNKNOWN"}
    site.drop_post = False
    site.commit_post = True
    assert website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)["status"] == "published_and_verified"
    assert len(site.bodies) == 2 and site.bodies[0] == site.bodies[1]
    assert site.summary_methods() == ["GET", "POST", "GET", "GET", "POST", "GET", "GET"]


@pytest.mark.parametrize("changed", ["runId", "receiptHash", "hash", "summary"])
def test_public_mismatch_cannot_be_marked_delivered(verified_session, changed):
    root, item, _, _ = verified_session
    site = Site()
    site.dashboard_mutation = {changed: "mismatched"}
    assert website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)["code"] == "PUBLICATION_PUBLIC_READBACK_MISSING"


def test_private_receipt_hash_mismatch_prevents_another_write(verified_session):
    root, item, _, _ = verified_session
    site = Site()
    assert website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)["status"] == "published_and_verified"
    site.receipt["payloadHash"] = "f" * 64
    site.calls.clear()
    assert website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)["code"] == "PUBLICATION_RECEIPT_MISMATCH"
    assert [call[0] for call in site.calls] == ["GET"]


def test_report_timeout_and_public_lag_resume_without_replaying_committed_data(verified_session):
    root, item, _, _ = verified_session
    site = Site()
    site.drop_report_put = True
    site.commit_report_put = False
    first = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert first == {"status": "needs_reconcile", "code": "PUBLICATION_REPORT_OUTCOME_UNKNOWN"}
    site.commit_report_put = True
    site.report_public = False
    second = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert second == {"status": "needs_reconcile", "code": "PUBLICATION_REPORT_PUBLIC_READBACK_MISSING"}
    site.report_public = True
    final = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert final["status"] == "published_and_verified" and final["report"]["sha256"] == REPORT_HASH
    assert len(site.bodies) == 1 and site.report_bodies == [REPORT, REPORT]


def test_same_market_date_public_mismatch_cannot_be_marked_delivered(verified_session):
    root, item, _, _ = verified_session
    site = Site()
    site.report_public_override = {"status": "published", "runId": "run-" + "1" * 32,
                                   "marketDate": SESSION, "sha256": "a" * 64}
    result = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert result == {"status": "needs_reconcile", "code": "PUBLICATION_REPORT_PUBLIC_READBACK_MISSING"}
    site.report_public_override["marketDate"] = "2026-11-30"
    assert website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)["report"]["sha256"] == REPORT_HASH
    assert site.report_bodies == [REPORT]


def test_already_committed_legacy_summary_can_be_reconciled_without_html_write(verified_session):
    root, item, _, _ = verified_session
    site = Site()
    old, _ = website._record(root, item)
    old.pop("reportSha256")
    site("POST", "/api/v1/research", {"Authorization": f"Bearer {TEST_RESEARCH_CREDENTIAL}",
         "Content-Type": "application/json", "Idempotency-Key": KEY}, website._node_check("record", old))
    site.calls.clear()
    result = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=site)
    assert result["status"] == "published_and_verified" and result["report_status"] == "legacy_summary_only"
    assert "report" not in result and len(site.bodies) == 1 and site.report_bodies == []
    assert [call[0] for call in site.calls] == ["GET", "GET"]


def test_bot_publishes_to_the_real_pnl_http_handler_and_verifies_redacted_dashboard(verified_session):
    root, item, _, _ = verified_session
    program = """
import { createPnlServer } from './pnl/server.mjs';
import { randomBytes } from 'node:crypto';
const app = await createPnlServer({dataDir: process.argv[1],
  token: randomBytes(24).toString('hex'),
  researchToken: process.argv[2]});
await new Promise(resolve => app.server.listen(0, '127.0.0.1', resolve));
console.log(app.server.address().port);
process.stdin.resume();
process.stdin.once('end', () => app.close());
"""
    with subprocess.Popen(["node", "--input-type=module", "-e", program, str(root / "pnl-data"), TEST_RESEARCH_CREDENTIAL],
                          cwd=Path(__file__).resolve().parents[1], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as server:
        try:
            assert select.select([server.stdout], [], [], 10)[0], "PnL failed to start"
            port = int(server.stdout.readline())

            def transport(method, path, headers, body):
                with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as connection:
                    connection.request(method, path, body, headers)
                    response = connection.getresponse()
                    return response.status, json.load(response)

            first = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=transport)
            assert first["status"] == "published_and_verified", first
            assert first["report"] == {"status": "published", "runId": RUN_ID,
                                       "marketDate": SESSION, "sha256": REPORT_HASH}
            second = website.publish_session(root, item, TEST_RESEARCH_CREDENTIAL, transport=transport)
            assert second["record_sha256"] == first["record_sha256"]
            status, dashboard = transport("GET", "/api/public/dashboard", {}, None)
            assert status == 200 and dashboard["records"] == [] and len(dashboard["research"]["history"]) == 1
            public = dashboard["research"]["latest"]
            assert public["runId"] == RUN_ID and public["model"]["response_count"] == len(STAGES)
            assert "response_ids" not in public["model"] and "cash_usd" not in public and "reportSha256" not in public
        finally:
            try:
                server.communicate(b"", timeout=6)
            except subprocess.TimeoutExpired:
                server.kill()
                server.communicate()
