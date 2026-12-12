# AzBot (`beta`) — Audit fixes applied

Source: `AzBot-beta.zip`. All items from the audit report were verified
against the actual files before patching. One report claim did **not**
survive verification and was corrected (see 1.1).

## 1. Instagram Cloudflare / 403

### 1.1 TLS impersonation + stale UA
- `requirements.txt`: `yt-dlp[default,curl-cffi]` + `curl-cffi` added.
- `Dockerfile`: build now verifies `curl_cffi` imports.
- `startup.sh`: pip fallback strip now also removes curl-cffi (and the
  yt-dlp extra) so exotic-arch hosts without a wheel fall back gracefully
  instead of dying; core deps stay mandatory.
- `bot_pkg/handlers_instagram.py` (`GDL_TUNING_ARGS`): removed hardcoded
  Chrome/125 `User-Agent`/`Accept` headers; added
  `-o extractor.instagram.browser=chrome`, slower IG pacing
  (`sleep-request=2.5`), and optional `IG_PROXY` →
  `-o extractor.instagram.proxy=...`.
  **Correction to the audit:** gallery-dl 1.32.x has *no* curl-cffi
  impersonation option upstream (checked its source; issue mikf/gallery-dl#8
  is still open). `extractor.instagram.browser-impersonation` does not
  exist — the real knob is `extractor.instagram.browser=chrome`
  (maintained Chrome headers + TLS cipher order). Full JA3 impersonation
  for IG is therefore done on the yt-dlp fallback path instead.
- `bot_pkg/engine.py`: removed hardcoded Chrome/125 UA from
  `_ydl_base_opts`. Added opt-in `impersonate=` param (threaded through
  `download()`): only when a caller asks *and* curl_cffi is importable is
  `opts["impersonate"]` set (yt-dlp warns forcing it globally hurts
  speed/stability), plus `IG_PROXY` → `opts["proxy"]` on that same path.

### 1.2 Real 403 reasons surfaced
- `handlers_instagram.py`: no longer blames every failure on cookies.
  Cloudflare/challenge/403 → IP/TLS guidance; login/401/checkpoint →
  cookie guidance; 429 → rate-limit.
- `ig_dm.py`: same 403/cloudflare/checkpoint branches added.
- `handlers_subproc.py` (`_parse_aria2_error`): now also surfaces
  gallery-dl `HttpError:`/`ChallengeError:` lines, with
  cloudflare/challenge markers taking priority.

### 1.3 Cookie upload validation (`handlers_core.py:cmd_cookie`)
New `_validate_cookie_file()`: normalizes CRLF→LF in place, verifies
7-field Netscape rows, checks for an Instagram `sessionid` cookie and its
expiry; warns in the confirmation reply when missing/expired/garbage.
File is still saved + mirrored (best-effort), just no longer silently.

### 1.4 Single IG post/reel fallback + folder arg
- `handlers_core.py:run_leech_job`: IG handoff now passes `folder=folder`
  (previously dropped, so `#folder` Drive routing was lost).
- `handlers_subproc.py:run_subprocess_job`: for a single IG post/reel,
  if gallery-dl produced nothing and the log shows 403/Cloudflare, the
  job retries once via `engine.download(..., impersonate="chrome")`
  before finalizing (live dispatcher picks the file up; zip path uses
  the files on disk). Photo-only posts still fail there — logged, falls
  through to the original gallery-dl error.

### 1.5 IG DM shared-media attachments (`ig_dm.py:run_dm_job`)
Attachments arriving as signed CDN URLs (`cdninstagram.com`,
`fbsbx.com`, `fbcdn.net`) now go through `engine.download_direct`
instead of gallery-dl (which cannot use a raw CDN link).

## 2. Functional bugs

- **2.1 `/igtoken` always rejected DMs** — `handlers_directdownload.py`
  compared `chat.type` (a `ChatType` enum) to the string `"private"`.
  Now `enums.ChatType.PRIVATE`.
- **2.2 Drive single-file zip crash** — `handlers_core.py:run_gdrive_job`
  zip branch used unassigned `size` (NameError) and `info`/`done_kb`
  (UnboundLocalError on Telegram dest). All three initialized.
- **2.3 `/setname` did nothing** — `state.apply_name_template()` was
  never called. Now applied in `LiveDispatcher._upload_one`
  (dispatcher.py, with seen-marking) and in `run_leech_job`
  (handlers_core.py, before explicit `| rename`). Dead `return True`
  removed from `state.py`.
- **2.4 `auto_leech` URL captured `|rename`/`-f`** — parsing reordered:
  `split_ytdlp_format` + `parse_payload` first, URL taken from cleaned
  links (same order as `cmd_mirror_leech`); magnet branch also carries
  rename/folder now.
- **2.5 Token expiry never tracked** — `/igtoken` now calls
  `refresh(force=True)` after saving, exchanging the pasted token for a
  60-day token with known `expires_at`. Additionally the watchdog in
  `ig_token.py` now also renews `unknown`-expiry tokens (env-only
  tokens), not just expiring/expired.
- **2.6 `handlers_fallback.py`** — duplicate `"gallery"`/`"clone"`
  removed from `KNOWN_COMMANDS`; `"igtoken"` added to `ADMIN_COMMANDS`.

## 3. Observability

- **3.1 `/stats`** now shows yt-dlp/gallery-dl versions, curl_cffi
  presence, and the active cookie profile.

## Verification (Windows dev host; bot targets Linux)

- `py_compile` clean tree-wide.
- `selftest_igdm.py` OK, `selftest_uploads.py` OK.
- `selftest_igtoken.py`: all functional asserts pass; fails only at the
  `0o600` file-mode assert because NTFS ignores POSIX chmod bits
  (pre-existing, passes on Linux). The unreachable `life_text` cases
  were verified separately.
- Targeted checks passed: cookie validator (good/CRLF/expired/
  missing/garbage/#HttpOnly_), `_parse_aria2_error` (cloudflare priority,
  HttpError, aria2 status), engine opts (no UA; impersonate gated on
  curl_cffi; IG_PROXY wired), `apply_name_template` rename,
  `/stats` stack line, ChatType enum semantics.
- gallery-dl accepted `-o extractor.instagram.browser=chrome` and
  `-o extractor.instagram.proxy=...` (proceeded to network; dead test
  proxy refused as expected), and its error line format matches the new
  parser (`[instagram][error] HttpError: ...`).
- `startup.sh` syntax could not be `sh -n`-checked on this host (no
  POSIX shell); the embedded Python fallback-strip logic was unit-tested.

## Deploy

Copy the fixed tree (or unzip `AzBot-beta-fixed.zip`) over the bot
source, reinstall deps (`pip install -r requirements.txt` — curl-cffi is
new), restart. Check `/stats` shows `curl_cffi ✅`. Optional: set
`IG_PROXY` in `.env` if IG still 403s from a datacenter IP.
