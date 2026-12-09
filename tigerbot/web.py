"""Private, read-only workbench for archived TigerBot research results."""

from base64 import b64decode
from binascii import Error as Base64Error
from contextlib import contextmanager
from datetime import date, datetime
from hashlib import sha256
from hmac import compare_digest
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import isfinite
from pathlib import Path
from threading import BoundedSemaphore
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo
import ipaddress
import json
import logging
import os
import re
import socket
import stat

from . import ARTIFACT_BYTES, SESSION_SCHEMA


API = "/bot/v1/tasks"
PAGE_SIZE = 20
SESSION_BYTES = 16 * 1024 * 1024
BEIJING = ZoneInfo("Asia/Shanghai")
SESSION_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
STATUS = {
    "waiting": "等待运行", "running": "研究中", "needs_reconcile": "等待核对",
    "succeeded": "已核验", "failed": "运行失败", "missed": "错过时限", "cancelled": "已取消",
}
ARTIFACTS = {
    "report.html": ("日报 HTML", "application/octet-stream"),
    "report.md": ("日报 Markdown", "text/markdown; charset=utf-8"),
    "receipt.json": ("核验回执", "application/json; charset=utf-8"),
}
SUMMARY_KEYS = ("action", "action_summary", "market_view", "picks", "positions", "pending",
                "cash_usd", "equity_usd", "as_of", "model")
JOB_KEYS = ("schema_version", "session", "report_date", "market_close_date", "status", "updated_at", "due_at", "deadline_at", "run_id",
            "error", "delivered_before_deadline", "notification")
LOGGER = logging.getLogger(__name__)


class StateError(ValueError):
    """A stored session or result has inconsistent or unreadable evidence."""


def _session_date(value: str) -> bool:
    if not SESSION_PATTERN.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


@contextmanager
def _directory(root: Path, *folders: str):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for folder in folders:
            child = os.open(folder, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


def _read_file(root: Path, folders: tuple[str, ...], name: str, limit: int) -> bytes:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with _directory(root, *folders) as directory:
        descriptor = os.open(name, flags, dir_fd=directory)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                raise StateError("Invalid archived file")
            body = stream.read(limit + 1)
            if len(body) != info.st_size or len(body) > limit:
                raise StateError("Archived file changed while reading")
            return body


def _dates(root: Path) -> list[str]:
    try:
        with _directory(root, "sessions") as folder:
            names = os.listdir(folder)
    except FileNotFoundError:
        return []
    return sorted((name[:-5] for name in names
                   if name.endswith(".json") and _session_date(name[:-5])), reverse=True)


def _invalid_json_constant(_value):
    raise ValueError("Nonfinite JSON numbers are invalid")


def _finite_float(value: str) -> float:
    parsed = float(value)
    if not isfinite(parsed):
        raise ValueError("Nonfinite JSON numbers are invalid")
    return parsed


def _session(root: Path, session: str) -> dict:
    data = _read_file(root, ("sessions",), f"{session}.json", SESSION_BYTES)
    try:
        job = json.loads(data, parse_constant=_invalid_json_constant, parse_float=_finite_float)
    except (ValueError, UnicodeError, RecursionError):
        raise StateError("Invalid session record") from None
    if (not isinstance(job, dict) or job.get("schema_version") != SESSION_SCHEMA
            or job.get("session") != session or not isinstance(job.get("status"), str)
            or job["status"] not in STATUS or not isinstance(job.get("events"), list)):
        raise StateError("Invalid session record")
    return job


def _mapping(data) -> dict:
    return data if isinstance(data, dict) else {}


def _subset(data, keys) -> dict:
    values = _mapping(data)
    return {key: values[key] for key in keys if key in values}


def _verified(job: dict) -> bool:
    return (job["status"] == "succeeded" and _mapping(job.get("proof")).get("ok") is True
            and isinstance(job.get("summary"), dict))


def _artifact_refs(job: dict) -> dict:
    if not _verified(job):
        return {}
    entries = _mapping(job.get("artifacts"))
    valid = {}
    for name in ARTIFACTS:
        entry = _mapping(entries.get(name))
        size = entry.get("bytes")
        digest = entry.get("sha256")
        if (type(size) is int and 0 < size <= ARTIFACT_BYTES and isinstance(digest, str)
                and re.fullmatch(r"[0-9a-f]{64}", digest)):
            valid[name] = {"bytes": size, "sha256": digest}
    return valid


def _job_view(job: dict, *, detail: bool = False) -> dict:
    value = _subset(job, JOB_KEYS)
    value["error"] = _subset(value.get("error"), ("code", "message")) or None
    value["notification"] = _subset(value.get("notification"), ("status", "delivered_at", "code")) or None
    value["verified"] = _verified(job)
    if value["status"] == "succeeded" and not value["verified"]:
        value["status"] = "needs_reconcile"
        value["error"] = {"code": "PROOF_UNAVAILABLE", "message": "该次运行缺少有效核验回执。"}
    if detail:
        value["summary"] = _subset(job.get("summary"), SUMMARY_KEYS) if value["verified"] else None
        value["proof"] = (_subset(job.get("proof"), ("ok", "receipt_sha256", "evidence_count", "checks"))
                          if value["verified"] else None)
        value["artifacts"] = {name: {**ref, "url": _artifact_url(job["session"], name)}
                              for name, ref in _artifact_refs(job).items()}
    return value


def _events(job: dict, after: int) -> dict:
    entries = job["events"][after:after + PAGE_SIZE]
    events = [{"sequence": index, **_subset(event, ("at", "status", "code"))}
              for index, event in enumerate(entries, after + 1)]
    return {"session": job["session"], "events": events,
            "next_after": after + len(events), "has_more": after + len(events) < len(job["events"])}


def _archive_page(root: Path, days: list[str], before: str | None) -> dict:
    window = [day for day in days if before is None or day < before][:PAGE_SIZE + 1]
    items = []
    for day in window[:PAGE_SIZE]:
        try:
            items.append(_job_view(_session(root, day)))
        except (OSError, StateError):
            items.append({"session": day, "status": "unreadable", "verified": False})
    return {"tasks": items, "next_before": window[PAGE_SIZE - 1] if len(window) > PAGE_SIZE else None}


def _latest_result(root: Path, days: list[str]) -> dict | None:
    for day in days:
        try:
            job = _session(root, day)
        except (OSError, StateError):
            continue
        if _verified(job):
            return _job_view(job, detail=True)
    return None


def _artifact_url(session: str, name: str) -> str:
    return f"{API}/{session}/artifacts/{name}"


def _display(value, default="—") -> str:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return default
    return escape(str(value)) if value != "" else default


def _local_time(value, fmt="%m-%d %H:%M") -> str:
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value)
            if moment.tzinfo is not None:
                return moment.astimezone(BEIJING).strftime(fmt)
        except (ValueError, OverflowError):
            return "—"
    return "—"


