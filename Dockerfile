FROM python:3.12-slim

# ffmpeg: MP3 conversion + tagging. deno: JS runtime recent yt-dlp versions need for YouTube.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./
RUN chmod -R a+rX /app

ENV MUSIC_DIR=/music \
    CONFIG_DIR=/config \
    TEMP_DIR=/tmp/yt-mp3-work \
    HOME=/tmp \
    PYTHONUNBUFFERED=1

EXPOSE 8080
# One worker on purpose: the download queue lives in this process.
CMD ["gunicorn", "-b", "0.0.0.0:8080", "--workers", "1", "--threads", "8", "--timeout", "120", "app:app"]
