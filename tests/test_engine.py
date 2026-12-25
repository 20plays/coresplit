"""The engine, on real processes. Its view of /proc is limited to children of
the test, so nothing else on the machine is touched."""

import json
import os
import subprocess
import sys
import unittest
from unittest import mock

from support import (
    APPS,
    STEAM_CLIENT,
    Child,
    eng,
    proc,
    ryzen_9900x,
    steam_game,
    table,
    wait_for,
)

ALL = frozenset(os.sched_getaffinity(0))
GAME = frozenset(sorted(ALL)[: len(ALL) // 2])
REST = ALL - GAME
IDLE = 3


def paper_engine(mode, **settings):
    """An engine that only plans; nothing here is pinned for real."""
    engine = eng.Engine(eng.Config(settings), topo=ryzen_9900x())
    engine._state.mode = mode
    return engine


def plan(engine, procs, polls=3):
    for step in range(polls):
        engine._state.game = engine._detector.update(procs, 1000.0 + step)
    engine._find_trees(procs)
    return engine._plan(procs)


class Planning(unittest.TestCase):
    def setUp(self):
        self.game = steam_game(200, "The Finals", 7)
        self.others = [
            STEAM_CLIENT,
            proc(400, "claude"), proc(401, "bash", 400), proc(402, "chrome", 401),
            proc(410, "firefox"), proc(420, "pipewire"), proc(430, "plasmashell"),
            proc(440, "sshd", uid=12345),
        ]
        self.procs = table(*self.game, *self.others)

    def roles(self, mode, **settings):
        return {pid: item.role for pid, item in plan(paper_engine(mode, **settings), self.procs).items()}

    def test_hard_moves_everything_but_the_game_and_the_desktop(self):
        self.assertEqual(self.roles("hard"), {
            200: "game", 201: "game", 202: "game", 203: "game", 420: "game",
            100: "test", 400: "test", 401: "test", 402: "test", 410: "test"})

    def test_smart_moves_agents_and_what_they_start(self):
        self.assertEqual(self.roles("smart"), {
            200: "game", 201: "game", 202: "game", 203: "game",
            400: "test", 401: "test", 402: "test"})

    def test_boost_pins_nothing(self):
        plans = plan(paper_engine("boost"), self.procs)
        self.assertEqual({item.mask for item in plans.values()}, {None})
        self.assertEqual({pid for pid, item in plans.items() if item.role == "yield"},
                         {100, 400, 401, 402, 410})

    def test_boost_waits_for_a_game(self):
        self.procs = table(*self.others)
        self.assertEqual(self.roles("boost"), {})

    def test_priority_can_be_turned_off(self):
        plans = plan(paper_engine("hard", game_priority=False), self.procs)
        self.assertEqual({(item.nice, item.idle_io) for item in plans.values()}, {(None, False)})

    def test_two_games_get_their_own_cores_and_follow_the_player(self):
        def both(one, two):
            return table(*steam_game(200, "Dying Light", 1, one), *steam_game(300, "The Finals", 2, two))
        engine = paper_engine("hard")
        plans = plan(engine, both(50, 1))
        first, second = plans[203], plans[303]
        self.assertFalse(first.mask & second.mask)
        self.assertEqual(first.mask | second.mask, engine.game_mask)
        self.assertEqual((first.nice, second.nice), (eng.GAME_NICE, eng.BACKGROUND_NICE))
        for _ in range(3):
            plans = plan(engine, both(1, 400), polls=1)
        self.assertEqual(engine._state.game.name, "The Finals")
        self.assertEqual((plans[203].nice, plans[303].nice), (eng.BACKGROUND_NICE, eng.GAME_NICE))


class Classifying(unittest.TestCase):
    def reason(self, *args, **kwargs):
        return eng.WorkClassifier(eng.Config()).reason(proc(1, *args, **kwargs))

    def test_work(self):
        self.assertTrue(self.reason("cargo"))
        self.assertTrue(self.reason("python3", argv=["python3", "-m", "pytest", "-q"]))
        self.assertTrue(self.reason("bash", argv=["bash", "./node_modules/.bin/vitest"]))
        for unit in ("app-code-123.scope", "app-code@1f.service", "app-flatpak-ai.opencode.desktop-9.scope"):
            with self.subTest(unit):
                self.assertTrue(self.reason("x", cgroup=f"{APPS}/{unit}"))

    def test_not_work(self):
        self.assertFalse(self.reason("kate", argv=["kate", "make", "/home/u/node"]))
        self.assertFalse(self.reason("less", argv=["less", "unittest.log"]))
        self.assertFalse(self.reason("x", cgroup=f"{APPS}/app-codecs-1.scope"))
        self.assertFalse(self.reason("heroic", cgroup=f"{APPS}/app-com.heroicgameslauncher.hgl@1.service"))


@unittest.skipIf(len(ALL) < 2, "needs two CPUs")
class RealProcesses(unittest.TestCase):
    """What was changed, on which threads, and that all of it comes back."""

    # A worker that starts a process of its own a second into its life.
    SPAWNS = ("import subprocess; time.sleep(1); "
              "print(subprocess.Popen(['sleep', '30']).pid, flush=True)")

    def setUp(self):
        self.watched = set()
        self.start_worker()
        self.engine = self.make_engine()

    def start_worker(self, code=""):
        self.worker = Child(code)
        self.addCleanup(self.worker.close)
        self.watched = {self.worker.pid}

    def make_engine(self):
        cfg = eng.Config({"game_cpus": eng.format_cpulist(GAME), "test_cpus": eng.format_cpulist(REST)})
        cfg.save = lambda: None
        engine = eng.Engine(cfg)
        scan = engine._scanner.scan
        engine._scanner.scan = lambda: {
            pid: item for pid, item in scan().items() if pid in self.watched or item.ppid in self.watched}
        self.addCleanup(engine._release_all)
        return engine

    def run_mode(self, mode):
        self.engine._set_mode(mode)
        self.engine._tick()

    def assertUntouched(self, child):
        self.assertEqual(child.affinities(), {ALL})
        self.assertEqual(child.nices(), {0})
        self.assertNotIn(IDLE, child.ioprio_classes())

    def test_every_thread_is_moved_and_comes_back(self):
        self.run_mode("hard")
        self.assertEqual(self.worker.affinities(), {REST})
        self.assertEqual(self.worker.ioprio_classes(), {IDLE})
        self.run_mode("off")
        self.assertUntouched(self.worker)

    def test_nice_is_left_alone_when_it_could_not_be_restored(self):
        with mock.patch.object(eng.prio, "can_set_nice", lambda pid, value: value >= 1):
            self.run_mode("hard")
            self.assertEqual(self.worker.nices(), {0})
            self.assertEqual(self.worker.affinities(), {REST})

    @unittest.skipUnless(eng.prio.can_set_nice(os.getpid(), 0), "nice is one-way here")
    def test_nice_covers_all_threads_and_comes_back(self):
        self.run_mode("hard")
        self.assertEqual(self.worker.nices(), {19})
        self.run_mode("off")
        self.assertUntouched(self.worker)

    def test_child_never_scanned_goes_back_to_all_cores(self):
        self.start_worker(self.SPAWNS)
        self.run_mode("hard")
        child = int(self.worker.popen.stdout.readline())
        self.addCleanup(os.kill, child, 9)
        self.assertEqual(frozenset(os.sched_getaffinity(child)), REST, "it inherits the pin")
        self.engine._release_all()
        self.assertEqual(frozenset(os.sched_getaffinity(child)), ALL)

    def test_child_seen_while_parked_goes_back_to_all_cores(self):
        self.start_worker(self.SPAWNS)
        self.run_mode("hard")
        child = int(self.worker.popen.stdout.readline())
        self.addCleanup(os.kill, child, 9)
        self.engine._tick()
        self.assertIn(child, self.engine._state.touched)
        eng.undo(child, self.engine._state.touched[child], self.engine._state.masks)
        self.assertEqual(frozenset(os.sched_getaffinity(child)), ALL)

    def test_threads_that_wander_off_are_brought_back(self):
        self.run_mode("hard")
        os.sched_setaffinity(self.worker.threads()[1], ALL)
        for _ in range(self.engine.SWEEP_EVERY):
            self.engine._tick()
        self.assertEqual(self.worker.affinities(), {REST})

    def test_changing_the_split_moves_everything_without_letting_go(self):
        self.run_mode("hard")
        self.engine.cfg["game_cpus"] = eng.format_cpulist(REST)
        self.engine.cfg["test_cpus"] = eng.format_cpulist(GAME)
        self.engine.request("apply_config")
        self.engine._drain()
        self.engine._tick()
        self.assertEqual(self.engine._state.mode, "hard")
        self.assertEqual(self.worker.affinities(), {GAME})
        self.run_mode("off")
        self.assertUntouched(self.worker)

    def test_release_keeps_one_process_free(self):
        self.run_mode("hard")
        self.engine.request("manual_release", pids=[self.worker.pid])
        self.engine._drain()
        self.engine._tick()
        self.assertUntouched(self.worker)

    def test_manual_pin_works_without_a_mode(self):
        self.engine.request("manual_pin", pids=[self.worker.pid], role="game")
        self.engine._drain()
        self.engine._tick()
        self.assertEqual(self.worker.affinities(), {GAME})
        self.engine.request("manual_release", pids=[self.worker.pid])
        self.engine._drain()
        self.engine._tick()
        self.assertUntouched(self.worker)

    def test_recovers_after_a_crash(self):
        # A second interpreter parks the worker and dies without cleaning up.
        code = ("import os, sys; sys.path[:0] = sys.argv[1:3]\n"
                "import engine as eng\n"
                f"cfg = eng.Config({{'game_cpus': '{eng.format_cpulist(GAME)}', "
                f"'test_cpus': '{eng.format_cpulist(REST)}'}}); cfg.save = lambda: None\n"
                "e = eng.Engine(cfg); scan = e._scanner.scan\n"
                f"e._scanner.scan = lambda: {{p: i for p, i in scan().items() if p == {self.worker.pid}}}\n"
                "e._set_mode('hard'); e._tick(); os._exit(1)\n")
        subprocess.run([sys.executable, "-c", code, *sys.path[:2]], check=False)
        self.assertEqual(self.worker.affinities(), {REST})
        self.assertGreaterEqual(eng.recover_from_disk(), 1)
        self.assertUntouched(self.worker)
        self.assertFalse(eng.STATE_PATH.exists())

    def test_a_reused_pid_is_never_touched(self):
        entry = eng.Entry(start=1, affinity=[min(ALL)], nice=0, mask=ALL)
        eng.undo(self.worker.pid, entry, {ALL})
        self.assertUntouched(self.worker)

    def test_nothing_is_touched_before_it_is_on_disk(self):
        def check(pid, mask, ours):
            saved = json.loads(eng.STATE_PATH.read_text())["entries"]
            self.assertIn(str(pid), saved)
            return True
        with mock.patch.object(eng, "pin_threads", check):
            self.run_mode("hard")


class Modes(unittest.TestCase):
    """Automatic engagement, without any processes to move."""

    def setUp(self):
        self.engine = eng.Engine(eng.Config(), topo=ryzen_9900x())
        self.engine._scanner.scan = dict
        self.info = eng.detect.GameInfo(5, "Doom", "", "Steam")

    def game(self, running):
        self.engine._detector.update = lambda procs, now: self.info if running else None
        self.engine._tick()
        return self.engine._state.mode

    def test_engages_and_lets_go(self):
        self.assertEqual(self.game(True), "hard")
        self.assertEqual(self.game(False), "off")

    def test_a_mode_picked_by_hand_outlives_the_game(self):
        self.engine._set_mode("smart")
        self.assertEqual(self.game(True), "smart")
        self.assertEqual(self.game(False), "smart")

    def test_switching_mid_game_still_ends_with_it(self):
        self.game(True)
        self.engine._set_mode("boost")
        self.assertEqual(self.game(True), "boost")
        self.assertEqual(self.game(False), "off")

    def test_off_means_off_for_the_rest_of_the_game(self):
        self.game(True)
        self.engine._set_mode("off")
        self.assertEqual(self.game(True), "off")

    def test_requests_do_not_wait_for_the_next_poll(self):
        self.engine.cfg["poll_interval"] = 30
        self.engine.start()
        self.addCleanup(self.engine.stop)
        self.assertTrue(wait_for(lambda: self.engine._last_snapshot))
        self.engine.set_mode("smart")
        self.assertTrue(wait_for(lambda: self.engine.status()["mode"] == "smart", 2))

    def test_guard_follows_the_game(self):
        seen = []
        self.engine.on_guard = seen.append
        self.game(True)
        self.game(False)
        self.assertEqual(seen, [True, False])


class Guarding(unittest.TestCase):
    def test_blocks_agents_and_their_windows_only(self):
        engine = paper_engine("hard")
        procs = table(*steam_game(200, "The Finals", 7), proc(400, "claude"), proc(401, "node", 400),
                      proc(402, "chrome", 401), proc(410, "firefox"), proc(420, "plasmashell"))
        plan(engine, procs)
        with mock.patch.object(eng, "read_process", procs.get):
            blocked = {pid for pid in procs if engine.should_block(pid)}
            self.assertEqual(blocked, {400, 401, 402})
            engine._state.mode = "off"
            self.assertFalse(engine.should_block(400))


class Settings(unittest.TestCase):
    def test_retired_defaults_leave_old_configs(self):
        cfg = eng.Config({"agent_scopes": ["app-com.heroicgameslauncher.hgl@", "app-mine-"]})
        self.assertNotIn("app-com.heroicgameslauncher.hgl@", cfg["agent_scopes"])
        self.assertIn("app-mine-", cfg["agent_scopes"])

    def test_broken_file_is_kept_aside(self):
        eng.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        eng.CONFIG_PATH.write_text("{oops")
        self.assertEqual(eng.Config.load()["auto_mode"], "hard")
        self.assertEqual(eng.CONFIG_PATH.with_suffix(".json.broken").read_text(), "{oops")

    def test_launch_option_only_names_what_is_installed(self):
        cfg = eng.Config({"game_cpus": "0-5"})
        with mock.patch.object(eng.shutil, "which", return_value=None):
            self.assertEqual(eng.steam_launch_option(cfg), "taskset -c 0-5 %command%")


if __name__ == "__main__":
    unittest.main()
