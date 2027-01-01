"""Linux worker accounting and result validation for tools/compare.py."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


RUNNER = Path(__file__).resolve().parents[1] / "tools" / "compare.py"
CLIENT = """#!/usr/bin/env python3
import sys
from pathlib import Path
sys.stderr.write("x" * 131072)
for f in sys.argv[1:]:
    if f.endswith(".json"):
        n = int(Path(f).stem)
        print(f"{n} 0x{n:064x} is valid, with {100 + n} gas")
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux wait4 accounting")
class Compare(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.client, self.ref = root / "client", root / "ref"
        for exe in (self.client, self.ref):
            exe.write_text(CLIENT)
            exe.chmod(0o700)
        self.inputs = [root / f"{i}.json" for i in (1, 2, 3, 4)]
        for i, f in enumerate(self.inputs):
            f.write_text(" " * i + "{}")

    def invoke(self, *opts, fail=None):
        result = subprocess.run([sys.executable, "-B", RUNNER, "--rounds", "2", *opts,
                                 self.client, self.ref, *self.inputs],
                                capture_output=True, text=True, timeout=20)
        if fail:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(fail, result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr[-400:])
        return json.loads(result.stdout)

    def check_samples(self, report, count):
        for name in ("eth-cpp", "eth-rattle"):
            samples = report["resources"][name]
            self.assertEqual(len(samples), 2)  # excludes the warm-up
            for sample in samples:
                workers = sample["workers"]
                self.assertEqual(len(workers), count)
                self.assertGreater(sample["max_process_rss_kib"], 0)
                self.assertEqual(sample["max_process_rss_kib"], max(w["peak_rss_kib"] for w in workers))
                self.assertAlmostEqual(sample["cpu_seconds"],
                                       sum(w["user_seconds"] + w["system_seconds"] for w in workers))

    def test_opt_in(self):
        plain = self.invoke()
        self.assertNotIn("resources", plain)
        report = self.invoke("--resources")
        self.check_samples(report, 1)
        self.assertEqual(report["outputs_sha256"], plain["outputs_sha256"])
        self.assertEqual(report["gas"], 410)

    def test_shards(self):
        cpus = sorted(os.sched_getaffinity(0))[:2]
        if len(cpus) < 2 or not shutil.which("taskset"):
            self.skipTest("two CPUs and taskset required")
        report = self.invoke("--resources", "--batch", "--jobs", "2", "--shard-both",
                             "--cpus", ",".join(map(str, cpus)))
        self.check_samples(report, 2)
        self.assertEqual(report["outputs_sha256"], self.invoke()["outputs_sha256"])

    def test_no_partial_results(self):
        self.ref.write_text(CLIENT.replace("100 + n", "101 + n"))
        self.invoke("--resources", fail="block, hash or gas mismatch")
        self.ref.write_text(CLIENT + "\nraise SystemExit('replay failed')\n")
        self.invoke("--resources", fail="replay failed")


if __name__ == "__main__":
    unittest.main()
