# -*- coding: utf-8 -*-
"""
pinterest_service.py — جستجوی عکس پینترست برای bot.py (کنار bot.py بگذار).

bot.py فقط همین تابع را import می‌کند:
    from pinterest_service import search_pinterest
    search_pinterest(query: str, limit: int = 20) -> list[dict]

هر آیتم خروجی (همان کلیدهایی که bot.py می‌خواند):
    image_url  آدرس عکس (ترجیحاً originals؛ bot.py خودش 1200x و 736x را هم امتحان می‌کند)  ← اجباری
    title      عنوان پین (ممکن است خالی باشد)
    width / height  ابعاد اصلی (برای تشخیص والپیپر عمودی و پروفایل؛ ممکن است نباشد)
    pin_url    لینک خود پین
    id         شناسهٔ پین

روش کار (بدون لاگین):
  ۱) API داخلی وب‌سایت پینترست (BaseSearchResource) با کوکی csrf که از صفحهٔ اصلی گرفته می‌شود، با صفحه‌بندی (bookmark)
  ۲) اگر نشد: خواندن صفحهٔ جستجو و بیرون کشیدن آدرس‌های i.pinimg.com از JSON داخل صفحه

.env (همه اختیاری):
  PINTEREST_PROXY=http://user:pass@host:port   پروکسی فقط برای پینترست (اگر سرور مستقیم به پینترست وصل نمی‌شود)
  PINTEREST_TIMEOUT=10                         مهلت هر درخواست (ثانیه)
  PINTEREST_CACHE_SEC=600                      کش نتیجهٔ هر عبارت (۰ = بدون کش)
  PINTEREST_DEBUG=1                            لاگ جزئیات در stderr
"""
import json
import os
import re
import sys
import threading
import time
import urllib.parse

import requests

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_BASE = "https://www.pinterest.com"
_DEBUG = (os.environ.get("PINTEREST_DEBUG", "") or "").strip().lower() in ("1", "true", "on", "yes")


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


_TIMEOUT = _num("PINTEREST_TIMEOUT", 10)
_CACHE_SEC = _num("PINTEREST_CACHE_SEC", 600)


def _log(msg: str) -> None:
    if _DEBUG:
        print(f"[pinterest_service] {msg}", file=sys.stderr)


# ------------------------------------------------------------------ نشست و کوکی
_SESS = None
_SESS_AT = 0.0
_SESS_LOCK = threading.Lock()
_SESS_TTL = 1200      # ۲۰ دقیقه؛ بعدش کوکی تازه


def _proxies():
    p = (os.environ.get("PINTEREST_PROXY", "") or "").strip()
    return {"http": p, "https": p} if p else None


