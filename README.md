# yt-mp3-web

A small self-hosted web app that turns YouTube playlists into a tidy MP3 library. Paste a playlist URL, and the tracks are downloaded, converted and saved to a shared folder with `Artist - Title (Year).mp3` filenames, ready for [Jellyfin](https://jellyfin.org/) or any other music server.

Built for NAS boxes: it runs in Docker, stores everything on a mounted volume, and lets you tune download and conversion parallelism separately.

> **Use responsibly.** Downloading from YouTube may conflict with YouTube's Terms of Service and with copyright law in your country. Only download content you have the right to: your own uploads, Creative Commons or public-domain material, or anything the owner permits.

## Features

- Web UI: paste a URL, pick the quality, watch live progress, cancel jobs, read logs
- Playlists and single videos (`youtube.com`, `music.youtube.com`, `youtu.be`)
- MP3 output at 128 / 192 / 256 / 320 kbps
- Jellyfin-friendly naming and tags: `/music/Artist/Artist - Title (Year).mp3`, with the same artist, title and year written as ID3 tags
- Cleans up typical YouTube noise: `Artist - Topic`, `ArtistVEVO`, `(Official Video)`, `[Lyrics]`, and `Artist - Song` titles
- Two-stage pipeline with separate limits: few simultaneous YouTube downloads (to avoid rate limits), many parallel ffmpeg conversions (to use your CPU)
- Download archive: re-submitting a playlist only fetches new tracks
- Files are written under a temporary name and renamed when finished, so a media server never scans half-written files
- Optional HTTP basic authentication
- No database; one small container

## How it works

```diagram
playlist URL
    │
    ▼
 list tracks (yt-dlp)
    │
    ▼
 download pool ── DOWNLOAD_SLOTS at a time (the only part that talks to YouTube)
    │
    ▼
 conversion pool ── TRANSCODE_SLOTS ffmpeg processes in parallel
    │
    ▼
 /music/Artist/Artist - Title (Year).mp3
```

A bounded buffer keeps downloads from running far ahead of the converters, so temporary files never pile up.

## Quick start

Requirements: Docker with Compose.

```bash
git clone https://github.com/<your-user>/yt-mp3-web.git
cd yt-mp3-web

# 1. Find the uid/gid of the NAS user that owns your music folder
id <your-nas-user>          # e.g. uid=1026 gid=100

# 2. Create a .env file next to docker-compose.yml
cat > .env <<'EOF'
PUID=1026
PGID=100
TZ=UTC
# Optional login (set both to enable)
BASIC_AUTH_USER=
BASIC_AUTH_PASS=
EOF

# 3. Create the config folder as that same user
mkdir -p config

# 4. Edit docker-compose.yml: point the /music volume at your real music folder

# 5. Build and start
docker compose up -d --build
```

Open `http://<nas-ip>:8080`.

## Configuration

### Environment variables

Set these in the `environment:` section of `docker-compose.yml`, or put the `${...}` ones in a `.env` file.

| Variable                              | Default            | Description                                                                                                                         |
| ------------------------------------- | ------------------ | ----------------------------------------------------------------------------------------------------------------------------------- |
| `PUID` / `PGID`                       | `1000` / `1000`    | User and group the container runs as. Must be able to write to the music folder. Used through the `user:` line in the compose file. |
| `TZ`                                  | `UTC`              | Timezone for log timestamps.                                                                                                        |
| `UMASK`                               | `002`              | Permissions of new files. `002` gives `664`/`775` (group-writable), `022` gives `644`/`755`.                                        |
| `BASIC_AUTH_USER` / `BASIC_AUTH_PASS` | empty              | Set **both** to require a login. If either is empty, auth is off.                                                                   |
| `DOWNLOAD_SLOTS`                      | `2`                | Simultaneous YouTube downloads (1 to 4). Keep low to avoid rate limiting.                                                           |
| `TRANSCODE_SLOTS`                     | CPU threads − 2    | Simultaneous ffmpeg conversions (1 to 16). Each conversion uses about one core.                                                     |
| `TRANSCODE_NICE`                      | `10`               | ffmpeg priority (0 to 19). Higher values let other services win CPU time.                                                           |
| `CONCURRENT_JOBS`                     | `1`                | How many playlists are processed at the same time.                                                                                  |
| `MUSIC_DIR`                           | `/music`           | Output folder inside the container. Change only if you change the volume path.                                                      |
| `CONFIG_DIR`                          | `/config`          | Archive, job history and cache inside the container.                                                                                |
| `TEMP_DIR`                            | `/tmp/yt-mp3-work` | Scratch space for downloads awaiting conversion.                                                                                    |

### Volumes and ports

| Setting                     | Purpose                                                                                                                              |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| `/your/music/folder:/music` | Where MP3s are saved. Point this at the folder your media server reads.                                                              |
| `./config:/config`          | Download archive (`archive.txt`), job history and yt-dlp cache. Create it yourself before the first start so it isn't owned by root. |
| `8080:8080`                 | `host_port:container_port`. Change only the left number if 8080 is taken.                                                            |

### Tuning parallelism

Downloads are limited by YouTube, conversions by your CPU. As a starting point:

- `DOWNLOAD_SLOTS=2` (raise to 3 only if you never see throttling)
- `TRANSCODE_SLOTS` = your CPU thread count minus 2, leaving headroom for your media server and the OS
- `TRANSCODE_NICE=10`

MP3 encoding is cheap, so on a modern CPU the downloads are usually the bottleneck and `DOWNLOAD_SLOTS` is the setting that changes overall speed the most. If YouTube starts returning "confirm you're not a bot" errors, lower it.

## Output layout

```tree
/music
└── Adele
    └── Adele - Hello (2015).mp3
```

How the pieces are chosen:

- **Artist:** YouTube's `artist` field, falling back to the channel name. `- Topic` and `VEVO` suffixes are removed. If the video title looks like `Artist - Song`, that is used when no artist field exists.
- **Title:** YouTube's `track` field, falling back to the video title with noise such as `(Official Video)` removed.
- **Year:** the release year when YouTube provides one, otherwise the upload year. The upload year can differ from the real release year for re-uploads. If no year is available, it is omitted from the filename.

No album tag is written, so Jellyfin groups by artist and fills in albums and artwork from its online metadata providers.

## Using it with Jellyfin

1. Add the same folder as a **Music** library in Jellyfin.
2. Enable the online metadata and image providers (such as MusicBrainz) for that library.
3. After a download finishes, run a library scan, or wait for the scheduled one.

## Updating

The image installs the latest yt-dlp at build time. YouTube changes often, and yt-dlp breaks and gets fixed regularly. If downloads suddenly start failing, rebuild to pull the newest version:

```bash
docker compose build --no-cache
docker compose up -d
```

## Troubleshooting

**`PermissionError: [Errno 13] ... '/app/app.py'`**
The container user can't read the app files. The Dockerfile runs `chmod -R a+rX /app` to prevent this; make sure you rebuilt with `docker compose up -d --build`.

**Permission denied writing to `/config` or `/music`**
`PUID`/`PGID` must match a user that can write to both. Create `./config` yourself as that user, and test with:

```bash
docker exec yt-mp3 touch /music/test && docker exec yt-mp3 rm /music/test
```

**"Sign in to confirm you're not a bot" or HTTP 429 errors**
Lower `DOWNLOAD_SLOTS` to 1, wait a while, and rebuild to get the latest yt-dlp.

**A track is skipped even though I deleted the file**
The archive remembers downloaded video IDs. Tick **Re-download tracks already fetched** when submitting, or delete the entry from `config/archive.txt`.

**Changes to `index.html` don't show up**
The page is baked into the image. Rebuild with `docker compose up -d --build`.

## Security notes

- Without `BASIC_AUTH_USER` and `BASIC_AUTH_PASS`, anyone who can reach the port can queue downloads. Enable auth or keep the port on your LAN only.
- Basic auth sends credentials unencrypted over plain HTTP. If you expose the service beyond your home network, put it behind a reverse proxy with HTTPS.
- Only YouTube URLs are accepted; other hosts are rejected.
- The container runs as a non-root user.

## Project structure

```tree
.
├── Dockerfile            # Python + ffmpeg + deno + app
├── docker-compose.yml    # ports, volumes, environment
├── requirements.txt      # flask, gunicorn, yt-dlp
└── app/
    ├── app.py            # Flask API, download/conversion pipeline
    └── index.html        # single-page web UI
```

Notes on the stack:

- **gunicorn** serves Flask, with `--workers 1 --threads 8`. One worker is deliberate: the job queue lives in that process's memory.
- **ffmpeg** converts and tags the audio.
- **deno** is bundled because current yt-dlp versions need a JavaScript runtime to work with YouTube.

## API

The web UI uses a small JSON API, which you can also script against.

| Method | Path                    | Body                                             | Description                              |
| ------ | ----------------------- | ------------------------------------------------ | ---------------------------------------- |
| `GET`  | `/api/jobs`             |                                                  | List jobs with status, counters and log. |
| `POST` | `/api/jobs`             | `{"url": "...", "quality": 192, "force": false}` | Queue a playlist or video.               |
| `POST` | `/api/jobs/<id>/cancel` |                                                  | Cancel a queued or running job.          |
| `POST` | `/api/jobs/clear`       |                                                  | Remove finished jobs from the list.      |
| `GET`  | `/healthz`              |                                                  | Health check (never requires auth).      |

Example:

```bash
curl -X POST http://nas:8080/api/jobs \
  -H 'Content-Type: application/json' \
  -d '{"url": "https://www.youtube.com/playlist?list=...", "quality": 320}'
```

## Local development

```bash
pip install flask yt-dlp
# ffmpeg and deno must be on your PATH
cd app
MUSIC_DIR=./music CONFIG_DIR=./config TEMP_DIR=./tmp flask --app app run --port 8080
```

## Acknowledgements

Built on [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://ffmpeg.org/), [Flask](https://flask.palletsprojects.com/), [gunicorn](https://gunicorn.org/) and [Deno](https://deno.com/).

## License

Add a `LICENSE` file of your choice (MIT is a common default) before publishing.
