"""SQLite لوکال + کش رم + بکاپ/بازیابی از پیامِ پین‌شدهٔ تلگرام (جایگزین PostgreSQL/Neon).

کوئری‌های ربات با همان سینتکس قبلی (%s و NOW()) نوشته می‌شوند و اینجا به SQLite ترجمه می‌شوند.
"""
import gzip
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import lru_cache

logger = logging.getLogger("db")

DOWNLOAD_WARN_BYTES = 18 * 1024 * 1024
DOWNLOAD_MAX_BYTES = 20 * 1000 * 1000          # سقف getFile در Bot API عمومی

_lock = threading.RLock()
_conn = None
_path = None
_clean_changes = 0                              # مقدار total_changes در آخرین بکاپ موفق

# جدول‌های پرخواندنی: نتیجهٔ SELECT در رم می‌ماند و با هر نوشتن در همان جدول باطل می‌شود
_CACHED_TABLES = {"settings", "groups_list", "group_seen_users", "force_join_channels",
                  "group_admin_lists", "fj_groups", "enf_chat_cfg"}
_cache = {}                                     # table -> {(sql, params): rows}
_CACHE_MAX_PER_TABLE = 1000


def default_path() -> str:
    return os.environ.get("SQLITE_PATH") or "./bot.db"


# ---------- زمان ----------
def _tz_offset_minutes() -> int:
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(os.environ.get("DB_TIMEZONE", "Asia/Tehran"))
        return int(datetime.now(tz).utcoffset().total_seconds() // 60)
    except Exception:
        return 210


_OFF = f"'{_tz_offset_minutes():+d} minutes'"
_NOW = f"(datetime('now',{_OFF}))"
_TODAY = f"(date('now',{_OFF}))"


def _adapt_datetime(d: datetime) -> str:
    if d.tzinfo is not None:
        d = d.astimezone(timezone(timedelta(minutes=_tz_offset_minutes()))).replace(tzinfo=None)
    return d.isoformat(" ")


def _conv_timestamp(b: bytes):
    s = b.decode("utf-8", "replace")
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return s


def _conv_date(b: bytes):
    s = b.decode("utf-8", "replace")
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return s


sqlite3.register_adapter(datetime, _adapt_datetime)
sqlite3.register_adapter(date, lambda d: d.isoformat())
sqlite3.register_adapter(list, json.dumps)
sqlite3.register_adapter(Decimal, float)
sqlite3.register_converter("TIMESTAMP", _conv_timestamp)
sqlite3.register_converter("DATE", _conv_date)
sqlite3.register_converter("BOOLEAN", lambda b: b not in (b"0", b"", b"false", b"f"))


# ---------- ترجمهٔ PostgreSQL → SQLite ----------
_QUOTED = re.compile(r"('(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|--[^\n]*)")
_INTERVAL = re.compile(
    r"\b(?:NOW\(\)|CURRENT_TIMESTAMP|LOCALTIMESTAMP)\s*([-+])\s*INTERVAL\s*'(\d+)\s*(day|hour|minute)s?'", re.I)


@lru_cache(maxsize=2048)
def translate(sql: str, has_params: bool) -> str:
    sql = _INTERVAL.sub(lambda m: f"(datetime('now',{_OFF},'{m[1]}{m[2]} {m[3].lower()}s'))", sql)
    out = []
    for i, part in enumerate(_QUOTED.split(sql)):
        if i % 2:                               # داخل رشته/کامنت
            out.append(part.replace("%%", "%") if has_params else part)
            continue
        part = re.sub(r"\b(?:BIG)?SERIAL\s+PRIMARY\s+KEY\b", "INTEGER PRIMARY KEY AUTOINCREMENT", part, flags=re.I)
        part = re.sub(r"\bNOW\(\)", lambda m: _NOW, part, flags=re.I)
        part = re.sub(r"\b(?:CURRENT_TIMESTAMP|LOCALTIMESTAMP)\b", lambda m: _NOW, part, flags=re.I)
        part = re.sub(r"\bCURRENT_DATE\b", lambda m: _TODAY, part, flags=re.I)
        part = re.sub(r"\bGREATEST\s*\(", "max(", part, flags=re.I)
        part = re.sub(r"\bLEAST\s*\(", "min(", part, flags=re.I)
        part = re.sub(r"=\s*ANY\s*\(\s*%s\s*\)", "IN (SELECT value FROM json_each(%s))", part, flags=re.I)
        part = re.sub(r"\bI?LIKE\s+%s", r"LIKE %s ESCAPE '\\'", part, flags=re.I)
        part = re.sub(r"\bILIKE\b", "LIKE", part, flags=re.I)
        if has_params:
            part = re.sub(r"%s|%%", lambda m: "?" if m[0] == "%s" else "%", part)
        out.append(part)
    return "".join(out)


# ---------- اتصال ----------
def _dict_row(cursor, row):
    return {d[0]: v for d, v in zip(cursor.description, row)}


def open_db(path: str | None = None) -> None:
    global _conn, _path, _clean_changes
    with _lock:
        close_db()
        _path = path or default_path()
        os.makedirs(os.path.dirname(os.path.abspath(_path)), exist_ok=True)
        _conn = sqlite3.connect(_path, timeout=5, check_same_thread=False, isolation_level=None,
                                detect_types=sqlite3.PARSE_DECLTYPES)
        _conn.row_factory = _dict_row
        for pragma in ("journal_mode=WAL", "busy_timeout=5000", "synchronous=NORMAL", "foreign_keys=ON"):
            _conn.execute("PRAGMA " + pragma)
        _cache.clear()
        _clean_changes = 0
        logger.info("[DB] SQLite آماده است: %s", _path)


def close_db() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            try:
                _conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                _conn.close()
                _conn = None
        _cache.clear()


_WRITE = re.compile(r"^\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM|REPLACE\s+INTO)\s+\"?(\w+)", re.I)
_TABLES = re.compile(r"\b(?:FROM|JOIN)\s+\"?(\w+)", re.I)
_ADD_COL = re.compile(r"^\s*ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+IF\s+NOT\s+EXISTS\s+(\w+)", re.I)


class _NoopConnection:
    """autocommit است؛ rollback/commit کاری لازم ندارند (برای سازگاری با کد قبلی)."""
    def rollback(self):
        pass

    def commit(self):
        pass


class Cursor:
    """نتیجه بلافاصله خوانده می‌شود تا قفل دیتابیس حین کارهای شبکه‌ایِ ربات نگه داشته نشود."""
    connection = _NoopConnection()

    def __init__(self):
        self._rows, self._pos, self.rowcount, self.description = [], 0, -1, None

    def execute(self, sql, params=None):
        q = translate(sql, params is not None)
        args = tuple(params) if params is not None else ()
        with _lock:
            if _conn is None:
                raise RuntimeError("دیتابیس هنوز باز نشده است")
            m = _ADD_COL.match(q)
            if m:
                cols = {r["name"] for r in _conn.execute(f"PRAGMA table_info({m[1]})").fetchall()}
                if m[2] in cols:
                    self._set([], 0, None)
                    return self
                q = re.sub(r"\s+IF\s+NOT\s+EXISTS", "", q, count=1, flags=re.I)
            head = q.lstrip()[:6].upper()
            key = bucket = None
            if head == "SELECT" and "datetime(" not in q and "random()" not in q.lower():
                tables = {t.lower() for t in _TABLES.findall(q)}
                if len(tables) == 1 and tables <= _CACHED_TABLES:
                    bucket = _cache.setdefault(tables.pop(), {})
                    key = (q, repr(args))
                    if key in bucket:
                        rows, desc = bucket[key]
                        self._set([dict(r) for r in rows], len(rows), desc)
                        return self
            cur = _conn.execute(q, args)
            rows = cur.fetchall() if cur.description else []
            self._set(rows, len(rows) if cur.description else cur.rowcount, cur.description)
            if key is not None:
                if len(bucket) >= _CACHE_MAX_PER_TABLE:
                    bucket.clear()
                bucket[key] = ([dict(r) for r in rows], cur.description)
            w = _WRITE.match(q)
            if w:
                _cache.pop(w[1].lower(), None)
            elif head != "SELECT":
                _cache.clear()
        return self

    def executemany(self, sql, seq):
        total = 0
        for params in seq:
            self.execute(sql, params)
            total += max(self.rowcount, 0)
        self.rowcount = total
        return self

    def _set(self, rows, rowcount, description):
        self._rows, self._pos, self.rowcount, self.description = rows, 0, rowcount, description

    def fetchone(self):
        if self._pos >= len(self._rows):
            return None
        self._pos += 1
        return self._rows[self._pos - 1]

    def fetchmany(self, size=1):
        out = self._rows[self._pos:self._pos + size]
        self._pos += len(out)
        return out

    def fetchall(self):
        out = self._rows[self._pos:]
        self._pos = len(self._rows)
        return out

    def __iter__(self):
        return iter(self.fetchall())

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@contextmanager
def db_cursor():
    yield Cursor()


def table_names() -> list:
    with _lock:
        rows = _conn.execute("SELECT name FROM sqlite_master WHERE type='table' "
                             "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
    return [r["name"] for r in rows]


def size_info() -> dict:
    tables = table_names()
    with _lock:
        n_rows = sum(_conn.execute(f'SELECT COUNT(*) AS n FROM "{t}"').fetchone()["n"] for t in tables)
    return {"mb": round(file_size() / 1048576, 2), "n_tables": len(tables), "n_rows": n_rows}


def file_size() -> int:
    return sum(os.path.getsize(p) for p in (_path, f"{_path}-wal") if p and os.path.exists(p))


# ---------- وارد کردن داده (بکاپ JSON قدیمی یا Neon) ----------
def _fix_value(v):
    if isinstance(v, dict) and "__b64__" in v:
        import base64
        return base64.b64decode(v["__b64__"])
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, memoryview):
        return bytes(v)
    return v


def import_tables(tables: dict, overwrite: bool) -> dict:
    """tables = {name: {"columns": [...], "rows": [[...]]}} → {name: تعداد ردیف} (None یعنی جدول رد شد)."""
    report = {}
    with _lock:
        existing = set(table_names())
        _conn.execute("BEGIN IMMEDIATE")
        try:
            for t, d in tables.items():
                if t not in existing:
                    report[t] = None
                    continue
                have = {r["name"] for r in _conn.execute(f'PRAGMA table_info("{t}")').fetchall()}
                idx = [i for i, c in enumerate(d["columns"]) if c in have]
                cols = [d["columns"][i] for i in idx]
                if not cols:
                    continue
                names = ", ".join(f'"{c}"' for c in cols)
                marks = ", ".join("?" * len(cols))
                if t == "settings":             # پیش‌فرض‌های تازه می‌مانند؛ مقدارِ خالی (کوکی حذف‌شده از بکاپ) جایگزین نمی‌شود
                    for r in d["rows"]:
                        row = [_fix_value(r[i]) for i in idx]
                        empty = row[cols.index("setting_value")] in ("", None)
                        verb = "IGNORE" if (empty or not overwrite) else "REPLACE"
                        _conn.execute(f'INSERT OR {verb} INTO "{t}" ({names}) VALUES ({marks})', row)
                else:
                    if overwrite:
                        _conn.execute(f'DELETE FROM "{t}"')
                    verb = "REPLACE" if overwrite else "IGNORE"
                    _conn.executemany(f'INSERT OR {verb} INTO "{t}" ({names}) VALUES ({marks})',
                                      ([_fix_value(r[i]) for i in idx] for r in d["rows"]))
                report[t] = len(d["rows"])
            _conn.execute("COMMIT")
        except Exception:
            _conn.execute("ROLLBACK")
            raise
        finally:
            _cache.clear()
    return report


# ---------- بررسی، بازیابی و بکاپ ----------
def quick_check(path: str | None = None) -> str:
    c = sqlite3.connect(path or _path, timeout=5)
    try:
        return c.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        c.close()


class RestoreError(RuntimeError):
    pass


def restore_from_pin(bot, chat_id, path: str, allow_empty: bool = False, retries: int = 3):
    """فقط وقتی فایل دیتابیس وجود ندارد صدا زده شود.
    خروجی: ("db", تاریخ) | ("json", داده) | ("empty", None). در هر خطا RestoreError."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    last = None
    for attempt in range(retries):
        try:
            pinned = getattr(bot.get_chat(chat_id), "pinned_message", None)
            doc = getattr(pinned, "document", None)
            name = (getattr(doc, "file_name", "") or "").lower()
            if not name.endswith((".db.gz", ".json.gz")):
                if allow_empty:
                    return "empty", None
                raise RestoreError(
                    "آخرین پیامِ پین‌شده فایل بکاپ (.db.gz یا .json.gz) نیست. فایل بکاپ را دوباره پین کن، "
                    "یا اگر واقعاً دیتابیس خالی می‌خواهی ALLOW_EMPTY_DB=1 بگذار.")
            raw = gzip.decompress(bot.download_file(bot.get_file(doc.file_id).file_path))
            when = datetime.fromtimestamp(pinned.date).strftime("%Y-%m-%d %H:%M")
            if name.endswith(".json.gz"):
                data = json.loads(raw.decode("utf-8"))
                if data.get("format") != "nokhod-backup-v1":
                    raise RestoreError("فرمت بکاپ JSON ناشناخته است.")
                return "json", data
            tmp = path + ".restore"
            with open(tmp, "wb") as fh:
                fh.write(raw)
            result = quick_check(tmp)
            if result != "ok":
                os.unlink(tmp)
                raise RestoreError(f"بکاپ خراب است: {result}")
            for suffix in ("-wal", "-shm"):     # WALِ باقی‌مانده نباید روی فایل تازه اعمال شود
                if os.path.exists(path + suffix):
                    os.unlink(path + suffix)
            os.replace(tmp, path)
            return "db", when
        except RestoreError:
            raise
        except Exception as e:
            last = e
            logger.warning("[RESTORE] تلاش %d ناموفق: %s", attempt + 1, type(e).__name__)
            time.sleep(3 * (attempt + 1))
    # متن خطای شبکه ممکن است توکن داشته باشد؛ فقط نوعش گزارش می‌شود
    raise RestoreError(f"دریافت بکاپ از تلگرام ناموفق بود ({type(last).__name__}).")


def total_changes() -> int:
    with _lock:
        return _conn.total_changes if _conn else 0


def is_dirty() -> bool:
    return total_changes() != _clean_changes


def mark_clean(token: int, bookkeeping=None) -> None:
    """token = total_changes قبل از snapshot. نوشته‌های bookkeeping دیتابیس را dirty حساب نمی‌کنند."""
    global _clean_changes
    with _lock:
        before = _conn.total_changes
        if bookkeeping:
            bookkeeping()
        _clean_changes = token + (_conn.total_changes - before)


def snapshot(include_secrets: bool = False):
    """با backup API از دیتابیس کپی می‌گیرد و gzip می‌کند. خروجی: (مسیر پوشهٔ موقت، مسیر gz، quick_check)."""
    folder = tempfile.mkdtemp(prefix="bot_backup_")
    try:
        copy = os.path.join(folder, "bot_backup.db")
        src, dst = sqlite3.connect(_path, timeout=5), sqlite3.connect(copy)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            if not include_secrets and dst.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='settings'").fetchone():
                dst.execute("PRAGMA secure_delete=ON")
                dst.execute("UPDATE settings SET setting_value='' WHERE lower(setting_key) LIKE '%cookie%'")
                dst.commit()
        finally:
            src.close()
            dst.close()
        result = quick_check(copy)
        gz = copy + ".gz"
        with open(copy, "rb") as fin, gzip.open(gz, "wb", compresslevel=6) as fout:
            shutil.copyfileobj(fin, fout)
        os.unlink(copy)
        return folder, gz, result
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
