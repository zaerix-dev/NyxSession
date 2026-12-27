<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="assets/banner-light.svg">
  <img alt="˹Nʏx ҳ Sᴇꜱꜱɪᴏɴ˼ Banner" src="assets/banner-dark.svg" width="100%">
</picture>

<br/><br/>

[![Use Bot](https://img.shields.io/badge/Try%20Bot-@NyxSessionBot-111118?style=for-the-badge&logo=telegram&logoColor=38BDF8)](https://t.me/NyxSessionBot)
[![Updates](https://img.shields.io/badge/Updates-@NyxSessionNews-111118?style=for-the-badge&logo=telegram&logoColor=A78BFA)](https://t.me/NyxSessionNews)
[![Support](https://img.shields.io/badge/Support-@NyxSessionChat-111118?style=for-the-badge&logo=telegram&logoColor=22C55E)](https://t.me/NyxSessionChat)
[![Developer](https://img.shields.io/badge/Developer-@kGodL-111118?style=for-the-badge&logo=telegram&logoColor=F59E0B)](https://t.me/kGodL)

<br/>

[![Python](https://img.shields.io/badge/Python-3.10%2B-111118?style=flat-square&logo=python&logoColor=A78BFA)](https://www.python.org/)
[![Telethon](https://img.shields.io/badge/Telethon-MTProto-111118?style=flat-square&logo=telegram&logoColor=38BDF8)](https://github.com/LonamiWebs/Telethon)
[![SQLite](https://img.shields.io/badge/Storage-SQLite%20WAL-111118?style=flat-square&logo=sqlite&logoColor=E2E8F0)](https://www.sqlite.org/)
[![Docker](https://img.shields.io/badge/Docker-Ready-111118?style=flat-square&logo=docker&logoColor=38BDF8)](Dockerfile)
[![License](https://img.shields.io/badge/License-MIT-111118?style=flat-square&logo=open-source-initiative&logoColor=22C55E)](LICENSE)

<h3>˹Nʏx ҳ Sᴇꜱꜱɪᴏɴ˼ · <code>v3.0</code></h3>
<p><i>Minimalist Telegram Session Manager, Per-Session Vault &amp; Bulk Action Hub — featuring monochrome Small Caps + JSON card UI, Telethon/Pyrogram cross-conversion, device-wise termination, exact 777000 OTP highlight, self-delete privacy controls, and crash-safe SQLite WAL persistence.</i></p>

<p>
  <a href="#-features">Features</a> •
  <a href="#-per-session-vault--self-delete">Vault &amp; Privacy</a> •
  <a href="#-commands">Commands</a> •
  <a href="#-deployment">Deployment</a> •
  <a href="#-configuration">Configuration</a> •
  <a href="#-architecture">Architecture</a>
</p>

</div>

<img src="assets/divider.svg" width="100%"/>

## ✨ Features

| Module | Capabilities |
| :--- | :--- |
| **Multi-Account Pack Creator** | Interactive **Phone + OTP + 2FA** login flow (Telethon / Pyrogram Packs) with automatic deletion of raw sensitive inputs, in-place card edits, and instant **Get ZIP** / **Get String** / **+ Add Another** controls. |
| **Per-Session Vault (`/sessions`)** | Paginated per-user vault (`6/page`). Open any account's **Session Control Card** to inspect structured JSON metadata, verify live status, fetch **777000 OTP**, view/terminate individual devices, run `@SpamBot` scan, export strings/files, or **delete/log out** that single session. |
| **Device-Wise Termination** | Structured **Device Report** separating Current Session and numbered Other Sessions (`#1`, `#2`, ...), with per-device **Terminate #N** and **Terminate All** buttons backed by confirmation cards. |
| **User Self-Delete & Privacy Center** | Dedicated `/delete` center with 4 granular controls: **Delete Specific Session**, **Remove Dead Sessions**, **Wipe All from Bot DB** (keeps Telegram logged in), or **Log Out & Wipe All** (revokes auth keys on Telegram + clears DB). |
| **Instant Drop & Merge Basket** | Drop `.zip`, `.session` (binary SQLite or plain string), `.txt`, `.json`, `.pdf`, or paste Session Strings / `Hex:DC` keys directly with automatic deduplication and live MTProto verification. |
| **Bulk Action Hub (`/hub`)** | Concurrent batch actions across active accounts: **Verify**, **Devices**, **Spam Scan**, **Account Age**, **Mail & 2FA**, **DC Info**, **Full System Scan**, **Fetch OTP**, **Mark All Read**, **Clean Accounts**, **Set Name / Bio / Username / Photo**, **Privacy Lock**, **2FA Manager**, **Terminate Others**, and **Fresh Reset**. |
| **Owner Admin Control Center (`/admin`)** | Privacy-safe owner telemetry & operations: **Broadcast**, **System Health** (RAM/CPU/Disk/DB), **User Analytics**, **DB Manager** (`VACUUM`, purge dead rows, wipe user vault by ID, sanitized config export), **Maintenance Mode**, **Whitelist & Ban Control**, **Force-Join Toggle**, and **Recent Sanitized Logs**. |
| **Size-Aware Monochrome UI** | Adaptive Telegram HTML formatting: copyable **JSON blocks** for structured metrics/metadata, native `<blockquote>` & expandable quotes for warnings/OTPs/long lists, and crisp normal text for short statuses. |

<img src="assets/divider.svg" width="100%"/>

## 🛡 Per-Session Vault & Self-Delete

Every user has full self-service control over their isolated vault without admin intervention:

- **Delete from Bot (DB Only):** `/sessions` → select account → **`Delete from Bot`**. Removes the session from `nyx_data.db` while keeping Telegram logged in.
- **Log Out & Delete:** `/sessions` → select account → **`Log Out & Delete`**. Calls Telegram's `LogOutRequest` to permanently revoke the session and removes it from the database.
- **Dead Session Cleanup:** One-tap cleanup of revoked sessions via **`Clean Dead`**.
- **Full Vault Wipe:** `/delete` → **`Wipe All from Bot DB`** or **`Log Out & Wipe All`**.

<img src="assets/divider.svg" width="100%"/>

## 📋 Commands

| Command | Description |
| :--- | :--- |
| `/start` | Open Home Dashboard with live status JSON & quick actions |
| `/sessions` | Browse saved sessions, open Session Control cards, or delete individual sessions |
| `/hub` | Open the Bulk Action Hub for all active accounts |
| `/generate` | Launch the Phone + OTP + 2FA Session & String Generator |
| `/merge` | Open Multi-Session Merge Basket mode |
| `/delete` | Open the Delete & Privacy Center |
| `/done` | Package and export the active Session Pack as a ZIP |
| `/cancel` | Abort any active login or input step |
| `/admin` | Owner-only Control Center (telemetry, broadcast, health, DB manager, access control) |

<img src="assets/divider.svg" width="100%"/>

## 🚀 Deployment

### 1. Linux / Termux
```bash
git clone https://github.com/zaerix-dev/NyxSession.git
cd NyxSession
pip install -r requirements.txt
cp .env.example .env
# Edit .env and set BOT_TOKEN and OWNER_ID
python3 -B bot.py
```

### 2. Docker Compose
```bash
cp .env.example .env
docker compose up -d --build
```

<img src="assets/divider.svg" width="100%"/>

## ⚙️ Configuration

Copy `.env.example` to `.env` and configure:

| Variable | Required | Default | Description |
| :--- | :---: | :--- | :--- |
| `BOT_TOKEN` | Yes | — | Telegram bot token from `@BotFather` |
| `OWNER_ID` | Recommended | `0` | Numeric Telegram User ID allowed to access `/admin` |
| `ALLOWED_USERS` | Optional | *(Public Isolated)* | Comma-separated User IDs for Private Whitelist mode |
| `API_ID` / `API_HASH` | Optional | Built-in | Telegram MTProto API credentials |
| `PROXY_URL` | Optional | *(Direct IP)* | Optional `socks5://`, `socks4://`, or `http://` proxy |
| `BOT_NAME` | Optional | `˹Nʏx ҳ Sᴇꜱꜱɪᴏɴ˼` | Display title shown on Home Dashboard |
| `BOT_VERSION` | Optional | `v3.0` | Version badge in header & telemetry |
| `CHANNEL_URL` | Optional | `https://t.me/NyxSessionNews` | Updates channel URL button |
| `SUPPORT_URL` | Optional | `https://t.me/NyxSessionChat` | Support group URL button |
| `LOG_GROUP_ID` | Optional | `0` | Optional non-sensitive startup & `/start` activity log group |

<img src="assets/divider.svg" width="100%"/>

## 🏗 Architecture

```mermaid
flowchart LR
    U[Telegram User] --> B[bot.py<br/>Small Caps + JSON UI Router]
    B --> W[core/workspace.py<br/>Isolated Per-User Vaults]
    W --> D[(core/database.py<br/>SQLite WAL + Settings)]
    B --> C[core/session_codec.py<br/>Telethon / Pyrogram / Hex / ZIP]
    B --> E[core/tg_engine.py<br/>Async MTProto Engine]
    B --> F[utils/fonts.py & security.py<br/>UI Helpers + Rate Limiter]
```

```text
NyxSession/
├── assets/
│   ├── banner-dark.svg        # Obsidian banner (GitHub Dark Mode)
│   ├── banner-light.svg       # Elevated black banner (GitHub Light Mode)
│   └── divider.svg            # Section divider
├── core/
│   ├── database.py            # Crash-safe SQLite WAL persistence & DB manager
│   ├── session_codec.py       # Telethon / Pyrogram / Hex / JSON / PDF / ZIP codec
│   ├── tg_engine.py           # Async MTProto execution & diagnostics engine
│   └── workspace.py           # Isolated per-user vault state
├── tests/
│   └── test_codec.py          # Codec, Small Caps UI & SQLite unit tests
├── utils/
│   ├── fonts.py               # Small Caps, JSON blocks, quotes & tree helpers
│   └── security.py            # Private-chat isolation, whitelist & rate limiter
├── bot.py                     # Main bot router, Vault, Action Hub & Admin Panel
├── config.py                  # Environment configuration & profile pool
├── CHANGELOG.md
├── CONTRIBUTING.md
├── SECURITY.md
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── .env.example
└── LICENSE
```

<img src="assets/divider.svg" width="100%"/>

## 🛡 Official Links, Credits & License

- **Live Bot:** [@NyxSessionBot](https://t.me/NyxSessionBot)
- **Updates Channel:** [@NyxSessionNews](https://t.me/NyxSessionNews)
- **Support Group:** [@NyxSessionChat](https://t.me/NyxSessionChat)
- **Developer:** [@kGodL](https://t.me/kGodL) · [zaerix-dev](https://github.com/zaerix-dev)
- **Privacy & Safety:** `.env`, `*.session`, and `*.db*` are strictly excluded via `.gitignore`; zero obfuscation or hidden webhooks.
- **License:** Released under the [MIT License](LICENSE).
