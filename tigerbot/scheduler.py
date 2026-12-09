"""Schedule a fixed Tiger paper research operation and publish verified artifacts."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
import fcntl
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from zoneinfo import ZoneInfo

from trading_system.admission_guards import TIGERBOT_NATIVE_PREPARATION_ENV, TIGERBOT_NATIVE_PREPARATION_SECONDS
from trading_system.agent_evidence import (
    EvidenceInvalid, atomic_bytes, atomic_json, checked_root, json_bytes, read_json, safe_path, strict_json, verify_ref,
)
from trading_system.market_close import completed_session, next_scheduled_close

from . import ARTIFACT_BYTES, SESSION_SCHEMA

ENGINE = Path(__file__).resolve().parents[1]
BEIJING = ZoneInfo("Asia/Shanghai")
NEW_YORK = ZoneInfo("America/New_York")
PROFILE = "us-public-intelligence-paper-v2"
RUNTIME_SECONDS = 5400
PROOF_TIMEOUT_SECONDS = 900
RUN_ID = re.compile(r"run-[a-f0-9]{32}")
ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{1,70}")
ACTIVE = {"waiting", "running", "needs_reconcile"}
TERMINAL = {"succeeded", "failed", "missed", "cancelled"}
MODEL = {"LLM_BACKEND": "api", "LLM_BASE_URL": "https://api.deepseek.com", "LLM_MODEL": "deepseek-flash"}
TRANSPORT_ERRORS = {"ACCOUNT_BUSY", "TIMEOUT", "RUNNER_FAILED", "RESULT_INVALID", "CANCELLED"}
LOGGER = logging.getLogger(__name__)


def utc_now():
    return datetime.now(timezone.utc)


def morning(now: datetime):
    """Return the New York assessment date for each Beijing morning."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Morning schedule requires a timezone-aware clock")
    local_date = now.astimezone(BEIJING).date()
    due = datetime.combine(local_date, time(7), BEIJING)
    close = completed_session(due)
    # The native system must also have a verified next session for signal expiry.
    next_scheduled_close(close.date())
    deadline = datetime.combine(local_date, time(9), BEIJING)
    return due.astimezone(NEW_YORK).date().isoformat(), due, deadline


def latest_start(deadline):
    return deadline - timedelta(seconds=RUNTIME_SECONDS, minutes=10)


def new_session(session, due, deadline):
    return {"schema_version": SESSION_SCHEMA, "session": session, "due_at": due.isoformat(),
            "report_date": due.astimezone(BEIJING).date().isoformat(),
            "market_close_date": completed_session(due).date().isoformat(),
            "deadline_at": deadline.isoformat(), "updated_at": None, "status": "waiting",
            "run_id": None, "error": None, "summary": None, "proof": None, "artifacts": {},
            "submission_started": False, "delivered_before_deadline": None, "events": []}


@contextmanager
def tick_lock(root):
    checked_root(root, create=True)
    path = safe_path(root, "tick.lock", must_exist=False)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def record(root, item, now, status, code=None, message=None):
    error = {"code": code, "message": message} if code else None
    if item["updated_at"] is not None and (item["status"], item["error"]) == (status, error):
        return item
    item.update(status=status, error=error, updated_at=now.isoformat())
    item["events"].append({"at": now.isoformat(), "status": status, "code": code})
    atomic_json(root, f"sessions/{item['session']}.json", item)
    return item


