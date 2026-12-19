<p align="center">
  <img src="docs/images/hero-banner.jpg" alt="Telegram AI Support Agent" width="100%" />
</p>

<h1 align="center">Telegram AI Support Agent</h1>

<p align="center">
  <strong>English</strong> · <a href="README.fa.md">فارسی (Persian)</a>
</p>

<p align="center">
  <strong>24/7 RAG-powered Telegram support userbot + Control Bot + Apple-style Telegram Mini App</strong>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11+-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Telegram-Telethon%20%2B%20Mini%20App-26A5E4?style=flat-square&logo=telegram&logoColor=white" alt="Telegram" />
  <img src="https://img.shields.io/badge/AI-Google%20Gemini%20RAG-4285F4?style=flat-square&logo=google&logoColor=white" alt="Gemini" />
  <img src="https://img.shields.io/badge/Edge-Cloudflare%20Workers-F38020?style=flat-square&logo=cloudflare&logoColor=white" alt="Cloudflare Workers" />
  <img src="https://img.shields.io/badge/License-MIT-30D158?style=flat-square" alt="MIT License" />
</p>

---

## Overview

**Telegram AI Support Agent** turns a Telegram support account into a 24/7 AI-assisted helpdesk. It learns your real tone and answers from your past Telegram chat exports (SQLite + Gemini embeddings RAG), drafts high-confidence replies in seconds, and gives you a sleek **Telegram Mini App** to review, edit, approve, and send replies with one tap.

> **Privacy-First Open Source:** This repository contains **zero personal data, zero databases, and zero session files**. You plug in your own API keys and chat history locally or on your own server.

## Key Features

- **RAG Knowledge Base Engine** — Ingests Telegram JSON chat exports into a local SQLite database with Gemini embeddings and structured playbooks to match your exact support tone.
- **Semi-Auto & Auto Modes** — Run in **Approve Mode** (AI drafts a reply with a confidence score; you tap once to send) or **Auto Mode** (automatically sends replies above your configured confidence threshold).
- **Telegram Mini App Control Panel** — Responsive dark-mode WebApp (FastAPI + Cloudflare Worker relay) for live inbox triage, fuzzy search, one-tap AI draft approval, auto-clearing sent drafts, and knowledge base inspection.
- **Automatic Off-Hours Profile Switching** — Automatically swaps your support account avatar during off-hours (e.g. `23:00–08:00`) and restores your active avatar when support hours resume.
- **Safety Guardrails** — Ignores saved Telegram contacts by default, supports user/group allowlists & denylists, and verifies Telegram `initData` HMAC signatures on every Mini App request.

## Preview

| Telegram Mini App (Inbox, AI Drafts & KB) | Automatic Off-Hours Profile Switch |
| :---: | :---: |
| <img src="docs/images/mini-app-preview.jpg" alt="Mini App Preview" width="100%" /> | <img src="docs/images/auto-offhours.jpg" alt="Auto Off-Hours Profile" width="100%" /> |

## Architecture

```mermaid
flowchart LR
    User["Telegram User / Group"] <-->|MTProto| Userbot["Telethon Userbot<br/>(src/live_agent.py)"]
    Userbot <--> RAG["Gemini RAG Engine<br/>(src/rag_engine.py)"]
    RAG <--> DB[("SQLite KB<br/>data/support_kb.db")]
    Userbot <--> Bot["Control Bot & FastAPI<br/>(src/webapp.py)"]
    Bot <-->|HTTPS Relay| CF["Cloudflare Worker<br/>(cf-relay/)"]
    CF <--> MiniApp["Telegram Mini App UI<br/>(src/webapp_static/)"]
```

## Quick Start (5 Minutes)

### 1. Clone & Install
```bash
git clone https://github.com/hesamsharif/telegram-ai-support-agent.git
cd telegram-ai-support-agent
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 2. Configure Environment
```bash
cp .env.example .env
```
Open `.env` and fill in your credentials:
- `GEMINI_API_KEY` — from [Google AI Studio](https://aistudio.google.com/)
- `TELEGRAM_API_ID` & `TELEGRAM_API_HASH` — from [my.telegram.org](https://my.telegram.org/)
- `CONTROL_BOT_TOKEN` — from `@BotFather`
- `ADMIN_TELEGRAM_ID` — your numeric Telegram user ID (from `@userinfobot`)

### 3. Build Your Knowledge Base (Optional)
Export your support chats from Telegram Desktop as JSON (`result.json`), place it inside `exports/`, and build your local SQLite KB:
```bash
python -m src.main build-kb --export exports/result.json
```

### 4. Run the Agent
```bash
python -m src.main run
```

### 5. Deploy the Mini App Relay (Optional — Cloudflare Workers)
```bash
cd cf-relay
npx wrangler deploy
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Project Structure

```text
├── src/
│   ├── main.py                    # CLI entrypoint (build-kb, run, ask)
│   ├── config.py                  # Environment configuration & validation
│   ├── database.py                # SQLite schema & queries
│   ├── telegram_export_parser.py  # Telegram Desktop JSON export parser
│   ├── kb_builder.py              # Knowledge base & embedding builder
│   ├── rag_engine.py              # Gemini RAG retrieval & response generation
│   ├── live_agent.py              # Telethon userbot + Control Bot + off-hours scheduler
│   ├── webapp.py                  # FastAPI Mini App backend (HMAC auth)
│   └── webapp_static/             # Mini App frontend (HTML/CSS/JS)
├── cf-relay/                      # Cloudflare Worker HTTPS proxy for Mini App
├── tests/                         # Unit tests
├── assets/                        # Sample active & off-hours avatars
├── Dockerfile                     # Container deployment
└── .env.example                   # Configuration template
```

## License

Released under the [MIT License](LICENSE).

---

<p align="center">
  Built by <strong>Hesam Sharif Askari</strong> ·
  <a href="https://t.me/hesamsharif1">Telegram</a> ·
  <a href="https://x.com/Hesam_sh007">X</a> ·
  <a href="https://www.linkedin.com/in/hesam-sharif-askari">LinkedIn</a> ·
  <a href="mailto:hesamsharif2007@gmail.com">Email</a>
</p>
