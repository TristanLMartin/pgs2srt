#!/usr/bin/env python3
"""Give every video an exactly-timed external English subtitle made from its own embedded track.

Jellyfin always prefers external subtitles (and in "Default" subtitle mode auto-enables them), while
Bazarr's provider SRTs are usually timed for a different release. So the sidecar should come from the
file itself:
  * embedded English PGS (Blu-ray image subs) -> OCR to <video>.en.srt (pgsrip + tesseract)
  * embedded full English text track          -> lossless copy to <video>.en.srt / .en.ass
Bazarr (use_embedded_subs=true, ignore_pgs_subs=false) then only fills videos with no English at all.

Meant to run on a schedule (e.g. hourly) against the media library.

  pgs2srt.py                 # files modified in the last 3 days (scheduled run)
  pgs2srt.py --all           # whole library (backlog)
  pgs2srt.py --dry-run PATH  # show what would happen for a file or directory
  pgs2srt.py --status        # print last-run summary and failures

Rules:
  * "full" track = not forced and not titled signs/songs/commentary
  * text: if the video already has an external English sub that Bazarr did NOT download (e.g. an
    external subtitle that already came with the file), leave it. Bazarr-downloaded ones (per its history DB, if BAZARR_DB is set) are
    replaced. With --all, videos that have no external English sub at all are left as they are (keeps
    each file's current auto-subtitle behaviour); new files (scheduled window) get one, as Bazarr would.
  * PGS: take the first full English track (on some anime BDs the 2nd is "dubtitles" for the English
    dub) unless it is tiny compared to the largest (signs-only track mislabeled as full)
  * replaced subtitles are moved to PGS2SRT_BACKUP_DIR/<path>, never deleted

Unattended-safety:
  * flock: overlapping runs exit immediately
  * refuses to run if a library root is missing or empty (e.g. a network mount is down)
  * per-file state (path + mtime) so each file is handled once; a file that errors is retried on
    later runs and given up on after MAX_TRIES; OCR that yields too few cues is not retried
  * status summary in PGS2SRT_STATE_DIR/status.json; optional log file is size-capped

Configuration is by environment variable; see README.md.
"""
import argparse, fcntl, glob, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, time, urllib.request


def _env_path(name, default):
    return os.path.expanduser(os.environ.get(name) or default)


ROOTS = [r for r in os.environ.get("PGS2SRT_ROOTS", "/media/tv:/media/movies").split(os.pathsep) if r]
STATE_DIR = _env_path("PGS2SRT_STATE_DIR", "~/.local/state/pgs2srt")
BACKUP = _env_path("PGS2SRT_BACKUP_DIR", "~/.local/share/pgs2srt/backups")
LOG = os.path.expanduser(os.environ.get("PGS2SRT_LOG", ""))  # optional log file (stdout always)
BAZARR_DB = os.environ.get("BAZARR_DB", "")  # optional path to Bazarr's bazarr.db (opened read-only)
BAZARR_PATH_MAP = os.environ.get("BAZARR_PATH_MAP", "")  # "<bazarr prefix>=<local prefix>", e.g. /data/=/media/
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "").rstrip("/")  # optional: refresh library after changes
JELLYFIN_API_KEY = os.environ.get("JELLYFIN_API_KEY", "")
OCR_THREADS = os.environ.get("PGS2SRT_OCR_THREADS", "")  # optional cap on tesseract's OpenMP threads

STATE = f"{STATE_DIR}/state.json"
STATUS = f"{STATE_DIR}/status.json"
LOCK = f"{STATE_DIR}/lock"
SKIP_TITLE = re.compile(r"forced|sign|song|comment|karaoke", re.I)
TEXT_CODECS = {"subrip", "ass", "ssa", "mov_text", "webvtt", "text"}
MIN_CUES = int(os.environ.get("PGS2SRT_MIN_CUES", "40"))
MAX_TRIES = 3
LOG_MAX_BYTES = 5_000_000
# OCR artifacts seen in practice: "_...", "\ooks"
CLEANUPS = [(re.compile(r'^(")?_+ ?\.\.\.', re.M), r"\1..."), (re.compile(r"\\(?=[a-z])"), "l")]