def _funds(value) -> str:
    if type(value) is int:
        return f"{value:,}.00"
    return f"{value:,.2f}" if type(value) is float else "—"


def _badge(status: str) -> str:
    return f'<span class="badge {escape(status)}">{STATUS.get(status, "记录无法读取")}</span>'


def _number_or_count(value) -> str:
    if isinstance(value, (dict, list)):
        return str(len(value))
    return _display(value)


def _current(job: dict | None) -> str:
    if job is None:
        return ('<section class="card" aria-labelledby="current"><h2 id="current">最近运行</h2>'
                '<p class="empty">尚无运行记录。首个交易日任务开始后会显示在这里。</p></section>')
    status = job["status"]
    message = _mapping(job.get("error")).get("message")
    error = f'<p class="notice">{_display(message)}</p>' if isinstance(message, str) and message else ""
    run_id = _display(job.get("run_id"))
    return f'''<section class="card" aria-labelledby="current">
      <div class="section-title"><h2 id="current">所选运行</h2>{_badge(status)}</div>
      <p class="detail">报告日期（北京） {_display(job.get('report_date') or _local_time(job.get('due_at'), '%Y-%m-%d'))} · 行情收盘日（纽约） {_display(job.get('market_close_date') or job['session'])}</p>
      <dl class="metrics" aria-label="北京时间"><div><dt>计划开始</dt><dd>{_local_time(job.get('due_at'))}</dd></div>
      <div><dt>交付截止</dt><dd>{_local_time(job.get('deadline_at'))}</dd></div>
      <div><dt>最近更新</dt><dd>{_local_time(job.get('updated_at'))}</dd></div></dl>
      <p class="detail">以上时间为北京时间</p>{error}<p class="detail">原生运行编号 <code>{run_id}</code></p>
      <div class="links"><a href="{API}/{job['session']}">运行 JSON</a>
      <a href="{API}/{job['session']}/events">事件记录</a></div>
    </section>'''


