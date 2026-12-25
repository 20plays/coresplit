import unittest

import detect
from support import APPS, KONSOLE, LIBRARY, STEAM, STEAM_CLIENT, eng, proc, steam_game, table

LUTRIS = f"{APPS}/app-net.lutris.Lutris@12ab.service"
HEROIC = f"{APPS}/app-heroic-55.scope"


def names(procs, **settings):
    cfg = eng.Config(settings)
    return [info.name for info in detect.Detector(cfg).scan(procs)]


class FindsGames(unittest.TestCase):
    def test_proton_game(self):
        found = detect.Detector(eng.Config()).scan(table(STEAM_CLIENT, *steam_game(200, "The Finals", 7)))
        self.assertEqual([(info.name, info.pid, info.reason) for info in found],
                         [("The Finals", 200, "Steam")])

    def test_steam_started_from_a_terminal(self):
        procs = table(*steam_game(200, "The Finals", 7))
        for item in procs.values():
            item.cgroup = KONSOLE
        self.assertEqual(names(procs), ["The Finals"])

    def test_non_steam_shortcut(self):
        self.assertEqual(names(table(
            proc(200, "reaper", 100, argv=["reaper", "SteamLaunch", "AppId=99", "--", "/opt/doom/doom"]),
            proc(201, "doom", 200, "/opt/doom/doom"))), ["doom"])

    def test_native_game_outside_a_launcher(self):
        exe = f"{LIBRARY}/Factorio/bin/x64/factorio"
        self.assertEqual(names(table(proc(5, "factorio", exe=exe))), ["Factorio"])

    def test_gamescope_in_front_of_the_game(self):
        exe = f"{LIBRARY}/Dying Light/DyingLightGame"
        self.assertEqual(names(table(
            proc(5, "gamescope", argv=["gamescope", "-f", "--", exe]),
            proc(6, "DyingLightGame", 5, exe))), ["Dying Light"])

    def test_lutris_wine_game_is_one_game(self):
        # wine detaches its services from the tree; they are not more games.
        wine = "/home/u/.local/share/lutris/runners/wine/ge/bin/wine64-preloader"
        procs = table(
            proc(10, "lutris", exe="/usr/bin/python3.13", argv=["python3", "/usr/bin/lutris"], cgroup=LUTRIS),
            proc(11, "Overwatch.exe", exe=wine, argv=["Z:\\home\\u\\Games\\overwatch\\Overwatch.exe"], cgroup=LUTRIS),
            proc(12, "services.exe", exe=wine, argv=["C:\\windows\\system32\\services.exe"], cgroup=LUTRIS),
            proc(13, "wineserver", exe=wine.replace("wine64-preloader", "wineserver"), cgroup=LUTRIS))
        self.assertEqual(names(procs), ["overwatch"])
        self.assertEqual(detect.game_trees(procs, [11]), [{11, 12, 13}])

    def test_minecraft(self):
        java = proc(5, "java", exe="/usr/lib/jvm/21/bin/java",
                    argv=["java", "-Xmx4G", "-cp", "x.jar", "org.prismlauncher.EntryPoint"])
        self.assertEqual(names(table(java)), ["Minecraft"])
        self.assertEqual(names(table(proc(5, "java", argv=["java", "-jar", "build.jar"]))), [])

    def test_emulator(self):
        self.assertEqual(names(table(proc(5, "pcsx2-qt"))), ["pcsx2-qt"])

    def test_own_list(self):
        game = proc(5, "mygame", exe="/opt/mygame/mygame")
        self.assertEqual(names(table(game)), [])
        self.assertEqual(names(table(game), games=[detect.program_key(game)]), ["mygame"])

    def test_gamemode_reply(self):
        reply = ("([(14043, objectpath '/com/feralinteractive/GameMode/Games/14043'), "
                 "(15, '/com/feralinteractive/GameMode/Games/15')],)")
        self.assertEqual(detect.parse_gamemode_games(reply), {14043, 15})
        self.assertEqual(detect.parse_gamemode_games("(@a(io) [],)"), set())


class LeavesTheRestAlone(unittest.TestCase):
    def assertNoGame(self, *procs, **settings):
        self.assertEqual(names(table(*procs), **settings), [])

    def test_open_launchers(self):
        self.assertNoGame(proc(10, "steam.sh", exe="/usr/bin/bash", cgroup=f"{APPS}/app-steam-10.scope"),
                          STEAM_CLIENT, proc(12, "steamwebhelper", 100, cgroup=STEAM))
        self.assertNoGame(proc(10, "lutris", exe="/usr/bin/python3.13", cgroup=LUTRIS))
        self.assertNoGame(proc(10, "heroic", exe="/opt/Heroic/heroic", cgroup=HEROIC))

    def test_download_in_heroic(self):
        self.assertNoGame(proc(10, "legendary", argv=["legendary", "install", "X"], cgroup=HEROIC))

    def test_programs_that_only_mention_a_game(self):
        path = f"{LIBRARY}/The Finals/config.ini"
        for name in ("rg", "nvim", "bash", "python3", "rsync"):
            with self.subTest(name):
                self.assertNoGame(proc(10, name, argv=[name, path]))

    def test_steam_runtimes(self):
        for folder in ("Proton 9.0 (Beta)", "Proton - Experimental", "SteamLinuxRuntime_sniper"):
            with self.subTest(folder):
                self.assertNoGame(proc(10, "tool", exe=f"{LIBRARY}/{folder}/tool"))

    def test_first_run_installer(self):
        self.assertNoGame(proc(10, "reaper", argv=["reaper", "SteamLaunch", "AppId=7", "--", "iscriptevaluator.exe"]))

    def test_dismissed_title(self):
        self.assertNoGame(*steam_game(200, "Wallpaper Engine", 7), not_games=["Wallpaper Engine"])


class Transitions(unittest.TestCase):
    def setUp(self):
        self.detector = detect.Detector(eng.Config())
        self.one = steam_game(200, "Dying Light", 1)
        self.two = steam_game(300, "The Finals", 2)

    def poll(self, procs, times=1, start=1000.0):
        for step in range(times):
            game = self.detector.update(table(*procs), start + step)
        return game

    def test_needs_a_few_polls_and_a_quiet_exit(self):
        self.assertIsNone(self.poll(self.one, 2))
        self.assertEqual(self.poll(self.one).name, "Dying Light")
        self.assertIsNotNone(self.poll([], start=1010.0), "a loading screen is not an exit")
        self.assertIsNone(self.poll([], start=1030.0))

    def test_two_games_and_handover(self):
        game = self.poll(self.one + self.two, 3)
        self.assertEqual((game.pid, game.extra_roots), (200, (300,)))
        self.detector.promote(300)
        game = self.poll(self.one + self.two)
        self.assertEqual((game.pid, game.extra_roots), (300, (200,)))
        self.assertEqual(self.poll(self.one).pid, 200)

    def test_new_settings_keep_the_running_game(self):
        self.poll(self.one, 3)
        self.detector.configure(eng.Config())
        self.assertEqual(self.poll(self.one).pid, 200)

    def test_dismissing_ends_it_at_once(self):
        self.poll(self.one, 3)
        self.detector.configure(eng.Config({"not_games": ["Dying Light"]}))
        self.assertIsNone(self.poll(self.one))

    def test_games_on_the_same_proton_do_not_share_processes(self):
        trees = detect.game_trees(table(*self.one, *self.two), [200, 300])
        self.assertEqual(trees, [{200, 201, 202, 203}, {300, 301, 302, 303}])


if __name__ == "__main__":
    unittest.main()