def _new_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": _UA,
        "Accept-Language": "en-US,en;q=0.9",
    })
    # Keep-Alive: جستجوی API چند صفحه (bookmark) پشت‌سرهم به یک دامنه می‌زند؛
    # با poolِ اتصال، هندشیک TLS تکراری حذف می‌شود (سریع‌تر).
    try:
        ad = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=8)
        s.mount("https://", ad)
        s.mount("http://", ad)
    except Exception:
        pass
    px = _proxies()
    if px:
        s.proxies.update(px)
    try:
        # فقط کوکی (csrftoken) لازم است؛ با stream=True بدنهٔ سنگینِ صفحهٔ اصلی
        # دانلود نمی‌شود و به‌محض رسیدنِ هدرها اتصال آزاد می‌شود (کمتر و سریع‌تر).
        r = s.get(_BASE + "/", timeout=_TIMEOUT, stream=True,
                  headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
        r.close()
    except Exception as e:
        _log(f"warm-up failed: {e}")
    return s


def _session(fresh: bool = False) -> requests.Session:
    global _SESS, _SESS_AT
    with _SESS_LOCK:
        if fresh or _SESS is None or time.time() - _SESS_AT > _SESS_TTL:
            _SESS = _new_session()
            _SESS_AT = time.time()
        return _SESS


# ------------------------------------------------------------------ تبدیل نتیجهٔ پین
def _pick_image(images: dict):
    """بزرگ‌ترین عکس موجود → (url, w, h)."""
    if not isinstance(images, dict):
        return "", 0, 0
    for key in ("orig", "originals", "1200x", "736x", "600x", "474x"):
        im = images.get(key)
        if isinstance(im, dict) and im.get("url"):
            try:
                w, h = int(im.get("width") or 0), int(im.get("height") or 0)
            except (TypeError, ValueError):
                w = h = 0
            return str(im["url"]), w, h
    # هر کلید دیگری که url دارد
    best = None
    for im in images.values():
        if isinstance(im, dict) and im.get("url"):
            try:
                area = int(im.get("width") or 0) * int(im.get("height") or 0)
            except (TypeError, ValueError):
                area = 0
            if best is None or area > best[0]:
                best = (area, im)
    if best:
        im = best[1]
        try:
            return str(im["url"]), int(im.get("width") or 0), int(im.get("height") or 0)
        except (TypeError, ValueError):
            return str(im["url"]), 0, 0
    return "", 0, 0


def _pin_from_item(it: dict):
    if not isinstance(it, dict):
        return None
    if it.get("type") not in (None, "pin"):
        return None
    if it.get("is_promoted") or it.get("promoter") or it.get("is_downstream_promotion"):
        return None                      # تبلیغ
    if it.get("videos") or it.get("story_pin_data") or it.get("is_video"):
        return None                      # فقط عکس
    url, w, h = _pick_image(it.get("images"))
    if not url or "pinimg.com" not in url:
        return None
    pid = str(it.get("id") or "")
    title = (it.get("grid_title") or it.get("title") or it.get("seo_title") or "")
    if not str(title).strip():
        title = it.get("description") or ""
    owner = ""
    pinner = it.get("pinner")
    if isinstance(pinner, dict):
        owner = str(pinner.get("username") or pinner.get("full_name") or "")
    return {
        "id": pid,
        "title": re.sub(r"\s+", " ", str(title)).strip()[:200],
        "image_url": url,
        "width": w,
        "height": h,
        "pin_url": f"{_BASE}/pin/{pid}/" if pid else "",
        "owner": owner,
    }


# ------------------------------------------------------------------ روش ۱: API داخلی
def _api_page(sess: requests.Session, query: str, bookmark, page_size: int):
    q = urllib.parse.quote(query)
    source_url = f"/search/pins/?q={q}&rs=typed"
    options = {
        "applied_unified_filters": None,
        "appliedProductFilters": "---",
        "article": None,
        "auto_correction_disabled": False,
        "corpus": None,
        "customized_rerank_type": None,
        "domains": None,
        "filters": None,
        "journey_depth": None,
        "page_size": page_size,
        "price_max": None,
        "price_min": None,
        "query_pin_sigs": None,
        "query": query,
        "redux_normalize_feed": True,
        "request_params": None,
        "rs": "typed",
        "scope": "pins",
        "selected_one_bar_modules": None,
        "source_id": None,
        "source_module_id": None,
        "source_url": source_url,
    }
    if bookmark:
        options["bookmarks"] = [bookmark]
    data = {"options": options, "context": {}}
    params = {
        "source_url": source_url,
        "data": json.dumps(data, separators=(",", ":"), ensure_ascii=False),
        "_": str(int(time.time() * 1000)),
    }
    csrf = ""
    try:
        csrf = sess.cookies.get("csrftoken") or ""
    except Exception:
        csrf = ""
    headers = {
        "Accept": "application/json, text/javascript, */*, q=0.01",
        "Referer": _BASE + source_url,
        "X-Requested-With": "XMLHttpRequest",
        "X-APP-VERSION": "a1b2c3d",
        "X-Pinterest-AppState": "active",
        "X-Pinterest-Source-Url": source_url,
        "X-Pinterest-PWS-Handler": "www/search/[scope].js",
    }
    if csrf:
        headers["X-CSRFToken"] = csrf
    r = sess.get(_BASE + "/resource/BaseSearchResource/get/", params=params, headers=headers, timeout=_TIMEOUT)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    js = r.json()
    rr = js.get("resource_response") or {}
    results = rr.get("data")
    if isinstance(results, dict):
        results = results.get("results") or []
    if not isinstance(results, list):
        results = []
    return results, rr.get("bookmark")


def _search_api(query: str, limit: int) -> list:
    out, seen = [], set()
    bookmark = None
    for attempt in range(2):                       # بار دوم با نشست تازه
        sess = _session(fresh=bool(attempt))
        try:
            for _page in range(4):
                results, bookmark = _api_page(sess, query, bookmark, page_size=min(50, max(limit, 25)))
                for it in results:
                    pin = _pin_from_item(it)
                    if not pin:
                        continue
                    key = pin["image_url"].rsplit("/", 1)[-1]
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append(pin)
                if len(out) >= limit or not bookmark or bookmark == "-end-":
                    break
            if out:
                return out[:limit]
        except Exception as e:
            _log(f"api attempt {attempt + 1} failed: {e}")
            bookmark = None
    return out[:limit]


# ------------------------------------------------------------------ روش ۲: صفحهٔ جستجو
_IMG_RE = re.compile(r"https://i\.pinimg\.com/(?:originals|\d+x(?:\d+)?)/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]+\.(?:jpg|jpeg|png|webp)",
                     re.I)


def _search_html(query: str, limit: int) -> list:
    sess = _session()
    url = f"{_BASE}/search/pins/?q={urllib.parse.quote(query)}&rs=typed"
    r = sess.get(url, timeout=_TIMEOUT + 4, headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    text = r.text.replace("\\u002F", "/").replace("\\/", "/")
    out, seen = [], set()
    for m in _IMG_RE.finditer(text):
        u = m.group(0)
        key = u.rsplit("/", 1)[-1]
        if key in seen:
            continue
        seen.add(key)
        # عکس‌های کوچک پروفایل/آواتار (75x75 و ...) را رد کن
        sm = re.search(r"/(\d+)x", u)
        if sm and int(sm.group(1)) < 236:
            continue
        out.append({"id": "", "title": "", "image_url": u, "width": 0, "height": 0, "pin_url": "", "owner": ""})
        if len(out) >= limit:
            break
    return out


# ------------------------------------------------------------------ تابع اصلی
_CACHE = {}
_CACHE_LOCK = threading.Lock()


def search_pinterest(query: str, limit: int = 20) -> list:
    """عکس‌های پینترست برای یک عبارت جستجو. خطا = لیست خالی (bot.py خودش «پیدا نشد» می‌گوید)."""
    query = re.sub(r"\s+", " ", str(query or "")).strip()
    if len(query) < 2:
        return []
    try:
        limit = max(1, min(int(limit or 20), 60))
    except (TypeError, ValueError):
        limit = 20
    ckey = query.lower()
    now = time.time()
    if _CACHE_SEC > 0:
        with _CACHE_LOCK:
            hit = _CACHE.get(ckey)
            if hit and now - hit[0] < _CACHE_SEC and len(hit[1]) >= min(limit, hit[2]):
                return [dict(p) for p in hit[1][:limit]]
    # حتی اگر کم خواسته شده، چند تا بیشتر بگیر تا کش برای «یکی دیگه» به کار بیاید
    want = max(limit, 30)
    res = []
    try:
        res = _search_api(query, want)
    except Exception as e:
        _log(f"api failed: {e}")
    if not res:
        try:
            res = _search_html(query, want)
        except Exception as e:
            _log(f"html failed: {e}")
    _log(f"{query!r} -> {len(res)} results")
    if res and _CACHE_SEC > 0:
        with _CACHE_LOCK:
            if len(_CACHE) > 300:
                for k in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:100]:
                    _CACHE.pop(k, None)
            _CACHE[ckey] = (now, [dict(p) for p in res], want)
    return [dict(p) for p in res[:limit]]


if __name__ == "__main__":      # تست دستی: python pinterest_service.py "billie eilish"
    q = " ".join(sys.argv[1:]) or "billie eilish"
    _DEBUG = True
    for p in search_pinterest(q, 8):
        print(p["image_url"], p.get("width"), p.get("height"), "|", p.get("title"))