def _report(result: dict | None, displayed: str | None) -> str:
    if result is None:
        return ('<section class="card" aria-labelledby="report"><h2 id="report">研究结果</h2>'
                '<p class="empty">暂无已核验日报。</p></section>')
    summary = _mapping(result.get("summary"))
    market_day = _mapping(summary.get("as_of")).get("benchmark_last_bar") or result["session"]
    title = "本次研究结果" if result["session"] == displayed else "最近已核验日报"
    delivery = result.get("delivered_before_deadline")
    timely = {True: '<span class="badge succeeded">按时交付</span>',
              False: '<span class="badge missed">超时交付</span>'}.get(delivery, "") if type(delivery) is bool else ""
    action = summary.get("action")
    actions = {"WAIT": "观望", "AVOID": "回避", "BUY": "纸面选中"}
    decision = actions.get(action, _display(action)) if isinstance(action, str) else "—"
    narrative = summary.get("action_summary")
    if not isinstance(narrative, str) or not narrative.strip():
        narrative = summary.get("market_view")
    links = "".join(f'<a href="{ref["url"]}">{ARTIFACTS[name][0]}</a>'
                    for name, ref in result["artifacts"].items())
    return f'''<section class="card report" aria-labelledby="report">
      <div class="section-title"><h2 id="report">{title}</h2>{timely}</div>
      <p class="detail">美股交易日 {_display(market_day)} · 纸面研究</p>
      <p class="decision">{decision}</p>
      <p class="narrative">{_display(narrative, '详见日报。')}</p>
      <dl class="metrics"><div><dt>纸面权益（USD）</dt><dd>{_funds(summary.get('equity_usd'))}</dd></div>
      <div><dt>纸面持仓</dt><dd>{_number_or_count(summary.get('positions'))}</dd></div>
      <div><dt>研究候选</dt><dd>{_number_or_count(summary.get('picks'))}</dd></div></dl>
      <div class="links downloads">{links}</div>
    </section>'''


def _history(page: dict, selected: str | None) -> str:
    rows = []
    for item in page["tasks"]:
        day = item["session"]
        current = ' aria-current="page"' if day == selected else ""
        rows.append(f'<li><a href="/?session={day}"{current}><time datetime="{day}">{day}</time></a>'
                    f'{_badge(item["status"])}</li>')
    content = (f'<ul class="history">{"".join(rows)}</ul>' if rows
               else '<p class="empty">暂无历史记录。</p>')
    older = page.get("next_before")
    next_link = f'<a class="button" href="/?before={older}">更早的运行</a>' if older else ""
    return f'<section class="card" aria-labelledby="history"><h2 id="history">运行历史</h2>{content}{next_link}</section>'


