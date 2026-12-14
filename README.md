# AzLeechBot — Complete Features Reference

AzLeechBot is a multi-destination MTProto media leeching, cloud mirroring, archiving, and remote-management bot built on Pyrogram 2.x. Unlike standard HTTP Bot API bots capped at 50 MB, AzLeechBot communicates directly over Telegram's MTProto layer to support uploads up to **2,000 MiB (2 GB)** per part, automatic multi-part splitting, and multi-session striped transfers.

---

## 1. Universal Link Detection & Core Leech / Mirror Pipeline

### Auto-Leech (Zero-Command Mode)
Pasting any supported URL or `magnet:` link directly into a chat automatically triggers a leech to Telegram without requiring a command prefix.
* **Smart Link Classifier:** Automatically routes links across specialized engines:
  * **YouTube & Media Platforms** (`youtube.com`, `youtu.be`, `tiktok.com`, `x.com`, `twitter.com`, `reddit.com`, `vimeo.com`, `twitch.tv`, `soundcloud.com`, `bilibili.com`, `threads.net`, etc.) → `yt-dlp` with interactive quality/format picker.
  * **Gallery & Forum Extractors** (`simpcity.cr`, `kemono`, `coomer`, `bunkr`, `pixiv`, `danbooru`, and any URL matched by `gallery_dl.extractor.find`) → `gallery-dl` with incremental archive ledgers.
  * **Instagram** (`instagram.com` posts, reels, stories, highlights, profiles) → `gallery-dl` (with automatic `yt-dlp` + `curl_cffi` TLS-impersonation fallback on Cloudflare/403 blocks).
  * **Google Drive** (`drive.google.com`, `drive.usercontent.google.com`, `docs.google.com` files & recursive folders) → Native Google Drive API v3 + multi-connection `aria2c`.
  * **Torrents & Magnets** (`magnet:?xt=urn:btih:...` or `.torrent` URLs/files) → Seedr.cc cloud or local `aria2c`.
  * **Direct Files** (`.mp4`, `.mkv`, `.zip`, `.rar`, `.7z`, `.iso`, `.apk`, `.pdf`, or any non-HTML `Content-Type` detected via `HEAD` / ranged `GET` probe) → 16-connection `aria2c` with `requests` streaming fallback.

### Core Commands & Power Grammar
* `/l <url>` — Leech file(s) to **Telegram**.
* `/m <url>` — Mirror file(s) to **Google Drive** (or active `rclone` remote).
* `/zl <url>` — Download, compress into a single `.zip`, and leech to **Telegram**.
* `/zm <url>` — Download, compress into a single `.zip`, and mirror to **Google Drive / rclone**.
* **Reply Mode:** Reply to any Telegram file, media group, `.torrent` document, or message containing links with `/l`, `/m`, `/zl`, or `/zm`.
* **Batch Links:** Pass multiple space-separated URLs in one command (`/m url1 url2 url3`) to run them sequentially under a single unified progress card.
* **Custom Rename (`| name`):** Append `| NewName` to rename the output while automatically preserving the true file extension (`/m https://site/v | Episode 01`).
* **Target Cloud Folder (`#folder`):** Append `#FolderName` (or `#Parent/Child`) to auto-create and upload into that destination folder on Google Drive or `rclone`.
* **Inline Split Size (`-s <size>`):** Append `-s 500m` or `-s 1.5g` (clamped `10 MB` – `2000 MB`) to override the chat's Telegram split size.
* **Raw `yt-dlp` Selector (`-f <format>`):** Append `-f "bv*[height<=720]+ba/b"` to bypass the quality picker and pass the selector straight to `yt-dlp`.
* **Raw CLI Passthrough (`-- <flags>`):** Admin-only raw flag injection for `gallery-dl`, `aria2c`, and `wget` (e.g., `/gallery <url> -- --range 1-5`).
* **Duplicate Task Guard:** Prevents the exact same URL from being downloaded twice simultaneously while active.

---

## 2. `yt-dlp` Media Engine & Quality Picker