class Native:
    def __init__(self, root):
        self.root = root
        self.state = root / "paper"
        self.runtime_file = ENGINE / "config/agent-clients/paper-runtime-5400.json.example"

    def call(self, operation, payload, *, paper=False):
        env = os.environ.copy()
        for secret_name in ("TIGERBOT_WEB_PASSWORD", "TIGER_PNL_RESEARCH_WRITE_TOKEN", "TIGER_PNL_WRITE_TOKEN"):
            env.pop(secret_name, None)
        env.update(MODEL, TIGER_AGENT_RUNTIME_POLICY_FILE=str(self.runtime_file))
        env.pop(TIGERBOT_NATIVE_PREPARATION_ENV, None)
        tigerbot_run = operation == "run" and paper and payload.get("profile") == PROFILE
        if tigerbot_run:
            env["TIGERBOT_SPEND_DB"] = str(self.root / "deepseek-spend.sqlite")
            env["TIGERBOT_SPEND_POLICY"] = os.environ.get("TIGERBOT_SPEND_POLICY", "/etc/tigerbot-orca/model-budget.json")
            env[TIGERBOT_NATIVE_PREPARATION_ENV] = str(TIGERBOT_NATIVE_PREPARATION_SECONDS)
        args = [os.environ.get("TIGERBOT_NODE", "node"), str(ENGINE / "scripts/tiger-agent.mjs"),
                operation, "--python", os.environ.get("TIGERBOT_PYTHON", sys.executable),
                "--state-root", str(self.state), "--mode", "paper" if paper else "readonly",
                "--input-file", "-"]
        timeout = (TIGERBOT_NATIVE_PREPARATION_SECONDS + 75 if tigerbot_run else
                   675 if operation == "run" else
                   PROOF_TIMEOUT_SECONDS if operation in {"receipt", "verify"} else 70)
        try:
            with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, cwd=ENGINE, env=env) as child:
                try:
                    stdout, _ = child.communicate(json_bytes(payload), timeout=timeout)
                except subprocess.TimeoutExpired:
                    # The public CLI handles SIGTERM by closing its active runner group.
                    child.terminate()
                    try:
                        child.communicate(timeout=8)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.communicate()
                    return {"operation_ok": False, "error": {"code": "RUNNER_TRANSPORT"}}
                result = strict_json(stdout)
        except (OSError, ValueError, RecursionError):
            return {"operation_ok": False, "error": {"code": "RUNNER_TRANSPORT"}}
        if (not isinstance(result, dict) or result.get("schema_version") != "tiger.agent-result/v1"
                or result.get("operation") != operation
                or not isinstance(result.get("status"), str)
                or type(result.get("operation_ok")) is not bool
                or result["operation_ok"] != (child.returncode == 0)):
            return {"operation_ok": False, "error": {"code": "RUNNER_TRANSPORT"}}
        return result

    def doctor(self):
        readiness = self.call("doctor", {})
        discovery = self.call("describe", {"profile": PROFILE})
        configured = bool(os.environ.get("LLM_API_KEY", "").strip())
        data = readiness.get("data", {})
        runtime = data.get("business_runtime", {})
        native_ready = bool(readiness["operation_ok"] and discovery["operation_ok"]
                            and runtime.get("business_deadline_seconds") == RUNTIME_SECONDS)
        return {"ready": native_ready and configured, "native_ready": native_ready,
                "model_key_configured": configured, "model_key_verified": False,
                "business_deadline_seconds": runtime.get("business_deadline_seconds"),
                "profile": PROFILE, "execution_mode": "paper",
                "dependencies": data.get("dependencies"), "platform": data.get("platform")}


def native_code(response, default):
    error = response.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and ERROR_CODE.fullmatch(code) else default


