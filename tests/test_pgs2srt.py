"""Tests on synthetic files only (needs ffmpeg/ffprobe; run inside the Docker image).

    docker build -t pgs2srt:local .
    docker run --rm -v "$PWD/tests:/tests:ro" --entrypoint python pgs2srt:local -m unittest discover -s /tests
"""
import importlib, pathlib, os, sqlite3, subprocess, sys, tempfile, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, "/app")


def make_srt(n):
    cues = []
    for i in range(n):
        cues.append(f"{i + 1}\n00:00:{i:02d},000 --> 00:00:{i:02d},800\nLine {i + 1}\n")
    return "\n".join(cues)


def make_mkv(path, tracks, workdir):
    """Tiny MKV (1 fps black video) with the given subtitle tracks: [(n_cues, lang, title, forced)]."""
    cmd = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=64x64:r=1:d=60"]
    for k, (n, *_rest) in enumerate(tracks):
        srt = os.path.join(workdir, f"in{k}.srt")
        with open(srt, "w") as f:
            f.write(make_srt(n))
        cmd += ["-i", srt]
    cmd += ["-map", "0:v"]
    for k in range(len(tracks)):
        cmd += ["-map", f"{k + 1}:s"]
    cmd += ["-c:v", "ffv1", "-c:s", "srt"]
    for k, (_n, lang, title, forced) in enumerate(tracks):
        cmd += [f"-metadata:s:s:{k}", f"language={lang}"]
        if title:
            cmd += [f"-metadata:s:s:{k}", f"title={title}"]
        if forced:
            cmd += [f"-disposition:s:{k}", "forced"]
    subprocess.run(cmd + [path], check=True)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.media = os.path.join(t, "media")
        os.makedirs(os.path.join(self.media, "tv", "Show"))
        os.makedirs(os.path.join(self.media, "movies"))
        os.environ.update(PGS2SRT_ROOTS=f"{self.media}/tv:{self.media}/movies",
                          PGS2SRT_STATE_DIR=os.path.join(t, "state"),
                          PGS2SRT_BACKUP_DIR=os.path.join(t, "backups"))
        for k in ("BAZARR_DB", "BAZARR_PATH_MAP", "JELLYFIN_URL", "JELLYFIN_API_KEY", "PGS2SRT_LOG"):
            os.environ.pop(k, None)
        import pgs2srt
        self.m = importlib.reload(pgs2srt)
        self.video = os.path.join(self.media, "tv", "Show", "Episode 01.mkv")

    def tearDown(self):
        self.tmp.cleanup()


class TrackRules(Base):
    def test_full_and_language(self):
        m = self.m
        self.assertTrue(m.is_eng({"tags": {"language": "eng"}}))
        self.assertFalse(m.is_eng({"tags": {"language": "jpn"}}))
        self.assertFalse(m.is_full({"disposition": {"forced": 1}}))
        self.assertFalse(m.is_full({"tags": {"title": "Signs & Songs"}}))
        self.assertTrue(m.is_full({"tags": {"title": "English"}}))

    def test_pick_text_track_prefers_default_then_non_sdh(self):
        tracks = [{"index": 2, "tags": {"title": "SDH"}}, {"index": 3, "tags": {"title": "English"}}]
        track, sdh = self.m.pick_text_track(tracks)
        self.assertEqual(track["index"], 3)
        tracks[0]["disposition"] = {"default": 1}
        self.assertEqual(self.m.pick_text_track(tracks)[0]["index"], 2)

    def test_backup_path_is_relative_to_library(self):
        p = os.path.join(self.media, "tv", "Show", "a.en.srt")
        self.assertEqual(self.m.backup_path(p), os.path.join(os.environ["PGS2SRT_BACKUP_DIR"], "tv/Show/a.en.srt"))

    def test_bazarr_history_with_path_map(self):
        db = os.path.join(self.tmp.name, "bazarr.db")
        c = sqlite3.connect(db)
        for t in ("table_history", "table_history_movie"):
            c.execute(f"create table {t} (subtitles_path text, action int)")
        c.execute("insert into table_history values ('/data/tv/Show/Episode 01.en.srt', 1)")
        c.execute("insert into table_history_movie values ('/data/movies/x.en.srt', 4)")
        c.commit(); c.close()
        self.m.BAZARR_DB, self.m.BAZARR_PATH_MAP = db, f"/data/={self.media}/"
        self.assertEqual(self.m.bazarr_downloaded(), {f"{self.media}/tv/Show/Episode 01.en.srt"})

    def test_jellyfin_refresh_request(self):
        import http.server, threading
        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append((self.path, self.headers.get("X-Emby-Token")))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.handle_request, daemon=True).start()
        self.m.JELLYFIN_URL = f"http://127.0.0.1:{srv.server_port}"
        self.m.JELLYFIN_API_KEY = "test-key"
        self.m.jellyfin_scan()
        srv.server_close()
        self.assertEqual(seen, [("/Library/Refresh", "test-key")])

    def test_unconfigured_integrations_are_noops(self):
        self.assertEqual(self.m.bazarr_downloaded(), set())
        self.m.jellyfin_scan()  # must not raise or contact anything


