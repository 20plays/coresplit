"""The program as people use it: its commands, and its window."""

import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from support import SRC, eng, ryzen_9900x, wait_for

os.environ["QT_QPA_PLATFORM"] = "offscreen"
try:
    from PySide6.QtCore import Qt
except ImportError:
    Qt = None


class Commands(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = {**os.environ, "HOME": temp.name, "XDG_CONFIG_HOME": f"{temp.name}/config",
                    "XDG_RUNTIME_DIR": f"{temp.name}/run"}
        os.mkdir(f"{temp.name}/run", 0o700)

    def run_command(self, *args):
        return subprocess.run([sys.executable, f"{SRC}/coresplit.py", *args], env=self.env,
                              capture_output=True, text=True, timeout=20)

    def start_daemon(self):
        # Nothing engages by itself, so the machine running the tests is left alone.
        path = self.home / "config/coresplit/config.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"auto_enable": false}')
        daemon = subprocess.Popen([sys.executable, f"{SRC}/coresplit.py", "daemon"], env=self.env,
                                  stdout=subprocess.DEVNULL)
        self.addCleanup(daemon.wait)
        self.addCleanup(daemon.kill)
        self.assertTrue(wait_for(lambda: self.run_command("status").returncode == 0, 10))
        return daemon

    def test_without_a_running_instance(self):
        for args, code, text in ((["--help"], 0, "Usage"), (["--version"], 0, "CoreSplit"),
                                 (["status"], 1, "not running"), (["hard"], 1, "not running"),
                                 (["reset"], 0, "back to normal"), (["bogus"], 2, "Unknown command"),
                                 (["--bogus"], 2, "Unknown option"), (["focusguard"], 2, "Usage")):
            with self.subTest(args):
                result = self.run_command(*args)
                self.assertEqual(result.returncode, code)
                self.assertIn(text, result.stdout + result.stderr)

    def test_daemon(self):
        daemon = self.start_daemon()
        self.assertIn("mode         off", self.run_command("status").stdout)
        self.assertIn('"mode": "off"', self.run_command("status", "--json").stdout)
        self.assertEqual(self.run_command("boost").returncode, 0)
        self.assertTrue(wait_for(lambda: "boost" in self.run_command("status").stdout))
        self.assertEqual(self.run_command("daemon").returncode, 1, "only one instance at a time")
        self.assertEqual(self.run_command("show").returncode, 1)
        daemon.send_signal(signal.SIGTERM)
        self.assertEqual(daemon.wait(10), 0)
        self.assertFalse((self.home / "run/coresplit/control.sock").exists())


@unittest.skipIf(Qt is None, "needs PySide6")
class Window(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import coresplit
        import ui
        cls.qt = ui.create_application([])
        cfg = eng.Config()
        topo = ryzen_9900x()
        eng.Topology.read, cls.read = classmethod(lambda _cls: topo), eng.Topology.read
        cls.app = coresplit._build_app()(cfg, cls.qt, has_window=True)
        eng.Topology.read = cls.read
        cls.window = ui.MainWindow(cls.app)
        cls.tray = ui.TrayController(cls.app, cls.window)
        cls.window.show()

    @classmethod
    def tearDownClass(cls):
        signal.set_wakeup_fd(-1)
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(number, signal.SIG_DFL)

    def snapshot(self, mode="hard", game=True, extra=()):
        rows = [{"pid": pid, "name": name, "cpu": cpu, "role": role, "affinity": "0-5",
                 "scope": "", "threads": 1, "own": own, "key": name}
                for pid, name, cpu, role, own in (
                    (10, "doom", 90.0, "game", True), (20, "cargo", 300.0, "test", True),
                    (30, "sshd", 0.0, "other", False), *extra)]
        snap = self.app.engine._build_snapshot({})
        snap.update(mode=mode, procs=rows, games=["Doom"] if game else [],
                    game={"pid": 10, "name": "Doom", "reason": "Steam"} if game else None)
        self.app.snapshot.emit(snap)
        self.qt.processEvents()

    def shown(self):
        proxy = self.window.proxy
        return [proxy.index(row, 0).data() for row in range(proxy.rowCount())]

    def test_every_mode_and_page_draws(self):
        for page in range(3):
            self.window._show_page(page)
            for mode in eng.MODES:
                for game in (True, False):
                    self.snapshot(mode, game)
                    self.window.grab()
        self.window._show_page(0)
        self.snapshot("hard")
        self.assertEqual(self.window.title.text(), "Doom")

    def test_selection_survives_refreshes(self):
        self.window._show_page(1)
        self.snapshot()
        self.assertEqual(self.shown(), ["cargo", "doom"], "own processes, busiest first")
        self.window.table.selectRow(1)
        self.snapshot(extra=[(5, "new", 500.0, "test", True)])
        self.assertEqual(self.shown()[0], "new")
        self.assertEqual(self.window._selected_pids(), [10])

    def test_filter(self):
        self.window._show_page(1)
        self.snapshot()
        self.window.filter.setText("car")
        self.assertEqual(self.shown(), ["cargo"])
        self.window.filter.setText("")

    def test_slider_changes_the_split(self):
        self.window._slider_changed(8)
        self.assertEqual(self.app.cfg["game_cpus"], "0-7,12-19")
        self.window._slider_changed(6)
        self.assertEqual(self.app.cfg["test_cpus"], "6-11,18-23")

    def test_dismissing_and_marking_games(self):
        self.window._show_page(0)
        self.snapshot()
        self.window.not_game.click()
        self.assertEqual(self.app.cfg["not_games"], ["Doom"])
        self.window._forget_programs()
        self.assertEqual(self.app.cfg["not_games"], [])

    def test_tray_offers_every_mode(self):
        self.assertEqual(set(self.tray._actions), set(eng.MODES))
        self.snapshot("boost")
        self.assertTrue(self.tray._actions["boost"].isChecked())

    def test_guard_switches_stay_in_step(self):
        self.app.set_focus_guard(False)
        self.qt.processEvents()
        self.assertFalse(self.window.guard_check.isChecked())
        self.assertFalse(self.tray.guard_action.isChecked())
        self.app.set_focus_guard(True)

    def test_test_load_does_not_freeze_the_window(self):
        with unittest.mock.patch.object(eng, "run_test_load", lambda *a: time.sleep(0.3) or 6):
            started = time.monotonic()
            self.window._run_test_load()
            self.assertLess(time.monotonic() - started, 0.2)
            self.assertTrue(wait_for(lambda: self.qt.processEvents() or self.window.load_button.isEnabled()))

    def test_autostart_goes_to_the_tray(self):
        self.window._autostart_toggled(True)
        import ui
        self.assertIn("--tray", ui.autostart_path().read_text())
        self.window._autostart_toggled(False)
        self.assertFalse(ui.autostart_path().exists())


if __name__ == "__main__":
    unittest.main()
