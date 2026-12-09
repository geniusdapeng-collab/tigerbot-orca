"""Publish one verified research record and its official HTML to Tiger PnL."""
from __future__ import annotations

from datetime import date, datetime, timezone
from http.client import HTTPException, HTTPSConnection
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit

from trading_system.agent_evidence import digest, json_bytes, read_bytes, strict_json

from trading_system.market_close import completed_session

from . import ARTIFACT_BYTES, SESSION_SCHEMA

_RESEARCH = "/api/v1/research"
_DASHBOARD = "/api/public/dashboard"
_REPORT_META = "/api/public/decision-report/meta"
_MAX_RECORD_BYTES = 1024 * 1024
_MAX_REPORT_BYTES = 4 * 1024 * 1024
_MAX_DASHBOARD_BYTES = 32 * 1024 * 1024
_PROFILE = "us-public-intelligence-paper-v2"
_SOURCE_ROOT = Path(__file__).resolve().parents[1]
_RECEIPT_FIELDS = ("schemaVersion", "idempotencyKey", "sequence", "asOf", "acceptedAt",
                   "hash", "previousHash", "payloadHash", "replayed")
_PUBLIC_MODEL_FIELDS = (
    "provider", "model", "release", "required", "response_ids", "call_count",
    "required_stages", "stage_counts", "search_count", "search_mode", "all_required_completed",
    "fetch_count", "acquisition_contract", "bundle_id", "source_requests",
)
_RETRYABLE_HTTP = {408, 425, 429}

# Reuse the site's JavaScript schema and canonical hashing. Python and JavaScript
# serialize some numbers differently, which would break the ledger hash.
_NODE_CHECK = """
import { readFileSync } from 'node:fs';
import { canonical, validateResearch } from './pnl/lib/schema.mjs';
import { publicationReceiptMatches } from './pnl/publish.mjs';
import { publicResearch } from './pnl/lib/projection.mjs';
import { renderDecisionReport } from './pnl/lib/decision-report.mjs';
try {
  if (process.argv[1] === 'decision-report') {
    renderDecisionReport(readFileSync(0));
    process.exit(0);
  }
  const input = JSON.parse(readFileSync(0, 'utf8'));
  if (process.argv[1] === 'record') {
    if (input.schemaVersion !== 3) throw new Error();
    validateResearch(input);
    process.stdout.write(canonical(input));
  } else {
    const readback = publicationReceiptMatches(input.readback, input.record);
    process.stdout.write(JSON.stringify({
      readback,
      post: publicationReceiptMatches(input.post, input.record),
      publicRecord: readback ? publicResearch({
        sequence: input.readback.sequence, hash: input.readback.hash, record: input.record,
      }) : null,
    }));
  }
} catch {
  process.exitCode = 2;
}
"""


class _PublicationError(ValueError):
    def __init__(self, code, status):
        super().__init__(code)
        self.code = code
        self.status = status


def _node_check(operation, input_value):
    try:
        result = subprocess.run(
            [os.environ.get("TIGERBOT_NODE", "node"), "--input-type=module", "-e",
             _NODE_CHECK, operation],
            input=input_value if isinstance(input_value, bytes) else json_bytes(input_value),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", os.defpath)}, cwd=_SOURCE_ROOT,
            timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _PublicationError("PUBLICATION_VALIDATOR_UNAVAILABLE", "needs_reconcile") from exc
    if result.returncode == 2:
        raise ValueError("Invalid PnL research contract")
    if result.returncode:
        raise _PublicationError("PUBLICATION_VALIDATOR_UNAVAILABLE", "needs_reconcile")
    return result.stdout


def _same_json_value(left, right):
    # Node may return an integral float or signed zero as an integer. JSON
    # booleans have a separate type, even though Python compares them to numbers.
    if type(left) is not type(right):
        return type(left) in (int, float) and type(right) in (int, float) and left == right
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_json_value(value, right[key])
                                                   for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_json_value(a, b) for a, b in zip(left, right))
    return left == right