* **Commands:** `/yt`, `/y`, `/ytdl`, `/ytdlleech`, `/yl`, `/ym`, `/ytm`, `/ytl`.
* **Interactive Format Menu:** Probes the live format table and displays buttons for every real video stream (resolution, FPS, container, estimated size, codec `av1`/`vp9`/`h264`, and `🔇` indicator for video-only streams that auto-merge best audio) plus top audio-only tracks (`🎵`).
* **Cookie-Less Fallback:** If an active cookie profile causes YouTube/sites to return an empty or low-resolution (`≤480p`) format table, the bot automatically re-probes without cookies to unlock full HD/4K formats.
* **TLS Impersonation (`curl_cffi`):** Automatically retries with Chrome TLS/HTTP2 impersonation if a site responds with HTTP `403` or Cloudflare challenges.
* **Soft Subtitles Toggle:** Toggle **💬 Subtitles** directly inside the picker menu to download and mux multi-language soft subtitle tracks (`en`, `fa`, `ar`, `es`, `fr`, `de`, `ru`, `hi`) into `.mp4` outputs.
* **Playlist Streaming:** Streams each playlist item to Telegram/Drive and deletes it from disk the moment it finishes downloading, avoiding disk exhaustion on large playlists.
* **Metadata & Natural Thumbnails:** Runs `ffprobe` and lossless `ffmpeg` header remuxing so Telegram displays accurate duration and dimensions, and attaches either the source video's cover image or an `ffmpeg` frame grab.

---

## 3. Gallery-dl & Website Mirroring (`wget`)

* **Commands:**
  * `/gallery` (`/g`, `/galleryl`) — Extract images/videos via `gallery-dl` and stream to Telegram.
  * `/gm` (`/gallerym`) — Mirror `gallery-dl` extractions directly to Drive/rclone (`#folder` supported).
  * `/galleryz` / `/galleryzm` — Pack all extracted gallery items into a single `.zip` and send to Telegram or Drive.
  * `/clone` / `/clonem` — Mirror a static website (`wget --mirror --convert-links --page-requisites --no-parent`) to Telegram or Drive.
* **Incremental Download Ledgers:** Tracks downloaded item IDs per URL (`data/indexes/g_<md5>.txt`, synced to Drive `AzBotData/indexes/`) using a transactional per-job copy so re-running a gallery URL fetches only newly posted items without losing progress on failed runs.
* **Custom `gallery-dl.conf` (`/gdlconf`):** Admins can upload a `gallery-dl.conf` JSON file via `/gdlconf` (mirrored to Drive) to configure extractor whitelists (such as SimpCity hosters `saint`, `cyberdrop`, `pixeldrain`, `gofile`) and custom rate-limit rules.
* **Disk Backpressure Control:** Automatically pauses progress polling when free disk drops below `MIN_FREE_MB` while waiting for live uploads to clear disk space, rather than killing long-running extractions.

---

## 4. Instagram Archiver & DM Auto-Downloader

### Profile & Post Archiver (`/ig`, `/igm`, `/igl`, `/igindex`)
* **Single Posts, Reels & Stories:** Pasting any Instagram post, carousel, reel, or story URL routes to `gallery-dl` (with an automatic `yt-dlp` + `curl_cffi` fallback if Cloudflare blocks `gallery-dl`).
* **Interactive Profile Picker:** Sending `/ig <profile_url>` (Telegram) or `/igm <profile_url>` (Drive, sorted into `Instagram/<username>/<type>/`) opens a multi-select toggle menu for:
  * **🖼 Posts** · **🎬 Reels** · **⏳ Stories** · **⭐ Highlights** · **🏷 Tagged**
* **Shared Incremental Indexes (`/igindex`):** Maintains per-user, per-type ledgers (`data/indexes/<user>.<type>.txt`) synced to `AzBotData/indexes/` on Drive. View item counts or delete specific user/type ledgers via `/igindex` to re-fetch from scratch.

### Instagram DM Auto-Forwarding (`/directdownload`, `/gdmlinks`, `/igtoken`)
* **Password-Free Account Pairing:** Links an Instagram user (IGSID) to a Telegram chat using a single-use 6-character code (`30-minute` expiry) sent via DM to your bot's Instagram Professional account.
* **Supported DM Content:** Posts, multi-slide carousels, reels, stories, highlights, and direct media shares arrive automatically in the paired Telegram chat.
* **Token Lifecycle & Auto-Renewal (`/igtoken`):** Tracks token expiration in `data/ig_token.json` (`0600` permissions) and runs a 6-hour background watchdog that automatically renews Instagram Login tokens (`graph.instagram.com`) before expiry.

---

