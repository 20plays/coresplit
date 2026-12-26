# CoreSplit

**Play games without your agents making them lag, or stealing your focus.**

![CoreSplit window](docs/screenshot.png)

Many Ryzen CPUs are really two chips in one package, each with its own pool of
fast cache. A game only needs one of them. While you play, CoreSplit keeps
everything else on your PC (test runs, compiles, coding agents) on the other
one, and puts it all back when you're done.

## The problem

When a test run or an agent works while you game, it competes with the game
for cores and your frame times spike. I was playing THE FINALS when all of a
sudden my agent runs `vitest`, my fps drops to 25-40, and I become infuriated.
It also likes to steal my mouse.

## The solution

CoreSplit notices when a game starts and picks one of these for you:

| Mode | What it does | Good for |
|---|---|---|
| **Hard** (default) | Moves everything of yours off the game's cores. It doesn't have to guess what a program is, so nothing slips through. | CPUs with two halves |
| **Smart** | Moves only tests, builds, agents, and whatever they start. | Keeping your browser or stream on all cores |
| **Boost** | Moves nothing. The game keeps every core and everything else yields to it. | CPUs with 8 cores or fewer |

The **focus guard** stops agent windows from taking your mouse and keyboard
while you play, including the browser that a test run just opened. Focus goes
back to wherever it was. If you really want a blocked window, pick it from the
taskbar or with Alt+Tab (on KDE, twice within three seconds). Browsers, chats
and terminals are left alone; code editors such as VS Code and Cursor count as
agents, because that is where agents run.

The window shows every core live, amber for the game and blue for everything
else. Drag the divider between them to change how many cores each side gets. The
starting point follows your CPU:

- **Two or more caches** (Ryzen 9): the game gets one cache to itself. On X3D
  chips it is the big one. Giving the game more cores than that makes it reach
  across both halves, which is usually slower.
- **Performance and efficiency cores** (recent Intel): the game gets the
  performance cores.
- **One shared cache** (most other CPUs): the game gets two thirds. There is
  less to win here, so try Boost as well.

## Install

