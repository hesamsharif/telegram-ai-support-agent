<p align="center">
  <img src="docs/images/hero-banner.jpg" alt="ایجنت پشتیبانی هوشمند تلگرام" width="100%" />
</p>

<h1 align="center">ایجنت پشتیبانی هوشمند تلگرام (Telegram AI Support Agent)</h1>

<p align="center">
  <a href="README.md">English</a> · <strong>فارسی (Persian)</strong>
</p>

<p align="center">
  <strong>پشتیبان هوشمند ۲۴ ساعته تلگرام با موتور RAG + بات کنترلی + مینی‌اپ اختصاصی به سبک اپل</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Telegram-Telethon%20%2B%20Mini%20App-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="Telegram" />
  <img src="https://img.shields.io/badge/AI-Google%20Gemini%20RAG-4285F4?style=flat-square&logo=google&logoColor=white" alt="Gemini" />
  <img src="https://img.shields.io/badge/Edge-Cloudflare%20Workers-F38020?style=flat-square&logo=cloudflare&logoColor=white" alt="Cloudflare Workers" />
  <img src="https://img.shields.io/badge/License-MIT-30D158?style=flat-square&logoColor=white" alt="MIT License" />
</p>

---

<div dir="rtl">

## معرفی پروژه

**Telegram AI Support Agent** اکانت پشتیبانی تلگرام شما را به یک سیستم پاسخ‌گویی هوشمند ۲۴ ساعته تبدیل می‌کند. این ایجنت از روی چت‌های واقعی قبلی شما (خروجی JSON تلگرام دسکتاپ) با استفاده از پایگاه دانش **SQLite + Gemini RAG** یاد می‌گیرد، لحن واقعی پشتیبانی خودتان را حفظ می‌کند و در چند ثانیه پیش‌نویس پاسخ دقیق آماده می‌کند تا از داخل یک **مینی‌اپ اختصاصی تلگرام** فقط با یک کلیک تایید و ارسال کنید.

> **اوپن‌سورس و کاملاً امن:** در این مخزن **هیچ دیتابیس، سشن تلگرام یا اطلاعات شخصی وجود ندارد**. شما فقط کلیدهای API و دیتای خودتان را روی سیستم یا سرور شخصی‌تان قرار می‌دهید.

## امکانات کلیدی

- **موتور پایگاه دانش RAG:** پردازش خروجی چت‌های تلگرام به دیتابیس محلی SQLite با جستجوی ترکیبی و امبدینگ‌های Gemini برای پاسخ‌گویی دقیق با لحن خودتان.
- **حالت نیمه‌خودکار و تمام‌خودکار:** قابل اجرا در حالت **تایید دستی (Approve Mode)** با نمایش درصد اطمینان، یا **ارسال خودکار (Auto Mode)** برای پاسخ‌هایی که امتیاز اطمینان بالاتری از آستانه شما دارند.
- **مینی‌اپ اختصاصی تلگرام:** پنل وب دارک‌مود و سریع (FastAPI + رله Cloudflare Workers) برای مدیریت چت‌ها، جستجوی هوشمند فارسی، تایید یک‌کلیکی پیش‌نویس‌ها، پاک‌شدن خودکار پیش‌نویس بعد از ارسال و مدیریت پایگاه دانش.
- **تغییر خودکار پروفایل در ساعات تعطیل:** تعویض خودکار عکس پروفایل اکانت پشتیبانی در ساعات استراحت (مثلاً `۲۳:۰۰ تا ۰۸:۰۰`) و بازگشت خودکار به پروفایل فعال در شروع ساعت کاری.
- **لایه امنیت و حریم خصوصی:** نادیده‌گرفتن خودکار مخاطبین ذخیره شده (Contacts)، لیست سیاه/سفید کاربران و گروه‌ها، و احراز هویت رمزنگاری‌شده (`HMAC initData`) روی تمام درخواست‌های مینی‌اپ.

## پیش‌نمایش

</div>

| مینی‌اپ اختصاصی تلگرام (چت‌ها، پیش‌نویس AI و دانش) | تغییر خودکار پروفایل در ساعات تعطیل |
| :---: | :---: |
| <img src="docs/images/mini-app-preview.jpg" alt="پیش‌نمایش مینی‌اپ" width="100%" /> | <img src="docs/images/auto-offhours.jpg" alt="تغییر خودکار پروفایل شبانه" width="100%" /> |

<div dir="rtl">

## معماری سیستم

</div>

```mermaid
flowchart LR
    User["کاربر / گروه تلگرام"] <-->|MTProto| Userbot["یوزربات Telethon<br/>(src/live_agent.py)"]
    Userbot <--> RAG["موتور RAG با Gemini<br/>(src/rag_engine.py)"]
    RAG <--> DB[("پایگاه دانش SQLite<br/>data/support_kb.db")]
    Userbot <--> Bot["بات کنترلی و FastAPI<br/>(src/webapp.py)"]
    Bot <-->|رله HTTPS| CF["Cloudflare Worker<br/>(cf-relay/)"]
    CF <--> MiniApp["مینی‌اپ تلگرام<br/>(src/webapp_static/)"]
```

<div dir="rtl">

## راه‌اندازی سریع (در ۵ دقیقه)

### ۱. کلون کردن و نصب پکیج‌ها

</div>

```bash
git clone https://github.com/hesamsharif/telegram-ai-support-agent.git
cd telegram-ai-support-agent
python -m venv .venv
source .venv/bin/activate   # در ویندوز: .venv\Scripts\activate
pip install -r requirements.txt
```

<div dir="rtl">

### ۲. تنظیم فایل `.env`

</div>

```bash
cp .env.example .env
```

<div dir="rtl">

فایل `.env` را باز کنید و مقادیر خودتان را قرار دهید:
- `GEMINI_API_KEY` — از [Google AI Studio](https://aistudio.google.com/)
- `TELEGRAM_API_ID` و `TELEGRAM_API_HASH` — از [my.telegram.org](https://my.telegram.org/)
- `CONTROL_BOT_TOKEN` — از `@BotFather`
- `ADMIN_TELEGRAM_ID` — آیدی عددی اکانت تلگرام خودتان (از `@userinfobot`)

### ۳. ساخت پایگاه دانش (اختیاری)
از چت‌های پشتیبانی خود در تلگرام دسکتاپ خروجی JSON (`result.json`) بگیرید، در پوشه `exports/` بگذارید و دستور زیر را اجرا کنید:

</div>

```bash
python -m src.main build-kb --export exports/result.json
```

<div dir="rtl">

### ۴. اجرای ایجنت

</div>

```bash
python -m src.main run
```

<div dir="rtl">

### ۵. دیپلوی رله مینی‌اپ روی Cloudflare Workers (اختیاری)

</div>

```bash
cd cf-relay
npx wrangler deploy
```

<div dir="rtl">

## اجرای تست‌ها

</div>

```bash
python -m unittest discover -s tests -v
```

<div dir="rtl">

## لایسنس

این پروژه تحت لایسنس [MIT](LICENSE) منتشر شده است و استفاده از آن آزاد است.

</div>

---

<p align="center">
  ساخته‌شده توسط <strong>حسام شریف عسکری (Hesam Sharif Askari)</strong> ·
  <a href="https://t.me/hesamsharif1">تلگرام</a> ·
  <a href="https://x.com/Hesam_sh007">ایکس (توییتر)</a> ·
  <a href="https://www.linkedin.com/in/hesam-sharif-askari">لینکدین</a> ·
  <a href="mailto:hesamsharif2007@gmail.com">ایمیل</a>
</p>
