# AzLeechBot — Setup & Integration Guide

This guide covers base deployment as well as step-by-step configuration for every optional integration (Google Drive, Rclone, Instagram DM Webhooks, Cookies, Seedr.cc, Pixeldrain, and upload.am).

---

## 1. Prerequisites & Base Deployment

### Required System Dependencies
* **Python 3.10+** (Docker image uses `python:3.12-slim`)
* **CLI Binaries:** `ffmpeg`, `ffprobe`, `aria2c`, `7z` (`p7zip-full`), `zip`, `wget`, `curl`, and `deno` (required by modern `yt-dlp` to solve YouTube JS signature challenges).
  * *Note:* `startup.sh` automatically detects missing static binaries (`ffmpeg`, `aria2c`, `7z`, `wget`, and optionally `rclone` when `INSTALL_RCLONE=1`) on Linux `amd64`/`arm64` hosts and installs them into `~/bin`.

### Step 1: Create Your Environment File
Copy `.env.example` to `.env` and fill in the mandatory Telegram credentials:

```env
# Obtain from https://my.telegram.org/apps (personal API_ID avoids Telegram throttling)
API_ID=12345678
API_HASH=0123456789abcdef0123456789abcdef

# Obtain from @BotFather
BOT_TOKEN=123456789:ABCdefGHIjklMNOpqrsTUVwxyz

# Your numeric Telegram User ID (send /id to the bot to check; leave blank for public access)
ADMIN_ID=206136283
```

### Step 2: Run the Bot
* **Docker (Recommended):**
  ```bash
  docker build -t azleechbot .
  docker run -d --name azleechbot --restart unless-stopped --env-file .env -v $(pwd)/data:/app/data azleechbot
  ```
* **Direct / PaaS (Wispbyte, Pterodactyl, VPS):**
  ```bash
  sh startup.sh
  ```
  *(Or `npm start` via `index.js`, which spawns `startup.sh` with automatic restart-on-exit.)*

---

## 2. Google Drive & Datastore Persistence Setup

Configuring Google Drive enables `/m`, `/zm`, `/igm`, `/drive`, `/ua` file bridging, and **automatic cloud backup (`AzBotData/`)** of your bot's settings, users, cookies, Seedr tokens, and archive indexes across container redeploys.