class Ocr(Base):
    def test_pgs_track_is_ocred_to_srt(self):
        import pgs_fixture
        sup = os.path.join(self.tmp.name, "in.sup")
        words = ["apple", "garden", "window", "yellow", "river"]
        lines = [f"The {words[i % 5]} is number {i + 1}" for i in range(42)]
        pgs_fixture.write_sup(sup, lines)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=black:s=64x64:r=1:d=50",
                        "-i", sup, "-map", "0:v", "-map", "1:s", "-c:v", "ffv1", "-c:s", "copy",
                        "-metadata:s:s:0", "language=eng", self.video], check=True)
        r = self.m.process(self.video, {}, dry=False, bazarr=set(), backlog=False)
        self.assertEqual(r, "converted:stream1:42cues")
        srt = pathlib.Path(self.video[:-4] + ".en.srt").read_text()
        self.assertIn("The garden is number 2", srt)
        self.assertIn("00:00:01,000 --> 00:00:01,800", srt)


class Process(Base):
    def test_extracts_full_english_text_track_once(self):
        make_mkv(self.video, [(5, "eng", "Forced", True), (45, "eng", "English", False)], self.tmp.name)
        state = {}
        r = self.m.process(self.video, state, dry=False, bazarr=set(), backlog=False)
        self.assertTrue(r.startswith("extracted:stream2:srt"), r)
        out = pathlib.Path(self.video[:-4] + ".en.srt").read_text()
        self.assertEqual(out.count("-->"), 45)
        self.assertIsNone(self.m.process(self.video, state, dry=False, bazarr=set(), backlog=False))

    def test_short_text_track_is_not_used(self):
        make_mkv(self.video, [(10, "eng", "", False)], self.tmp.name)
        self.assertEqual(self.m.process(self.video, {}, False, set(), False), "text-too-short")

    def test_existing_sidecar_is_kept_bazarr_one_is_replaced(self):
        make_mkv(self.video, [(45, "eng", "", False)], self.tmp.name)
        side = self.video[:-4] + ".en.srt"
        pathlib.Path(side).write_text("old")
        self.assertEqual(self.m.process(self.video, {}, False, set(), False), "text-has-external")
        self.assertEqual(pathlib.Path(side).read_text(), "old")
        r = self.m.process(self.video, {}, False, {side}, False)
        self.assertTrue(r.startswith("extracted"), r)
        backup = self.m.backup_path(side)
        self.assertEqual(pathlib.Path(backup).read_text(), "old")

    def test_backlog_leaves_files_without_sidecar_alone(self):
        make_mkv(self.video, [(45, "eng", "", False)], self.tmp.name)
        self.assertEqual(self.m.process(self.video, {}, False, set(), True), "text-left-as-is")
        self.assertFalse(os.path.exists(self.video[:-4] + ".en.srt"))

    def test_non_english_only_is_left_to_bazarr(self):
        make_mkv(self.video, [(45, "spa", "", False)], self.tmp.name)
        self.assertEqual(self.m.process(self.video, {}, False, set(), False), "no-subs")

    def test_main_refuses_when_library_missing(self):
        os.rmdir(os.path.join(self.media, "movies"))
        with self.assertRaises(SystemExit):
            self.m.main([])

    def test_main_run_and_status(self):
        make_mkv(self.video, [(45, "eng", "", False)], self.tmp.name)
        open(os.path.join(self.media, "movies", "keep"), "w").close()
        self.m.main([])
        self.assertTrue(os.path.exists(self.video[:-4] + ".en.srt"))
        self.assertTrue(os.path.exists(self.m.STATUS))


if __name__ == "__main__":
    unittest.main()
