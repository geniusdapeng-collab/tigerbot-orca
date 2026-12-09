"""Daily DeepSeek spend reservations for the scheduled TigerBot paper worker."""
from contextlib import closing
from datetime import date, datetime
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from ..redline.model_diagnostics import RequiredModelUnavailable
from .model_budget import CONTEXT_TOKENS, MAX_OUTPUT_TOKENS

BEIJING = ZoneInfo("Asia/Shanghai")
PRICE_LIST = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
# Integer millionths of a yuan, at peak uncached rates.
INPUT_RATE, OUTPUT_RATE, TOOL_COST = 2, 8, 5000


class TariffTable(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in {"th", "td"} and self.row is not None:
            self.row.append("")

    def handle_data(self, data):
        if self.row:
            self.row[-1] += data

    def handle_endtag(self, tag):
        if tag == "tr" and self.row is not None:
            self.rows.append(tuple(cell.strip() for cell in self.row))
            self.row = None


def check_tariff():
    with urlopen(PRICE_LIST, timeout=10) as response:
        if response.geturl() != PRICE_LIST:
            raise ValueError("Unexpected tariff source")
        raw = response.read(1024 * 1024)
    table = TariffTable()
    table.feed(raw.decode("utf-8"))
    rows = table.rows
    start = rows.index(("价格(2)", "百万tokens输入（缓存命中）", "空闲时段", "0.02元", "0.15元"))
    if (("模型", "deepseek-flash(1)", "deepseek-v4-pro") not in rows
            or rows[start + 1:start + 6] != [
                ("高峰时段", "0.04元", "0.30元"),
                ("百万tokens输入（缓存未命中）", "空闲时段", "1元", "4.5元"),
                ("高峰时段", "2元", "9.0元"), ("百万tokens输出", "空闲时段", "4元", "13.5元"),
                ("高峰时段", "8元", "27.0元")]
            or any((name, "每 1,000 次成功请求", "5元") not in rows for name in ("Search API（文字）", "Fetch API"))):
        raise ValueError("Tariff changed")


def _daily_authorization():
    today = datetime.now(BEIJING).date()
    policy = json.loads(Path(os.environ["TIGERBOT_SPEND_POLICY"]).read_text())
    cap = policy["daily_cny"]
    if type(cap) is not int or cap <= 0 or today > date.fromisoformat(policy["valid_through"]):
        raise RequiredModelUnavailable("SPEND_AUTHORIZATION_BLOCKED")
    return today.isoformat(), cap * 1_000_000


def _try_reserve(db, path, amount, deadline, day, cap):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS days(day TEXT PRIMARY KEY)")
        db.execute("CREATE TABLE IF NOT EXISTS charges(id INTEGER PRIMARY KEY, day TEXT NOT NULL, "
                   "route TEXT NOT NULL, reserved INTEGER NOT NULL, settled INTEGER)")
        db.execute("CREATE INDEX IF NOT EXISTS charges_day ON charges(day)")
        if db.execute("SELECT 1 FROM days WHERE day=?", (day,)).fetchone() is None:
            check_tariff()
            db.execute("INSERT INTO days VALUES (?)", (day,))
        committed, exposure = db.execute(
            "SELECT COALESCE(SUM(settled),0), COALESCE(SUM(COALESCE(settled,reserved)),0) "
            "FROM charges WHERE day=?", (day,)).fetchone()
        if committed + amount > cap:
            raise RequiredModelUnavailable("DAILY_SPEND_LIMIT")
        if deadline is not None and time.monotonic() >= deadline:
            raise RequiredModelUnavailable("RESPONSE_DEADLINE")
        if exposure + amount > cap:
            if deadline is None:
                raise RequiredModelUnavailable("DAILY_SPEND_LIMIT")
            return None
        return db.execute("INSERT INTO charges(day,route,reserved) VALUES (?,?,?)",
                          (day, path, amount)).lastrowid


def reserve(path, request, *, deadline=None):
    ledger = os.environ.get("TIGERBOT_SPEND_DB")
    if ledger is None:
        return None
    try:
        chat = path in {"/chat/completions", "/beta/chat/completions"}
        if chat:
            limit = request["max_tokens"]
            if type(limit) is not int or not 0 < limit <= MAX_OUTPUT_TOKENS:
                raise ValueError("Invalid output limit")
            amount = CONTEXT_TOKENS * INPUT_RATE + limit * OUTPUT_RATE
        elif path in {"/v1/tools/search", "/v1/tools/fetch"}:
            amount = TOOL_COST
        else:
            raise ValueError("Unpriced route")
        # Opening a missing ledger is a write. Check policy before SQLite creates the file.
        day, cap = _daily_authorization()
        with closing(sqlite3.connect(ledger, timeout=30)) as db:
            while True:
                row = _try_reserve(db, path, amount, deadline, day, cap)
                if row is not None:
                    return ledger, row, amount
                # Other processes must be able to settle while this caller waits.
                time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                day, cap = _daily_authorization()
    except RequiredModelUnavailable:
        raise
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        raise RequiredModelUnavailable("SPEND_AUTHORIZATION_BLOCKED") from exc


def settle(ticket, obj, *, chat):
    if ticket is None:
        return
    ledger, row, reserved = ticket
    amount = TOOL_COST
    if chat:
        usage = obj.get("usage")
        if not isinstance(usage, dict):
            return
        inp, out, total = (usage.get(key) for key in ("prompt_tokens", "completion_tokens", "total_tokens"))
        if (type(inp) is not int or type(out) is not int or type(total) is not int
                or inp <= 0 or out < 0 or total != inp + out):
            return
        amount = inp * INPUT_RATE + out * OUTPUT_RATE
        if amount > reserved:
            raise RequiredModelUnavailable("SPEND_AUTHORIZATION_BLOCKED")
    with closing(sqlite3.connect(ledger, timeout=30)) as db, db:
        db.execute("UPDATE charges SET settled=? WHERE id=? AND settled IS NULL", (amount, row))