def read_text(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def load_json(path):
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def log(msg):
    line = f"{time.strftime('%F %T')} {msg}"
    print(line, flush=True)
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=0)
    os.replace(tmp, path)  # atomic: a crash never leaves half-written state


def rotate_log():
    if LOG and os.path.exists(LOG) and os.path.getsize(LOG) > LOG_MAX_BYTES:
        os.replace(LOG, LOG + ".1")


def probe(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
                          "stream=index,codec_name:stream_tags=language,title:stream_disposition=forced,default",
                          "-of", "json", path], capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {out.stderr.strip()[:200]}")
    return json.loads(out.stdout or "{}").get("streams", [])


def is_eng(s):
    return (s.get("tags", {}).get("language") or "").lower() in ("eng", "en")


def is_full(s):
    return not s.get("disposition", {}).get("forced") and not SKIP_TITLE.search(s.get("tags", {}).get("title") or "")


def existing_srts(base):
    """External English subs next to the video (any text format), excluding forced-only ones."""
    found = []
    for lang in ("en", "eng"):
        for ext in ("srt", "ass", "ssa", "vtt"):
            found += glob.glob(f"{glob.escape(base)}.{lang}.{ext}") + glob.glob(f"{glob.escape(base)}.{lang}.*.{ext}")
    return sorted({p for p in found if ".forced." not in p and not p.endswith(".pgs2srt-tmp")})


def bazarr_downloaded():
    """Local paths of every subtitle Bazarr ever downloaded, read from its history tables. Empty set when
    BAZARR_DB is unset or unreadable, which only means no existing sidecar gets replaced this run."""
    if not BAZARR_DB:
        return set()
    src, _, dst = BAZARR_PATH_MAP.partition("=")
    try:
        db = sqlite3.connect(f"file:{BAZARR_DB}?mode=ro", uri=True, timeout=30)
        try:
            paths = [r[0] for t in ("table_history", "table_history_movie")
                     for r in db.execute(f"select distinct subtitles_path from {t} "
                                         "where action in (1,2,3) and subtitles_path is not null")]
        finally:
            db.close()
    except Exception as e:
        log(f"warning: could not read Bazarr history ({e!r}); Bazarr subs will not be replaced this run")
        return set()
    return {dst + p[len(src):] if src and p.startswith(src) else p for p in paths}


def backup_path(old):
    """Where a replaced subtitle goes: its path relative to the library, under BACKUP."""
    base = os.path.commonpath(ROOTS) if ROOTS else "/"
    try:
        rel = os.path.relpath(old, base)
    except ValueError:
        rel = old
    if rel.startswith(".."):
        rel = old.lstrip(os.sep)
    return os.path.join(BACKUP, rel)


def move_aside(paths):
    for old in paths:
        dest = backup_path(old)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(old, dest)


def write_atomic(path, text):
    tmp = path + ".pgs2srt-tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def extract_text(video, track, workdir):
    """Lossless copy of an embedded text track. Returns (text, extension) or (None, None)."""
    is_ass = track["codec_name"] in ("ass", "ssa")
    out = f"{workdir}/x.{'ass' if is_ass else 'srt'}"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", video, "-map", f"0:{track['index']}",
                    "-c:s", "copy" if is_ass else "srt", out], check=True, timeout=1800, capture_output=True)
    text = read_text(out)
    cues = text.count("\nDialogue:") if is_ass else text.count("-->")
    return (text, "ass" if is_ass else "srt") if cues >= MIN_CUES else (None, None)


def pick_text_track(tracks):
    """Prefer the default-flagged full track, then a non-SDH one, then the first."""
    def sdh(s):
        return bool(re.search(r"sdh|\bcc\b|hearing", s.get("tags", {}).get("title") or "", re.I))
    return sorted(tracks, key=lambda s: (not s.get("disposition", {}).get("default"), sdh(s), s["index"]))[0], sdh


