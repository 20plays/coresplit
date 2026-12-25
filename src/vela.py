#!/usr/bin/env python3
"""Focus guard for Vela (velade.org), a desktop with a compositor of its own.

Vela already keeps programs from raising windows that are open: they can only
ask for attention. What still takes the keyboard is a window that was just
opened, so that is all there is to guard here. Anything else that gets focus
was picked by a person, and is left alone.

There is no scripting as in KWin. Windows are followed, and focus is given
back, over the wlr-foreign-toplevel protocol that Vela's own taskbar uses. It
is spoken directly, because the few messages needed are not worth a dependency.

That protocol does not say which process a window belongs to, and neither does
anything else in Vela. `Owners` works it out from who is connected to the
compositor and what the window calls itself.
"""

from __future__ import annotations

import json
import os
import re
import socket
import struct
import time
from pathlib import Path

from PySide6.QtCore import QObject, QSocketNotifier, QTimer, Slot

import engine as eng

RETRY_MS = 2000
# A window whose name fits nobody is put down to a program this young.
YOUNG_SECONDS = 20.0
# No window has focus while Start or another panel is open. Longer than this
# means a person opened one; for a while after, a new window may be theirs.
PANEL_SECONDS = 0.15
AFTER_PANEL_SECONDS = 6.0


def find_session(env=os.environ) -> tuple[Path, Path] | None:
    """(Wayland socket, command socket) of the Vela we run in, if any."""
    runtime = env.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    base = Path(runtime)
    if name := env.get("WAYLAND_DISPLAY"):
        names = [Path(name).name]
    else:  # started as a service, without the session's environment
        names = [path.name[len("vela-"):-len(".sock")] for path in base.glob("vela-*.sock")]
        if len(names) != 1:
            return None
    display, commands = base / names[0], base / f"vela-{names[0]}.sock"
    return (display, commands) if display.is_socket() and commands.is_socket() else None


# --------------------------------------------------------------------------- #
# windows, over the Wayland wire protocol
# --------------------------------------------------------------------------- #

TOPLEVELS = "zwlr_foreign_toplevel_manager_v1"
MINIMIZED, ACTIVATED, FULLSCREEN = 1, 2, 3


class Window:
    def __init__(self, handle, is_new):
        self.handle = handle
        self.title = ""
        self.app_id = ""
        self.parent = 0
        self.states: frozenset = frozenset()
        self.is_new = is_new        # just opened, while we watch
        self.had_focus = False
        self.closed = False

    @property
    def active(self):
        return not self.closed and ACTIVATED in self.states

    @property
    def usable(self):
        return not self.closed and MINIMIZED not in self.states


