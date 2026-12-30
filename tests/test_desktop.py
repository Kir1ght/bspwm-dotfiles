"""Offline tests: no real wallpaper, audio service or X session is changed."""
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


sys.path.insert(0, str(ROOT / "bin"))
wall = load("anime_wall", "bin/anime-wall")
hid = load("vxe_battery", "bin/vxe-battery")
theme = load("wallpaper_theme", "config/theme/apply.py")
idle = load("idle_lock", "bin/idle-lock")
picker = load("wallpaper_picker", "bin/select-wallpaper")
try:
    wall_ui = load("anime_wall_gtk", "bin/anime_wall_ui.py")
except (ImportError, ValueError):
    wall_ui = None


class HTTPFixture(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        endpoint = self.path.partition("?")[0]
        if endpoint == "/slow":
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(12):
                    self.wfile.write(b" ")
                    self.wfile.flush()
                    time.sleep(0.15)
            except OSError:
                pass
            return
        status, data = {
            "/json": (200, b'[{"id": 1}]'),
            "/image.png": (200, self.server.image),
            "/bad.png": (200, b"\x89PNG\r\n\x1a\nbroken"),
            "/big": (200, b"x" * 4096),
        }.get(endpoint, (429, b""))
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class WallpaperNetwork(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        cache = patch.dict(os.environ, XDG_CACHE_HOME=str(self.path / "cache"),
                           XDG_CONFIG_HOME=str(self.path / "config"),
                           NO_PROXY="localhost,127.0.0.1")
        cache.start()
        self.addCleanup(cache.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), HTTPFixture)
        image = self.path / "image.png"
        Image.new("RGB", (8, 8), "#763b9e").save(image)
        server.image = image.read_bytes()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def post(self, path):
        return wall.normalize({"id": 1, "file_url": path, "width": "unknown",
                               "rating": "g", "tags": []}, "danbooru", self.url)

    def test_api_and_bounded_transfer(self):
        self.assertEqual(wall.http_json(self.url + "/json", {"tags": "space here"}),
                         [{"id": 1}])
        with self.assertRaisesRegex(wall.BooruError, "Rate limited"):
            wall.http_json(self.url + "/no", {})
        with self.assertRaisesRegex(wall.BooruError, "size limit"):
            wall.transfer(self.url + "/big", {}, self.path / "big", 1, 1024)
        start = time.monotonic()
        with self.assertRaisesRegex(wall.BooruError, "timed out"):
            wall.http_json(self.url + "/slow", {}, timeout=1)
        self.assertLess(time.monotonic() - start, 1.8)

    def test_download_validation_and_reuse(self):
        store = self.path / "vault"
        with self.assertRaisesRegex(wall.BooruError, "invalid image"):
            wall.download(self.post("/bad.png"), store)
        self.assertEqual(list(store.iterdir()), [])
        post = self.post("/image.png")
        target = wall.download(post, store)
        with patch.object(wall, "transfer", side_effect=AssertionError("cache missed")):
            self.assertEqual(wall.download(post, store), target)
        self.assertEqual(post.width, 0)
        self.assertEqual(post.tags, "")

    def test_unsafe_rating_and_bad_state(self):
        sensitive = wall.normalize({"id": 2, "file_url": "/image.png",
                                    "rating": "s"}, "danbooru", self.url)
        self.assertEqual(sensitive.normalized_rating(), "unknown")
        wall.state_file().write_text('{"last_tags": []}')
        self.assertEqual(wall.load_state()["last_tags"], {})

    def test_apply_failure_is_visible(self):
        with patch.object(wall, "wallpaper_apply_command",
                          return_value=[sys.executable, "-c", "raise SystemExit(1)"]):
            with self.assertRaisesRegex(wall.BooruError, "random_wallpaper failed"):
                wall.apply_wallpaper(self.path / "image.png")

    def test_stale_cache_is_available_when_provider_times_out(self):
        settings = wall.Settings(provider="yandere", min_width=0, min_height=0)
        wall.write_api_cache(wall.api_cache_key(settings), [
            {"id": 1, "file_url": self.url + "/image.png", "rating": "s",
             "width": 2048, "height": 1536, "score": 100},
        ])
        with patch.object(wall, "http_json", side_effect=wall.BooruError("timeout")):
            posts = wall.fetch_posts(settings, wall.load_config(), use_cache=False, quiet=True)
        self.assertEqual([post.id for post in posts], [1])

    def test_rofi_hides_invalid_previews_and_keeps_the_original_post(self):
        posts = [wall.normalize({"id": i, "file_url": "/image.png"},
                                "danbooru", self.url) for i in range(1, 4)]
        empty, corrupt, valid = [wall.preview_path(post) for post in posts]
        empty.touch()
        corrupt.write_bytes(b"\x89PNG\r\n\x1a\nbroken")
        valid.write_bytes((self.path / "image.png").read_bytes())
        previews = {post.id: path for post, path in zip(posts, (empty, corrupt, valid))}
        payload, visible = wall.build_entries(posts, previews, self.path / "downloads")
        self.assertEqual(visible, [posts[-1]])
        self.assertEqual(payload.split(b"\0icon\x1f", 1)[1], os.fsencode(valid) + b"\n")

        settings = wall.Settings(provider="danbooru", download_dir=self.path / "downloads")
        with patch.object(wall, "fetch_posts", return_value=posts), \
             patch.object(wall, "fetch_previews", return_value=previews), \
             patch.object(wall, "run_grid", side_effect=[("save", 0), ("quit", None)]) as grid, \
             patch.object(wall, "spawn_download") as save, patch.object(wall.time, "sleep"):
            self.assertEqual(wall.results_loop(settings, wall.load_config(), {}), "quit")
            save.assert_called_once_with(posts[-1], settings, False)
            self.assertEqual(grid.call_args.args[2], 1)
            self.assertEqual(grid.call_args.kwargs["pending"], 2)

    def test_preview_download_rejects_broken_data_and_publishes_good_data(self):
        bad, good = self.post("/bad.png"), self.post("/image.png")
        self.assertIsNone(wall.download_preview(bad))
        self.assertFalse(wall.preview_path(bad).exists())
        self.assertTrue(wall.valid_preview(wall.download_preview(good)))
        self.assertFalse(list(wall.preview_path(bad).parent.glob("*.tmp")))

    def test_older_download_does_not_replace_newer_selection(self):
        post = self.post("/image.png")
        (wall.cache_dir() / "apply.latest").write_text("new")
        payload = wall.json.dumps({"post": wall.asdict(post),
                                   "download_dir": str(self.path), "apply": "old"})
        with patch.object(wall, "apply_wallpaper", side_effect=AssertionError("obsolete apply")):
            self.assertEqual(wall.download_one(payload), 0)
        self.assertTrue(list(self.path.rglob("danbooru_1.png")))


class Scripts(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), DISPLAY=":90",
                        XDG_RUNTIME_DIR=str(self.home), XDG_CACHE_HOME=str(self.home / ".cache"),
                        PATH=f"{self.bin}:{os.environ['PATH']}")

    def stub(self, name, script):
        stub = self.bin / name
        stub.write_text("#!/bin/sh\n" + script)
        stub.chmod(0o755)

    def run_script(self, name, *args):
        return subprocess.run([str(ROOT / "bin" / name), *args], env=self.env,
                              capture_output=True, text=True, timeout=8)

    def test_wallpaper_grid_caps_rows_for_few_results(self):
        self.assertIs(wall.grid_args, picker.grid_args)
        for count, regular, short in ((1, 1, 1), (4, 1, 1), (5, 2, 2), (12, 3, 2), (30, 3, 2)):
            with self.subTest(count=count):
                self.assertEqual(wall.grid_args(count),
                                 ["-theme", "wallpaper.rasi", "-theme-str",
                                  f"* {{ grid-rows: {regular}; grid-short-rows: {short}; }}"])
                self.assertEqual(wall.grid_args(count, online=True),
                                 ["-theme", "wallpaper-online.rasi", "-theme-str",
                                  f"* {{ grid-rows: {regular}; grid-short-rows: {short}; }}"])

    def test_rofi_glass_token_uses_the_current_wallpaper_palette(self):
        palette = theme.build_palette(110, 0.4)
        rgb = tuple(int(palette["bg"][i:i + 2], 16) for i in (1, 3, 5))
        with patch.object(theme, "CFG", self.home):
            theme.write_rofi(palette)
        stylesheet = (self.home / "rofi/theme.rasi").read_text()
        self.assertIn(f"rgba({rgb[0]}, {rgb[1]}, {rgb[2]}, 90%)", stylesheet)
        self.assertIn(palette["accent"], stylesheet)

    def setup_picker(self):
        desktop = self.home / "Images/Wallpaper_desktop"
        lockscreen = self.home / "Images/Wallpaper_lockscreen"
        desktop.mkdir(parents=True)
        lockscreen.mkdir()
        cache = self.home / ".cache/select-wallpaper"
        thumbs = cache / "thumbs"
        thumbs.mkdir(parents=True)
        paths = patch.multiple(
            picker, LIBRARY_DIRS={"desktop": desktop, "lockscreen": lockscreen},
            CURRENT_LINKS={"desktop": self.home / ".current_wallpaper",
                           "lockscreen": self.home / ".current_lockscreen"},
            CACHE_ROOT=cache, THUMB_DIR=thumbs, GC_MARKER=cache / "last-gc",
            LIBRARY_LOCK=self.home / ".cache/theme/wallpaper-import.lock",
        )
        paths.start()
        self.addCleanup(paths.stop)
        return desktop, lockscreen

    def test_picker_refuses_both_active_targets(self):
        desktop, lockscreen = self.setup_picker()
        for mode, folder in (("desktop", desktop), ("lockscreen", lockscreen)):
            active = folder / "live.png"
            active.touch()
            picker.CURRENT_LINKS[mode].symlink_to(active)
            with self.assertRaisesRegex(OSError, "активные"):
                picker.archive_image(active, active.lstat())
            self.assertTrue(active.is_file())

    def test_archive_uses_the_selected_files_library_and_cleans_its_cache(self):
        desktop, lockscreen = self.setup_picker()
        source = desktop / "art.png"
        source.write_bytes(b"desktop")
        (lockscreen / source.name).write_bytes(b"lockscreen")
        rows, _ = picker.find_images(lockscreen, desktop)
        key = picker.thumbnail_path(source)
        key.touch()
        key.with_suffix(".json").touch()
        moved = picker.archive_image(rows[1], source.lstat())
        self.assertTrue(moved.is_relative_to(desktop / ".archive"))
        self.assertEqual(moved.read_bytes(), b"desktop")
        self.assertFalse(source.exists())
        self.assertFalse(key.exists())
        self.assertFalse(key.with_suffix(".json").exists())
        self.assertEqual((lockscreen / source.name).read_bytes(), b"lockscreen")

    def test_picker_gc_is_bounded_and_preserves_current_keys(self):
        self.setup_picker()
        old = time.time() - picker.STALE_SECONDS - 60
        kept = "a" * 20
        current = picker.THUMB_DIR / f"{kept}.jpg"
        current.touch()
        os.utime(current, (old, old))
        for index in range(40):
            stale = picker.THUMB_DIR / f"{index:020x}.jpg"
            stale.touch()
            os.utime(stale, (old, old))
        picker.collect_old_previews({current.name})
        self.assertTrue(current.exists())
        self.assertEqual(len(list(picker.THUMB_DIR.glob("*.jpg"))), 9)
        self.assertFalse(picker.gc_due())

    def test_picker_exif_filter_and_separate_preferences(self):
        desktop, _ = self.setup_picker()
        landscape = desktop / "fits.png"
        small = desktop / "fullhd.png"
        portrait = desktop / "portrait.jpg"
        Image.new("RGB", (2560, 1600)).save(landscape)
        Image.new("RGB", (1920, 1080)).save(small)
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (2560, 1600)).save(portrait, exif=exif)
        for path in (landscape, small, portrait):
            picker.cache_dimensions(path, picker.thumbnail_path(path))
        with patch.object(picker, "start_warmer"):
            _, labels, _, _ = picker.load_mode("desktop", False)
            self.assertIn("1600×2560 · портрет", labels[portrait])
            rows, _, _, _ = picker.load_mode("desktop", True)
            self.assertEqual(rows, [landscape])
        self.assertFalse(picker.fits_screen((4096, 1200)))  # Excessive crop.
        picker.save_fit_options({"desktop": True, "lockscreen": False})
        self.assertEqual(picker.fit_options(), {"desktop": True, "lockscreen": False})

    def test_picker_cold_cache_opens_without_decoding_and_worker_lock_is_shared(self):
        desktop, _ = self.setup_picker()
        art = desktop / "cold.png"
        art.touch()
        fd = []

        def spawn(_argv, *, pass_fds, **_kwargs):
            fd.append(os.dup(pass_fds[0]))

        try:
            with patch.object(picker.subprocess, "Popen", side_effect=spawn) as launch, \
                 patch.object(picker, "build_thumbnail", side_effect=AssertionError("blocking render")):
                rows, labels, thumbs, _ = picker.load_mode("desktop", False)
                self.assertEqual(rows, [art])
                self.assertIn("размер неизвестен", labels[art])
                self.assertFalse(thumbs)
                self.assertFalse(picker.start_warmer("lockscreen"))
                self.assertEqual(launch.call_count, 1)
                os.close(fd.pop())
                self.assertTrue(picker.start_warmer("lockscreen"))
        finally:
            for handle in fd:
                os.close(handle)

    def test_random_lockpaper_waits_for_archives_library_lock(self):
        _, lockscreen = self.setup_picker()
        source = lockscreen / "queued.png"
        Image.new("RGB", (80, 80)).save(source)
        self.stub("xrandr", "echo 'Screen 0: minimum 1 x 1, current 120 x 80'\n")
        with picker.library_lock(0):
            command = [str(ROOT / "bin/random_wallpaper"), "--lockscreen", "--set", str(source)]
            worker = subprocess.Popen(command, env=self.env,
                                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            with self.assertRaises(subprocess.TimeoutExpired):
                worker.wait(timeout=0.2)
            self.assertFalse(picker.CURRENT_LINKS["lockscreen"].exists())
        self.assertEqual(worker.wait(timeout=4), 0)
        self.assertEqual(picker.CURRENT_LINKS["lockscreen"].resolve(), source)

    @unittest.skipIf(wall_ui is None, "requires GTK4 bindings")
    def test_gtk_retries_a_corrupt_preview_once(self):
        broken = self.home / "cached.png"
        broken.write_bytes(b"\x89PNG\r\n\x1a\nbroken")
        fixed = self.home / "fresh.png"
        Image.new("RGB", (100, 80)).save(fixed)
        with patch.object(wall, "preview_path", return_value=broken), \
             patch.object(wall, "download_preview", return_value=fixed) as fetch:
            frontend = SimpleNamespace(api=wall)
            self.assertIsNotNone(wall_ui.Gallery.preview_texture(frontend, "post"))
            fetch.assert_called_once_with("post", refresh=True)
            fetch.reset_mock()
            fetch.return_value = broken
            self.assertIsNone(wall_ui.Gallery.preview_texture(frontend, "post"))
            fetch.assert_called_once_with("post", refresh=True)

    def test_anime_wall_checks_actual_dimensions_before_applying(self):
        source = self.home / "real.png"
        Image.new("RGB", (1920, 1080)).save(source)
        post = wall.Post("yandere", 12, "", "", 2560, 1600, 1, "s", "")
        keys = {"post": wall.asdict(post), "download_dir": str(self.home),
                "apply": "latest", "report_status": True}
        self.assertIsNone(wall.desktop_fit(0, 0))
        self.assertIs(wall.desktop_fit(post.width, post.height), True)
        with patch.dict(os.environ, XDG_CACHE_HOME=str(self.home / "cache")), \
             patch.object(wall, "download", return_value=source), patch.object(wall, "notify"), \
             patch.object(wall, "apply_wallpaper") as apply:
            (wall.cache_dir() / "apply.latest").write_text("latest")
            self.assertEqual(wall.download_one(json.dumps(keys)), 4)
            apply.assert_not_called()
            Image.new("RGB", (2560, 1600)).save(source)
            self.assertEqual(wall.download_one(json.dumps(keys)), 0)
            apply.assert_called_once_with(source)

    def test_fd_sanitizer(self):
        read, write = os.pipe()
        try:
            result = subprocess.run(
                [str(ROOT / "bin/desktop-no-fds"), sys.executable, "-c",
                 f"import os; assert not os.path.exists('/proc/self/fd/{write}')"],
                pass_fds=(write,), capture_output=True, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        finally:
            os.close(read)
            os.close(write)

    def test_caffeine_saves_enforces_and_restores_display_policy(self):
        self.stub("setsid", "exit 0\n")
        (self.home / "x-state").write_text("300 20 Enabled 600 900 1200\n")
        self.stub("xset", """read -r saver cycle dpms standby suspend off <"$HOME/x-state"
case "$*" in
q) echo "  timeout: $saver    cycle: $cycle"
   echo "  Standby: $standby    Suspend: $suspend    Off: $off"
   echo "  DPMS is $dpms"; exit 0 ;;
's off') saver=0 ;;
s\\ *) saver=$2; cycle=$3 ;;
dpms\\ *) standby=$2; suspend=$3; off=$4; dpms=Enabled ;;
-dpms) dpms=Disabled ;;
+dpms) dpms=Enabled ;;
*) exit 1 ;;
esac
echo "$saver $cycle $dpms $standby $suspend $off" >"$HOME/x-state"
""")
        state = self.home / "x-state"
        self.assertEqual(self.run_script("caffeine.sh", "--on").returncode, 0)
        self.assertEqual(state.read_text(), "0 20 Disabled 0 0 0\n")
        self.assertEqual(self.run_script("caffeine.sh", "--active").returncode, 0)
        state.write_text("300 20 Enabled 600 900 1200\n")
        self.assertEqual(self.run_script("caffeine.sh", "--restore").returncode, 0)
        self.assertEqual(state.read_text(), "0 20 Disabled 0 0 0\n")
        self.assertEqual(self.run_script("caffeine.sh", "--off").returncode, 0)
        self.assertEqual(state.read_text(), "300 20 Enabled 600 900 1200\n")
        self.assertNotEqual(self.run_script("caffeine.sh", "--active").returncode, 0)
        state.write_text("0 20 Enabled 600 900 1200\n")
        self.assertEqual(self.run_script("caffeine.sh", "--on").returncode, 0)
        self.assertEqual(self.run_script("caffeine.sh", "--idle-policy").returncode, 0)
        self.assertEqual(state.read_text(), "0 20 Disabled 0 0 0\n")
        self.assertEqual(self.run_script("caffeine.sh", "--off").returncode, 0)
        self.assertEqual(state.read_text(), "300 20 Enabled 600 900 1200\n")

    def test_suspend_requires_sleep_inhibitor_on_the_same_display(self):
        inhibitors = [{"uid": os.getuid(), "pid": 1234, "comm": "xss-lock",
                       "mode": "delay", "what": "sleep"}]
        proc = {"environ": b"DISPLAY=:90\0XDG_SESSION_ID=c1\0",
                "cmdline": b"xss-lock\0--transfer-sleep-lock\0--\0/bin/screen-lock\0"}
        with patch.dict(os.environ, XDG_SESSION_ID="c1"), \
             patch.object(idle.subprocess, "check_output",
                          side_effect=lambda *_a, **_kw: json.dumps(inhibitors).encode()), \
             patch.object(idle.Path, "read_bytes", lambda path: proc[path.name]):
            self.assertTrue(idle.ready(":90"))
            self.assertFalse(idle.ready(":91"))
            proc["cmdline"] = b"xss-lock\0--\0/bin/screen-lock\0"
            self.assertFalse(idle.ready(":90"))
            proc["cmdline"] = b"xss-lock\0--transfer-sleep-lock\0--\0/bin/screen-lock\0"
            inhibitors[0]["mode"] = "block"
            self.assertFalse(idle.ready(":90"))
        with patch.object(idle.subprocess, "check_output", return_value=b"[]"):
            self.assertFalse(idle.ready(":90"))

    def test_powermenu_logout_and_suspend_do_not_spawn_a_locker(self):
        menu = self.bin / "powermenu"
        menu.write_bytes((ROOT / "bin/powermenu").read_bytes())
        menu.chmod(0o755)
        self.stub("rofi", 'cat >/dev/null\nprintf "%s\\n" "$CHOICE"\n')
        self.stub("notify-send", "exit 0\n")
        self.stub("idle-lock", '[ "${READY:-}" = yes ]\n')
        for command in ("screen-wake", "bspwmctl", "systemctl", "screen-lock", "pkill"):
            self.stub(command, f'printf "%s\\n" "{command} $*" >>"$HOME/commands"\n')
        calls = self.home / "commands"

        def power(choice, ready=""):
            return subprocess.run([str(menu)], env=dict(self.env, CHOICE=choice, READY=ready),
                                  capture_output=True, text=True, timeout=4)

        self.assertNotEqual(power("2").returncode, 0)
        self.assertFalse(calls.exists())
        self.assertEqual(power("2", "yes").returncode, 0)
        self.assertEqual(power("1").returncode, 0)
        self.assertEqual(calls.read_text().splitlines(),
                         ["systemctl suspend", "screen-wake ", "bspwmctl quit"])

    def test_powermenu_reports_missing_logout_helper_without_waking_screen(self):
        menu = self.bin / "powermenu"
        menu.write_bytes((ROOT / "bin/powermenu").read_bytes())
        menu.chmod(0o755)
        self.stub("rofi", "echo 1\n")
        self.stub("notify-send", "exit 0\n")
        self.stub("screen-wake", 'touch "$HOME/woke"\n')

        result = subprocess.run([str(menu)], env=self.env, capture_output=True, text=True, timeout=4)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"{self.bin}/bspwmctl is missing or not executable", result.stderr)
        self.assertFalse((self.home / "woke").exists())

    def test_powermenu_reports_bspwm_error_or_timeout(self):
        menu = self.bin / "powermenu"
        menu.write_bytes((ROOT / "bin/powermenu").read_bytes())
        menu.chmod(0o755)
        self.stub("rofi", "echo 1\n")
        self.stub("notify-send", "exit 0\n")
        self.stub("screen-wake", "exit 0\n")

        for helper, message in (
            ("echo 'WM did not answer' >&2\nexit 1\n", "WM did not answer"),
            ("exit 124\n", "Timed out waiting for bspwm to quit"),
        ):
            with self.subTest(message=message):
                self.stub("bspwmctl", helper)
                result = subprocess.run([str(menu)], env=self.env, capture_output=True,
                                        text=True, timeout=4)
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)

    def test_lockscreen_prerender_invalidation_and_fd_handoff(self):
        self.stub("xrandr", """
printf 'Screen 0: minimum 1 x 1, current %s x 80, maximum 10000 x 10000\\n' "${WIDTH:-120}"
""")
        self.stub("i3lock", """
test -e "/proc/$$/fd/$XSS_SLEEP_LOCK_FD" || exit 9
printf '%s\\n' "$@" >"$HOME/lock-args"
""")
        library = self.home / "Images" / "Wallpaper_lockscreen"
        library.mkdir(parents=True)
        art = library / "source.webp"
        Image.new("RGB", (50, 25), "#ff0000").save(art)
        for fmt, suffix in (("PNG", "png"), ("JPEG", "jpg")):
            Image.new("RGB", (50, 25), "#00ff00").save(library / f"sample.{suffix}", format=fmt)
        short = self.home / ".current_lockscreen"
        short.symlink_to(art)
        args_path = self.home / "lock-args"
        read, write = os.pipe()

        def lock(width):
            return subprocess.run(
                [str(ROOT / "bin/screen-lock")], pass_fds=(read,),
                env=dict(self.env, WIDTH=str(width), XSS_SLEEP_LOCK_FD=str(read)),
                capture_output=True, text=True, timeout=4,
            )

        try:
            result = lock(120)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("--image=", args_path.read_text())
            self.assertFalse((self.home / ".cache/lockscreen").exists())
            result = self.run_script("random_wallpaper", "--lockscreen", "--set", str(art))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(list((self.home / ".cache/lockscreen").glob("*.png"))), 1)
            result = self.run_script("random_wallpaper", "--lockscreen", "--cache-all")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(len(list((self.home / ".cache/lockscreen").glob("*.png"))), 3)
            result = self.run_script("lockscreen-render", "lookup", str(short))
            self.assertEqual(result.returncode, 0, result.stderr)
            cache = result.stdout.strip()
            with Image.open(cache) as image:
                self.assertEqual((image.format, image.size), ("PNG", (120, 80)))
                self.assertLess(image.getpixel((60, 40))[0], 200)
            self.assertEqual(lock(120).returncode, 0)
            self.assertIn(f"--image={cache}", args_path.read_text())
            self.assertIn("--keylayout=0", args_path.read_text())
            self.assertEqual(lock(160).returncode, 0)
            self.assertNotIn("--image=", args_path.read_text())
            stat = art.stat()
            os.utime(art, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
            self.assertEqual(lock(120).returncode, 0)
            self.assertNotIn("--image=", args_path.read_text())
            self.stub("xrandr", "exec sleep 5\n")
            start = time.monotonic()
            self.assertEqual(lock(120).returncode, 0)
            self.assertLess(time.monotonic() - start, 2)
            self.assertNotIn("--image=", args_path.read_text())
        finally:
            os.close(read)
            os.close(write)

    def test_quit_and_restart_not_sent_to_unresponsive_wm(self):
        self.stub("bspc", '''printf '%s\\n' "$*" >>"$HOME/bspc-log"
 [ "$1" != query ] || exec sleep 10
 ''')
        for command in (("quit",), ("wm", "-r")):
            with self.subTest(command=command):
                log = self.home / "bspc-log"
                log.write_text("")
                result = self.run_script("bspwmctl", *command)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(log.read_text(), "query -M\n")

    def test_wallpaper_reports_feh_failure_and_escapes_filenames(self):
        images = self.home / "Images/Wallpaper_desktop"
        images.mkdir(parents=True)
        image = images / """a'$(false)".png"""
        image.touch()
        self.stub("xdpyinfo", "echo 'dimensions: 2560x1600 pixels'\n")
        self.stub("vipsthumbnail", "exit 1\n")
        self.stub("feh", "exit 1\n")
        self.assertNotEqual(self.run_script("random_wallpaper", "--set", str(image)).returncode, 0)
        self.assertFalse((self.home / ".current_wallpaper").is_symlink())
        self.stub("feh", 'printf "%s" "$3" >"$HOME/feh-applied"\n')
        result = self.run_script("random_wallpaper", "--set", str(image))
        self.assertEqual(result.returncode, 0, result.stderr)
        subprocess.run(["sh", str(self.home / ".fehbg")], env=self.env, check=True)
        self.assertEqual((self.home / "feh-applied").read_text(), str(image))

    def test_battery_glyphs_do_not_depend_on_the_locale(self):
        supply = self.home / "power_supply/BAT0"
        supply.mkdir(parents=True)
        (supply / "capacity").write_text("66\n")
        (supply / "status").write_text("Discharging\n")
        self.stub("busctl", "exit 1\n")
        env = dict(self.env, LC_ALL="C", POWER_SUPPLY_ROOT=str(self.home / "power_supply"))
        result = subprocess.run([str(ROOT / "bin" / "polybar-battery")], env=env,
                                capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("\uf241", result.stdout)
        self.assertNotIn("\\u", result.stdout)

    def test_wifi_menu_lists_one_row_per_ssid_connected_first(self):
        self.stub("nmcli", r"""case "$*" in
"radio wifi") echo enabled ;;
"-t -f DEVICE,TYPE,STATE device status") echo "wlan0:wifi:connected" ;;
"-t -f IN-USE,SSID,SIGNAL,SECURITY,FREQ,RATE device wifi list") cat <<'EOF'
 :Cafe\:Bar:100:WPA2:2412 MHz:54 Mbit/s
*:Home:90:WPA2:5180 MHz:866 Mbit/s
 :Home:40:WPA2:2412 MHz:54 Mbit/s
 ::80:WPA2:2412 MHz:54 Mbit/s
 :Open:70::2412 MHz:54 Mbit/s
EOF
;;
*) exit 1 ;;
esac
""")
        result = self.run_script("wifimenu", "--list")
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = [line for line in result.stdout.splitlines() if "%" in line]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], "✓ \uf023 Home   90%")
        self.assertEqual(rows[1], "  \uf023 Cafe:Bar   100%")
        self.assertEqual(rows[2], "  Open   70%")
        self.assertNotIn("WPA2", result.stdout)
        self.assertIn("Saved networks", result.stdout)
        self.assertIn("Rescan", result.stdout)

    def test_wifi_menu_feeds_rofi_through_stdin(self):
        self.stub("nmcli", r"""case "$*" in
"radio wifi") echo enabled ;;
"-t -f DEVICE,TYPE,STATE device status") echo "wlan0:wifi:connected" ;;
"-t -f IN-USE,SSID,SIGNAL,SECURITY,FREQ,RATE device wifi list") cat <<'EOF'
*:Home:90:WPA2:5180 MHz:866 Mbit/s
 :Cafe\:Bar:100:WPA2:2412 MHz:54 Mbit/s
EOF
;;
*) exit 1 ;;
esac
""")
        self.stub("rofi", r"""printf '%s\n' "$@" >"$HOME/rofi-args"
cat >"$HOME/rofi-stdin"
""")
        result = self.run_script("wifimenu")
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = (self.home / "rofi-stdin").read_text()
        self.assertIn("Home", entries)
        self.assertIn("Cafe:Bar", entries)
        args = (self.home / "rofi-args").read_text()
        self.assertIn("-dmenu", args)
        self.assertNotIn("Cafe:Bar", args)
        self.assertNotIn("90%", args)

    def test_audio_menu_hides_the_easyeffects_virtual_sink(self):
        self.stub("pactl", r"""case "$1" in
get-default-sink) echo bluez_output.test ;;
list) cat <<'EOF'
Sink #1
    Name: alsa_output.pci-0000_06_00.6.analog-stereo
    Description: Analog
    device.description = "Laptop Speakers"
Sink #2
    Name: easyeffects_sink
    Description: Easy Effects
    device.description = "Easy Effects Sink"
Sink #3
    Name: bluez_output.test
    Description: Bluetooth
    device.description = "FIIO BTR11"
EOF
;;
*) exit 1 ;;
esac
""")
        self.stub("rofi", r"""cat >"$HOME/rofi-stdin"
""")
        result = self.run_script("audio-select")
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = (self.home / "rofi-stdin").read_text()
        self.assertIn("Laptop Speakers", entries)
        self.assertIn("FIIO BTR11", entries)
        self.assertNotIn("Easy Effects", entries)
        self.assertEqual(len([line for line in entries.splitlines() if line]), 2)

    def test_bluetooth_menu_marks_connected_and_paired_devices(self):
        self.stub("bluetoothctl", """case "$*" in
"devices Connected") echo "Device AA:BB:CC:DD:EE:01 FIIO" ;;
"devices Paired") echo "Device AA:BB:CC:DD:EE:01 FIIO" ;;
"devices") cat <<'EOF'
Device AA:BB:CC:DD:EE:01 FIIO
Device AA:BB:CC:DD:EE:02 Phone
EOF
;;
"info AA:BB:CC:DD:EE:01") cat <<'EOF'
Alias: FIIO
Connected: yes
Paired: yes
Battery Percentage: 0x1e (30)
EOF
;;
"info AA:BB:CC:DD:EE:02") cat <<'EOF'
Alias: Phone
Connected: no
Paired: yes
EOF
;;
*) exit 1 ;;
esac
""")
        result = self.run_script("bluetooth-menu", "--list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(),
                         ["FIIO  (connected, 30%)", "Phone  (paired)"])

    def bluetooth_session(self, **env):
        self.stub("sleep", "exit 0\n")
        self.stub("bluetoothctl", r"""case "$1" in
info)
    printf 'Alias: FIIO\nUUID: Audio Sink (0000110b-0000-1000-8000-00805f9b34fb)\n'
    [ -e "$HOME/paired" ] && echo 'Paired: yes' || echo 'Paired: no'
    # A transport can exist before a bond or an audio profile does.
    echo 'Connected: yes'
    ;;
devices)
    echo "Device AA:BB:CC:DD:EE:FF FIIO"
    ;;
show)
    printf 'Controller A8:E2:91:14:CA:41\nName: krgt\nAlias: krgt\n'
    printf 'Powered: yes\nDiscoverable: no\nPairable: no\n'
    ;;
*) exit 1 ;;
esac
""")
        self.stub("pactl", r"""
[ -e "$HOME/connected" ] && echo '42 bluez_output.AA_BB_CC_DD_EE_FF.1'
""")
        self.stub("rofi", r"""prompt=""
previous=""
for arg; do
    [ "$previous" = "-p" ] && prompt=$arg
    previous=$arg
done
case "$prompt" in
Bluetooth)
    [ -e "$HOME/selected" ] || head -n1
    ;;
FIIO)
    if [ ! -e "$HOME/selected" ]; then
        touch "$HOME/selected"
        head -n1
    fi
    ;;
Код*)
    printf '%s\n' "$prompt" >"$HOME/code-prompt"
    cat >"$HOME/answers"
    echo "${ANSWER:-Yes}"
    ;;
PIN:*|Passkey:*) echo "${ANSWER:-001234}" ;;
esac
""")
        self.stub("notify-send", 'echo "$*" >>"$HOME/notifications"\n')
        result = subprocess.run(
            ["dbus-run-session", "--", sys.executable, str(ROOT / "tests/bluez_fixture.py"),
             str(ROOT / "bin/bluetooth-menu")],
            env=dict(self.env, **env), capture_output=True, text=True, timeout=8, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.splitlines(), (self.home / "notifications").read_text()

    def test_bluetooth_pairing_confirms_the_code_in_the_menu(self):
        calls, messages = self.bluetooth_session()
        self.assertEqual(calls, ["GetManagedObjects", "RegisterAgent", "Pair", "Set",
                                 "Connect", "UnregisterAgent"], messages)
        self.assertIn("001234", (self.home / "code-prompt").read_text())
        self.assertEqual((self.home / "answers").read_text(), "No\nYes\n")
        self.assertIn("Connected: FIIO", messages)

    def test_bluetooth_rejection_never_trusts_or_connects(self):
        calls, messages = self.bluetooth_session(ANSWER="No")
        self.assertEqual(calls[-2:], ["Pair", "UnregisterAgent"], messages)
        self.assertIn("AuthenticationRejected", messages)
        self.assertFalse((self.home / "paired").exists())

    def test_bluetooth_numeric_passkey(self):
        calls, messages = self.bluetooth_session(BT_PROMPT="RequestPasskey")
        self.assertIn("Connect", calls, messages)

    def test_bluetooth_pin_keeps_leading_zeros(self):
        calls, messages = self.bluetooth_session(BT_PROMPT="RequestPinCode")
        self.assertIn("Connect", calls, messages)

    def test_bluetooth_invalid_passkey_is_rejected(self):
        calls, messages = self.bluetooth_session(BT_PROMPT="RequestPasskey", ANSWER="1234567")
        self.assertEqual(calls[-2:], ["Pair", "UnregisterAgent"], messages)
        self.assertIn("AuthenticationRejected", messages)

    def test_bluetooth_falls_back_to_stereo_without_pairing_again(self):
        calls, messages = self.bluetooth_session(FAIL_CONNECT="1")
        self.assertEqual(calls.count("Pair"), 1)
        self.assertEqual(calls.count("ConnectProfile"), 1)
        self.assertIn("Connected: FIIO", messages)

    def test_bluetooth_connect_failure_after_pairing_is_reported(self):
        calls, messages = self.bluetooth_session(FAIL_CONNECT="all")
        self.assertIn("Connect", calls)
        self.assertIn("profile-unavailable", messages)
        self.assertNotIn("Connected: FIIO", messages)

    def test_bluetooth_reconnect_without_audio_does_not_repeat_pairing(self):
        (self.home / "paired").touch()
        calls, messages = self.bluetooth_session()
        self.assertEqual(calls, ["GetManagedObjects", "RegisterAgent", "Connect",
                                 "UnregisterAgent"], messages)
        self.assertIn("Connected: FIIO", messages)

    def test_night_mode_state_follows_the_gamma_ramp(self):
        self.stub("redshift", 'printf "%s\\n" "$*" >"$HOME/redshift-args"\n')
        self.stub("notify-send", "exit 0\n")
        state = self.home / "night-mode.state"

        result = self.run_script("night-mode", "on", "--temp", "4200")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(state.exists())
        self.assertEqual((self.home / "redshift-args").read_text().strip(), "-O 4200")

        result = self.run_script("night-mode", "toggle")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(state.exists())
        self.assertEqual((self.home / "redshift-args").read_text().strip(), "-x")

        result = self.run_script("night-mode", "toggle")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(state.exists())

    def battery_label(self, capacity, status, profile):
        supply = self.home / "power_supply/BAT0"
        supply.mkdir(parents=True, exist_ok=True)
        (supply / "capacity").write_text(f"{capacity}\n")
        (supply / "status").write_text(f"{status}\n")
        self.stub("busctl", f'echo \'s "{profile}"\'\n')
        env = dict(self.env, POWER_SUPPLY_ROOT=str(self.home / "power_supply"))
        result = subprocess.run([str(ROOT / "bin" / "polybar-battery")], env=env,
                                capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_battery_shows_the_charging_plug_in_balanced_mode(self):
        out = self.battery_label(50, "Charging", "balanced")
        self.assertIn("\uf1e6", out)
        self.assertNotIn("\uf242", out)
        self.assertNotIn("Bal", out)
        self.assertIn("50%", out)

    def test_battery_uses_one_icon_beside_the_percentage(self):
        for status, capacity, balanced in (("Charging", 50, ""),
                                           ("Discharging", 50, ""),
                                           ("Full", 100, "")):
            for profile, icon in (("balanced", balanced), ("performance", ""),
                                  ("power-saver", "")):
                with self.subTest(status=status, profile=profile):
                    out = self.battery_label(capacity, status, profile)
                    self.assertEqual(re.sub(r"%\{[^}]*\}", "", out).strip(),
                                     f"{icon} {capacity}%")

    def test_hdmi_mirrors_at_a_shared_mode(self):
        self.stub("bspc", "exit 0\n")
        self.stub("xrandr", """case "$1" in
--query) cat <<'EOF'
eDP-1 connected primary 2560x1600+1600+0
   2560x1600     180.00*+ 60.00
   1920x1080      60.00
HDMI-1-0 connected 1600x900+0+0
   1600x900      60.00+
   1440x900      74.98 59.89
   1920x1080     60.00 50.00
EOF
;;
*) printf '%s\\n' "$*" >"$HOME/randr-args";;
esac
""")
        result = self.run_script("hdmi", "mirror")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.home / "randr-args").read_text()
        self.assertIn("--output eDP-1 --mode 1920x1080", args)
        self.assertIn("--output HDMI-1-0 --mode 1920x1080", args)
        self.assertNotIn("--scale-from", args)
        self.assertEqual((self.home / "hdmi-_90").read_text().split(), ["2560x1600", "180.00"])

        result = self.run_script("hdmi", "off")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.home / "randr-args").read_text()
        self.assertIn("--output HDMI-1-0 --off", args)
        self.assertIn("--output eDP-1 --mode 2560x1600 --rate 180.00", args)
        self.assertFalse((self.home / "hdmi-_90").exists())

    def test_hdmi_falls_back_to_scaling_without_a_shared_mode(self):
        self.stub("bspc", "exit 0\n")
        self.stub("xrandr", """case "$1" in
--query) cat <<'EOF'
eDP-1 connected primary 2560x1600+0+0
   2560x1600     180.00*+
   1920x1080      60.00
HDMI-1-0 connected 1366x768+0+0
   1366x768      60.00+
EOF
;;
*) printf '%s\\n' "$*" >"$HOME/randr-args";;
esac
""")
        result = self.run_script("hdmi", "mirror", "--common")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.home / "randr-args").exists())
        result = self.run_script("hdmi", "mirror")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.home / "randr-args").read_text()
        self.assertIn("--scale-from 2560x1600", args)
        self.assertIn("--output HDMI-1-0 --mode 1366x768", args)

    def test_hdmi_toggle_follows_the_actual_layout(self):
        self.stub("bspc", "exit 0\n")
        base = """case "$1" in
--query) cat <<'EOF'
eDP-1 connected primary @INTERNAL@
   2560x1600     180.00*+ 60.00
   1920x1080      60.00 50.00
HDMI-1-0 connected @EXTERNAL@
   1600x900      60.00+
   1920x1080     60.00 50.00
EOF
;;
*) printf '%s\\n' "$*" >"$HOME/randr-args";;
esac
"""

        def layout(internal, external):
            return base.replace("@INTERNAL@", internal).replace("@EXTERNAL@", external)

        self.stub("xrandr", layout("2560x1600+0+0", "1600x900+2560+0"))
        result = self.run_script("hdmi", "toggle")
        self.assertEqual(result.returncode, 0, result.stderr)
        args = (self.home / "randr-args").read_text()
        self.assertIn("--output eDP-1 --mode 1920x1080", args)
        self.assertNotIn("--off", args)

        self.stub("xrandr", layout("1920x1080+0+0", "1920x1080+0+0"))
        result = self.run_script("hdmi", "toggle")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--output HDMI-1-0 --off", (self.home / "randr-args").read_text())

    def test_hdmi_watch_mirrors_a_freshly_plugged_screen(self):
        self.stub("bspc", "echo 'monitor_add HDMI-1-0'\n")
        self.stub("hdmi", 'printf "%s\\n" "$*" >"$HOME/hdmi-call"\n')
        self.stub("xrandr", """cat <<'EOF'
eDP-1 connected primary 2560x1600+0+0
   2560x1600     60.00*+
HDMI-1-0 connected 1600x900+0+0
   1600x900      60.00+
EOF
""")
        self.env["HDMI_WATCH_DELAY"] = "0"
        self.env["HDMI_WATCH_ONCE"] = "1"
        result = self.run_script("hdmi-watch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "hdmi-call").read_text().strip(), "mirror")

        self.stub("xrandr", """cat <<'EOF'
eDP-1 connected primary 1440x900+0+0
HDMI-1-0 connected 1440x900+0+0
EOF
""")
        (self.home / "hdmi-call").unlink()
        result = self.run_script("hdmi-watch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "hdmi-call").exists())

    def test_hdmi_watch_restores_the_laptop_mode_on_unplug(self):
        self.stub("bspc", "echo 'monitor_remove HDMI-1-0'\n")
        self.stub("hdmi", 'printf "%s\\n" "$*" >"$HOME/hdmi-call"\n')
        self.stub("xrandr", """cat <<'EOF'
eDP-1 connected primary 1440x900+0+0
HDMI-1-0 disconnected (normal left inverted right x axis y axis)
EOF
""")
        self.env["HDMI_WATCH_DELAY"] = "0"
        self.env["HDMI_WATCH_ONCE"] = "1"
        result = self.run_script("hdmi-watch")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "hdmi-call").read_text().strip(), "off")

    def test_hid_fallback_bounds(self):
        reply = bytearray(17)
        self.assertEqual(hid.parse(reply, 0x17), (0, None, None))
        reply[5] = 51
        self.assertIsNone(hid.parse(reply, 0x17))
        with patch.object(hid, "candidates", return_value=iter(())):
            with self.assertRaises(FileNotFoundError):
                hid.read_battery()

    def test_cancelled_gtk_generation_leaves_the_installed_theme_alone(self):
        themes = self.home / ".themes"
        source = themes / "Dracula"
        target = themes / "Dynamic"
        source.mkdir(parents=True)
        target.mkdir()
        (source / "gtk.css").write_text("#bd93f9")
        (target / "gtk.css").write_text("existing")
        palette = theme.build_palette(250, 0.55)
        with patch.object(theme, "HOME", self.home), \
             patch.object(theme, "CFG", self.home / ".config"), \
             patch.object(theme, "log"):
            theme.apply_gtk(palette, cancelled=lambda: True)
        self.assertEqual((target / "gtk.css").read_text(), "existing")


if __name__ == "__main__":
    unittest.main()