def run_pgsrip(sup):
    """OCR one .sup file with pgsrip; it writes the .srt next to it."""
    env = dict(os.environ, OMP_THREAD_LIMIT=OCR_THREADS) if OCR_THREADS else None
    return subprocess.run(["pgsrip", "-l", "en", sup], capture_output=True, text=True, timeout=1800, env=env)


def ocr(video, candidates, workdir):
    """Extract all candidate tracks in one read, OCR the chosen one, return (srt text, stream index)."""
    cmd = ["ffmpeg", "-v", "error", "-y", "-i", video]
    for n, s in enumerate(candidates):
        cmd += ["-map", f"0:{s['index']}", "-c", "copy", f"{workdir}/t{n}.en.sup"]
    subprocess.run(cmd, check=True, timeout=1800, capture_output=True)
    sizes = [os.path.getsize(f"{workdir}/t{n}.en.sup") for n in range(len(candidates))]
    order = [n for n in range(len(candidates)) if sizes[n] >= 0.15 * max(sizes)]
    for n in order:
        r = run_pgsrip(f"{workdir}/t{n}.en.sup")
        srt = f"{workdir}/t{n}.en.srt"
        if r.returncode == 0 and os.path.exists(srt):
            text = read_text(srt)
            if text.count("-->") >= MIN_CUES:
                for rx, rep in CLEANUPS:
                    text = rx.sub(rep, text)
                return text, candidates[n]["index"]
    return None, None


FINAL = ("converted", "extracted", "text-", "no-subs")  # results that are not re-evaluated


def process(video, state, dry, bazarr, backlog):
    base = video[:-4]
    key = str(os.stat(video).st_mtime_ns)
    prev = state.get(video, {})
    if prev.get("mtime") == key:
        if prev.get("result", "").startswith(FINAL):
            return None
        if prev.get("result") in ("error", "ocr-failed") and prev.get("tries", 0) >= MAX_TRIES:
            return None  # gave up on this file; a replaced file (new mtime) resets it

    eng = [s for s in probe(video) if is_eng(s)]
    ext = existing_srts(base)
    text_tracks = [s for s in eng if s.get("codec_name") in TEXT_CODECS and is_full(s)]
    pgs_tracks = [s for s in eng if s.get("codec_name") == "hdmv_pgs_subtitle" and is_full(s)]

    if text_tracks:
        foreign = [p for p in ext if p not in bazarr]
        if foreign:
            result = "text-has-external"      # already came with the file (or made by hand): leave it
        elif not ext and backlog:
            result = "text-left-as-is"        # never had a sidecar; keep its current behaviour
        elif dry:
            log(f"WOULD EXTRACT text (replaces {ext or 'nothing'}) {video}")
            return "dry"
        else:
            track, sdh = pick_text_track(text_tracks)
            with tempfile.TemporaryDirectory(prefix="pgs2srt-") as wd:
                text, fmt = extract_text(video, track, wd)
            if text is None:
                result = "text-too-short"     # embedded track is not real full subs; keep what's there
            else:
                move_aside(ext)
                write_atomic(f"{base}.en{'.sdh' if sdh(track) else ''}.{fmt}", text)
                result = f"extracted:stream{track['index']}:{fmt}"
    elif pgs_tracks and [p for p in ext if p not in bazarr]:
        result = "text-has-external"          # e.g. an external subtitle that already came with the file: keep it
    elif pgs_tracks:
        if dry:
            log(f"WOULD OCR ({len(pgs_tracks)} candidates; replaces {ext or 'nothing'}) {video}")
            return "dry"
        with tempfile.TemporaryDirectory(prefix="pgs2srt-") as wd:
            text, idx = ocr(video, pgs_tracks, wd)
        if text is None:
            result = "ocr-failed"
        else:
            move_aside(ext)
            write_atomic(base + ".en.srt", text)
            result = f"converted:stream{idx}:{text.count('-->')}cues"
    else:
        result = "no-subs"                    # nothing embedded in English: Bazarr's job
    if not dry:
        tries = prev.get("tries", 0) + 1 if result == "ocr-failed" and prev.get("mtime") == key else 1
        state[video] = {"mtime": key, "result": result, "tries": tries, "at": time.strftime("%F %T")}
    if result.startswith(("converted", "extracted", "ocr-failed")):
        log(f"{result} {video}")
    return result


