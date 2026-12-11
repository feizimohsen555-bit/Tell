# -*- coding: utf-8 -*-
"""
sitecustomize.py — پچ بدون دست‌زدن به main.py (پایتون خودش موقع بالا آمدن این فایل را لود می‌کند؛
نیازمند ENV PYTHONPATH=/app که در Dockerfile گذاشته شده).

دو کار می‌کند:
1) رنگ دکمه‌ها: نسخه‌های قدیمی pyTelegramBotAPI پارامتر style (primary/success/danger) را بی‌صدا دور می‌ریزند.
   این پچ style را نگه می‌دارد و در JSON دکمه می‌گذارد (روی سرور رسمی تلگرام، Bot API 9.4+ کار می‌کند).
2) «Logged out»: وقتی ربات قبلاً روی سرور لوکال بوده و تازه به api.telegram.org برگشته، تلگرام چند دقیقه
   با 400 Logged out جواب می‌دهد. به‌جای کرش و Deploy failed، هر ۲۰ ثانیه دوباره تلاش می‌کند تا تلگرام اجازه بدهد.
"""
try:
    import time as _time
    from telebot import types as _types, apihelper as _api

    # ---------- 1) رنگ دکمه‌ها ----------
    _B = _types.InlineKeyboardButton
    if not getattr(_B, "_nk_style_patched", False):
        _orig_init = _B.__init__
        _orig_to_dict = _B.to_dict

        def _init(self, *a, style=None, **kw):
            if style is not None:
                try:
                    _orig_init(self, *a, style=style, **kw)
                except TypeError:
                    _orig_init(self, *a, **kw)
            else:
                _orig_init(self, *a, **kw)
            self._nk_style = style

        def _to_dict(self):
            d = _orig_to_dict(self)
            st = getattr(self, "_nk_style", None)
            if st and "style" not in d:
                d["style"] = st
            return d

        _B.__init__ = _init
        _B.to_dict = _to_dict
        _B._nk_style_patched = True

    # ---------- 2) تلاش مجدد روی Logged out ----------
    if not getattr(_api, "_nk_logout_patched", False):
        _orig_mr = _api._make_request

        def _mr(*args, **kwargs):
            is_poll = len(args) > 1 and args[1] in ("getUpdates", "getMe")
            if not is_poll:
                return _orig_mr(*args, **kwargs)
            waited = 0
            while True:
                try:
                    return _orig_mr(*args, **kwargs)
                except _api.ApiTelegramException as e:
                    if getattr(e, "error_code", None) == 400 and "logged out" in str(getattr(e, "description", e)).lower():
                        waited += 20
                        print(f"[NK-PATCH] تلگرام هنوز Logged out می‌دهد؛ ۲۰ثانیه صبر و تلاش مجدد (مجموع {waited}s)", flush=True)
                        _time.sleep(20)
                        continue
                    raise

        _api._make_request = _mr
        _api._nk_logout_patched = True

    print("[NK-PATCH] sitecustomize فعال شد (style دکمه‌ها + retry روی Logged out)", flush=True)
except Exception as _e:  # هیچ‌وقت نباید باعث نیامدن ربات شود
    try:
        print(f"[NK-PATCH] پچ اعمال نشد: {type(_e).__name__}: {_e}", flush=True)
    except Exception:
        pass
