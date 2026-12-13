FROM python:3.12-slim

# ffmpeg            — media remux/metadata pass (WZML-X-style) + thumbnails
# aria2             — multi-connection downloads (direct links + torrents)
# p7zip-full        — 7z AND rar extraction: `7z x file.rar` (p7zip's RAR
#                     plugin handles RAR/rar5 + multipart volumes; unrar-free
#                     is a dead-end package that can't open modern archives)
# wget/curl         — /clone mirrors + health checks
# gcc/python3-dev   — only needed if tgcrypto has no wheel for your arch;
#                     kept so the build never fails on fresh platforms
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg aria2 p7zip-full zip wget curl ca-certificates gcc python3-dev \
    && rm -rf /var/lib/apt/lists/*

# deno — JS runtime yt-dlp needs to solve YouTube's JS bot/signature
# challenges on recent builds (valid cookies alone no longer suffice).
# Installed to /usr/local so `deno` lands on PATH at /usr/local/bin/deno.
RUN DENO_INSTALL=/usr/local sh -c "$(curl -fsSL https://deno.land/install.sh)" \
    && deno --version

WORKDIR /app
COPY requirements.txt .
# No `|| echo` swallowing: if a dependency fails to install, the BUILD fails
# loudly instead of crashing at runtime with ModuleNotFoundError.
RUN pip install --no-cache-dir -r requirements.txt \
    && python -c "import pyrogram, tgcrypto, yt_dlp, gallery_dl, curl_cffi; print('deps OK')"

COPY . .

ENV MALLOC_ARENA_MAX=2
ENV PYTHONOPTIMIZE=1

CMD ["python", "bot.py"]