def _report_artifact(root, item, receipt, summary):
    market_date = summary["as_of"]["market_date"]
    if date.fromisoformat(market_date).isoformat() != market_date:
        raise ValueError("Invalid original report date")
    original_path = f"work/reports/日报_{market_date.replace('-', '')}.html"
    refs = [ref for ref in receipt["artifacts"] if ref["path"] == original_path]
    local = item["artifacts"]["report.html"]
    size, sha256 = local["bytes"], local["sha256"]
    expected = {"path": original_path, "schema": "text/html", "bytes": size, "sha256": sha256}
    if (refs != [expected] or not re.fullmatch(r"[a-f0-9]{64}", sha256)
            or type(size) is not int or not 0 < size <= _MAX_REPORT_BYTES):
        raise ValueError("Official HTML does not match the sealed receipt reference")
    content = read_bytes(root, f"artifacts/{item['session']}/report.html", limit=size)
    if len(content) != size or digest(content) != sha256:
        raise ValueError("Official HTML artifact integrity did not match")
    content.decode("utf-8")
    return content


def _record(root, item):
    if item["schema_version"] != SESSION_SCHEMA or item["status"] != "succeeded":
        raise ValueError("Session is not independently verified")
    session, run_id = item["session"], item["run_id"]
    if date.fromisoformat(session).isoformat() != session or not re.fullmatch(r"run-[a-f0-9]{32}", run_id):
        raise ValueError("Invalid publication identity")
    proof = item["proof"]
    receipt_hash = proof["receipt_sha256"]
    if proof["ok"] is not True or not re.fullmatch(r"(?!0{64})[a-f0-9]{64}", receipt_hash):
        raise ValueError("Missing independent receipt proof")
    ref = item["artifacts"]["receipt.json"]
    if (ref["sha256"] != receipt_hash or type(ref["bytes"]) is not int
            or not 0 < ref["bytes"] <= ARTIFACT_BYTES):
        raise ValueError("Invalid receipt artifact reference")
    content = read_bytes(root, f"artifacts/{session}/receipt.json", limit=ref["bytes"])
    if len(content) != ref["bytes"] or digest(content) != receipt_hash:
        raise ValueError("Receipt artifact integrity check did not match")
    receipt = strict_json(content)
    if (receipt["schema"] != "tiger.receipt.v1" or receipt["run_id"] != run_id
            or receipt["profile"] != _PROFILE or receipt["paper_account"] != "public-usd"
            or receipt["status"] != "completed"):
        raise ValueError("Original receipt identity differs")
    summary = receipt["summary"]
    if not _same_json_value(summary, item["summary"]):
        raise ValueError("Session summary differs from the verified receipt")
    disclosures = summary["disclosures"]
    close_date = item.get("market_close_date", session)
    if "market_close_date" in item and completed_session(datetime.fromisoformat(item["due_at"])).date().isoformat() != close_date:
        raise ValueError("Cash session disagrees with the scheduled run")
    if (summary["as_of"]["benchmark_last_bar"] != close_date
            or disclosures["synthetic"] is not False or disclosures["execution_mode"] != "paper"
            or disclosures["model_mode"] != "enabled" or disclosures["model_required"] is not True):
        raise ValueError("Verified session is outside the public research contract")
    report = _report_artifact(root, item, receipt, summary)
    sealed = datetime.fromisoformat(receipt["sealed_at_utc"])
    if sealed.utcoffset() is None:
        raise ValueError("Receipt seal time has no timezone")
    as_of = sealed.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    instructions = summary["execution_decisions"]
    decisions = [
        {"id": f"{run_id}-{row['action']}-{row['symbol']}", "symbol": row["symbol"],
         "action": row["action"], "targetWeight": row["target_weight"],
         "thesis": row["action_summary"], "decidedAt": as_of, "runId": run_id}
        for row in instructions
    ]
    record = {"schemaVersion": 3, "idempotencyKey": f"tigerbot-us-public-research-{session}",
              "asOf": as_of, "runId": run_id, "receiptHash": receipt_hash, "dataAsOf": close_date,
              "executionMode": "paper", "modelMode": "enabled", "status": "completed",
              "universeSize": disclosures["scan_stats"]["universe_size"],
              "summary": summary["action_summary"], "decisions": decisions,
              "model": {key: summary["model"][key] for key in _PUBLIC_MODEL_FIELDS},
              "executionDecisions": instructions, "reportSha256": digest(report)}
    return record, report


def publication_origin():
    raw = os.environ.get("TIGERBOT_PNL_ORIGIN", "").strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None
            or parsed.path not in {"", "/"} or parsed.query or parsed.fragment
            or any(ch.isspace() or ch == "\\" for ch in raw)):
        raise ValueError("TIGERBOT_PNL_ORIGIN must be a standalone HTTPS origin")
    _ = parsed.port
    return "https://" + parsed.netloc


