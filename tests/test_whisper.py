"""Offline regressions for the X11 dictation controller."""

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import runpy
import struct
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import wave


SCRIPT = Path(__file__).resolve().parents[1] / "bin/whisper-type"
WHISPER = runpy.run_path(str(SCRIPT))["main"].__globals__
TEXT = "Ёжик — Hello! №42 «кавычки» @#$%^&*()[]{} /\\ +-= 🐧"


class Dictation(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)

    def wav(self, amplitude=200, rate=16000):
        path = self.home / "recording.wav"
        with wave.open(str(path), "wb") as audio:
            audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            audio.writeframes(struct.pack("<hh", amplitude, -amplitude) * 2500)
        return path

    def test_audio_validation(self):
        WHISPER["validate_wav"](self.wav())
        error = WHISPER["DictationError"]
        with self.assertRaisesRegex(error, "Silence"):
            WHISPER["validate_wav"](self.wav(0))
        with self.assertRaisesRegex(error, "16 kHz"):
            WHISPER["validate_wav"](self.wav(rate=44100))
        path = self.wav()
        path.write_bytes(path.read_bytes()[:-2])
        with self.assertRaisesRegex(error, "incomplete"):
            WHISPER["validate_wav"](path)

    def test_timed_out_child_is_reaped_even_if_it_ignores_term(self):
        marker = self.home / "pid"
        code = ("import os, signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(15)")
        start = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            WHISPER["bounded"]([sys.executable, "-c", code], 0.35)
        self.assertLess(time.monotonic() - start, 3)
        with self.assertRaises(ProcessLookupError):
            os.kill(int(marker.read_text()), 0)

    def test_gpu_timeout_or_error_falls_back_with_cuda_masked(self):
        for failure in (subprocess.TimeoutExpired("gpu", 75),
                        SimpleNamespace(returncode=1, stderr=b"CUDA unavailable")):
            with self.subTest(failure=failure):
                run = Mock(side_effect=[failure, SimpleNamespace(returncode=0, stdout=TEXT.encode())])
                with patch.dict(WHISPER, bounded=run, notify=Mock()), redirect_stderr(io.StringIO()), \
                     patch.dict(os.environ, CUDA_VISIBLE_DEVICES="0"):
                    result = WHISPER["transcribe"]("gpu", self.wav(), Path(sys.executable), "ru")
                self.assertEqual(result, ("cpu", TEXT))
                self.assertEqual([item.args[0][-3] for item in run.call_args_list], ["gpu", "cpu"])
                self.assertEqual([item.args[0][-1] for item in run.call_args_list], ["ru", "ru"])
                self.assertEqual(run.call_args_list[1].kwargs["env"]["CUDA_VISIBLE_DEVICES"], "")
                self.assertEqual(run.call_args_list[1].kwargs["env"]["HF_HUB_OFFLINE"], "1")

    def test_engine_parameters_and_lazy_result(self):
        for mode, device, compute, language in (
                ("cpu", "cpu", "int8", "auto"), ("gpu", "cuda", "float16", "ru"),
                ("gpu", "cuda", "float16", "en")):
            with self.subTest(mode=mode):
                fake = Mock()
                consumed = Mock()

                def segments():
                    consumed()
                    yield SimpleNamespace(text=TEXT)

                fake.return_value.transcribe.return_value = segments(), None
                check = Mock()
                samples = object()
                stdout = io.StringIO()
                with patch.dict(sys.modules, faster_whisper=SimpleNamespace(WhisperModel=fake)), \
                     patch.dict(WHISPER, cuda_devices=check, engine_audio=Mock(return_value=samples)), \
                     redirect_stdout(stdout), \
                     patch.dict(os.environ, CUDA_VISIBLE_DEVICES="0"):
                    WHISPER["engine_cli"](["transcribe", mode, str(self.wav()), language])
                    self.assertEqual(os.environ["CUDA_VISIBLE_DEVICES"], "" if mode == "cpu" else "0")
                fake.assert_called_once()
                self.assertEqual(fake.call_args.args[0], WHISPER["MODELS"][mode])
                self.assertEqual(fake.call_args.kwargs["device"], device)
                self.assertEqual(fake.call_args.kwargs["compute_type"], compute)
                self.assertTrue(fake.call_args.kwargs["local_files_only"])
                self.assertIs(fake.return_value.transcribe.call_args.args[0], samples)
                self.assertEqual(fake.return_value.transcribe.call_args.kwargs["language"],
                                 None if language == "auto" else language)
                self.assertEqual(fake.return_value.transcribe.call_args.kwargs["multilingual"],
                                 language == "auto")
                self.assertEqual(check.call_count, mode == "gpu")
                consumed.assert_called_once()
                self.assertEqual(stdout.getvalue(), TEXT)

    def test_focus_change_copies_text_without_injecting_a_keystroke(self):
        copy, key = Mock(), Mock()
        with patch.dict(WHISPER, active_window=Mock(return_value="other"),
                        xwrite=copy, bounded=key):
            self.assertFalse(WHISPER["paste"](TEXT, "original", "auto", True))
        copy.assert_called_once_with("clipboard", TEXT.encode())
        key.assert_not_called()

    def fake_desktop(self):
        commands = self.home / "bin"
        commands.mkdir()
        env = dict(os.environ, HOME=str(self.home), XDG_RUNTIME_DIR=str(self.home),
                   XDG_DATA_HOME=str(self.home), PATH=f"{commands}:{os.environ['PATH']}",
                   CUDA_VISIBLE_DEVICES="0")

        def stub(path, code):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"#!{sys.executable}\n" + code, encoding="utf-8")
            path.chmod(0o755)

        stub(commands / "ffmpeg", """
import os, signal, struct, sys, time, wave
from pathlib import Path
def finish(*_):
    with wave.open(sys.argv[-1], "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack("<hh", 200, -200) * 2500)
    sys.exit(255)
signal.signal(signal.SIGINT, finish)
Path(os.environ["HOME"], "recorder.pid").write_text(str(os.getpid()))
time.sleep(30)
""")
        stub(commands / "xdotool", """
import os, sys
from pathlib import Path
if sys.argv[1] == "getactivewindow":
    print(1234)
else:
    Path(os.environ["HOME"], "paste-key").write_text(sys.argv[-1])
""")
        stub(commands / "xprop", 'print(\'WM_CLASS(STRING) = "Alacritty", "Alacritty"\')\n')
        stub(commands / "xclip", """
import os, sys
from pathlib import Path
if "-in" in sys.argv:
    Path(os.environ["HOME"], "clipboard").write_bytes(sys.stdin.buffer.read())
""")
        stub(commands / "notify-send", "pass\n")
        stub(self.home / "whisper/venv/bin/python", f"""
import os, sys
from pathlib import Path
assert sys.argv[-3] == "cpu" and sys.argv[-1] == "ru" and os.environ["CUDA_VISIBLE_DEVICES"] == ""
Path(os.environ["HOME"], "backend").write_text(sys.argv[-3])
print({TEXT!r})
""")
        return env

    def start_recording(self):
        env = self.fake_desktop()
        controller = subprocess.Popen([str(SCRIPT), "--cpu"], env=env, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.PIPE)
        self.addCleanup(controller.stderr.close)

        def cleanup():
            if controller.poll() is None:
                controller.terminate()
                controller.wait(timeout=5)

        self.addCleanup(cleanup)
        deadline = time.monotonic() + 4
        marker = self.home / "recorder.pid"
        while not marker.exists() or not marker.read_text():
            self.assertLess(time.monotonic(), deadline, "recorder did not start")
            time.sleep(0.02)
        return controller, env, int(marker.read_text())

    def assert_clean(self, pid):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        directory = self.home / "whisper-dictation"
        self.assertFalse((directory / "stop").exists())
        self.assertFalse(list(directory.glob("audio-*")))

    def test_second_hotkey_stops_and_finalizes_same_recording(self):
        controller, env, pid = self.start_recording()
        subprocess.run([str(SCRIPT), "--gpu"], env=env, check=True, timeout=5)
        self.assertEqual(controller.wait(timeout=5), 0, controller.stderr.read().decode())
        self.assertEqual((self.home / "backend").read_text(), "cpu")
        self.assertEqual((self.home / "clipboard").read_bytes(), TEXT.encode())
        self.assertEqual((self.home / "paste-key").read_text(), "ctrl+shift+v")
        self.assert_clean(pid)

    def test_terminate_cancels_recording_and_cleans_private_files(self):
        controller, _, pid = self.start_recording()
        controller.terminate()
        self.assertEqual(controller.wait(timeout=5), 143)
        self.assertFalse((self.home / "backend").exists())
        self.assert_clean(pid)


if __name__ == "__main__":
    unittest.main()
