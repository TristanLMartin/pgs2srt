# pgs2srt

Gives every video in a media library an exactly-timed external English
subtitle made from the video's **own** embedded subtitle track, so
[Jellyfin](https://jellyfin.org/) can show text subtitles instead of burning in
image subtitles.

## Why

Blu-ray remuxes of discs you own usually carry subtitles as **PGS** (bitmap images). Many Jellyfin
clients cannot render PGS, so the server has to burn them into the video,
which forces a full video transcode and can max out the CPU. Text subtitles
(SRT/ASS) do not have that problem.

Subtitle downloaders such as [Bazarr](https://www.bazarr.media/) can fetch an
SRT, but provider subtitles are often timed for a different release and drift.
The embedded track already has the right timing, so this tool converts it:

- embedded English **PGS** track → OCR to `<video>.en.srt`
  (with [pgsrip](https://github.com/ratoaq2/pgsrip) and
  [Tesseract](https://github.com/tesseract-ocr/tesseract))
- embedded full English **text** track → lossless copy to `<video>.en.srt` or
  `<video>.en.ass` (with [FFmpeg](https://ffmpeg.org/))

Jellyfin prefers external subtitles, so the sidecar is picked up automatically.
Bazarr (with `use_embedded_subs` on and `ignore_pgs_subs` off) then only has to
fill videos that have no English subtitles at all.

## How it works

`pgs2srt.py` is a single script meant to run on a schedule (for example hourly
for new files, plus a weekly `--all` pass for the backlog).

- **Track choice.** A "full" track is not flagged forced and is not titled
  signs/songs/commentary/karaoke. For text tracks it prefers the default-flagged
  one, then a non-SDH one. For PGS it OCRs the first full English track unless
  it is tiny compared to the largest one (a signs-only track mislabeled as full),
  and falls back to the next candidate if OCR yields too few cues.
- **Existing sidecars are respected.** An external English subtitle that already
  came with the file (or that you made) is left alone. Only sidecars that Bazarr
  downloaded are replaced, and only if you give it read-only access to Bazarr's
  database. Replaced files are moved to a backup directory, never deleted.
- **Backlog runs are conservative.** With `--all`, videos that have a text track
  but no sidecar at all are left as they are, so their current Jellyfin
  behaviour does not change; newly added files get a sidecar.
- **Unattended safety.** An exclusive lock stops overlapping runs; it refuses
  to run if a library root is missing or empty (for example an unmounted
  network share); per-file state (path + mtime) means each file is handled once;
  files that error are retried up to three times; all writes are atomic.
- **Jellyfin refresh.** Optionally asks Jellyfin to rescan when something new was
  written.
- Only `.mkv` files are scanned, and only English is handled.

## Quick start (Docker Compose)

Requires Docker with Compose v2.24+ (`compose.yaml` uses `env_file` with
`required: false`, so `.env` is optional).

The image contains Python, FFmpeg, Tesseract (English) and pgsrip. It runs as a
one-shot job, not a daemon. The container's root filesystem is read-only: it
writes only to the library (`/media`, sidecars next to the videos), `state/`,
`backups/` and an in-memory `/tmp` (1 GB cap) used as scratch space while a
track is extracted and OCRed.

1. `cp .env.example .env`
2. Set `MEDIA_DIR` to your library on the host (mounted at `/media` and must be
   writable), `PGS2SRT_ROOTS` to the library folders inside it (default
   `/media/tv:/media/movies`), and `PUID`/`PGID` to the owner of the media files.
3. `mkdir -p state backups && docker compose build`
4. Preview without changing anything:
   `docker compose run --rm pgs2srt --dry-run --all`
5. Run it once: `docker compose run --rm pgs2srt`
6. Schedule it, for example with cron on the host:

   ```cron
   0 * * * *    cd /path/to/pgs2srt && docker compose run --rm pgs2srt
   40 3 * * 6   cd /path/to/pgs2srt && docker compose run --rm pgs2srt --all
   ```

`docker compose run --rm pgs2srt --status` prints the last run's summary and any
files that keep failing.

### Without Docker

Install `ffmpeg`, `tesseract-ocr` with English data, and `pip install -r
requirements.txt`, then run `./pgs2srt.py` with the environment variables below
(state defaults to `~/.local/state/pgs2srt`, backups to `~/.local/share/pgs2srt/backups`).

## Configuration

All settings are environment variables (read from `.env` by Compose).

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `PGS2SRT_ROOTS` | yes | `/media/tv:/media/movies` | Colon-separated library roots to scan (as seen by the script) |
| `MEDIA_DIR` | Compose only | `/srv/media` (in `.env.example`) | Host directory mounted at `/media` |
| `PUID` / `PGID` | Compose only | `1000` / `1000` | User and group the job runs as |
| `PGS2SRT_CPUS` | Compose only | `4` | CPU limit for the container |
| `PGS2SRT_STATE_DIR` | no | `~/.local/state/pgs2srt` (`/state` in Docker) | Per-file state, status and lock file |
| `PGS2SRT_BACKUP_DIR` | no | `~/.local/share/pgs2srt/backups` (`/backups` in Docker) | Where replaced subtitles are moved, keeping their library path |
| `PGS2SRT_DAYS` | no | `3` | A scheduled run (no `--all`, no paths) only looks at files modified within this many days |
| `PGS2SRT_MIN_CUES` | no | `40` | Fewer cues than this means the track is not a full subtitle track |
| `PGS2SRT_OCR_THREADS` | no | unset | Caps Tesseract's threads per OCR job |
| `PGS2SRT_LOG` | no | unset | Also append log lines to this file (rotated at 5 MB); stdout is always used |
| `BAZARR_DB` | no | unset | Path to Bazarr's `bazarr.db`, opened read-only, to know which sidecars Bazarr downloaded |
| `BAZARR_PATH_MAP` | with `BAZARR_DB` | unset | `<prefix in Bazarr>=<prefix here>`, e.g. `/data/=/media/`, when Bazarr sees the library under another path |
| `JELLYFIN_URL` | no | unset | e.g. `http://jellyfin:8096` or `https://jellyfin.example.com`; enables a library refresh after changes |
| `JELLYFIN_API_KEY` | with `JELLYFIN_URL` | unset | Jellyfin API key (Dashboard → API Keys) |

Command line: `pgs2srt.py [--all] [--days N] [--dry-run] [--status] [PATH ...]`.
Passing paths (files or directories) processes them regardless of age.

## Tests

The tests build tiny synthetic videos with FFmpeg, including a generated PGS
track that is OCRed end to end (`tests/pgs_fixture.py`), so no real media is
needed. Run them in the image, which has all the tools:

```sh
docker build -t pgs2srt:local .
docker run --rm --network none -v "$PWD/tests:/tests:ro" --entrypoint python \
  pgs2srt:local -m unittest discover -s /tests
```

## Notes

- OCR is not perfect. A couple of common Tesseract artifacts are cleaned up,
  but expect the occasional misread letter, especially with italic or stylized
  subtitles.
- The video files themselves are never modified; only sidecar files next to
  them are written or moved.

## License

MIT (see [LICENSE](LICENSE)). pgsrip, Tesseract, FFmpeg, Jellyfin and Bazarr
are separate projects under their own licenses.
