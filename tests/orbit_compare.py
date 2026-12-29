"""Offline checks for peer-import row and Orbit RPC comparison."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from compare_orbit import compare


class Comparison(unittest.TestCase):
    def setUp(self):
        self.origin = dict(number="0x0", hash="genesis", stateRoot="root0")
        self.one = dict(number="0x1", hash="first", stateRoot="root1", parentHash="genesis",
                        transactions=["tx"], gasUsed="0x10")
        self.two = dict(number="0x2", hash="second", stateRoot="root2", parentHash="first",
                        transactions=[], gasUsed="0x0")
        self.snapshot = dict(genesis="genesis", finalized=self.one, safe=deepcopy(self.one),
                             latest=self.two, gasUsed=16, transactions=1, blocksAfterGenesis=2)
        self.rows = "1 first 1 16 root1\n2 second 0 0 root2\n"

    def check(self, *blocks):
        with redirect_stdout(StringIO()):
            compare(self.snapshot, StringIO(self.rows), StringIO(self.rows), iter(blocks))

    def test_matches(self):
        self.check(self.origin, self.one, self.two)

    def test_inconsistent_tags(self):
        self.snapshot["safe"]["stateRoot"] = "wrong"
        with self.assertRaisesRegex(ValueError, "conflicting checkpoints"):
            self.check(self.origin, self.one, self.two)

    def test_missing_block(self):
        with self.assertRaisesRegex(ValueError, "missing RPC block at height 2"):
            self.check(self.origin, self.one)

    def test_bad_parent_or_payload(self):
        for key, value in dict(parentHash="other", hash="other", gasUsed="0x1", stateRoot="other",
                               transactions=["extra"], number="0x3").items():
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, "RPC mismatch at height 2"):
                self.check(self.origin, self.one, dict(self.two, **{key: value}))


if __name__ == "__main__":
    unittest.main()