class Connection:
    """The few Wayland messages it takes to list windows and activate one."""

    # Object ids. The compositor wants new ones to come in order.
    DISPLAY, REGISTRY, FIRST_SYNC, SEAT, MANAGER, SECOND_SYNC = range(1, 7)

    def __init__(self, path):
        self.windows: dict[int, Window] = {}
        self.ready = False          # the windows that were already open are in
        self._buffer = b""
        self._globals: dict[str, tuple[int, int]] = {}
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        try:
            self._socket.settimeout(2)
            self._socket.connect(str(path))
            self._send(self.DISPLAY, 1, struct.pack("=I", self.REGISTRY))
            self._send(self.DISPLAY, 0, struct.pack("=I", self.FIRST_SYNC))
            self._socket.setblocking(False)
        except OSError:
            self._socket.close()
            raise

    def fileno(self):
        return self._socket.fileno()

    def close(self):
        self._socket.close()

    def activate(self, window):
        self._send(window.handle, 4, struct.pack("=I", self.SEAT))

    def read(self) -> list[Window]:
        """Take in what has arrived. Returns the windows that changed, in the
        order they did. Raises OSError when the compositor is gone."""
        while True:
            try:
                data = self._socket.recv(65536)
            except (BlockingIOError, InterruptedError):
                break
            if not data:
                raise ConnectionError("the compositor closed the connection")
            self._buffer += data
        changed: list[Window] = []
        offset = 0
        while len(self._buffer) - offset >= 8:
            target, word = struct.unpack_from("=II", self._buffer, offset)
            size = word >> 16
            if size < 8:
                raise ConnectionError("malformed message")
            if len(self._buffer) - offset < size:
                break
            self._event(target, word & 0xFFFF, self._buffer[offset + 8:offset + size], changed)
            offset += size
        self._buffer = self._buffer[offset:]
        return changed

    # -- wire -------------------------------------------------------------- #

    def _send(self, target, opcode, body=b""):
        self._socket.sendall(struct.pack("=II", target, (8 + len(body)) << 16 | opcode) + body)

    def _bind(self, interface, version, new_id):
        name, offered = self._globals[interface]
        text = interface.encode() + b"\0"
        text += b"\0" * (-len(text) % 4)
        self._send(self.REGISTRY, 0, struct.pack("=II", name, len(interface) + 1) + text
                   + struct.pack("=II", min(version, offered), new_id))

    @staticmethod
    def _string(body, offset=0):
        length = struct.unpack_from("=I", body, offset)[0]
        return body[offset + 4:offset + 4 + max(0, length - 1)].decode("utf-8", "replace")

    def _event(self, target, opcode, body, changed):
        if window := self.windows.get(target):
            self._window_event(window, opcode, body, changed)
        elif target == self.DISPLAY and opcode == 0:
            raise ConnectionError(f"protocol error: {self._string(body, 8)}")
        elif target == self.REGISTRY and opcode == 0:
            name = struct.unpack_from("=I", body)[0]
            interface = self._string(body, 4)
            version = struct.unpack_from("=I", body, len(body) - 4)[0]
            self._globals.setdefault(interface, (name, version))
        elif target == self.FIRST_SYNC:
            if TOPLEVELS not in self._globals or "wl_seat" not in self._globals:
                raise ConnectionError("the compositor does not list its windows")
            self._bind("wl_seat", 1, self.SEAT)
            self._bind(TOPLEVELS, 3, self.MANAGER)
            self._send(self.DISPLAY, 0, struct.pack("=I", self.SECOND_SYNC))
        elif target == self.SECOND_SYNC:
            self.ready = True
        elif target == self.MANAGER:
            if opcode == 0:
                handle = struct.unpack("=I", body)[0]
                self.windows[handle] = Window(handle, is_new=self.ready)
            else:
                raise ConnectionError("the compositor stopped listing its windows")

    def _window_event(self, window, opcode, body, changed):
        if opcode == 0:
            window.title = self._string(body)
        elif opcode == 1:
            window.app_id = self._string(body)
        elif opcode == 4:
            count = struct.unpack_from("=I", body)[0] // 4
            window.states = frozenset(struct.unpack_from(f"={count}I", body, 4))
        elif opcode == 5:
            if window not in changed:
                changed.append(window)
        elif opcode == 6:
            window.closed = True
            del self.windows[window.handle]
            self._send(window.handle, 7)
            if window not in changed:
                changed.append(window)
        elif opcode == 7:
            window.parent = struct.unpack("=I", body)[0]


# --------------------------------------------------------------------------- #
# whose window is it
# --------------------------------------------------------------------------- #

NETLINK_SOCK_DIAG = 4
SOCK_DIAG_BY_FAMILY = 20
NLM_F_REQUEST_DUMP = 0x301
NLMSG_ERROR, NLMSG_DONE = 2, 3
UDIAG_SHOW_NAME, UDIAG_SHOW_PEER = 1, 4
UNIX_DIAG_NAME, UNIX_DIAG_PEER = 0, 2


def client_inodes() -> set[int]:
    """Sockets of every program connected to a Wayland or X display.

    The kernel lists each connection from the display's side, under the name
    the display listens on, together with the socket at the other end.
    """
    found: set[int] = set()
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW | socket.SOCK_CLOEXEC,
                       NETLINK_SOCK_DIAG) as netlink:
        netlink.settimeout(1)
        request = struct.pack("=BBHIIIII", socket.AF_UNIX, 0, 0, 0xFFFFFFFF, 0,
                              UDIAG_SHOW_NAME | UDIAG_SHOW_PEER, 0xFFFFFFFF, 0xFFFFFFFF)
        netlink.send(struct.pack("=IHHII", 16 + len(request), SOCK_DIAG_BY_FAMILY,
                                 NLM_F_REQUEST_DUMP, 1, 0) + request)
        while True:
            data = netlink.recv(1 << 18)
            offset = 0
            while offset + 16 <= len(data):
                size, kind = struct.unpack_from("=IH", data, offset)
                if kind == NLMSG_DONE or size < 16:
                    return found
                if kind == NLMSG_ERROR:
                    raise OSError("the kernel does not list socket peers")
                name, peer = b"", 0
                at, end = offset + 32, offset + size
                while at + 4 <= end:
                    length, attribute = struct.unpack_from("=HH", data, at)
                    if length < 4:
                        break
                    if attribute == UNIX_DIAG_NAME:
                        name = data[at + 4:at + length]
                    elif attribute == UNIX_DIAG_PEER:
                        peer = struct.unpack_from("=I", data, at + 4)[0]
                    at += (length + 3) & ~3
                if peer and (b"/.X11-unix/X" in name or b"wayland" in name.rsplit(b"/", 1)[-1]):
                    found.add(peer)
                offset += (size + 3) & ~3


