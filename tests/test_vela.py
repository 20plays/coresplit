"""The focus guard for Vela, against a stand-in for its compositor."""

import os
import socket
import struct
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from support import eng, proc, table

os.environ["QT_QPA_PLATFORM"] = "offscreen"
try:
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication

    import vela
except ImportError:
    vela = None

ACTIVE, FULL = 2, 3


def text(value):
    data = value.encode() + b"\0"
    return struct.pack("=I", len(data)) + data + b"\0" * (-len(data) % 4)


class Compositor:
    """Speaks the server's side of the few messages the guard needs."""

    def __init__(self, folder):
        self.path = Path(folder) / "wayland-t"
        self.listeners = []
        for path in (self.path, Path(folder) / "vela-wayland-t.sock"):
            path.unlink(missing_ok=True)
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(str(path))
            listener.listen()
            listener.setblocking(False)
            self.listeners.append(listener)
        self.client = None
        self.manager = 0
        self.windows = {}     # handle -> [app id, states]
        self.activated = []   # app ids the guard gave focus to

    def close(self):
        for item in (self.client, *self.listeners):
            if item:
                item.close()
        self.client, self.listeners = None, []

    def event(self, target, opcode, body=b""):
        self.client.sendall(struct.pack("=II", target, (8 + len(body)) << 16 | opcode) + body)

    def serve(self):
        """Handle whatever the guard has sent."""
        if self.client is None:
            if not self.listeners:
                return
            try:
                self.client, _address = self.listeners[0].accept()
            except BlockingIOError:
                return
            self.client.setblocking(False)
        try:
            data = self.client.recv(65536)
        except BlockingIOError:
            return
        while data:
            target, word = struct.unpack_from("=II", data)
            body, data = data[8:word >> 16], data[word >> 16:]
            self.request(target, word & 0xFFFF, body)

    def request(self, target, opcode, body):
        if target == 1 and opcode == 1:
            for name, interface in ((7, "wl_seat"), (9, vela.TOPLEVELS)):
                self.event(2, 0, struct.pack("=I", name) + text(interface) + struct.pack("=I", 3))
        elif target == 1:
            self.event(struct.unpack("=I", body)[0], 0, struct.pack("=I", 0))
        elif target == 2 and struct.unpack_from("=I", body)[0] == 9:
            self.manager = struct.unpack_from("=I", body, len(body) - 4)[0]
            for handle in self.windows:
                self.announce(handle)
        elif target in self.windows and opcode == 4:
            self.activated.append(self.windows[target][0])
            self.focus(target)

    def announce(self, handle):
        self.event(self.manager, 0, struct.pack("=I", handle))
        self.event(handle, 1, text(self.windows[handle][0]))
        self.tell(handle)

    def tell(self, handle):
        states = self.windows[handle][1]
        self.event(handle, 4, struct.pack(f"=I{len(states)}I", 4 * len(states), *states))
        self.event(handle, 5)

    def focus(self, handle):
        for other, (_name, states) in self.windows.items():
            if other != handle and ACTIVE in states:
                states.discard(ACTIVE)
                self.tell(other)
        if handle:
            self.windows[handle][1].add(ACTIVE)
            self.tell(handle)

    def open(self, name, *states):
        handle = 0xFF000000 + len(self.windows)
        self.windows[handle] = [name, set(states)]
        if self.client:
            self.announce(handle)
            self.focus(handle)
        return handle

    def rename(self, handle, title):
        self.event(handle, 0, text(title))
        self.event(handle, 5)


