FROM python:3.11-slim

# ── کتابخانه‌های پایهٔ سیستم‌عامل: cairosvg + ffmpeg + LibreOffice (تبدیل پاورپوینت به PDF) ──
#   libreoffice-impress = فقط بخش پاورپوینت (سبک‌تر از کل LibreOffice)؛ دستور soffice را می‌دهد
#   فونت‌ها: Noto (شامل فارسی/عربی) + DejaVu + Liberation؛ بدون فونت، متن فارسی اسلایدها مربع می‌شود
RUN apt-get update && apt-get install -y --no-install-recommends \
        libcairo2 \
        ffmpeg \
        ca-certificates \
        curl \
        libreoffice-impress \
        fonts-noto-core \
        fonts-dejavu-core \
        fonts-liberation \
        fontconfig \
    && fc-cache -f \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# ── فونتِ وزیرمتن (تایپوگرافیِ حرفه‌ایِ فارسی در کارت‌های نمودار و متن‌ها) ──
# فونت در /app/fonts قرار می‌گیرد و در کد اولویت اول را دارد (بعدش Noto و بعد DejaVu).
RUN mkdir -p /app/fonts \
 && (curl -fsSL -o /app/fonts/Vazirmatn-Regular.ttf \
        "https://github.com/rastikerdar/vazirmatn/raw/master/fonts/ttf/Vazirmatn-Regular.ttf" || true) \
 && (curl -fsSL -o /app/fonts/Vazirmatn-Bold.ttf \
        "https://github.com/rastikerdar/vazirmatn/raw/master/fonts/ttf/Vazirmatn-Bold.ttf" || true) \
 && (test -s /app/fonts/Vazirmatn-Regular.ttf && fc-cache -f || echo "WARN: فونت وزیرمتن دانلود نشد؛ فونتِ سیستمی استفاده می‌شود")

# پچ sitecustomize.py (رنگ دکمه‌ها + تلاش مجدد روی Logged out) بدون دست‌زدن به bot.py
# (PYTHONPATH=/app باعث می‌شود sitecustomize.py — اگر در ریپو باشد — خودکار در اجرا import شود)
ENV PYTHONPATH=/app
ENV PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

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

# نتیجهٔ کپی شدنِ کوکیِ اینستاگرام در لاگِ بیلد (محتوا چاپ نمی‌شود؛ بیلد متوقف نمی‌شود)
RUN if [ -s /app/coookie ]; then echo "coookie: OK ($(wc -c < /app/coookie) bytes)"; else echo "WARN: /app/coookie نیست یا خالی است (ریپو، .gitignore و .dockerignore را ببین)"; fi

CMD ["python", "-u", "bot.py"]
