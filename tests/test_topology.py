import tempfile
import unittest
from pathlib import Path

from support import SANDBOX, eng, ryzen_9900x


def machine(caches, threads=None, offline=(), hybrid=None):
    """A sysfs tree. `caches` is [(cpulist, "32768K")], `threads` SMT pairs."""
    root = Path(tempfile.mkdtemp(dir=SANDBOX))
    cpus = set().union(*(eng.parse_cpulist(spec) for spec, _size in caches))
    pairs = {cpu: spec for spec in threads or () for cpu in eng.parse_cpulist(spec)}
    base = root / "system/cpu"
    for spec, size in caches:
        for cpu in eng.parse_cpulist(spec):
            node = base / f"cpu{cpu}"
            node.mkdir(parents=True)
            if cpu in offline:
                continue
            for name, text in (("cache/index3/shared_cpu_list", spec), ("cache/index3/size", size),
                               ("topology/thread_siblings_list", pairs.get(cpu, str(cpu)))):
                (node / name).parent.mkdir(parents=True, exist_ok=True)
                (node / name).write_text(text + "\n")
    (base / "online").write_text(eng.format_cpulist(cpus - set(offline)) + "\n")
    if hybrid:
        (root / "cpu_core").mkdir()
        (root / "cpu_core/cpus").write_text(hybrid + "\n")
    return eng.Topology.read(root)


def split(topo):
    return tuple(eng.format_cpulist(side) for side in topo.default_split())


class DefaultSplit(unittest.TestCase):
    def test_two_ccds(self):
        topo = machine([("0-5,12-17", "32768K"), ("6-11,18-23", "32768K")],
                       [f"{cpu},{cpu + 12}" for cpu in range(12)])
        self.assertEqual(split(topo), ("0-5,12-17", "6-11,18-23"))

    def test_x3d_cache_on_the_second_ccd(self):
        topo = machine([("0-7", "32768K"), ("8-15", "98304K")])
        self.assertEqual(split(topo), ("8-15", "0-7"))
        self.assertEqual(topo.span(topo.split_by_core_count(8)[0]), 1)

    def test_four_small_domains(self):  # 3900X
        topo = machine([(f"{n}-{n + 2}", "16384K") for n in (0, 3, 6, 9)])
        self.assertEqual(split(topo), ("0-5", "6-11"))

    def test_single_cache_favours_the_game(self):
        self.assertEqual(split(machine([("0-5", "32768K")])), ("0-3", "4-5"))

    def test_performance_and_efficiency_cores(self):
        topo = machine([("0-23", "36864K")], [f"{n}-{n + 1}" for n in range(0, 16, 2)], hybrid="0-15")
        self.assertEqual(split(topo), ("0-15", "16-23"))

    def test_offline_cpus_do_not_count(self):
        topo = machine([("0-3", "1K"), ("4-7", "1K")], offline={6, 7})
        self.assertEqual(split(topo), ("0-3", "4-5"))

    def test_one_core_does_not_crash(self):
        machine([("0", "1K")]).default_split()


class Slices(unittest.TestCase):
    def test_whole_cores_for_each_game(self):
        topo = ryzen_9900x()
        side = topo.default_split()[0]
        parts = topo.split_side(side, 2)
        self.assertEqual([eng.format_cpulist(part) for part in parts], ["0-2,12-14", "3-5,15-17"])

    def test_more_games_than_cores(self):
        parts = ryzen_9900x().split_side({0, 12}, 3)
        self.assertEqual(parts, [{0, 12}] * 3)


class CpuLists(unittest.TestCase):
    def test_round_trip(self):
        self.assertEqual(eng.format_cpulist(eng.parse_cpulist("0-2, 5,7-8")), "0-2,5,7-8")
        self.assertEqual(eng.parse_cpulist("x,3-y,,4"), {4})


if __name__ == "__main__":
    unittest.main()