# Words that say nothing about which program something is.
_GENERIC = frozenset(
    "org com net io dev app apps application desktop linux gnu bin sbin lib lib32 lib64 libexec opt "
    "usr local share home var run tmp mnt srv snap flatpak nix store main master src build dist "
    "release debug client gui kde gnome gtk qt x86 amd64 exe asar node modules resources".split())


def words(text: str) -> set[str]:
    found = {word for word in re.split(r"[^a-z0-9]+", text.lower())
             if len(word) > 1 and not word.isdigit()} - _GENERIC
    if found & {"chrome", "chromium"}:  # its program and its windows disagree
        found |= {"chrome", "chromium"}
    return found


def words_of(proc) -> set[str]:
    """What a process could call its windows, going by its path and arguments."""
    found = words(proc.comm)
    for path in (proc.exe, *(arg for arg in proc.argv[:4] if not arg.startswith("-"))):
        found |= words("/".join(path.replace("\\", "/").split("/")[-3:]))
    for index, arg in enumerate(proc.argv[:60]):
        option, _equals, value = arg.partition("=")
        if option in ("--class", "--name", "--app-id"):
            found |= words(value or " ".join(proc.argv[index + 1:index + 2]))
    return found


class Owners:
    """Tells whether a window that just opened belongs to an agent."""

    def __init__(self, should_block):
        self._should_block = should_block
        self._pids: dict[int, int] = {}  # client socket -> process
        self._guessed: dict[tuple[int, int], str] = {}  # (process, start) -> its app id

    def clients(self) -> dict[int, eng.ProcInfo]:
        """Every program of ours that is connected to the display."""
        wanted = client_inodes()
        self._pids = {inode: pid for inode, pid in self._pids.items() if inode in wanted}
        missing = wanted - set(self._pids)
        if missing:
            # Newest first: what is missing has usually only just started.
            for pid in sorted((int(name) for name in os.listdir("/proc") if name.isdigit()),
                              reverse=True):
                for inode in self._sockets(pid) & missing:
                    self._pids[inode] = pid
                    missing.discard(inode)
                if not missing:
                    break
        procs = {pid: eng.read_process(pid) for pid in set(self._pids.values())}
        return {pid: proc for pid, proc in procs.items()
                if proc is not None and proc.uid == os.getuid()}

    @staticmethod
    def _sockets(pid) -> set[int]:
        found = set()
        try:
            for fd in os.listdir(f"/proc/{pid}/fd"):
                try:
                    link = os.readlink(f"/proc/{pid}/fd/{fd}")
                except OSError:
                    continue
                if link.startswith("socket:["):
                    found.add(int(link[8:-1]))
        except OSError:
            pass
        return found

    def is_agent(self, app_id: str, other_ids, person_opened: bool) -> bool:
        """`other_ids` are the names of the other open windows. `person_opened`
        settles it when an agent and you are running the same browser."""
        clients = self.clients()
        alive = {(pid, proc.starttime) for pid, proc in clients.items()}
        self._guessed = {owner: name for owner, name in self._guessed.items() if owner in alive}
        name = words(app_id)
        named = [pid for pid, proc in clients.items()
                 if self._guessed.get((pid, proc.starttime)) == app_id or name & words_of(proc)]
        if named:
            agents = [pid for pid in named if self._should_block(pid)]
            return bool(agents) and (len(agents) == len(named) or not person_opened)
        # A name that fits nobody, as with a test's own little window. It is
        # the newest program, if possible one no other window is named after.
        taken = set().union(*map(words, other_ids))
        ticks = os.sysconf("SC_CLK_TCK")
        now = time.clock_gettime(time.CLOCK_BOOTTIME) * ticks
        young = [proc for pid, proc in clients.items()
                 if now - proc.starttime < YOUNG_SECONDS * ticks and pid != os.getpid()
                 and (pid, proc.starttime) not in self._guessed]
        if not young:
            return False
        young = [proc for proc in young if not words_of(proc) & taken] or young
        owner = max(young, key=lambda proc: (proc.starttime, proc.pid))
        self._guessed[owner.pid, owner.starttime] = app_id
        return self._should_block(owner.pid)