CSS = """
:root {color-scheme: dark; font-family: system-ui, sans-serif; color: #edf0f5; background: #12171e;
  --muted: #a7b3c2; --border: #303b49; --accent: #ffcc86; --panel: #1b232e}
* {box-sizing: border-box}
body {margin: 0; min-width: 0; line-height: 1.55}
header {border-bottom: 1px solid var(--border); background: #171e27}
.wrap {max-width: 1080px; margin: auto; padding-inline: clamp(16px, 4vw, 48px)}
.top {min-height: 70px; display: flex; justify-content: space-between; align-items: center; gap: 16px}
.brand {font-size: 1.25rem; font-weight: 780; color: var(--accent); text-decoration: none; letter-spacing: .025em}
.top a:last-child {font-size: .9rem}
main {padding-block: clamp(22px, 5vw, 48px)}
h1 {font-size: clamp(1.9rem, 5vw, 3rem); margin: 0 0 24px; letter-spacing: .015em; line-height: 1.14}
h2,p,dl,dd {margin: 0}
h2 {font-size: 1.1rem; line-height: 1.3}
a {color: var(--accent); text-decoration-thickness: 1px; text-underline-offset: .21em}
a:hover {color: #ffeccc}
a:active {color: #ecae61}
a:focus-visible {outline: 2px solid #fff; outline-offset: 4px; border-radius: 2px}
.grid {display: grid; grid-template-columns: minmax(0, 1.7fr) minmax(0, 1fr); gap: 16px; align-items: start}
.primary {display: grid; gap: 16px; min-width: 0}
.card {border: 1px solid var(--border); padding: clamp(16px, 3.2vw, 26px); border-radius: 14px; background: var(--panel);
  min-width: 0; overflow-wrap: anywhere}
.report {border-top: 2px solid #daa45d}
.section-title {display: flex; flex-wrap: wrap; align-items: center; gap: 10px; justify-content: space-between}
.badge {display: inline-block; white-space: nowrap; padding: 2px 9px; border-radius: 99px; font-size: .76rem;
  color: #e2e9f7; background: #344559; border: 1px solid #52637c}
.badge.succeeded {background: #213a35; color: #a7ebcc; border-color: #386958}
.badge.failed,.badge.missed,.badge.unreadable {background: #472c32; color: #ffd2d5; border-color: #82505c}
.badge.needs_reconcile,.badge.running {background: #423424; color: #ffe1a7; border-color: #8a6e43}
.metrics {display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 125px), 1fr)); gap: 14px;
  margin: 17px 0 13px; padding: 12px 0; border-block: 1px solid var(--border); font-size: .91rem}
.metrics dt,.detail,.empty {color: var(--muted); font-size: .87rem}
.metrics dd {font-weight: 660; font-variant-numeric: tabular-nums}
.detail,.empty,.notice,.narrative {margin-top: 10px}
code {color: #e0e7ef}
.notice {color: #ffd2d5}
.decision {font-size: 1.6rem; font-weight: 720; color: var(--accent); margin-top: 12px}
.narrative {white-space: pre-line; max-width: 65ch}
.links {display: flex; flex-wrap: wrap; gap: 8px 16px; font-size: .87rem; margin-top: 12px}
.downloads a,.button {display: inline-block; border: 1px solid #8a6e43; padding: 6px 10px; border-radius: 7px}
.downloads a:hover,.button:hover {background: #4a3b2c}
.history {list-style: none; padding: 0; margin: 12px 0; font-size: .9rem}
.history li {display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; justify-content: space-between;
  padding: 8px 0; border-bottom: 1px solid var(--border)}
.history [aria-current] {font-weight: 720}
@media (max-width: 710px) {.grid {grid-template-columns: minmax(0, 1fr)}}
"""


