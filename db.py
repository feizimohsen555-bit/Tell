"""SQLite لوکال + کش رم + بکاپ/بازیابی از پیامِ پین‌شدهٔ تلگرام (جایگزین PostgreSQL/Neon).

کوئری‌های ربات با همان سینتکس قبلی (%s و NOW()) نوشته می‌شوند و اینجا به SQLite ترجمه می‌شوند.
"""
import base64
import gzip
import hashlib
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

# جدول‌های پرخواندنی: نتیجهٔ SELECT در رم می‌ماند و با هر نوشتن در همان جدول باطل می‌شود
_CACHED_TABLES = {"settings", "groups_list", "group_seen_users", "force_join_channels",
                  "group_admin_lists", "fj_groups", "enf_chat_cfg"}
_cache = {}                                     # table -> {(sql, params): rows}
_CACHE_MAX_PER_TABLE = 1000


def default_path() -> str:
    """SQLITE_PATH (یا ./bot.db)؛ اگر پوشه‌اش قابل‌نوشتن نبود، پوشهٔ موقت سیستم."""
    path = os.environ.get("SQLITE_PATH") or "./bot.db"
    folder = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(folder, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            pass
        return path
    except OSError:
        fallback = os.path.join(tempfile.gettempdir(), "bot.db")
        logger.warning("[DB] مسیر %s قابل‌نوشتن نیست؛ از %s استفاده می‌شود", path, fallback)
        return fallback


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
    global _conn, _path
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
        _reset_tracking()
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


def _is_backup(pinned) -> bool:
    name = (getattr(getattr(pinned, "document", None), "file_name", "") or "").lower()
    return name.endswith((".db.gz", ".json.gz")) or (getattr(pinned, "text", None) or "").startswith(_MAGIC)


def restore_from_pin(bot, chat_id, path: str, allow_empty: bool = False, retries: int = 3):
    """فقط وقتی فایل دیتابیس وجود ندارد صدا زده شود.
    خروجی: ("db", تاریخ) | ("json", داده) | ("empty", None). در هر خطا RestoreError."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    last = None
    for attempt in range(retries):
        try:
            pinned = getattr(bot.get_chat(chat_id), "pinned_message", None)
            # انتقالِ یک‌باره: اگر چتِ مقصد هنوز بکاپی ندارد، از چتِ MIGRATE_FROM_CHAT_ID بخوان
            source = (os.environ.get("MIGRATE_FROM_CHAT_ID", "") or "").strip()
            if source and not _is_backup(pinned):
                pinned = getattr(bot.get_chat(int(source)), "pinned_message", None)
                logger.info("[RESTORE] چتِ مقصد بکاپ ندارد؛ از MIGRATE_FROM_CHAT_ID خوانده می‌شود")
            text = getattr(pinned, "text", None) or ""
            if text.startswith(_MAGIC):
                return "db", _restore_manifest(bot, json.loads(text[len(_MAGIC):]), path)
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


# ---------- Snapshot + Delta + Manifest ----------
# پیام متنیِ پین‌شده (Manifest) به آخرین Snapshot و Deltaهای بعد از آن اشاره می‌کند.
# Delta = وضعیتِ فعلیِ ردیف‌های تغییرکرده (نه متن کوئری)؛ پس NOW() و random() مشکلی ندارند.
_MAGIC = "NKWAL1\n"
_MAX_DELTAS = 20
_FULL_EVERY_SEC = 2 * 3600
_KEEP_SNAPSHOTS = 3
_writer = os.urandom(6).hex()
_manifest = None          # آخرین Manifest ثبت‌شده توسط همین پروسه
_manifest_mid = None
_full_at = 0.0
_fenced = False
_tracked_schema = None
_norowid = False


class FencedError(RuntimeError):
    pass


def _reset_tracking() -> None:
    """بعد از باز شدن دیتابیس: اولین همگام‌سازی همیشه Snapshot کامل است."""
    global _manifest, _manifest_mid, _tracked_schema
    _manifest = _manifest_mid = _tracked_schema = None
    _conn.execute("PRAGMA recursive_triggers=ON")       # تا حذفِ ناشی از REPLACE هم ثبت شود
    _conn.execute("CREATE TEMP TABLE _dirty(seq INTEGER PRIMARY KEY AUTOINCREMENT, tbl TEXT, rid INTEGER)")


def _schema_version() -> int:
    return _conn.execute("PRAGMA schema_version").fetchone()["schema_version"]


def _install_triggers() -> None:
    global _tracked_schema, _norowid
    with _lock:
        if _tracked_schema == _schema_version():
            return
        _norowid = False
        for t in table_names():
            try:
                _conn.execute(f'SELECT rowid FROM "{t}" LIMIT 0')
            except sqlite3.OperationalError:            # WITHOUT ROWID ⇒ همیشه Snapshot کامل
                _norowid = True
                continue
            for op, refs in (("INSERT", ("NEW",)), ("UPDATE", ("OLD", "NEW")), ("DELETE", ("OLD",))):
                body = "".join(f"INSERT INTO _dirty(tbl,rid) VALUES('{t}',{r}.rowid);" for r in refs)
                _conn.execute(f'CREATE TEMP TRIGGER IF NOT EXISTS "_tr_{op}_{t}" '
                              f'AFTER {op} ON main."{t}" BEGIN {body} END')
        _tracked_schema = _schema_version()


def _last_seq() -> int:
    return _conn.execute("SELECT COALESCE(MAX(seq),0) AS n FROM _dirty").fetchone()["n"]


def is_dirty() -> bool:
    with _lock:
        if _conn is None or _fenced:
            return False
        return _manifest is None or _tracked_schema != _schema_version() or _last_seq() > 0


def _build_delta(upto: int, include_secrets: bool) -> bytes:
    plain = sqlite3.connect(_path, timeout=5)           # بدون converter، مقدارها خام خوانده می‌شوند
    try:
        keys = _conn.execute("SELECT DISTINCT tbl, rid FROM _dirty WHERE seq<=?", (upto,)).fetchall()
        changes = []
        for k in keys:
            cur = plain.execute(f'SELECT rowid AS "__rid", * FROM "{k["tbl"]}" WHERE rowid=?', (k["rid"],))
            row = cur.fetchone()
            data = None
            if row is not None:
                data = dict(zip([d[0] for d in cur.description][1:], row[1:]))
                if (k["tbl"] == "settings" and not include_secrets
                        and "cookie" in str(data.get("setting_key", "")).lower()):
                    data["setting_value"] = ""
                data = {c: {"__b64__": base64.b64encode(v).decode()} if isinstance(v, bytes) else v
                        for c, v in data.items()}
            changes.append([k["tbl"], k["rid"], data])
        return gzip.compress(json.dumps(changes, ensure_ascii=False).encode("utf-8"))
    finally:
        plain.close()


def _send_file(bot, chat_id, path: str, name: str) -> list:
    size = os.path.getsize(path)
    if size > DOWNLOAD_MAX_BYTES:
        raise RuntimeError("فایل بزرگ‌تر از سقف دانلود Bot API است")
    with open(path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()[:24]
        fh.seek(0)
        sent = bot.send_document(chat_id, fh, visible_file_name=name, disable_notification=True)
    return [sent.message_id, sent.document.file_id, digest]


def _delete(bot, chat_id, mid) -> None:
    try:
        bot.delete_message(chat_id, mid)
    except Exception:
        pass


def _check_owner(bot, chat_id) -> bool:
    """False ← پین دیگر Manifest نیست (باید دوباره ساخته شود). نسخهٔ دیگر ⇒ FencedError."""
    global _fenced
    text = getattr(getattr(bot.get_chat(chat_id), "pinned_message", None), "text", None) or ""
    if not text.startswith(_MAGIC):
        return False
    if json.loads(text[len(_MAGIC):])["w"] != _writer:
        _fenced = True
        raise FencedError("نسخهٔ دیگری از ربات بکاپ را در دست گرفته؛ این نسخه دیگر چیزی نمی‌نویسد")
    return True


def sync(bot, chat_id, force_full: bool = False, include_secrets: bool = False, bookkeeping=None) -> str:
    """یک Delta (یا Snapshot کامل) آپلود و Manifest را به‌روز می‌کند. هم‌زمان صدا زده نشود."""
    global _manifest, _manifest_mid, _full_at
    if _fenced:
        raise FencedError("این نسخه کنار گذاشته شده است")
    old = _manifest
    owned = old is not None and _check_owner(bot, chat_id)
    folder = None
    try:
        with _lock:
            full = (force_full or not owned or _norowid or _tracked_schema != _schema_version()
                    or len(old["d"]) >= _MAX_DELTAS or time.time() - _full_at >= _FULL_EVERY_SEC)
            _install_triggers()
            upto = _last_seq()
            if full:
                folder, path, check = snapshot(include_secrets)
                if check != "ok":
                    raise RuntimeError(f"quick_check: {check}")
            else:
                folder = tempfile.mkdtemp(prefix="bot_delta_")
                path = os.path.join(folder, "delta.json.gz")
                with open(path, "wb") as fh:
                    fh.write(_build_delta(upto, include_secrets))
        size = os.path.getsize(path)
        entry = _send_file(bot, chat_id, path, "snap.db.gz" if full else "delta.json.gz")
        if full:
            older = (old["o"] + [old["s"][0]]) if old else []
            new = {"w": _writer, "s": entry, "d": [], "o": older[-(_KEEP_SNAPSHOTS - 1):]}
        else:
            new = dict(old, d=old["d"] + [entry])
        text = _MAGIC + json.dumps(new, separators=(",", ":"))
        if len(text) > 4096:
            raise RuntimeError("Manifest از ۴۰۹۶ کاراکتر بیشتر شد")
        if full:
            # پیام تازه، چون getChat جدیدترین پیامِ پین‌شده را برمی‌گرداند
            mid = bot.send_message(chat_id, text, parse_mode="", disable_notification=True).message_id
            bot.pin_chat_message(chat_id, mid, disable_notification=True)
            if _manifest_mid:
                _delete(bot, chat_id, _manifest_mid)
            _manifest_mid, _full_at = mid, time.time()
        else:
            bot.edit_message_text(text, chat_id, _manifest_mid, parse_mode="")
        _manifest = new
        with _lock:
            _conn.execute("DELETE FROM _dirty WHERE seq<=?", (upto,))
            if bookkeeping:                             # ثبتِ خودِ بکاپ نباید Delta تازه بسازد
                mark = _last_seq()
                bookkeeping()
                _conn.execute("DELETE FROM _dirty WHERE seq>?", (mark,))
        if full and old:
            for mid in [d[0] for d in old["d"]] + [m for m in older if m not in new["o"]]:
                _delete(bot, chat_id, mid)
        return f"{'Snapshot' if full else 'Delta'} {size / 1024:.0f}KB"
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)


def _fetch(bot, entry) -> bytes:
    raw = bot.download_file(bot.get_file(entry[1]).file_path)
    if hashlib.sha256(raw).hexdigest()[:24] != entry[2]:
        raise RestoreError("فایل بکاپ خراب است (هش نمی‌خواند)")
    return gzip.decompress(raw)


def _restore_manifest(bot, m: dict, path: str) -> str:
    tmp = path + ".restore"
    with open(tmp, "wb") as fh:
        fh.write(_fetch(bot, m["s"]))
    c = sqlite3.connect(tmp, isolation_level=None)      # foreign_keys پیش‌فرض خاموش است
    try:
        for entry in m["d"]:
            changes = json.loads(_fetch(bot, entry).decode("utf-8"))
            c.execute("BEGIN")
            for t, rid, _ in changes:                   # اول همهٔ حذف‌ها تا تداخل unique پیش نیاید
                c.execute(f'DELETE FROM "{t}" WHERE rowid=?', (rid,))
            for t, rid, data in changes:
                if data is None:
                    continue
                cols = ["rowid"] + [k for k in data]
                vals = [rid] + [_fix_value(v) for v in data.values()]
                names = ",".join(f'"{k}"' if k != "rowid" else k for k in cols)
                c.execute(f'INSERT OR REPLACE INTO "{t}" ({names}) VALUES ({",".join("?" * len(vals))})', vals)
            c.execute("COMMIT")
        if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise RestoreError("دیتابیس بازسازی‌شده سالم نیست")
    finally:
        c.close()
    for suffix in ("-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.unlink(path + suffix)
    os.replace(tmp, path)
    return f"Snapshot + {len(m['d'])} Delta"