def jellyfin_scan():
    """Ask Jellyfin to rescan so new sidecars show up now. Skipped when not configured."""
    if not (JELLYFIN_URL and JELLYFIN_API_KEY):
        return
    try:
        req = urllib.request.Request(f"{JELLYFIN_URL}/Library/Refresh", method="POST",
                                     headers={"X-Emby-Token": JELLYFIN_API_KEY})
        urllib.request.urlopen(req, timeout=30)
    except Exception as e:  # Jellyfin down: its own scheduled scan will pick the files up later
        log(f"warning: jellyfin scan request failed: {e!r}")


def print_status(state):
    st = load_json(STATUS)
    print(json.dumps(st, indent=1))
    bad = {p: v for p, v in state.items() if v.get("result", "").startswith(("error", "ocr-failed"))}
    for p, v in sorted(bad.items()):
        print(f"{v['result']:<14} tries={v.get('tries', 1)} {p}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Make external English subtitles from embedded PGS/text tracks.")
    ap.add_argument("paths", nargs="*", default=ROOTS,
                    help=f"files or directories (default: PGS2SRT_ROOTS = {os.pathsep.join(ROOTS)})")
    ap.add_argument("--all", action="store_true", help="ignore the modified-within window")
    ap.add_argument("--days", type=float, default=float(os.environ.get("PGS2SRT_DAYS", "3")),
                    help="only look at files modified within this many days (default 3)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args(argv)

    os.makedirs(STATE_DIR, exist_ok=True)
    if LOG:
        os.makedirs(os.path.dirname(os.path.abspath(LOG)), exist_ok=True)
    state = load_json(STATE)
    if a.status:
        return print_status(state)

    lock = open(LOCK, "w")
    if not a.dry_run:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # previous run still going
        rotate_log()

    if not all(os.path.isdir(r) and os.listdir(r) for r in ROOTS):
        log(f"error: media library not mounted ({', '.join(ROOTS)} missing or empty); skipping run")
        sys.exit(1)

    cutoff = 0 if a.all or a.paths != ROOTS else time.time() - a.days * 86400
    videos = []
    for root in a.paths:
        if root.endswith(".mkv"):
            videos.append(root)
            continue
        for d, _, files in os.walk(root):
            videos += [os.path.join(d, f) for f in files if f.endswith(".mkv")]
    videos = sorted(v for v in videos if os.path.exists(v) and os.stat(v).st_mtime >= cutoff)

    bazarr = bazarr_downloaded() if videos else set()
    converted = errors = 0
    for n, v in enumerate(videos, 1):
        try:
            r = process(v, state, a.dry_run, bazarr, backlog=a.all)
        except Exception as e:
            errors += 1
            prev = state.get(v, {})
            tries = prev.get("tries", 0) + 1 if prev.get("result", "").startswith("error") else 1
            if not a.dry_run and os.path.exists(v):
                state[v] = {"mtime": str(os.stat(v).st_mtime_ns), "result": "error", "tries": tries,
                            "error": repr(e)[:300], "at": time.strftime("%F %T")}
            log(f"error (try {tries}/{MAX_TRIES}) {e!r} {v}")
            continue
        converted += bool(r and r.startswith(("converted", "extracted")))
        if not a.dry_run and n % 20 == 0:
            save_json(STATE, state)

    if not a.dry_run:
        save_json(STATE, state)
        if converted:
            jellyfin_scan()
        failures = sum(1 for v in state.values() if v.get("result", "").startswith(("error", "ocr-failed")))
        save_json(STATUS, {"last_run": time.strftime("%F %T"), "checked": len(videos), "converted": converted,
                           "errors_this_run": errors, "files_failing_total": failures,
                           "ocr_total": sum(1 for v in state.values() if v.get("result", "").startswith("converted")),
                           "extracted_total": sum(1 for v in state.values() if v.get("result", "").startswith("extracted"))})
    log(f"done: {len(videos)} checked, {converted} converted, {errors} errors")


if __name__ == "__main__":
    main()