## 5. Seedr.cc Cloud Torrent Engine & Full Manager

* **Hybrid Torrent Routing (`/torrent`):** Supports three per-chat modes configurable in `/settings`:
  * `AUTO` — Uses Seedr cloud if an account is connected, otherwise local `aria2c`.
  * `SEEDR` — Forces Seedr cloud torrenting over HTTPS port `443` (ideal for VPS/PaaS hosts where P2P/BitTorrent ports are blocked).
  * `ARIA2` — Forces local `aria2c` with DHT, PEX, LPD, and live `ngosang/trackerslist` tracker injection.
* **Multi-Account Seedr Support:** Picks the account with the most available cloud storage automatically, downloads files over HTTPS into `task_dir`, uploads them to Telegram/Drive, and deletes the temporary Seedr folder afterward to keep quota free.
* **Interactive Seedr Cloud Manager (`/seedr` / `/seedrfiles`):**
  * **Browser:** Paginated folder/file explorer with storage usage bar, active transfer progress + stop button, and breadcrumbs.
  * **File Actions:** Leech to Telegram, Mirror to Drive, get direct HTTPS link, Rename, or Delete.
  * **Folder Actions:** Open, Zip & Leech to Telegram, Zip & Mirror to Drive, get folder archive link, Rename, or Delete.
  * **Cloud Tools & CLI:** Add magnet/`.torrent` (`/seedr add <link>` or reply to `.torrent`), Create folder, Search (`/seedr search <query>`), Account info & token export, and one-tap **🧹 Clear All** quota wipe.
* **Persistent Login (`/seedrlogin`):** Supports device-code flow with 10-minute background auto-polling, direct email/password login (auto-deletes credential message), or token import—synced to Drive `AzBotData/seedr_tokens.json`.

---

## 6. Third-Party File Host Integrations (Pixeldrain & upload.am)

### Pixeldrain (`/px`, `/pxlist`)
* **Instant Public & Direct Links:** Reply to any Telegram file with `/px` (up to `10 GB`) to get both a shareable viewer link (`https://pixeldrain.com/u/<id>`) and a direct download URL (`/api/file/<id>?download`).
* **Multi-Key Rotation (`keyring.py`):** Rotates across multiple `PIXELDRAIN_API_KEYS` automatically when an account hits `user_out_of_space` or `too_many_files` (with configurable cooldown), permanently retires revoked/banned keys, and optionally falls back to keyless `x0.at` (`≤1 GiB`).
* **Paged File Manager (`/pxlist`):** Lists files across all configured keys with search filter (`/pxlist <query>`), account badges, per-file deletion, copy-all-links, and a **🧪 Test / Keep-Alive All Keys** button (plus automatic 3-day keep-alive pings) so free API keys do not expire from inactivity.

### upload.am (`/ua`, `/ualist`)
* **Zero-Disk Remote Fetch:** `/ua <direct_url>` instructs upload.am's servers to fetch the file directly into your cloud account without consuming bot disk space.
* **Telegram File Drive Bridge:** Replying to a Telegram file with `/ua` stages it privately on Google Drive, temporarily enables public link access for upload.am to pull it, renames the file on upload.am to match the original filename, and immediately deletes the temporary Drive copy.
* **Multi-Token Rotation & Browser (`/ualist`):** Rotates across multiple `UA_TOKENS` on quota/rate-limit errors and provides a paginated file browser with search and delete buttons.

---

## 7. Google Drive & Rclone Multi-Cloud Suite

* **Interactive Google Drive Browser (`/drive`, `/drivesearch`):**
  * Browse folders with breadcrumbs, page jump (`⏭`), item/folder counts, and total folder size.
  * Open any file or folder card to **📥 Send to Telegram**, **🔗 Get link**, **🌐 Make public / 🔒 Make private**, **✏️ Rename**, **🗑 Delete**, or create **📁 New folder**.
  * **Server-Side Drive Copy:** Mirroring a Google Drive file link to Google Drive (`/m <drive_url>`) performs an instant server-side `files().copy()` without downloading bytes to the bot.
* **Multi-Account OAuth Management (`/drivelogin`, `/tokenup`, `/drivelist`):** Add multiple Google accounts directly from Telegram via OAuth authorization code copy/paste or refresh token paste, persisted to `AzBotData/overrides.json`.
* **Rclone Multi-Cloud (`/rclone`):** Upload any standard `rclone.conf` (supporting Mega, OneDrive, Dropbox, S3, Backblaze B2, WebDAV, pCloud, Box, etc.) and select any remote as a chat's cloud destination in `/settings`.