@unittest.skipIf(vela is None, "needs PySide6")
class Guard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QCoreApplication.instance() or QApplication([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = temp.name
        env = {"XDG_RUNTIME_DIR": temp.name, "WAYLAND_DISPLAY": "wayland-t"}
        for patch in (unittest.mock.patch.dict(os.environ, env),
                      unittest.mock.patch.object(vela, "RETRY_MS", 20),
                      unittest.mock.patch("builtins.print")):
            patch.start()
            self.addCleanup(patch.stop)
        self.compositor = Compositor(temp.name)
        self.addCleanup(lambda: self.compositor.close())
        self.game = self.compositor.open("game", ACTIVE, FULL)
        self.guard = vela.VelaGuard(lambda pid: pid == 2)
        self.guard._owners.clients = lambda: table(proc(1, "game"), proc(2, "agent"), proc(3, "notes"))
        self.guard.set_active(True)
        self.addCleanup(self.guard.set_active, False)
        self.settle(lambda: self.guard.working)

    def settle(self, condition=None):
        """Let both sides talk until `condition`, or for a moment without one."""
        end = time.monotonic() + (3 if condition else 0.05)
        while time.monotonic() < end:
            self.compositor.serve()
            self.qt.processEvents()
            time.sleep(0.002)
            if condition and condition():
                return
        if condition:
            self.fail("nothing happened")

    def focused(self):
        self.settle()
        return [name for name, states in self.compositor.windows.values() if ACTIVE in states]

    def test_new_agent_windows_are_sent_back(self):
        agent = self.compositor.open("agent")
        self.assertEqual(self.focused(), ["game"])
        self.compositor.rename(agent, "a new title")
        self.compositor.open("agent")
        self.assertEqual(self.focused(), ["game"])
        self.assertEqual(self.compositor.activated, ["game", "game"])

    def test_own_windows_and_own_choices_are_left_alone(self):
        self.compositor.open("notes")
        self.assertEqual(self.focused(), ["notes"])
        agent = self.compositor.open("agent")
        self.assertEqual(self.focused(), ["notes"], "back to where focus was, not to the game")
        self.compositor.focus(agent)
        self.assertEqual(self.focused(), ["agent"], "picked by hand")
        self.compositor.open("agent")
        self.settle()
        self.assertEqual(self.compositor.activated, ["notes"], "a dialog of the program in use")

    def test_survives_a_compositor_restart(self):
        self.compositor.close()
        self.settle(lambda: not self.guard.working)
        self.compositor = Compositor(self.folder)
        self.compositor.open("game", ACTIVE, FULL)
        self.settle(lambda: self.guard.working)
        self.compositor.open("agent")
        self.assertEqual(self.focused(), ["game"])

    def test_off_means_off(self):
        self.guard.set_active(False)
        self.assertFalse(self.guard.working)
        self.assertIsNone(self.guard._connection)


@unittest.skipIf(vela is None, "needs PySide6")
class Ownership(unittest.TestCase):
    PLAYWRIGHT = "/home/u/.cache/ms-playwright/chromium-1187/chrome-linux/chrome"

    def owners(self, *procs, agents):
        owners = vela.Owners(lambda pid: pid in agents)
        owners.clients = lambda: table(*procs)
        return owners

    def test_by_name(self):
        owners = self.owners(proc(1, "firefox", exe="/usr/lib/firefox/firefox"),
                             proc(2, "code", exe="/usr/share/code/code"),
                             proc(3, "chrome", exe=self.PLAYWRIGHT), agents={2, 3})
        for app_id, agent in (("org.mozilla.firefox", False), ("code", True), ("chromium-browser", True),
                              ("Chromium-browser", True), ("google-chrome-for-testing", True)):
            self.assertEqual(owners.is_agent(app_id, set(), False), agent, app_id)

    def test_the_same_browser_twice(self):
        owners = self.owners(proc(1, "chrome", exe="/opt/google/chrome/chrome"),
                             proc(2, "chrome", exe=self.PLAYWRIGHT), agents={2})
        self.assertTrue(owners.is_agent("google-chrome", set(), person_opened=False))
        self.assertFalse(owners.is_agent("google-chrome", set(), person_opened=True))

    def test_an_unknown_name_belongs_to_the_newest_program(self):
        now = int(time.clock_gettime(time.CLOCK_BOOTTIME) * os.sysconf("SC_CLK_TCK"))
        mine, tests = proc(901, "one"), proc(902, "two")
        mine.starttime, tests.starttime = now - 300, now - 100
        owners = self.owners(mine, tests, agents={902})
        self.assertTrue(owners.is_agent("odd.name", set(), False))
        self.assertTrue(owners.is_agent("odd.name", set(), False), "its second window")
        self.assertFalse(owners.is_agent("other.name", set(), False), "the next newest is mine")
        self.assertFalse(owners.is_agent("third.name", set(), False), "nobody left")

    def test_finds_who_is_connected(self):
        with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX) as listener:
            listener.bind(f"{folder}/wayland-9")
            listener.listen()
            owners = vela.Owners(lambda pid: False)
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(f"{folder}/wayland-9")
                with listener.accept()[0]:
                    self.assertIn(os.getpid(), owners.clients())

    def test_the_compositor_is_never_background_work(self):
        cfg = eng.Config()
        self.assertIn("vela-compositor", cfg["protected"])
        spares = eng.WorkClassifier(cfg).spares
        for name in ("vela-compositor", "vela-supervise", "vela-shell"):
            self.assertTrue(spares(proc(1, name)), name)


if __name__ == "__main__":
    unittest.main()
