# zcode2api

<div align="center">

**Multi-Account Management & Full-Protocol AI API Reverse Proxy Gateway for ZCode / Z.AI / Zhipu BigModel**

[![License](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-brightgreen.svg)](https://www.python.org/)
[![Node.js](https://img.shields.io/badge/Node.js-18%2B-green.svg)](https://nodejs.org/)
[![Docker](https://img.shields.io/badge/Docker-Ready-blue.svg)](Dockerfile)
[![Protocol](https://img.shields.io/badge/Protocol-OpenAI%20%7C%20Anthropic%20%7C%20Responses-orange.svg)](#-api-proxy--client-integration-guide)

Seamlessly convert ZCode (`zcode.z.ai`) Coding Plan and Zhipu Open Platform (BigModel) credentials into standard **OpenAI Chat Completions**, **OpenAI Responses API**, and **Anthropic Messages** APIs — featuring multi-account load balancing, automatic mid-request failover, tool calling & reasoning passthrough, multi-tenant API keys, real-time observability, and webhook alerting.

[Highlights](#-key-highlights) • [Quick Start](#-quick-start) • [Client Setup](#-api-proxy--client-integration-guide) • [Docker](#-docker-deployment) • [Models](#-supported-models) • [Security](#-security--anti-ban-recommendations) • [Changelog](#-changelog)

</div>

---

## ✨ Key Highlights

* 🌐 **Full-Protocol API Gateway (OpenAI + Anthropic + Responses API)**:
  * **OpenAI Chat Completions**: `/v1/chat/completions` and `/v1/models`, compatible with Cherry Studio, NextChat, Cursor, One-API, New API, Chatbox, LobeChat, LangChain, and standard OpenAI SDKs.
  * **OpenAI Responses API**: `/v1/responses` (streaming and non-streaming) for modern OpenAI SDKs and Codex CLI.
  * **Anthropic Messages**: `/v1/messages` with native support for Claude Code, Cline, Roo Code, and Anthropic SDKs.
  * **Complete Tool Calling, Reasoning & Vision Support**: Bidirectional translation for `tools`, `tool_choice`, `tool_calls`, `role: "tool"`, `role: "developer"`, `stop`, `thinking` (`reasoning_content`), `stream_options.include_usage`, Base64 images, and remote image URLs.
* ⚖️ **5 Load-Balancing Strategies & Zero-Downtime Failover (`auto_switch`)**:
  * **Selectable Scheduling Policies**: `round_robin`, `weighted_quota` (remaining-quota weighted), `least_inflight` (lowest concurrency first), `sticky` (session-sticky routing for higher prompt cache hit rates), and `expire_first` (prioritize expiring plans).
  * **Model-Aware Quota Scheduling**: Inspects per-model remaining quota across accounts. If Account A is out of `GLM-5.3` quota but still has `GLM-5.3-Flash`, requests for `GLM-5.3` route to Account B while Flash requests still utilize Account A.
  * **Cross-Provider Failover & Exponential Backoff**: Transparently switches accounts within the same request upon quota exhaustion (`402`), rate limiting (`429` with `Retry-After` parsing), auth errors (`401`/`403`), or `5xx` errors, plus automatic model fallback chains when a primary model is exhausted across the entire pool.
* 🔑 **Multi-Tenant Sub-API Keys & Model Routing Center (`/admin/keys`)**:
  * Auto-generates a secure master gateway key (`sk-zcode2api-...`) on first launch.
  * Issue independent sub-API keys with per-key **model allowlists**, **account group isolation**, **RPM rate limits**, **token quota caps**, and usage tracking.
  * Visual editor for custom **model aliases** (e.g., `claude-3-7-sonnet-20250219`, `gpt-4o` → `GLM-5.3`) and **fallback chains**.
* 📊 **Real-Time Observability Dashboard & Built-in Playground (`/admin/dashboard` · `/admin/playground`)**:
  * **Monitoring Dashboard**: Live request/success-rate/token/TTFT/tok-s KPIs, real-time SSE request log terminal, per-model/per-account/hourly charts, audit log table, `/healthz`, and Prometheus `/metrics`.
  * **Multimodal Playground**: Test OpenAI, Anthropic, and Responses endpoints directly in the browser with streaming output, collapsible reasoning blocks, image upload/paste, and live TTFT / account hit headers.
  * **Multi-Plan Quota Visualization**: Displays multi-plan progress bars, exact expiration timestamps, active account banner with pulse indicator, and traceable switch reasons.
* 🛡️ **Account-Level Fingerprint Isolation, Proxies & Alerts**:
  * **Per-Account `X-Device-Mid`**: Each account persists its own unique device fingerprint instead of sharing a single ID across the pool.
  * **Proxy Isolation & Grouping**: Configure a global HTTP/SOCKS5 upstream proxy or override proxies per account, plus account tags/groups and JWT expiration countdown warnings.
  * **Multi-Channel Webhook Alerts**: Supports Feishu, DingTalk, WeCom, Telegram, Bark, and generic JSON webhooks with 5-minute deduplication for low quota, invalid tokens, expiring JWTs, successful auto-claims, and pool exhaustion.
* 🚀 **High-Performance Async Core & Persistent Captcha Worker**:
  * Shared `httpx.AsyncClient` connection pools (HTTP/2 + proxy-scoped pooling), thread-local SQLite WAL connections, non-blocking startup, and debounced post-stream quota refreshes.
  * Lightweight headless Node.js + jsdom persistent worker (`captcha_node/worker.js`) with in-memory SDK caching and automatic fallback to one-shot `solver.js` (no Chromium required).
* 📦 **ZCode & Z-Accounts Local Credential Import**:
  * Built-in `app/zcode_importer.py` decrypts and imports local `~/.zcode/v2/credentials.json` and `~/.zcode-switch/accounts/*.json` snapshots with smart deduplication and config synchronization.
* 🖥️ **Dual-Mode Windows Launcher**:
  * **Mode A (Web Multi-Account Cluster)**: Run `start.bat` to launch the full FastAPI gateway and admin UI (default port `3335`).
  * **Mode B (Interactive Self-Healing Proxy Console)**: Run `start_proxy.bat` for the lightweight guardian console (default `127.0.0.1:8080`) with live token speed telemetry, API key authentication, and hotkeys.

---

## 🚀 Quick Start

### Option 1: One-Click Windows Launch (Recommended)

#### Mode A: Web Multi-Account Gateway Cluster (Recommended)
1. Make sure [Python 3.10+](https://www.python.org/) and [Node.js 18+](https://nodejs.org/) are installed.
2. Double-click **`start.bat`** in the repository root.
   * Automatically initializes the virtual environment, installs dependencies, resolves port conflicts (default `3335`), and starts the server.
   * Open `http://localhost:3335/admin` (default admin password: `zcode`).
   * Double-click **`stop.bat`** to stop the service.

#### Mode B: Interactive Guardian Proxy Console
1. Double-click **`start_proxy.bat`**.
   * Launches an interactive menu and starts the self-healing proxy on `http://127.0.0.1:8080`.
   * Includes shortcuts for OAuth login, local credential import, quota inspection, plan claiming, and Web UI access.

### Option 2: Manual CLI Launch (Windows / Linux / macOS)

```bash
# 1. Clone the repository
git clone https://github.com/zhengwuji/zcode2api.git
cd zcode2api

# 2. Create a Python virtual environment and install dependencies
python -m venv venv
# Linux / macOS: source venv/bin/activate
# Windows PowerShell: .\venv\Scripts\Activate.ps1
pip install -r requirements.txt

# 3. Install Node.js captcha solver dependencies
cd captcha_node && npm install && cd ..

# 4. Copy and customize environment variables (optional)
cp .env.example .env

# 5. Start the gateway (default port: 3335)
python main.py serve
```

Once running, the following endpoints are available:
* **Admin Panel**: `http://localhost:3335/admin` (default password: `zcode`)
* **Dashboard & Logs**: `http://localhost:3335/admin/dashboard`
* **Playground**: `http://localhost:3335/admin/playground`
* **Keys & Routing**: `http://localhost:3335/admin/keys`
* **OpenAI Chat Completions**: `http://localhost:3335/v1/chat/completions`
* **OpenAI Responses API**: `http://localhost:3335/v1/responses`
* **Anthropic Messages**: `http://localhost:3335/v1/messages`
* **Models List**: `http://localhost:3335/v1/models`
* **Health & Metrics**: `http://localhost:3335/healthz` · `http://localhost:3335/metrics`

---

## 🔌 API Proxy & Client Integration Guide

Connect `zcode2api` to any client supporting custom OpenAI or Anthropic endpoints:

### Core Connection Parameters

| Setting | Value | Notes |
| :--- | :--- | :--- |
| **OpenAI Base URL** | `http://127.0.0.1:3335/v1` | For Cherry Studio, NextChat, Cursor, Chatbox, OpenAI SDKs, etc. |
| **Anthropic Base URL** | `http://127.0.0.1:3335` | For Claude Code, Cline, Roo Code, and Anthropic SDKs |
| **API Key** | `sk-zcode2api-...` (auto-generated) | Copy or rotate in **Settings** / **API Guide**, or issue scoped sub-keys in **Keys & Routing** |
| **Recommended Models** | `GLM-5.3`, `GLM-5.3-Flash`, `GLM-5.2`, `GLM-5-Turbo` | Supports customizable aliases such as `glm-4-plus`, `gpt-4o`, and `claude-3-7-sonnet-20250219` |

### Popular Client Configurations

#### 1. Cherry Studio
1. Go to **Settings** → **Model Providers** → **Add** → choose **OpenAI**.
2. **API Host**: `http://127.0.0.1:3335/v1`.
3. **API Key**: Paste your gateway key (`sk-zcode2api-...`) or a sub-key.
4. **Models**: Add `GLM-5.3` and `GLM-5.3-Flash`, and enable **Vision** for image support.

#### 2. NextChat (ChatGPT-Next-Web)
1. Open **Settings** → select **OpenAI** as the provider.
2. **Endpoint URL**: `http://127.0.0.1:3335/v1`.
3. **API Key**: Enter your gateway key.
4. **Custom Models**: Append `+GLM-5.3,+GLM-5.3-Flash` and save.

#### 3. Cursor
1. Open **Settings** → **Features** → **Models**.
2. Enable **OpenAI API Key** and check **Override OpenAI Base URL**.
3. Set the URL to `http://127.0.0.1:3335/v1` and add `GLM-5.3`.

#### 4. One-API / New API / Chatbox
1. Add a new **OpenAI** channel with Base URL `http://127.0.0.1:3335`.
2. Fill in your gateway API key and models: `GLM-5.3,GLM-5.3-Flash,GLM-5.2,GLM-5-Turbo`.

#### 5. Claude Code / Cline / Roo Code
1. Choose **Anthropic Compatible** provider.
2. Set Base URL to `http://127.0.0.1:3335` and pass your gateway API key via `x-api-key` or `Authorization: Bearer`.

#### 6. cURL Quick Test

```bash
curl -X POST "http://127.0.0.1:3335/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer YOUR_GATEWAY_KEY" \
  -d '{
    "model": "GLM-5.3",
    "messages": [{"role": "user", "content": "Hello! Introduce yourself briefly."}],
    "stream": true
  }'
```

---

## 🐳 Docker Deployment

The Docker image bundles Python and the Node.js headless captcha worker while excluding Windows-only binaries via `.dockerignore`:

```bash
# Option 1: Docker Compose (Recommended)
docker compose up -d --build

# Option 2: Docker CLI
docker build -t zcode2api:latest .
docker run -d --name zcode2api \
  -p 3335:3335 \
  -v "$(pwd)/data:/data" \
  -e ZCODE_ADMIN_KEY=zcode \
  -e ZCODE_PORT=3335 \
  --restart unless-stopped \
  zcode2api:latest
```

* Mount `/data` to a host volume to persist the SQLite database (`accounts.db`), multi-tenant keys, routing rules, and audit logs.
* Built-in container `HEALTHCHECK` probes `/healthz` automatically.

---

## 📦 Supported Models

| Model ID | Vision Support | Recommended Use Case |
| :--- | :---: | :--- |
| **`GLM-5.3`** | ✅ **Supported** | Primary flagship multimodal model for coding, screenshots, and UI analysis |
| **`GLM-5.3-Flash`** | ✅ **Supported** | Fast, low-latency multimodal model ideal for rapid coding and chat |
| **`GLM-5.2`** | ⚪ Partial | Previous-generation general flagship model |
| **`GLM-5-Turbo`** | ❌ Text Only | Long-context and text/code reasoning model |
| **`glm-4-plus` / `gpt-4o`** | Mapped Alias | Automatically routed to `GLM-5.3` (customizable in `/admin/keys`) |
| **`claude-3-7-sonnet-20250219` / `claude-sonnet-4-5`** | Mapped Alias | Automatically routed to `GLM-5.3` for Claude Code / Cline compatibility |

---

## 🛡️ Security & Anti-Ban Recommendations

1. **Official API Key Mode**: Uses official commercial API endpoints with standard billing and minimal risk.
2. **Coding Plan (JWT) Mode**:
   * **Per-Account Fingerprint Isolation**: Every account automatically generates and persists its own unique `X-Device-Mid` (resettable in the Edit Account dialog).
   * **Avoid Extreme Burst Traffic**: Do not point aggressive scanners or high-frequency bots at a single JWT account. Use `least_inflight` or `weighted_quota` across multiple accounts.
   * **Optional Proxy Isolation**: Assign dedicated HTTP/SOCKS5 proxies per account if running a larger pool.
   * **Protect Admin & Gateway Endpoints**: Change the default admin password (`zcode`) immediately when exposing the server beyond `127.0.0.1`. Admin login includes built-in per-IP brute-force rate limiting.

---

## 🧪 Running Tests

```bash
pip install pytest pytest-asyncio
pytest -v tests/test_gateway_e2e.py
```

The end-to-end test suite verifies OpenAI/Anthropic/Responses protocol translation, tool calling, thinking passthrough, all 5 load-balancing policies, automatic `429` failover with `Retry-After` backoff, multi-tenant sub-key enforcement, webhook delivery, CORS, `/healthz`, and `/metrics`.

---

## 📁 Project Structure

```text
├── app/
│   ├── main.py               # FastAPI factory, CORS, /healthz, /metrics & lifespan
│   ├── settings.py           # Environment variables & default configuration
│   ├── models.py             # Account, ApiKeyItem, LB strategies & JWT exp parser
│   ├── store.py              # Thread-local SQLite WAL store, LB engine & audit logs
│   ├── http_client.py        # Shared async HTTP/2 & proxy-scoped connection pool
│   ├── agent.py              # Upstream request builder with per-account Device-Mid
│   ├── claim.py              # Plan eligibility preview & auto-claim workflow
│   ├── captcha.py            # Persistent Node worker manager & pre-warmer
│   ├── zcode_importer.py     # ZCode & Z-Accounts local credential decryption/import
│   ├── openai_bridge.py      # OpenAI Chat / Responses <-> Anthropic bidirectional bridge
│   ├── quota.py              # Quota fetcher, debounced refresh & alert triggers
│   ├── telemetry.py          # Live SSE log hub, health snapshot & Prometheus metrics
│   ├── notifier.py           # Multi-channel webhook notifier with deduplication
│   ├── oauth.py              # Z.AI / BigModel OAuth login flow
│   ├── auth_admin.py         # Admin brute-force guard & multi-tenant API key auth
│   ├── logs.py               # Colored terminal logging
│   ├── routes/               # gateway.py / admin_api.py / pages.py
│   └── statics/              # Admin UI (accounts, dashboard, playground, keys, settings)
├── captcha_node/
│   ├── worker.js             # Persistent jsdom captcha worker with SDK caching
│   └── solver.js             # One-shot fallback captcha solver
├── proxy/                    # Optional Windows guardian proxy console
│   ├── guardian.py           # Self-healing local proxy with API key auth & token telemetry
│   ├── account_info.py       # Local credential & quota inspection utility
│   └── config.yaml           # Proxy configuration
├── tests/
│   └── test_gateway_e2e.py   # Full automated unit & E2E integration test suite
├── main.py                   # CLI entrypoint
├── start.bat / start.ps1     # Windows one-click cluster launcher
├── stop.bat / stop.ps1       # Windows stop scripts
├── start_proxy.bat           # Windows interactive guardian proxy launcher
├── requirements.txt          # Python dependencies
├── Dockerfile                # Multi-layer Python + Node container build
├── docker-compose.yml        # Docker Compose deployment template
└── .env.example              # Environment variable template
```

---

## 📢 Changelog

### [v2.4.0] - 2026-12-09

#### 🚀 New Features
* **Full Protocol & Tool Calling Parity**:
  * Added complete `/v1/chat/completions` support for `tools`, `tool_choice`, `tool_calls`, `role: "tool"`, `role: "developer"`, `stop`, `thinking` (`reasoning_content`) passthrough, remote image URL fetching, and `stream_options.include_usage`.
  * Added **OpenAI Responses API (`/v1/responses`)** compatibility (streaming & non-streaming).
  * Updated `/v1/models` to conform to both OpenAI and Anthropic schemas while exposing custom model aliases.
* **Multi-Tenant Sub-API Keys & Model Routing Center (`/admin/keys`)**:
  * Issue independent sub-keys with model allowlists, account group isolation, RPM rate limits, and token quota caps.
  * Added visual configuration for custom model aliases and pool-wide fallback chains.
* **Real-Time Observability Dashboard & Playground (`/admin/dashboard` · `/admin/playground`)**:
  * Added live KPI dashboard, SSE request log stream, per-model/account/hourly charts, audit history, `/healthz`, and Prometheus `/metrics`.
  * Added an interactive multimodal Playground supporting OpenAI, Anthropic, and Responses protocols with streaming reasoning display.
* **5 Load-Balancing Policies, Isolation & Multi-Channel Alerts**:
  * Implemented `round_robin`, `weighted_quota`, `least_inflight`, `sticky`, and `expire_first` strategies plus `Retry-After`-aware exponential backoff.
  * Added per-account persistent `device_mid`, per-account HTTP/SOCKS5 proxy override, account grouping, and JWT expiration warnings.
  * Added multi-channel webhook notifications (Feishu, DingTalk, WeCom, Telegram, Bark, generic JSON) with deduplication and one-click testing.

#### 🛠️ Performance & Bug Fixes
* **Async Pool & Persistent Worker**: Shared `httpx.AsyncClient` connection pooling, persistent Node captcha worker (`captcha_node/worker.js`) with pre-warming, thread-local SQLite WAL reuse, async startup enrichment, `mtime`-cached local credential lookup, and debounced post-stream quota refreshes.
* **Critical Fixes**: Fixed missing `captcha_manager.solve()` crash in `app/claim.py`, added missing `cryptography`/`PyYAML` to `requirements.txt`, excluded 91MB Windows binaries from `.dockerignore`, fixed `proxy/guardian.py` `UnboundLocalError`/dead `429` branch/socket leak and added default localhost binding + auth, URL-encoded non-ASCII `X-ZCode-Account` trace headers to prevent `latin-1` 500 errors, added `/favicon.ico`, and removed broken external CDN font links.

---

### [v2.3.0] - 2026-09-26
* **Active Account Visibility & Zero-F5 Live Sync**: Added top active-account pulse banner, highlighted current table row, one-click switch, 3-second silent polling with switch toast notifications, and persisted per-account switch reasons (`502`, `429`, `401`, quota exhausted, manual switch).
* **Live Token Telemetry & Silent Guardian Process Management**: Added live streaming token counter and `tok/s` speed display in the guardian console (e.g., `Account: 138****0000 (Z.AI)`), periodic idle health heartbeats, and clean port termination without PID 0 noise.

---

### [v2.2.0] - 2026-09-26
* **Multi-Plan Quota Visualization**: Grouped multi-plan cards with per-model progress bars, expiration timestamps, and smart unit formatting.
* **Model-Aware Scheduling & Same-Request Failover**: Automatic per-model remaining quota checks and cross-provider failover without interrupting active requests.
* **Smart Deduplication & Z-Accounts Integration**: Automatic credential merging by user identity and one-click import from `~/.zcode` and `~/.zcode-switch/accounts/*.json`.

---

### [v2.1.0] - 2026-09-20
* **Plan Eligibility Preview & Auto-Claim (`auto_claim`)**: Batch eligibility scanning and automated headless captcha-backed trial plan claiming.
* **Quota Diagnostics & Auto-Generated Gateway Keys**: Detailed unavailable-quota diagnostics and automatic random gateway API key generation.

---

### [v2.0.0] - 2026-09-10
* **Dual-Protocol OpenAI & Anthropic Reverse Proxy**: Initial `/v1/chat/completions`, `/v1/models`, and `/v1/messages` gateway with SSE streaming, Base64 vision, multi-account round-robin, and SQLite persistence.

---

## 📄 License & Disclaimer

This project is licensed under the [AGPL-3.0](LICENSE) License.

**Disclaimer**: This project is intended strictly for educational, research, personal development assistance, and experimental purposes. Do not use it in violation of any platform's Terms of Service or applicable laws. Users assume full responsibility for their usage and account security.