def _layout(content: str, *, title: str = "美股收盘简报") -> bytes:
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <title>{title} · TigerBot</title><style>{CSS}</style></head><body>
      <header><div class="wrap top"><a class="brand" href="/">TigerBot ORCA</a><a href="/">最新运行</a></div></header>
      <main class="wrap"><h1>{title}</h1>{content}</main></body></html>'''.encode()


def _home(state: Path, session: str | None, before: str | None) -> bytes:
    days = _dates(state)
    selected = session or (days[0] if days else None)
    job = _session(state, selected) if selected else None
    current = _job_view(job, detail=True) if job else None
    result = current if current and current["verified"] else _latest_result(state, days)
    timeline = _history(_archive_page(state, days, before), selected)
    return _layout(f'<div class="grid"><div class="primary">{_current(current)}'
                   f'{_report(result, selected)}</div>{timeline}</div>')


class _Handler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "TigerBot"
    sys_version = ""

    def log_message(self, *_args):
        return

    def _response(self, code, media, body, *, headers=()):
        self.send_response(code)
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, code, value, *, headers=()):
        self._response(code, "application/json; charset=utf-8",
                       json.dumps(value, ensure_ascii=False, allow_nan=False).encode(), headers=headers)

    def _authorized(self):
        credentials = self.headers.get_all("Authorization", [])
        if len(credentials) == 1:
            scheme, sep, encoded = credentials[0].partition(" ")
            if sep and scheme.lower() == "basic" and 0 < len(encoded) <= 1024:
                try:
                    actual = sha256(b64decode(encoded, validate=True)).digest()
                except (Base64Error, ValueError):
                    actual = b""
                if compare_digest(actual, self.server.workbench_auth):
                    return True
        self._json(HTTPStatus.UNAUTHORIZED, {"error": "AUTH_REQUIRED"},
                   headers=(("WWW-Authenticate", 'Basic realm="TigerBot", charset="UTF-8"'),))
        return False

    def _bad_request(self):
        self._json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_QUERY"})

    def _not_found(self):
        self._json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND"})

    def _method_not_allowed(self):
        if self._authorized():
            self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "METHOD_NOT_ALLOWED"},
                       headers=(("Allow", "GET, HEAD"),))

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _method_not_allowed

    def _download(self, state: Path, job: dict, name: str):
        ref = _artifact_refs(job).get(name)
        if ref is None:
            return self._not_found()
        try:
            body = _read_file(state, ("artifacts", job["session"]), name, ref["bytes"])
        except OSError:
            raise StateError("The archived result was not readable") from None
        if len(body) != ref["bytes"] or not compare_digest(sha256(body).hexdigest(), ref["sha256"]):
            raise StateError("The archived result did not match its verification metadata")
        self._response(HTTPStatus.OK, ARTIFACTS[name][1], body, headers=(
            ("Content-Disposition", f'attachment; filename="TigerBot-{job["session"]}-{name}"'),))

    def _serve(self):
        try:
            target = urlsplit(self.path)
            if target.scheme or target.netloc or target.fragment:
                return self._bad_request()
            query = parse_qs(target.query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
        except ValueError:
            return self._bad_request()
        if any(len(options) != 1 for options in query.values()):
            return self._bad_request()
        params = {key: values[0] for key, values in query.items()}
        state = self.server.workbench_state
        if target.path == "/":
            if set(params) - {"before", "session"} or not all(map(_session_date, params.values())):
                return self._bad_request()
            return self._response(HTTPStatus.OK, "text/html; charset=utf-8",
                                  _home(state, params.get("session"), params.get("before")))
        if target.path == "/bot/v1/projects/tigerbot/capabilities" and not params:
            return self._json(HTTPStatus.OK, {"projectId": "tigerbot", "capabilities": [{
                "capabilityId": "us-close-research", "version": "1", "trigger": "schedule",
                "executionMode": "paper", "access": "read_only", "tasks": API}]})
        if target.path == API:
            if set(params) - {"before"} or not all(map(_session_date, params.values())):
                return self._bad_request()
            return self._json(HTTPStatus.OK, _archive_page(state, _dates(state), params.get("before")))
        if not target.path.startswith(f"{API}/"):
            return self._not_found()
        parts = target.path[len(API) + 1:].split("/")
        if not _session_date(parts[0]):
            return self._not_found()
        job = _session(state, parts[0])
        if len(parts) == 1 and not params:
            return self._json(HTTPStatus.OK, _job_view(job, detail=True))
        if parts[1:] == ["events"]:
            cursor = params.get("after", "0")
            if set(params) - {"after"} or not re.fullmatch(r"[0-9]{1,9}", cursor):
                return self._bad_request()
            return self._json(HTTPStatus.OK, _events(job, int(cursor)))
        if len(parts) == 3 and parts[1] == "artifacts" and parts[2] in ARTIFACTS and not params:
            return self._download(state, job, parts[2])
        return self._not_found()

    def do_GET(self):
        if not self._authorized():
            return
        try:
            self._serve()
        except FileNotFoundError:
            self._not_found()
        except (OSError, StateError) as exc:
            if isinstance(exc, (BrokenPipeError, ConnectionResetError, TimeoutError)):
                return
            LOGGER.error("TigerBot workbench state read failed (%s)", type(exc).__name__)
            if self.path.partition("?")[0] == "/":
                self._response(HTTPStatus.SERVICE_UNAVAILABLE, "text/html; charset=utf-8", _layout(
                    '<p class="card notice">无法读取该运行记录。请检查工作台服务日志后刷新。</p>', title="运行记录暂不可用"))
            else:
                self._json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "STATE_UNAVAILABLE"})

    do_HEAD = do_GET


class _Server(ThreadingHTTPServer):
    """Bound concurrent reads and keep attachment buffers away from the worker process."""

    def __init__(self, state_dir: Path, bind: str, port: int, username: str, password: str):
        try:
            ip = ipaddress.ip_address(bind)
        except ValueError:
            raise ValueError("Workbench bind must be a loopback IP address") from None
        if not ip.is_loopback:
            raise ValueError("Workbench bind must be a loopback IP address")
        if ip.version == 6:
            self.address_family = socket.AF_INET6
        if not username or ":" in username or not password:
            raise ValueError("Workbench credentials are required")
        raw = f"{username}:{password}".encode()
        if len(raw) > 768 or any(code < 32 or code == 127 for code in raw):
            raise ValueError("Workbench credentials exceed the supported format")
        self.workbench_auth = sha256(raw).digest()
        self.workbench_state = state_dir.absolute()
        self._slots = BoundedSemaphore(8)
        super().__init__((bind, port), _Handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def serve(state_dir: Path, bind: str, port: int, username: str, password: str) -> None:
    """Serve the private workbench over a loopback listener."""
    with _Server(state_dir, bind, port, username, password) as server:
        LOGGER.info("TigerBot workbench listening on %s port %d", bind, server.server_port)
        server.serve_forever()