# --------------------------------------------------------------------------- #
# the guard
# --------------------------------------------------------------------------- #

class VelaGuard(QObject):
    """Lives on the Qt main thread; the engine reaches it through signals."""

    def __init__(self, should_block):
        super().__init__()
        self.working = False        # following the windows
        self._owners = Owners(should_block)
        self._wanted = False
        self._connection: Connection | None = None
        self._notifier = None
        self._home: Window | None = None   # the window that rightfully has focus
        self._unfocused_since = None       # when focus went to a panel
        self._panel_until = 0.0
        self._retry = QTimer(self)
        self._retry.setSingleShot(True)
        self._retry.timeout.connect(self._connect)

    def available(self) -> bool:
        return find_session() is not None

    @Slot(bool)
    def set_active(self, active: bool):
        if active == self._wanted:
            return
        self._wanted = active
        if active:
            self._connect()
        else:
            self._retry.stop()
            self._disconnect()

    def _connect(self):
        session = find_session()
        try:
            if session is None:
                raise ConnectionError("Vela is not running")
            client_inodes()  # without it no window could be told apart
            self._connection = Connection(session[0])
        except OSError:
            self._lost()
            return
        self._notifier = QSocketNotifier(self._connection.fileno(),
                                         QSocketNotifier.Type.Read, self)
        self._notifier.activated.connect(self._readable)

    def _disconnect(self):
        self.working = False
        self._home = None
        self._unfocused_since = None
        self._panel_until = 0.0
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def _lost(self):
        """Vela restarts itself after a crash, and the session goes on."""
        self._disconnect()
        if self._wanted:
            self._retry.start(RETRY_MS)

    @Slot()
    def _readable(self, *_args):
        connection = self._connection
        if connection is None:
            return
        try:
            for window in connection.read():
                # Windows also report new titles and sizes; only gaining focus counts.
                gained = window.active and not window.had_focus
                window.had_focus = window.active
                if gained:
                    self._focused(window)
                # Vela focuses a window as it opens. Later than that, it was picked.
                window.is_new = False
            self.working = connection.ready
        except (OSError, struct.error):
            self._lost()
            return
        if any(window.active for window in connection.windows.values()):
            self._unfocused_since = None
        elif self._unfocused_since is None:
            self._unfocused_since = time.monotonic()

    def _focused(self, window):
        since, now = self._unfocused_since, time.monotonic()
        from_panel = since is not None and now - since > PANEL_SECONDS
        if from_panel:
            self._panel_until = now + AFTER_PANEL_SECONDS
        self._unfocused_since = None
        if window is self._home:
            return
        home = self._home_window(window)
        if (window.is_new and home is not None and not self._same_app(window, home)
                and self._owners.is_agent(window.app_id, self._other_ids(window),
                                          person_opened=now < self._panel_until)
                and (not from_panel or self._same_desktop(window, home))):
            self._connection.activate(home)
            print(f"CoreSplit: kept focus away from {window.app_id or 'a window'}", flush=True)
        else:
            self._home = window

    def _home_window(self, window):
        if self._home is not None and self._home.usable:
            return self._home
        for other in self._connection.windows.values():
            if other is not window and other.usable and FULLSCREEN in other.states:
                self._home = other
                return other
        return None

    def _same_app(self, window, home):
        """A dialog or second window of the program being used."""
        return window.parent == home.handle or (window.app_id and window.app_id == home.app_id)

    def _other_ids(self, window):
        return {other.app_id for other in self._connection.windows.values() if other is not window}

    @staticmethod
    def _same_desktop(window, home) -> bool:
        """Going back must not drag anyone to another virtual desktop. Only
        asked when no window had focus, as on an empty desktop."""
        session = find_session()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC) as commands:
                commands.settimeout(0.5)
                commands.connect(str(session[1]))
                commands.sendall(b"state\n")
                reply = b""
                while not reply.endswith(b"\n"):
                    data = commands.recv(65536)
                    if not data:
                        break
                    reply += data
            listed = json.loads(reply)["windows"]
        except (OSError, TypeError, KeyError, ValueError):
            return True

        def desktops(wanted):
            return {entry["workspace"] for entry in listed
                    if (entry["app"], entry["title"]) == (wanted.app_id, wanted.title)}

        there = [entry for entry in listed
                 if entry["sticky"] and (entry["app"], entry["title"]) == (home.app_id, home.title)]
        return bool(there) or bool(desktops(window) & desktops(home))
