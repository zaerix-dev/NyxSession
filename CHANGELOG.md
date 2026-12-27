# Changelog

All notable changes to **˹Nʏx ҳ Sᴇꜱꜱɪᴏɴ˼** are documented in this file.

## [2.0.0] — 2026-12-26

### Added
- **Per-Session Vault (`/sessions` & `📂 My Sessions`):** Paginated individual session browser (`6/page`) with full **Session Control Cards** showing status, phone, name, `@username`, TG ID, DC location, estimated age, premium badge, and format.
- **Single-Session Operations:** Per-account **Fetch OTP (Popup Alert)**, **Verify Live**, **Devices**, **Spam Scan**, **Mail & 2FA**, **Get Strings (Telethon + Pyrogram)**, and **Export `.session`**.
- **User Self-Delete & Privacy Center (`/delete`):** Granular deletion options — **Delete Specific Session (Bot DB only)**, **Log Out & Delete Specific Session (Telegram + Bot DB)**, **Remove Dead Sessions**, **Wipe All from Bot DB**, and **Log Out & Wipe All**.
- **Direct `/generate` Shortcut:** Quick menu command to launch the Phone + OTP + 2FA generator.
- **HTML-Safe Small Caps UI Engine (`utils/fonts.py`):** Added `sc_html()`, `card_header()`, `kv_tree()`, and `status_badge()` for uniform Unicode Small Caps + `┣` / `┗` tree formatting while keeping `<code>` blocks, session strings, OTPs, and `@usernames` copy-safe.
- **Expanded Unit Tests:** Added test coverage for HTML-safe Small Caps preservation and single-session deletion persistence in SQLite WAL.

### Changed
- Upgraded all screens, reports, confirmations, and Telegram Menu commands to unified Small Caps tree-branch styling.
- Upgraded `README.md`, `SECURITY.md`, `CONTRIBUTING.md`, and `.env.example` to full open-source release standards.

## [1.0.0] — Initial Release
- Phone + OTP + 2FA session/string generator (Telethon, Pyrogram, Both).
- Instant drop import (`.zip`, `.session`, `.txt`, `.json`, `.pdf`, strings, `Hex:DC`) and Merge Basket.
- Bulk Action Hub diagnostics, profile editing, privacy lock, 2FA management, and cross-format exports.
- SQLite WAL persistence (`nyx_data.db`), Docker, `systemd`, and GitHub Actions CI.