Needs Linux, Python 3.10 or newer, and PySide6. The focus guard needs KDE
Plasma 6 or [Vela](https://velade.org); everything else works on any desktop.

```bash
git clone https://github.com/20plays/coresplit.git
cd coresplit
./install.sh
```

No root, nothing outside your home folder. If PySide6 is missing, the installer
tells you the package name, or run `./install.sh --venv` to keep a private copy.
Run `./install.sh` again after a `git pull` to update, and
`./install.sh --uninstall` to remove it.

Then turn on **Settings → Start CoreSplit at login** and forget about it.

## Which games it finds

Steam (native, Proton and non-Steam shortcuts), Heroic, Lutris, Bottles,
anything using GameMode, Minecraft, and common emulators. Opening a launcher or
downloading a game doesn't count.

If it misses one, select the program on the **Processes** page and choose **This
is a game**. If it gets one wrong, click **Not a game?** under its name.

## Commands

```bash
coresplit                       # open the window (closing it hides it in the tray)
coresplit hard|smart|boost|off  # switch mode
coresplit focusguard on|off     # toggle the focus guard
coresplit status                # what is it doing right now (--json for scripts)
coresplit detect                # which games does it see
coresplit pace                  # share the graphics card with AI, see below
coresplit reset                 # put everything back, even if the app died
coresplit quit                  # put everything back and close
```

`coresplit --tray` starts hidden and `coresplit daemon` runs without a window.

Settings has two more tools: a launch option for Steam that puts a game on its
cores before it even starts, and `testcpus`, which runs any command on the other
side (`testcpus cargo test`).

## AI on the same graphics card (experimental)

Splitting the CPU doesn't help when a game and a local AI want the same graphics
card. Frame pacing does: the AI computes only in the gaps between the game's
frames. At 60 fps a frame has 16.7 ms. If the game needs 10, the AI can work in
the rest, and it waits as soon as the next frame is due.

```bash
coresplit pace setup                               # once; needs gcc and the Vulkan headers
coresplit pace run llama-server -m model.gguf ...  # start the AI
```

Give the game this launch option in Steam, and **limit its frame rate** to
something it holds easily. Without a limit most games use the whole card and
there are no gaps:

```
CORESPLIT_PACE=1 %command%
```

`coresplit pace` shows what is happening, `coresplit pace off` and `on` switch it
while both are running, and `coresplit pace test` compares your frame times and
the AI's speed with and without it.

- It needs the **Vulkan** build of llama.cpp. ROCm and CUDA builds aren't
  affected by it. RustingStrata's Vulkan build works, but sends whole steps that
  can't be interrupted, so it mostly gets the minimum share.
- The game has to use Vulkan, as everything under Proton does, and be 64-bit.
- Work already running on the card can't be interrupted. If `coresplit pace`
  reports many late pieces, try `GGML_VK_MAX_NODES_PER_SUBMIT=2` in front of the
  command and `-ub 128` for llama.cpp.
- When there are no gaps the AI still gets 5% of the time, so it slows down but
  doesn't stop. `CORESPLIT_PACE_SHARE=0` in front of the command turns that off.
- It is a Vulkan layer inside the game, like MangoHud. It changes nothing the
  game draws, but don't use it with anti-cheat you wouldn't trust with MangoHud.
- So far it has been tested with Mesa's software driver, not on real cards.

## Priorities

On top of moving things, CoreSplit makes them yield to the game. Disk priority
always works. CPU priority (`nice`) has a catch: by default Linux lets you lower
it but not raise it again, so your programs would stay slow after the game.
CoreSplit never changes what it can't put back:

- **Hard and Smart** don't depend on it, because the game has its own cores.
- **Boost** uses systemd's CPU weights instead, which can always be undone. They
  apply to whole apps, so an agent in the same terminal window as the game isn't
  slowed down.

To allow real priorities, for Boost or for the game itself, create
`/etc/security/limits.d/90-coresplit.conf` with your user name and log in again:

```
yourname - nice -5
```

## How it works

A background thread looks at the process list every 1.5 seconds. When a game
shows up, it rewrites the CPU affinity (the list of cores a process may run on)
of your other programs, thread by thread. What each one had before is saved
first, so if CoreSplit crashes or gets killed, the next start puts everything
back. It never touches a process that merely reuses an old ID, and it doesn't
touch other users' or system processes at all.

Cores are grouped by shared L3 cache instead of by number, so the odd layout of
these chips (cores 0-5 plus 12-17 on one half) comes out right.

On KDE, the focus guard is a small KWin script that is loaded only while a game
runs. When a window gets focus, it asks CoreSplit whether that window belongs to
an agent.

On Vela, CoreSplit follows the windows the way the taskbar does. Vela itself
stops programs from raising windows that are already open, so only new ones are
checked. It doesn't tell which program a window belongs to, so CoreSplit goes by
the window's name and by who is connected to the display. When you and an agent
have the same browser open, a new window that appears in the middle of a game is
taken for the agent's.

## Development

```bash
python3 -m unittest discover -s tests
```

The tests pin a few processes of their own, never yours.

| File | Job |
|---|---|
| `src/detect.py` | finds games |
| `src/engine.py` | CPU layout, deciding who goes where, doing and undoing it |
| `src/priority.py` | nice, disk priority, systemd weights |
| `src/guard.py`, `src/vela.py` | focus guard for KDE and for Vela |
| `src/ui.py`, `src/theme.py` | window and tray |
| `src/stage.py` | the live core bars and the divider |
| `src/pacing.py`, `src/pace/` | frame pacing: the commands and the Vulkan layer |
| `src/coresplit.py` | command line, control socket, startup |

## License

MIT. The font is a cut-down [Archivo](https://github.com/Omnibus-Type/Archivo),
under the SIL Open Font License (`src/assets/fonts/OFL.txt`).
