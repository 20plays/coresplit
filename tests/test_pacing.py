"""Frame pacing: the Vulkan layer between a stand-in game and a stand-in AI.

Runs on Mesa's software driver, so no graphics card is needed. The checks go by
what the layer counted instead of by the clock, because test machines stutter.
"""

import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import pacing

PROBE = ROOT / "tests/pace"


def software_driver():
    for folder in ("/usr/share/vulkan/icd.d", "/etc/vulkan/icd.d"):
        for name in sorted(Path(folder).glob("lvp_icd*.json")):
            return name
    return None


class SharedFile(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.shared = pacing.Shared(Path(self.folder.name) / "shared")
        self.addCleanup(self.shared.close)

    def game(self, slot=0, frames=0, seen=None, times=()):
        at = pacing._HEAD.size + pacing.SLOTS * pacing.AI_SIZE + slot * pacing.GAME_SIZE
        seen = time.monotonic_ns() if seen is None else seen
        pacing._GAME.pack_into(self.shared._map, at, 7 + slot, seen, 0, 16_000_000, 0, frames, 0, 1, 42, b"game")
        for n, us in times:
            place = at + pacing._GAME.size + 4 * (n % pacing.FRAME_RING)
            self.shared._map[place:place + 4] = us.to_bytes(4, sys.byteorder)

    def test_starts_empty_and_switched_on(self):
        self.assertFalse(self.shared.off)
        self.assertEqual((self.shared.games(), self.shared.ais()), ([], []))

    def test_only_games_that_are_drawing(self):
        self.game(0)
        self.game(1, seen=time.monotonic_ns() - 2 * pacing.GAME_STALE)
        self.assertEqual([game["slot"] for game in self.shared.games()], [0])

    def test_frame_times_wrap_around(self):
        ring = pacing.FRAME_RING
        self.game(frames=ring + 2, times=[(ring - 1, 1000), (ring, 2000), (ring + 1, 3000)])
        self.assertEqual(self.shared.frame_times(0, ring - 1, ring + 2), [1.0, 2.0, 3.0])
        self.assertLess(len(self.shared.frame_times(0, 0, ring * 3)), ring)

    def test_summary(self):
        result = pacing.summarise([10.0] * 99 + [50.0])
        self.assertAlmostEqual(result["low"], 20)
        self.assertEqual(result["worst_ms"], 50)
        self.assertAlmostEqual(result["fps"], 1000 / 10.4)

    def test_a_link_is_not_followed(self):
        link = Path(self.folder.name) / "link"
        link.symlink_to(Path(self.folder.name) / "elsewhere")
        with self.assertRaises(OSError):
            pacing.Shared(link)

    def test_comparison_puts_the_switch_back(self):
        for before in (False, True):
            self.shared.off = before
            with mock.patch.object(pacing, "measure", side_effect=pacing.PaceError("gone")), \
                    mock.patch.object(pacing.time, "sleep"), self.assertRaises(pacing.PaceError):
                pacing.compare(self.shared, 1, say=lambda _: None)
            self.assertEqual(self.shared.off, before)


class Command(unittest.TestCase):
    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pacing.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_help_and_mistakes(self):
        self.assertEqual(self.run_main("help")[0], 0)
        for wrong in (["nonsense"], ["run"], ["on", "now"], ["test", "zero"], ["test", "0"], ["test", "nan"]):
            self.assertEqual(self.run_main(*wrong)[0], 2, wrong)

    def test_run_needs_the_setup(self):
        with mock.patch.object(pacing, "is_set_up", return_value=False):
            code, _, err = self.run_main("run", "llama-server", "--port", "1")
        self.assertEqual(code, 1)
        self.assertIn("pace setup", err)

    def test_options_of_the_ai_program_are_passed_on(self):
        import coresplit
        with mock.patch.object(pacing, "is_set_up", return_value=True), \
                mock.patch.object(pacing.os, "execvpe", side_effect=FileNotFoundError(2, "missing")) as start, \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(coresplit.main(["coresplit", "pace", "run", "llama-server", "--help", "-ngl", "99"]), 1)
        program, args, env = start.call_args.args
        self.assertEqual((program, args), ("llama-server", ["llama-server", "--help", "-ngl", "99"]))
        self.assertEqual((env["CORESPLIT_PACE"], env["CORESPLIT_PACE_ROLE"]), ("1", "ai"))

    def test_own_piece_size_wins(self):
        self.assertEqual(pacing.ai_environment({"GGML_VK_MAX_NODES_PER_SUBMIT": "3"})["GGML_VK_MAX_NODES_PER_SUBMIT"],
                         "3")

    def test_a_missing_compiler_is_explained(self):
        with mock.patch.object(pacing.shutil, "which", return_value=None), \
                self.assertRaisesRegex(pacing.PaceError, "compiler"):
            pacing.build(Path("/nonexistent/x.so"))

    def test_layout_matches_the_layer(self):
        source = (ROOT / "src/pace/coresplit_pace.c").read_text()
        for name, value in (("PACE_VERSION", pacing.VERSION), ("SLOTS", pacing.SLOTS),
                            ("FRAME_RING", pacing.FRAME_RING)):
            self.assertRegex(source, rf"#define {name} {value}\b")


@unittest.skipUnless(software_driver() and shutil.which("cc") and Path("/usr/include/vulkan/vk_layer.h").exists(),
                     "needs a C compiler, the Vulkan headers and Mesa's software driver")
class Layer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        folder = Path(cls.folder.name)
        library = pacing.build(folder / "layer.so")
        cls.probe = folder / "probe"
        subprocess.run(["cc", "-std=c11", "-O2", "-o", cls.probe, PROBE / "probe.c", "-lvulkan"], check=True)
        layers = folder / "vulkan/implicit_layer.d"
        layers.mkdir(parents=True)
        (layers / "pace.json").write_text(pacing.manifest(library))

    def setUp(self):
        fd, name = tempfile.mkstemp(prefix="coresplit-test-", dir="/dev/shm")
        os.close(fd)
        self.addCleanup(os.unlink, name)
        self.shared = pacing.Shared(Path(name))
        self.addCleanup(self.shared.close)
        self.env = dict(os.environ, VK_DRIVER_FILES=str(software_driver()), VK_ICD_FILENAMES=str(software_driver()),
                        XDG_DATA_HOME=self.folder.name, CORESPLIT_PACE_FILE=name, CORESPLIT_PACE="1",
                        LP_NUM_THREADS="2", PROBE_ROUNDS_PER_MS="10")

    def start(self, *args, **extra):
        process = subprocess.Popen([self.probe, *map(str, args)], env={**self.env, **extra}, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def tidy():
            if process.poll() is None:
                process.kill()
            process.communicate()
        self.addCleanup(tidy)
        return process

    def start_ai(self, *args, **extra):
        return self.start("ai", *args, CORESPLIT_PACE_ROLE="ai", **extra)

    def finish(self, process):
        out, err = process.communicate(timeout=30)
        self.assertEqual((process.returncode, err), (0, ""))
        return json.loads(out)

    def wait_for(self, what, seconds=10):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            if result := what():
                return result
            time.sleep(0.02)
        self.fail("timed out")

    def paced(self):
        return sum(ai["paced"] for ai in self.shared.ais())

    def test_the_ai_works_between_frames(self):
        game = self.start("game", 4, 60, 3)
        self.wait_for(self.shared.games)
        ai = self.start_ai(2, 16, 0.2)
        self.wait_for(lambda: self.paced() > 200)
        [seen], [drawing] = self.shared.ais(), self.shared.games()
        self.assertEqual((seen["name"], drawing["name"]), ("probe", "probe"))
        self.assertLess(drawing["period_ms"], 17)
        self.assertGreater(seen["gap_ns"], 5 * seen["outside_ns"])
        self.assertLess(seen["overruns"], seen["paced"] / 5)
        self.assertGreater(self.finish(ai)["pieces"], 200)
        self.assertGreater(self.finish(game)["frames"], 100)

    def test_without_a_game_nothing_is_held_back(self):
        ai = self.start_ai(1, 16, 0.2)
        self.wait_for(lambda: self.shared.ais() and self.shared.ais()[0]["pieces"] > 100)
        self.assertEqual(self.paced(), 0)
        self.finish(ai)

    def test_a_game_that_needs_the_whole_card_keeps_it(self):
        game = self.start("game", 4, 2000, 8)
        self.wait_for(self.shared.games)
        ai = self.start_ai(2, 16, 0.2)
        first = self.wait_for(lambda: self.paced() > 5 and self.shared.ais()[0])
        began = time.monotonic_ns()
        time.sleep(1)
        after = self.shared.ais()[0]
        lasted = time.monotonic_ns() - began
        used = sum(after[key] - first[key] for key in ("gap_ns", "outside_ns"))
        self.assertGreater(after["paced"], first["paced"], "the AI must not stop entirely")
        self.assertLess(used, lasted * 0.15)
        self.finish(ai)
        self.finish(game)

    def test_a_piece_longer_than_any_gap_still_runs(self):
        self.start("game", 20, 60, 3)
        self.wait_for(self.shared.games)
        ai = self.start_ai(2, 1, 25)
        self.wait_for(lambda: self.paced() >= 3)
        self.finish(ai)

    def test_one_slow_piece_does_not_hold_up_the_rest(self):
        self.start("game", 20, 60, 3)
        self.wait_for(self.shared.games)
        self.start_ai(20, 16, 0.2, PROBE_STALL_MS="1500")
        self.wait_for(lambda: self.paced() > 0 and self.shared.ais()[0]["largest_ns"] > 500e6)
        old = self.paced()
        # Before this was handled, the next pieces came about 30 seconds apart.
        self.wait_for(lambda: self.paced() > old + 200, seconds=6)

    def test_a_game_that_dies_or_freezes_lets_the_ai_go(self):
        for number in (signal.SIGSTOP, signal.SIGKILL):
            with self.subTest(number.name):
                game = self.start("game", 20, 60, 3)
                self.wait_for(self.shared.games)
                ai = self.start_ai(20, 16, 0.2)
                before = self.paced()
                self.wait_for(lambda before=before: self.paced() > before + 50)
                game.send_signal(number)
                self.wait_for(lambda: not self.shared.games())
                time.sleep(0.1)
                mine = lambda ai=ai: next(a for a in self.shared.ais() if a["pid"] == ai.pid)
                old = mine()
                self.wait_for(lambda old=old, mine=mine: mine()["pieces"] > old["pieces"] + 100)
                self.assertEqual(mine()["paced"], old["paced"])
                game.kill()
                ai.kill()
                ai.wait()

    def test_switching_off_and_on_while_running(self):
        self.start("game", 20, 60, 3)
        self.wait_for(self.shared.games)
        self.start_ai(20, 16, 0.2)
        self.wait_for(lambda: self.paced() > 50)
        self.shared.off = True
        time.sleep(0.3)
        old = self.shared.ais()[0]
        self.wait_for(lambda: self.shared.ais()[0]["pieces"] > old["pieces"] + 50)
        self.assertEqual(self.paced(), old["paced"])
        self.shared.off = False
        self.wait_for(lambda: self.paced() > old["paced"] + 50)

    def test_comparison(self):
        self.start("game", 30, 60, 3)
        self.wait_for(self.shared.games)
        self.start_ai(30, 16, 0.2)
        self.wait_for(lambda: self.paced() > 20)
        off, on = pacing.compare(self.shared, 1, say=lambda _: None)
        for result in (off, on):
            self.assertGreater(result["fps"], 20)
            self.assertLessEqual(result["low"], result["fps"])
            self.assertGreater(result["pieces"], 0)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            pacing.print_comparison(off, on)
            pacing.print_status(self.shared)
        self.assertRegex(out.getvalue(), r"AI speed +100% +\d+%")
        self.assertRegex(out.getvalue(), r"between frames +\d+% of its work")

    def test_killed_ai_makes_room_for_the_next(self):
        for _ in range(pacing.SLOTS + 1):
            ai = self.start_ai(20, 4, 0.2)
            self.wait_for(lambda ai=ai: any(a["pid"] == ai.pid for a in self.shared.ais()))
            ai.kill()
            ai.wait()
        self.assertEqual(self.shared.ais(), [])

    def test_a_useless_shared_file_changes_nothing(self):
        broken = {"CORESPLIT_PACE_FILE": "/nonexistent/file"}
        for process in (self.start("game", 1, 60, 1, **broken), self.start_ai(1, 4, 0.2, **broken)):
            out, err = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0)
            self.assertIn("frames are not paced", err)
            self.assertTrue(json.loads(out))

    def test_silly_settings_are_reported(self):
        ai = self.start_ai(0.2, 1, 0.1, CORESPLIT_PACE_SHARE="lots")
        _, err = ai.communicate(timeout=30)
        self.assertEqual(ai.returncode, 0)
        self.assertTrue(re.search(r"CORESPLIT_PACE_SHARE=lots is not between 0 and 100; using 5", err))


if __name__ == "__main__":
    unittest.main()
