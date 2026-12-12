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

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# FIX: /tmp همیشه writable و با sticky-bit
RUN mkdir -p /tmp && chmod 1777 /tmp

# FIX: دایرکتوری دائمی برای runtime artifacts
RUN mkdir -p /data && chmod 777 /data

VOLUME ["/tmp", "/data"]

COPY . .

CMD ["python", "-u", "main.py"]