def publish(root, native, item, now):
    run_id = item["run_id"]
    request = {"run_id": run_id}
    receipt = native.call("receipt", request)
    try:
        if (not receipt["operation_ok"] or receipt["status"] != "completed"
                or receipt["run_id"] != run_id or receipt["verification"]["ok"] is not True):
            raise ValueError("Native receipt incomplete")
        verify = native.call("verify", request)
        if (not verify["operation_ok"] or verify["status"] != "completed"
                or verify["run_id"] != run_id or verify["verification"]["ok"] is not True):
            raise ValueError("Native verification incomplete")
        proof = receipt["verification"]
        receipt_sha = proof["receipt_sha256"]
        if not re.fullmatch(r"[a-f0-9]{64}", receipt_sha) or receipt_sha != verify["verification"]["receipt_sha256"]:
            raise ValueError("Independent receipt digests differ")
        summary = receipt["summary"]
        as_of = summary["as_of"]
        admitted = datetime.fromisoformat(as_of["admitted_at_utc"])
        due = datetime.fromisoformat(item["due_at"])
        deadline = datetime.fromisoformat(item["deadline_at"])
        if (as_of["benchmark_last_bar"] != completed_session(due).date().isoformat()
                or not due <= admitted <= deadline - timedelta(seconds=RUNTIME_SECONDS)
                or as_of["market_date"] != admitted.astimezone(NEW_YORK).date().isoformat()
                or summary["disclosures"]["synthetic"] is not False
                or summary["disclosures"]["execution_mode"] != "paper"
                or summary["disclosures"]["model_mode"] != "enabled"):
            raise ValueError("Receipt is outside the scheduled public paper session")
        compact = as_of["market_date"].replace("-", "")
        wanted = {"report.html": f"work/reports/日报_{compact}.html",
                  "report.md": f"work/reports/日报_{compact}.md", "receipt.json": "receipt.json"}
        refs = {ref["path"]: ref for ref in receipt["evidence_refs"]}
        native_root = native.state / "runs" / run_id
        artifacts = {}
        for name, relative in wanted.items():
            ref = refs[relative]
            if type(ref["bytes"]) is not int or not 0 < ref["bytes"] <= ARTIFACT_BYTES:
                raise ValueError("Artifact is outside the supported size range")
            content = verify_ref(native_root, ref)
            if name == "receipt.json" and ref["sha256"] != receipt_sha:
                raise ValueError("Receipt artifact digest differs")
            atomic_bytes(root, f"artifacts/{item['session']}/{name}", content)
            artifacts[name] = {"sha256": ref["sha256"], "bytes": ref["bytes"]}
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return record(root, item, now(), "needs_reconcile", "PROOF_NOT_VERIFIED",
                      "Tiger 已返回完成状态，正在等待独立验真及日报完整性核对。")
    finished = now()
    item.update(summary=summary, proof=proof, artifacts=artifacts,
                delivered_before_deadline=finished < deadline)
    return record(root, item, finished, "succeeded")


def process(root, native, item, clock):
    if item["status"] in TERMINAL:
        return item
    now = clock()
    due = datetime.fromisoformat(item["due_at"])
    deadline = datetime.fromisoformat(item["deadline_at"])
    if now < due:
        return item
    run_id = item["run_id"]
    if not run_id:
        if now >= latest_start(deadline):
            if item["submission_started"]:
                return record(root, item, now, "needs_reconcile", "ADMISSION_UNKNOWN",
                              "接单回执未知，需核对原运行。排程已停止派发。")
            return record(root, item, now, "missed", (item["error"] or {}).get("code", "WINDOW_MISSED"),
                          "已过本场最后接单时间，未发起新研究。")
        if not item["submission_started"]:
            readiness = native.doctor()
            if not readiness["ready"]:
                code = "MODEL_KEY_MISSING" if not readiness["model_key_configured"] else "NATIVE_NOT_READY"
                return record(root, item, clock(), "waiting", code, "Tiger 运行配置尚未就绪。")
            # Recheck immediately before making the durable submission intent.
            if clock() >= latest_start(deadline):
                return record(root, item, clock(), "missed", "WINDOW_MISSED", "已过本场最后接单时间。")
            item["submission_started"] = True
            record(root, item, clock(), "running")
        result = native.call("run", {"schema_version": "tiger.agent-request/v1", "profile": PROFILE,
                                    "paper_account": "public-usd", "idempotency_key": "tigerbot-us-" + item["session"]},
                             paper=True)
        run_id = result.get("run_id")
        if isinstance(run_id, str) and RUN_ID.fullmatch(run_id):
            item["run_id"] = run_id
            # RUNNER_TRANSPORT and evidence errors are reconciled by original ID.
            # Persist identity even when the visible state remains running.
            atomic_json(root, f"sessions/{item['session']}.json", item)
        else:
            code = native_code(result, "ADMISSION_UNKNOWN")
            if code == "ACCOUNT_BUSY":
                item["submission_started"] = False
                return record(root, item, clock(), "waiting", code, "纸面账户已有运行，稍后核对。")
            if code in TRANSPORT_ERRORS | {"ADMISSION_UNKNOWN", "RUNNER_TRANSPORT"}:
                return record(root, item, clock(), "needs_reconcile", code, "等待 Tiger 原接单回执，可按同一编号恢复。")
            return record(root, item, clock(), "failed", code, "Tiger 拒绝了本场研究。")
    # The detailed status path observes liveness without replaying the receipt.
    response = native.call("status", {"run_id": run_id, "detail": "cards", "limit": 1})
    if not response["operation_ok"] or response.get("run_id") != run_id:
        return record(root, item, clock(), "needs_reconcile", native_code(response, "STATUS_UNAVAILABLE"),
                      "暂时无法核对 Tiger 原运行状态。")
    status = response["status"]
    if status == "completed":
        # The account commitment is visible before native closeout releases the run lock.
        if response.get("data", {}).get("active") is True:
            return record(root, item, clock(), "running")
        return publish(root, native, item, clock)
    if status in {"running", "accepted", "cancelling"}:
        return record(root, item, clock(), "running")
    if status == "interrupted":
        return record(root, item, clock(), "needs_reconcile", "INTERRUPTED",
                      "原运行中断，保留原身份和证据。")
    if status == "cancelled":
        return record(root, item, clock(), "cancelled", "CANCELLED", "原运行已停止。")
    if status in {"failed", "blocked", "completed_degraded"}:
        code = native_code(response.get("data", {}), "NATIVE_" + status.upper())
        messages = {"DAILY_SPEND_LIMIT": "剩余预算不足以发起下一次请求。",
                    "SPEND_AUTHORIZATION_BLOCKED": "本场费用授权或供应商费率未通过核验。",
                    "MODEL_BALANCE_INSUFFICIENT": "模型服务余额不足，本场研究已停止。",
                    "MODEL_OUTPUT_TRUNCATED": "文档提取输出被截断，本场未取得完整研究结果。"}
        return record(root, item, clock(), "failed", code, messages.get(code, "Tiger 原运行未通过完整研究交付条件。"))
    return record(root, item, clock(), "needs_reconcile", "STATUS_UNAVAILABLE", "等待了解原运行状态。")


