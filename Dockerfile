FROM python:3.11-slim

# ── کتابخانه‌های پایهٔ سیستم‌عامل: cairosvg + ffmpeg + LibreOffice (تبدیل پاورپوینت به PDF) ──
#   libreoffice-impress = فقط بخش پاورپوینت (سبک‌تر از کل LibreOffice)؛ دستور soffice را می‌دهد
#   فونت‌ها: Noto (شامل فارسی/عربی) + DejaVu + Liberation؛ بدون فونت، متن فارسی اسلایدها مربع می‌شود
RUN apt-get update && apt-get install -y --no-install-recommends \
        libcairo2 \
        ffmpeg \
        ca-certificates \
        libreoffice-impress \
        fonts-noto-core \
        fonts-dejavu-core \
        fonts-liberation \
        fontconfig \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# پچ sitecustomize.py (رنگ دکمه‌ها + تلاش مجدد روی Logged out) بدون دست‌زدن به main.py
ENV PYTHONPATH=/app
ENV PYTHONDONTWRITEBYTECODE=1

# کش پروکسی‌ها + رأی‌های ✅/❌ کاربرها (tg_proxy.py). بدون این، فایل کنار کد ذخیره می‌شد و با هر دیپلوی پاک می‌شد.
ENV PROXY_CACHE_FILE=/data/proxy_cache.json

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# بررسی cryptography (سرعت اسکن پروکسی). نبودنش دیگر بیلد را نمی‌شکند: tg_proxy.py جایگزین AES داخلی دارد
RUN python -c "from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes; print('cryptography OK')" \
    || echo "WARN: cryptography نصب نشد؛ tg_proxy.py از AES داخلی پایتون استفاده می‌کند (کندتر ولی هندشیک کامل کار می‌کند)"

# FIX: /tmp همیشه writable و با sticky-bit
RUN mkdir -p /tmp && chmod 1777 /tmp

# FIX: دایرکتوری دائمی برای runtime artifacts
RUN mkdir -p /data && chmod 777 /data

VOLUME ["/tmp", "/data"]

# شکستن کش بیلد: اگه پلتفرم سلف هاستت امکان پاس‌دادن build-arg رو داره،
# هر بار یه مقدار متفاوت (مثلاً timestamp یا کامیت‌هش) بده تا این لایه و
# لایه‌ی COPY زیرش همیشه از نو ساخته بشن، حتی اگه کش بیلد قدیمی نگه داشته شده باشه:
#   docker build --build-arg CACHEBUST=$(date +%s) .
# اگه پلتفرمت build-arg نمی‌گیره، این خط فقط بی‌اثره و ضرری نداره.
ARG CACHEBUST=0
RUN echo "cachebust=${CACHEBUST}"

COPY . .

CMD ["python", "-u", "main.py"]