def _request(method, path, headers, body=None):
    # A direct HTTPSConnection validates TLS and never follows a redirect.
    origin = publication_origin()
    if not origin:
        raise ValueError("TIGERBOT_PNL_ORIGIN is required")
    configured = urlsplit(origin)
    conn = HTTPSConnection(configured.hostname, configured.port, timeout=15)
    try:
        conn.request(method, path, body, {"Accept": "application/json", **headers})
        with conn.getresponse() as response:
            content_type = response.getheader("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                return response.status, None
            limit = _MAX_DASHBOARD_BYTES if path == _DASHBOARD else _MAX_RECORD_BYTES
            raw = response.read(limit + 1)
            if len(raw) > limit:
                return response.status, None
            try:
                payload = strict_json(raw)
            except (ValueError, RecursionError):
                return response.status, None
            return response.status, payload
    finally:
        conn.close()


def _call(transport, method, path, headers, body=None):
    try:
        status, payload = transport(method, path, headers, body)
    except (OSError, HTTPException):
        return None, None
    if status is not None and 300 <= status < 400:
        raise _PublicationError("PUBLICATION_REDIRECT", "blocked")
    return status, payload if isinstance(payload, dict) else {}


def _is_missing(status, payload):
    error = (payload or {}).get("error")
    return (status == 404 and isinstance(error, dict)
            and error.get("code") == "RECEIPT_NOT_FOUND")


def _read_receipt(transport, path, auth):
    status, payload = _call(transport, "GET", path, auth)
    if _is_missing(status, payload):
        return None
    if status in {401, 403}:
        raise _PublicationError("PUBLICATION_AUTHORITY_REJECTED", "blocked")
    if status != 200 or not isinstance(payload.get("receipt"), dict):
        raise _PublicationError("PUBLICATION_RECEIPT_UNAVAILABLE", "needs_reconcile")
    return payload["receipt"]


def _dashboard_matches(payload, expected):
    research = payload.get("research")
    if (not isinstance(expected, dict) or not isinstance(research, dict)
            or not isinstance(research.get("history"), list)):
        return False
    return any(row == expected for row in [research.get("latest"), *research["history"]])


def _report_matches(payload, expected):
    return all(payload.get(key) == value for key, value in expected.items())


def _read_report(transport, path, auth, expected):
    status, payload = _call(transport, "GET", path, auth)
    if status == 404:
        return None
    if status in {401, 403}:
        raise _PublicationError("PUBLICATION_AUTHORITY_REJECTED", "blocked")
    if status != 200:
        raise _PublicationError("PUBLICATION_REPORT_RECEIPT_UNAVAILABLE", "needs_reconcile")
    if not _report_matches(payload, expected):
        raise _PublicationError("PUBLICATION_REPORT_RECEIPT_MISMATCH", "needs_reconcile")
    return expected


def _public_report_matches(payload, expected):
    metadata = payload.get("report") if isinstance(payload, dict) else None
    if not isinstance(metadata, dict):
        return False
    if _report_matches(metadata, expected):
        return True
    try:
        market_date = metadata["marketDate"]
        return (date.fromisoformat(market_date).isoformat() == market_date
                and market_date > expected["marketDate"]
                and re.fullmatch(r"run-[a-f0-9]{32}", metadata["runId"]) is not None
                and re.fullmatch(r"[a-f0-9]{64}", metadata["sha256"]) is not None)
    except (KeyError, TypeError, ValueError):
        return False


def _publish_report(transport, record, content, auth):
    key = record["idempotencyKey"]
    path = f"{_RESEARCH}/decision-report/{key}"
    public_identity = {"runId": record["runId"], "marketDate": record["dataAsOf"],
                       "sha256": record["reportSha256"]}
    expected = {"status": "published", **public_identity}
    if _read_report(transport, path, auth, expected) is None:
        status, _ = _call(transport, "PUT", path,
                          {**auth, "Content-Type": "text/html; charset=utf-8"}, content)
        # A lost acknowledgement resolves using the original key and the same seal.
        if _read_report(transport, path, auth, expected) is None:
            if status in {401, 403}:
                raise _PublicationError("PUBLICATION_AUTHORITY_REJECTED", "blocked")
            if status is not None and 400 <= status < 500 and status not in _RETRYABLE_HTTP:
                raise _PublicationError("PUBLICATION_REPORT_REJECTED", "blocked")
            raise _PublicationError("PUBLICATION_REPORT_OUTCOME_UNKNOWN", "needs_reconcile")
    status, public = _call(transport, "GET", _REPORT_META, {"Cache-Control": "no-cache"})
    if status != 200 or not _public_report_matches(public, public_identity):
        raise _PublicationError("PUBLICATION_REPORT_PUBLIC_READBACK_MISSING", "needs_reconcile")
    return expected


def publish_session(root: Path, item: dict, token: str, *, transport=_request) -> dict:
    """Reconcile by the original key, then verify authenticated and public readbacks."""
    if not isinstance(token, str) or not re.fullmatch(r"[!-~]{32,512}", token):
        return {"status": "blocked", "code": "PUBLICATION_AUTHORITY_REQUIRED"}
    try:
        record, report = _record(root, item)
        _node_check("decision-report", report)
        content = _node_check("record", record)
        encoded_token = json_bytes(token).strip()[1:-1]
        if not 0 < len(content) <= _MAX_RECORD_BYTES or encoded_token in content or token.encode() in report:
            raise ValueError("Invalid public record or report body")
        # Match precisely what the JS server hashes and serializes.
        record = strict_json(content)
    except _PublicationError as exc:
        return {"status": exc.status, "code": exc.code}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return {"status": "blocked", "code": "PUBLICATION_EVIDENCE_INVALID"}

    key = record["idempotencyKey"]
    private_path = f"{_RESEARCH}/receipts/{key}"
    auth = {"Authorization": f"Bearer {token}"}
    try:
        posted = None
        receipt = _read_receipt(transport, private_path, auth)
        if receipt is None:
            status, ack = _call(transport, "POST", _RESEARCH,
                                {**auth, "Content-Type": "application/json", "Idempotency-Key": key},
                                content)
            posted = ack.get("receipt") if status in {200, 201} else None
            # A lost POST or malformed response is never permission to mint a
            # fresh key. A later tick will start with the same receipt read.
            receipt = _read_receipt(transport, private_path, auth)
            if receipt is None:
                if status in {401, 403}:
                    raise _PublicationError("PUBLICATION_AUTHORITY_REJECTED", "blocked")
                if status is not None and 400 <= status < 500 and status not in _RETRYABLE_HTTP:
                    raise _PublicationError("PUBLICATION_PAYLOAD_REJECTED", "blocked")
                raise _PublicationError("PUBLICATION_OUTCOME_UNKNOWN", "needs_reconcile")
        verified = strict_json(_node_check(
            "receipts", {"readback": receipt, "post": posted, "record": record}))
        legacy = False
        if verified["readback"] is not True:
            # A pre-upgrade POST may already have committed this key without an HTML hash.
            legacy_record = {k: v for k, v in record.items() if k != "reportSha256"}
            verified = strict_json(_node_check(
                "receipts", {"readback": receipt, "post": posted, "record": legacy_record}))
            legacy = verified["readback"] is True
        if (verified["readback"] is not True
                or verified["post"] is True and posted["hash"] != receipt["hash"]
                or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z",
                                    receipt["acceptedAt"])):
            raise _PublicationError("PUBLICATION_RECEIPT_MISMATCH", "needs_reconcile")
        status, public = _call(transport, "GET", _DASHBOARD, {"Cache-Control": "no-cache"})
        if status != 200 or not _dashboard_matches(public, verified["publicRecord"]):
            raise _PublicationError("PUBLICATION_PUBLIC_READBACK_MISSING", "needs_reconcile")
        delivery = {"report_status": "legacy_summary_only"} if legacy else {
            "report_status": "published", "report": _publish_report(transport, record, report, auth),
        }
    except _PublicationError as exc:
        return {"status": exc.status, "code": exc.code}
    except (ValueError, TypeError, KeyError, RecursionError):
        return {"status": "needs_reconcile", "code": "PUBLICATION_RECEIPT_MISMATCH"}

    return {**delivery, "status": "published_and_verified", "run_id": record["runId"],
            "receipt_sha256": record["receiptHash"], "record_sha256": receipt["hash"],
            "public_url": publication_origin(), "receipt": {key: receipt[key] for key in _RECEIPT_FIELDS}}