def read_session(root, path):
    session = date.fromisoformat(path.stem).isoformat()
    item = read_json(root, f"sessions/{session}.json")
    try:
        due, deadline = (datetime.fromisoformat(item[key]) for key in ("due_at", "deadline_at"))
        identity = item["run_id"]
        valid = (item["schema_version"] == SESSION_SCHEMA and item["session"] == session
                 and item["status"] in ACTIVE | TERMINAL and due.utcoffset() is not None
                 and deadline.utcoffset() is not None and due < deadline
                 and (identity is None or isinstance(identity, str) and RUN_ID.fullmatch(identity))
                 and type(item["submission_started"]) is bool and isinstance(item["events"], list)
                 and (item["error"] is None or isinstance(item["error"], dict))
                 and isinstance(item["updated_at"], str))
    except (TypeError, ValueError, KeyError):
        valid = False
    if not valid:
        raise EvidenceInvalid("RESULT_INVALID", "Invalid TigerBot session state")
    return item


def tick(root, native, *, clock=utc_now):
    now = clock()
    current = morning(now)
    with tick_lock(root) as entered:
        if not entered:
            return {"status": "busy"}
        sessions = checked_root(root / "sessions", create=True)
        result = {"status": "no_due_session"}
        current_session = current[0] if current else None
        if current:
            session, due, deadline = current
            if now < due:
                return result
            path = safe_path(root, f"sessions/{session}.json", must_exist=False)
            item = read_session(root, path) if path.exists() else new_session(session, due, deadline)
            result = process(root, native, item, clock)
            if result["status"] in ACTIVE:
                # Proof of an older run can be expensive. Give the current
                # admission and its entire delivery window priority.
                follow_until = (latest_start(deadline) if not result["run_id"] and not result["submission_started"]
                                else deadline)
                return {**result, "follow_until": follow_until}
        # Reconcile known recent native runs after restart or a delayed receipt.
        # Old unresolved issues remain visible. They cannot start another paid job.
        cutoff = (now.astimezone(NEW_YORK).date() - timedelta(days=7)).isoformat()
        for path in sorted(sessions.glob("????-??-??.json"), reverse=True):
            if path.stem < cutoff:
                break
            if path.stem != current_session:
                try:
                    item = read_session(root, path)
                except (OSError, ValueError):
                    LOGGER.warning("Cannot reconcile a damaged prior TigerBot session record: %s", path.name)
                    continue
                if item["status"] in ACTIVE:
                    process(root, native, item, clock)
        return result
