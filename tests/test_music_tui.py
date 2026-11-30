"""Offline tests for the lyrics renderer: no player, network or X session."""
import importlib.machinery
import importlib.util
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(ROOT / path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    loader.exec_module(module)
    return module


music = load("music_tui", "bin/music-tui")
SGR = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def plain(line):
    return SGR.sub("", line)


class ParseLrcTest(unittest.TestCase):
    def test_plain_lines(self):
        rows = music.parse_lrc(
            "[ar:Someone]\n[00:01.50]first line\n[00:04.00]second line\n"
        )
        self.assertEqual([row[0] for row in rows], [1.5, 4.0])
        self.assertEqual([row[1] for row in rows], ["first line", "second line"])
        self.assertEqual([row[2] for row in rows], [[], []])

    def test_empty_stamp_is_a_boundary(self):
        rows = music.parse_lrc("[00:01.00]sing\n[00:05.00]\n[00:09.00]again\n")
        self.assertEqual([row[1] for row in rows], ["sing", "", "again"])

    def test_word_stamps(self):
        rows = music.parse_lrc(
            "[00:10.00]<00:10.00>Hello <00:10.50>big <00:11.20>world\n"
        )
        self.assertEqual(rows[0][1], "Hello big world")
        self.assertEqual(
            [word for _, word in rows[0][2]], ["Hello", "big", "world"]
        )
        self.assertEqual([time for time, _ in rows[0][2]], [10.0, 10.5, 11.2])

    def test_repeated_stamp_moves_its_word_timing(self):
        rows = music.parse_lrc(
            "[00:01.00][00:21.00]<00:01.00>la <00:01.40>la\n"
        )
        self.assertEqual([row[0] for row in rows], [1.0, 21.0])
        self.assertEqual([time for time, _ in rows[1][2]], [21.0, 21.4])

    def test_positive_offset_shows_lyrics_earlier(self):
        rows = music.parse_lrc("[offset:+500]\n[00:10.00]<00:10.00>word\n")
        self.assertAlmostEqual(rows[0][0], 9.5)
        self.assertAlmostEqual(rows[0][2][0][0], 9.5)


class TimingTest(unittest.TestCase):
    def test_syllables(self):
        self.assertEqual(music.syllables("I"), 1)
        self.assertEqual(music.syllables("beautiful"), 3)
        self.assertEqual(music.syllables("Жизнь"), 1)
        self.assertEqual(music.syllables("跳"), 1)

    def test_long_word_gets_more_time(self):
        rows = music.parse_lrc("[00:00.00]I am beautiful\n[00:06.00]next\n")
        words = music.word_schedule(rows, 10)
        spans = {word: end - start for start, end, word, _ in words}
        self.assertGreater(spans["beautiful"], spans["I"])
        self.assertGreater(spans["beautiful"], spans["am"])

    def test_word_stamps_are_used_when_present(self):
        rows = music.parse_lrc(
            "[00:01.00]<00:01.00>one <00:01.75>two\n[00:04.00]next\n"
        )
        words = music.word_schedule(rows, 10)
        self.assertAlmostEqual(words[0][0], 1.0)
        self.assertAlmostEqual(words[1][0], 1.75)
        self.assertAlmostEqual(words[0][1], 1.75)

    def test_line_span_is_capped(self):
        rows = music.parse_lrc("[00:00.00]hold\n[01:00.00]later\n")
        words = music.word_schedule(rows, 120)
        self.assertLessEqual(words[0][1] - words[0][0], 1.5)


class GroupTest(unittest.TestCase):
    def test_short_words_pair_up(self):
        words = [
            (1.0, 1.5, "Hold", 0),
            (1.5, 2.0, "on", 0),
            (3.0, 3.5, "another", 0),
            (3.5, 4.0, "verylongword", 1),
        ]
        shown = music.groups(words)
        self.assertEqual(len(shown[0][2]), 2)
        self.assertEqual([part[2] for part in shown[0][2]], ["Hold", "on"])
        self.assertEqual(len(shown[1][2]), 1)

    def test_cjk_chunks_never_pair(self):
        words = [(0.0, 0.5, "こんにち", 0), (0.5, 1.0, "はち", 0)]
        shown = music.groups(words)
        self.assertEqual([len(group[2]) for group in shown], [1, 1])

    def test_short_pause_holds_the_phrase(self):
        words = [(1.0, 2.0, "one", 0), (3.0, 3.5, "two", 1)]
        shown = music.groups(words)
        self.assertEqual(shown[0][1], 3.0)

    def test_long_pause_clears(self):
        words = [(1.0, 2.0, "one", 0), (9.0, 9.5, "two", 1)]
        shown = music.groups(words)
        self.assertEqual(shown[0][1], 2.0)


class StylesTest(unittest.TestCase):
    parts = ((1.0, 2.0, "one"), (2.0, 3.0, "two"))

    def test_whole_phrase_is_visible_before_the_first_word(self):
        self.assertEqual(music.styles_at(self.parts, 0.5), [1, 1])

    def test_first_word_is_lit_second_faint(self):
        self.assertEqual(music.styles_at(self.parts, 1.2), [2, 1])

    def test_highlight_moves_to_the_second_word(self):
        self.assertEqual(music.styles_at(self.parts, 2.4), [1, 2])

    def test_hold_keeps_the_last_word_lit(self):
        self.assertEqual(music.styles_at(self.parts, 4.0), [1, 2])


class LevelsTest(unittest.TestCase):
    def test_parse_levels(self):
        self.assertEqual(music.parse_levels("0;12;100;\n"), [0.0, 12.0, 100.0])
        self.assertEqual(music.parse_levels("junk"), [])

    def test_resample_down_and_up(self):
        values = [0, 10, 20, 30, 40, 50, 60, 70]
        self.assertEqual(len(music.resample(values, 4)), 4)
        self.assertEqual(music.resample(values, 4)[0], 10)
        self.assertEqual(len(music.resample(values, 8)), 8)
        self.assertEqual(music.resample(values, 8)[-1], 70)
        self.assertEqual(music.resample([], 4), [])

    def test_idle_levels_are_in_range(self):
        values = music.idle_levels(32, 12.3)
        self.assertEqual(len(values), 32)
        self.assertTrue(all(0 <= value <= 100 for value in values))
        self.assertGreater(max(values), 5)


class BandsTest(unittest.TestCase):
    def test_missing_cava_is_survivable(self):
        bands = music.Bands()
        with patch.object(music.shutil, "which", return_value=None):
            bands.ensure()
        self.assertEqual(bands.read(), ())
        bands.stop()


class SpectrumTest(unittest.TestCase):
    def test_rows_fit_the_window(self):
        lines = music.Spectrum().draw([50] * 64, 120, 30, 1.0)
        self.assertTrue(lines)
        self.assertLessEqual(len(lines), 30)
        for line in lines:
            self.assertLessEqual(len(music.ESCAPE.sub("", line)), 120)

    def test_the_spectrum_fills_the_window(self):
        lines = music.Spectrum().draw([50] * 64, 200, 30, 1.0)
        self.assertGreaterEqual(max(len(line.rstrip()) for line in lines), 160)
        self.assertEqual(len(lines), int(30 * 0.70))

    def test_quiet_bands_are_lifted(self):
        spectrum = music.Spectrum()
        lines = []
        for step in range(10):
            lines = spectrum.draw([12] * 64, 120, 30, 1.0 + step / 20)
        drawn = sum("█" in line or "▄" in line for line in lines)
        self.assertGreaterEqual(drawn, len(lines) // 4)

    def test_bars_are_drawn(self):
        lines = music.Spectrum().draw([100] * 64, 120, 30, 1.0)
        self.assertIn("\u2588", "".join(lines))

    def test_silence_falls_back_to_the_wave(self):
        spectrum = music.Spectrum()
        spectrum.draw([0] * 64, 120, 30, 1.0)
        lines = spectrum.draw([0] * 64, 120, 30, 3.0)
        self.assertIn("\u2588", "".join(lines))

    def test_tiny_window_is_skipped(self):
        self.assertEqual(music.Spectrum().draw([50] * 64, 10, 4, 0.0), [])


class IdleTest(unittest.TestCase):
    def test_frames_decode(self):
        frames = music.idle_frames()
        self.assertEqual(len(frames), 24)
        width, height = music.IDLE_GRID
        stride = (width * height + 7) // 8
        self.assertTrue(all(len(frame) == stride for frame in frames))

    def test_art_fits_the_window(self):
        frames = music.idle_art(120, 30)
        self.assertEqual(len(frames), 24)
        for lines in frames[:2]:
            self.assertTrue(lines)
            self.assertLessEqual(len(lines), 30)
            for line in lines:
                self.assertEqual(len(line), 120)

    def test_the_smiley_moves(self):
        frames = music.idle_art(120, 30)
        self.assertNotEqual(frames[0], frames[len(frames) // 2])

    def test_tiny_windows_still_draw(self):
        frames = music.idle_art(40, 10)
        self.assertTrue(frames)
        self.assertLessEqual(len(frames[0]), 10)
        self.assertTrue(all(len(line) == 40 for line in frames[0]))

    def test_ink_is_drawn(self):
        joined = "".join(music.idle_art(120, 30)[0])
        self.assertIn("\u2588", joined)

    def test_broken_data_is_survivable(self):
        with patch.object(music, "IDLE_DATA", "not base64!"):
            music.idle_frames.cache_clear()
            self.assertEqual(music.idle_frames(), ())
        music.idle_frames.cache_clear()


class FitTest(unittest.TestCase):
    def test_escapes_are_not_counted_as_cells(self):
        line = "ab\x1b[2mcd\x1b[22m\x1b[39mef"
        self.assertEqual(music.fit(line, 4), "ab\x1b[2mcd" + music.RESET)

    def test_short_line_is_untouched(self):
        line = "\x1b[2mab"
        self.assertEqual(music.fit(line, 10), line)


class LyricsAtTest(unittest.TestCase):
    def test_groups_and_starts(self):
        lyrics = music.Lyrics()
        shown = (((1.0, 2.0, ((1.0, 2.0, "hi"),)),), (1.0,))
        lyrics.ready = shown
        self.assertEqual(lyrics.at(1.5), 0)
        self.assertEqual(lyrics.at(0.5), -1)
        self.assertEqual(lyrics.at(5.0), -1)


@unittest.skipUnless(music.has_fonts(), "no bitmap font available")
class ArtTest(unittest.TestCase):
    def test_single_word_matches_the_plain_renderer(self):
        old = music.art("Hello", 80, 24)
        new = music.styled_art(["Hello"], [music.STYLE_NOW], 80, 24)
        self.assertEqual([line.rstrip() for line in plain("\n".join(new)).splitlines()],
                         [line.rstrip() for line in old])

    def test_sung_words_are_faint(self):
        lines = music.styled_art(
            ["Hello", "world"], [music.STYLE_DIM, music.STYLE_NOW], 120, 24
        )
        self.assertTrue(lines)
        self.assertIn(music.SGR_DIM, "\n".join(lines))

    def test_width_never_exceeds_the_terminal(self):
        for columns in (20, 60, 120):
            for line in music.styled_art(
                ["Jumping", "jacks"], [music.STYLE_DIM, music.STYLE_NOW],
                columns, 24,
            ):
                self.assertLessEqual(len(plain(line)), columns)

    def test_last_letter_survives_the_width_limit(self):
        lines = music.styled_art(
            ["the", "cheese"], [music.STYLE_NOW, music.STYLE_DIM], 120, 30
        )
        for line in lines:
            visible = music.ESCAPE.sub("", line)
            self.assertEqual(len(music.ESCAPE.sub("", music.fit(line, 120))),
                             len(visible))

    def test_one_word_has_no_faint_codes(self):
        lines = music.styled_art(["Hello"], [music.STYLE_NOW], 80, 24)
        self.assertNotIn(music.SGR_DIM, "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