---

## 8. Archive Creation, Splitting & Extraction

* **Single-Step & Multi-Item Zipping (`/zipl`, `/zipm`, `/zipmulti`, `/zipmultim`):**
  * `/zipl` and `/zipm` zip replied files, media groups, or URLs into one `.zip`.
  * `/zipmulti` and `/zipmultim` open an interactive collection session where users forward multiple files, photos, videos, or links one by one, pick an optional split size (`50M`–`2000M`), and tap **🗜 Zip → Telegram** or **☁️ Zip → Drive**.
* **Smart File Splitting:**
  * Videos exceeding the split limit are stream-copied via `ffmpeg` into playable, equal-duration video segments.
  * Non-video files and archives are streamed into `.part001`, `.part002` slices in 8 MB chunks (constant RAM) with split-time MD5 checksums embedded in captions.
* **Archive Extraction & Multi-Part Reassembly (`/unzip`, `/unzipl`, `/unzipm`, `/unzipmulti`):**
  * Extracts `.zip`, `.rar` (including RAR5), `.7z`, `.tar`, `.tar.gz`, `.tgz`, `.bz2`, and `.xz` via Python `zipfile` (with ZipSlip & symlink traversal protection) and `p7zip-full`.
  * **Multi-Volume Support:** Handles `.001`/`.002`, `.part1.rar`, `.z01`+`.zip`, `.r00`+`.rar`, Drive folders of parts, and bot-split `.part001` sets (verifying MD5 checksums on download, reassembling, validating zip EOCD headers, and running `zip -FF` auto-repair if truncated).
  * `/unzipmulti` provides an interactive collector for multi-part archives sent across separate messages or mixed with URLs.

---

## 9. Upload Acceleration, Cookies & Administration

* **Striped Multi-Session MTProto Uploader (`fast_upload.py`):** Uploads files `>10 MB` across multiple parallel MTProto media sessions (`UPLOAD_SESSIONS` × `UPLOAD_WINDOW`) with global `FloodWait` coordination and automatic RAM-pressure fallback to stock Pyrogram.
* **Smart Photo/Video Media Groups:** Batches up to 10 photos and short videos (`≤20 MB`) into a single `send_media_group` album to avoid per-file `FloodWait` delays; automatically converts static `.webp` to `.jpg` and animated `.webp` to `.gif` so images never render as stickers.
* **Domain-Aware Cookie Manager (`/cookie`):** Stores Netscape or JSON-exported cookies under `data/cookies/<name>.txt` (mirrored to Drive), automatically matches domain-specific cookie files to incoming URLs (`simpcity.txt`, `youtube.txt`, `instagram.txt`), and lets chats switch active profiles or toggle cookies `/cookie off`.
* **Per-Chat Settings (`/settings`) & Auto-Rename Rules (`/setname`):**
  * `/settings`: Toggle **Auto-clean**, **Send as document**, **Albums**, **Drive/rclone target**, **Split size (`10–2000 MB`)**, and **Seedr/Torrent mode**.
  * `/setname`: Configure persistent `prefix`, `suffix`, and `strip` word lists applied automatically to downloaded filenames.
* **Drive-Backed Disaster Recovery (`datastore.py`):** Automatically mirrors `settings.json`, `users.json`, `overrides.json`, `seedr_tokens.json`, `rclone.conf`, `gallery-dl.conf`, `cookies/*.txt`, and `indexes/*.txt` to `AzBotData/` on Google Drive and restores them on fresh container deploys.
* **Admin & Diagnostics (`/stats`, `/clean`, `/cancel`, `/cancelall`, `/sh`, `/allow`, `/ban`):**
  * `/stats`: Displays free/total disk, container cgroup-aware RAM usage, active TgCrypto acceleration status, active/queued job counts, `yt-dlp`/`gallery-dl`/`curl_cffi` versions, and Git/mtime build stamp.
  * `/sh`: Opens a live persistent PTY `bash` terminal inside Telegram with inline arrow keys (`▲`/`▼`), `Tab`, `Backspace`, `Enter`, `Ctrl+C`, `Ctrl+D`, and one-shot `/sh <cmd>` mode.