### Step 1: Create Google OAuth Desktop Credentials
1. Go to the [Google Cloud Console](https://console.cloud.google.com/) and create a project.
2. Navigate to **APIs & Services → Library**, search for **Google Drive API**, and click **Enable**.
3. Go to **APIs & Services → OAuth consent screen**:
   * Select **External**, fill in the app name and email, and save.
   * Under **Test users**, add your own Google account email (or publish the app to **In production** so refresh tokens do not expire after 7 days).
4. Go to **APIs & Services → Credentials → + Create Credentials → OAuth client ID**:
   * Choose **Desktop app**, name it, and copy the **Client ID** and **Client Secret**.

### Step 2: Generate a Refresh Token
* **Option A — From Telegram (Recommended):**
  1. Add `GCP_CLIENT_ID` and `GCP_CLIENT_SECRET` to `.env` and start the bot.
  2. Send `/drivelogin main` to the bot.
  3. Open the Google authorization link, sign in, and approve Drive access.
  4. Your browser will redirect to `http://localhost:1/?code=...` (an unreachable page—this is expected). Copy the **entire URL** from the browser address bar and send it back to the bot.
* **Option B — From Your PC:**
  ```bash
  python3 gen_token.py main <CLIENT_ID> <CLIENT_SECRET>
  ```
  Paste the resulting `GCP_REFRESH_TOKEN` into `.env` (or import it via `/tokenup main`).

### Step 3: Optional Folder Pinning & Multi-Account Setup
```env
# Optional: restrict uploads and AzBotData inside a specific Drive folder ID
DRIVE_FOLDER_ID=1A2b3C4d5E6f7G8h9I0j
DATA_DRIVE_FOLDER=AzBotData

# Primary account
GCP_CLIENT_ID=...
GCP_CLIENT_SECRET=...
GCP_REFRESH_TOKEN=...

# Additional accounts (switchable per chat in /settings -> Drive)
GDrive_work_CLIENT_ID=...
GDrive_work_CLIENT_SECRET=...
GDrive_work_REFRESH_TOKEN=...
```
> **Privacy Tip:** Keep your Google Drive folder set to **Restricted** (private). The bot uses your OAuth token directly and does not require public folder sharing.

---

## 3. Rclone Multi-Cloud Setup (Mega, OneDrive, Dropbox, S3, WebDAV)

1. Generate an `rclone.conf` on your PC using `rclone config`.
2. Send or forward `rclone.conf` to the bot and reply to it with `/rclone` (admin only).
3. Open `/settings` → **☁️ Drive** and select `🌐 rclone: <remote_name>`. All `/m`, `/zm`, and `/igm` commands in that chat will now upload to that remote via `rclone copyto`.
4. *(If using `startup.sh`)* Set `INSTALL_RCLONE=1` in `.env` so `startup.sh` downloads the static `rclone` binary if it isn't already installed on the host.

---

## 4. Instagram DM Auto-Forwarding Setup (`/directdownload`)

Instagram DMs can only be received through Meta's official **Instagram Messaging API**, which requires an **Instagram Professional account** (Business or Creator) and a **public HTTPS webhook endpoint**.

### Step 1: Prepare Your Instagram & Meta App
1. Switch your bot's Instagram account to a **Professional** account (**Settings → Account type and tools → Switch to professional account**).
2. Go to the [Meta for Developers Dashboard](https://developers.facebook.com/apps/) and create a new app (**Business** or **Other → Business**).
3. Add the **Instagram** product to your app.
4. Under **Instagram → API setup with Instagram login**:
   * Add your Instagram Professional account as a tester (and accept the tester invite in Instagram **Settings → Website permissions → Apps and websites → Tester invites**).
   * Generate an **Instagram User Access Token** (starts with `IGAA...` or `IGQ...`).
   * Copy your **Instagram App Secret** (under **App settings → Basic** or the Instagram API setup panel).
   * Note your numeric **Instagram Account ID** (starts with `178414...`, *not* your `@username`).

### Step 2: Configure `.env`
```env
IG_API_HOST=https://graph.instagram.com
IG_API_VERSION=v23.0
IG_APP_SECRET=your_meta_app_secret
IG_PAGE_TOKEN=your_generated_instagram_token
IG_ACCOUNT_ID=17841400000000000
IG_VERIFY_TOKEN=pick_any_random_secret_string
IG_WEBHOOK_PORT=8080
IG_WEBHOOK_PATH=/ig/webhook

# Optional: residential proxy for Instagram scraping (avoids datacenter 403s)
IG_PROXY=http://user:pass@host:port
```
*(If using Facebook Login with a linked Facebook Page instead, set `IG_API_HOST=https://graph.facebook.com` and supply the Page Access Token.)*

### Step 3: Expose the Webhook Over HTTPS
Meta requires a valid TLS certificate (self-signed certificates are rejected). Point a reverse proxy or tunnel at `http://127.0.0.1:8080`:
* **Cloudflare Tunnel (no open ports required):**
  ```bash
  cloudflared tunnel --url http://localhost:8080
  ```
* **Caddy:**
  ```caddyfile
  bot.yourdomain.com {
      reverse_proxy localhost:8080
  }
  ```

### Step 4: Verify Webhook & Pair Your Chat
1. In the Meta App Dashboard under **Instagram → Configure webhooks**, enter:
   * **Callback URL:** `https://bot.yourdomain.com/ig/webhook`
   * **Verify Token:** The exact `IG_VERIFY_TOKEN` from your `.env`
   * Click **Verify and save**, then subscribe to the **`messages`** webhook field.
2. In Telegram, send `/directdownload` → tap **🔗 Connect Instagram** → DM the 6-character code to your bot's Instagram account.
3. Send any post, reel, carousel, story, or highlight link to that Instagram DM thread—the downloaded media will appear in your Telegram chat.
4. Use `/igtoken <new_token>` (in private chat) or `/igtoken refresh` anytime to rotate or renew the token.

---

## 5. Cookies & `gallery-dl.conf` Setup (YouTube, Instagram, SimpCity)

### Exporting Clean Cookies
* **YouTube (Preventing Cookie Rotation):**
  1. Open a fresh **Incognito / Private** browser window.
  2. Sign into YouTube.
  3. Export cookies in **Netscape format** (using an extension like *Get cookies.txt LOCALLY*).
  4. **Close the incognito window immediately** without browsing further so Google does not invalidate the session cookie.
* **SimpCity / Forums:**
  1. Log out, then log back in with **"Stay logged in"** checked (required to generate the persistent `ogaddgmetaprof_user` cookie).
  2. Export cookies in Netscape format.

### Importing into AzLeechBot
* Send the `cookies.txt` file to the bot and reply to it with:
  * `/cookie` or `/cookie global` — sets the default profile.
  * `/cookie youtube` or `/cookie simpcity` — saves a named profile. The bot automatically matches domain-specific cookie files to matching URLs.
* Use `/cookie` (with no attachment) to switch active profiles, or `/cookie off` to disable cookies for the current chat.
* *(Optional)* Reply to a `gallery-dl.conf` JSON file with `/gdlconf` (admin only) to configure custom `gallery-dl` extractors and hoster whitelists.

---

## 6. Seedr.cc Cloud Torrent Setup

1. Create an account at [seedr.cc](https://www.seedr.cc/).
2. Connect it to AzLeechBot using any of these admin commands:
   * **Device Code Flow:** Send `/seedrlogin [name]`, open `https://www.seedr.cc/devices`, and enter the displayed code (the bot polls in the background for up to 10 minutes and saves automatically).
   * **Direct Login:** Send `/seedrlogin <email> <password> [name]` (your message is deleted immediately).
   * **Environment Variable:** Set `SEEDR_TOKENS=<base64_token_1>,<base64_token_2>` in `.env`.
3. Open `/settings` → **🌱 Seedr & Torrent** to choose between `AUTO`, `SEEDR`, or `ARIA2`, or run `/seedr` to browse and manage your Seedr cloud files.

---

## 7. Pixeldrain & upload.am Setup

### Pixeldrain (`/px`, `/pxlist`)
1. Copy your API key(s) from [pixeldrain.com/user/api_keys](https://pixeldrain.com/user/api_keys).
2. Add one or more keys to `.env`:
   ```env
   PIXELDRAIN_API_KEYS=key_one,key_two,key_three
   PIXELDRAIN_COOLDOWN_H=6
   PIXELDRAIN_FALLBACK=1
   # Auto-ping idle keys every N days so free keys don't deactivate (0 = off)
   PIXELDRAIN_KEEPALIVE_DAYS=3
   ```
3. Run `/pxlist` anytime and tap **🧪 Test / Keep-Alive All Keys** to verify every account and refresh activity timestamps.

### upload.am (`/ua`, `/ualist`)
1. Copy your API token(s) from **upload.am → Account → API**.
2. Add them to `.env`:
   ```env
   UA_TOKENS=ua_live_token1,ua_live_token2
   UA_FOLDER_UUID=
   UA_POLL_MIN=20
   UA_COOLDOWN_H=6
   ```

---

## 8. Performance & Low-RAM Tuning (`.env`)

For small containers (`≤512 MB` RAM), use conservative worker counts; raise them on VPS hosts with more headroom:

```env
# Parallel MTProto sessions and in-flight 512KB parts for >10MB Telegram uploads
UPLOAD_SESSIONS=2
UPLOAD_WINDOW=4

# Concurrent job workers and per-job upload workers
QUEUE_WORKERS=2
UPLOAD_WORKERS=1
DRIVE_UPLOAD_CONCURRENCY=1
HANDLER_WORKERS=6

# TgCrypto C-extension guard (auto-tests on boot; set DISABLE_TGCRYPTO=1 to force pure-Python)
DISABLE_TGCRYPTO=
TGCRYPTO_SELFTTEST=1
```
