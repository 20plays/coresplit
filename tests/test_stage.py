"""The order of the bars, the advice under them, and the per-core readings."""

import os
import tempfile
import unittest

from support import eng, ryzen_9900x

os.environ["QT_QPA_PLATFORM"] = "offscreen"
try:
    import stage
except ImportError:
    stage = None


def ryzen(cores, per_cache):
    siblings = {cpu: sorted([cpu, (cpu + cores) % (2 * cores)]) for cpu in range(2 * cores)}
    caches = [[cpu for cpu in range(2 * cores) if cpu % cores // per_cache == index]
              for index in range(cores // per_cache)]
    return eng.Topology(range(2 * cores), caches, siblings)


HYBRID = eng.Topology(range(8), [range(4), range(4, 8)],
                      {0: [0, 1], 1: [0, 1], 2: [2, 3], 3: [2, 3], **{cpu: [cpu] for cpu in range(4, 8)}},
                      hybrid=True)


@unittest.skipIf(stage is None, "needs PySide6")
class Bars(unittest.TestCase):
    def order(self, topo, game, current=()):
        game = eng.parse_cpulist(game)
        order = stage.display_order(topo, game, set(topo.all_cpus) - game, current)
        self.assertEqual(sorted(order), sorted(map(tuple, topo.physical_cores())), "every core once")
        return [core[0] for core in order]

    def test_usual_order_when_the_game_leads_it(self):
        for game in ("0-5,12-17", "0-7,12-19", "0,12"):
            self.assertEqual(self.order(ryzen_9900x(), game), list(range(12)))

    def test_game_on_the_second_cache_moves_to_the_front(self):
        self.assertEqual(self.order(ryzen_9900x(), "6-11,18-23"), [*range(6, 12), *range(6)])
        self.assertEqual(self.order(ryzen_9900x(), "8,9,20,21"), [8, 9, 6, 7, 10, 11, *range(6)])

    def test_dragging_never_reshuffles(self):
        topo = ryzen(12, 3)
        order = stage.display_order(topo, {9, 21}, set(range(24)) - {9, 21})
        for cores in range(1, 12):
            game = {cpu for core in order[:cores] for cpu in core}
            again = stage.display_order(topo, game, set(range(24)) - game, order)
            self.assertEqual({cpu for core in again[:cores] for cpu in core}, game)

    def advice(self, topo, cores):
        return stage.advice(topo, *topo.split_by_core_count(cores))

    def test_advice(self):
        for topo, cores, words, warning in (
                (ryzen_9900x(), 6, "has its cache to itself", False),
                (ryzen_9900x(), 4, "shares its cache", False),
                (ryzen_9900x(), 8, "across both caches", True),
                (ryzen(12, 3), 6, "has 2 caches to itself", False),
                (ryzen(12, 3), 8, "across 3 caches", True),
                (ryzen(8, 8), 5, "any balance works", False),
                (HYBRID, 2, "stays on the performance cores", False),
                (HYBRID, 4, "efficiency cores", True)):
            with self.subTest(words):
                text, warned = self.advice(topo, cores)
                self.assertIn(words, text)
                self.assertEqual(warned, warning)

    def test_the_recommended_split_never_warns(self):
        for topo in (ryzen_9900x(), ryzen(12, 3), ryzen(16, 8), ryzen(8, 8), ryzen(96, 8), HYBRID):
            self.assertFalse(self.advice(topo, topo.recommended_game_cores())[1])


class CoreLoads(unittest.TestCase):
    def test_reads_the_share_of_busy_time(self):
        with tempfile.NamedTemporaryFile("w+") as file:
            def write(*lines):
                file.seek(0)
                file.truncate()
                file.write("cpu  1 1 1 1 1 1 1 1 0 0\n" + "\n".join(lines) + "\nintr 5 cpu9 1\n")
                file.flush()
            loads = eng.CoreLoads(file.name)
            write("cpu0 100 0 0 100 0 0 0 0 0 0", "cpu1 50 0 0 50 0 0 0 0 0 0")
            self.assertEqual(loads.sample(), {}, "one reading says nothing yet")
            write("cpu0 175 0 0 120 5 0 0 0 75 0", "cpu1 50 0 0 150 0 0 0 0 0 0", "cpu2 9 0 0 9 0 0 0 0 0 0")
            self.assertEqual(loads.sample(), {0: 75.0, 1: 0.0}, "waiting for a disk is idle")
            self.assertEqual(loads.sample(), {}, "no time has passed")

    def test_this_machine(self):
        loads = eng.CoreLoads()
        loads.sample()
        end = os.times().elapsed + 0.2
        while os.times().elapsed < end:
            pass
        self.assertGreater(max(loads.sample().values()), 20)


if __name__ == "__main__":
    unittest.main()
