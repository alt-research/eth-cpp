"""Offline checks for peer-import row and Orbit RPC comparison."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import json
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from compare_orbit import compare, compare_rpc
import orbit_sync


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

    def test_checked_cache(self):
        snapshot = dict(self.snapshot, chainId=708091751)
        with tempfile.TemporaryDirectory() as folder, patch.object(orbit_sync.orbit, "ANCHOR", "genesis"), \
                patch.object(orbit_sync.orbit, "batch") as batch, redirect_stdout(StringIO()):
            cache = Path(folder)
            def run():
                compare_rpc(snapshot, StringIO(self.rows), StringIO(self.rows), cache, True)
            batch.return_value = [self.origin, self.one, dict(self.two, parentHash="orphan")]
            with self.assertRaisesRegex(ValueError, "RPC mismatch"):
                run()
            self.assertFalse(list(cache.rglob("*.json")))
            batch.return_value = [self.origin, self.one, self.two]
            run()
            self.assertEqual(sorted(p.name for p in cache.rglob("*.json")), ["000000.json", "000001.json"])
            self.assertFalse((cache / "blocks").exists())
            batch.reset_mock()
            batch.return_value = [self.two]
            run()
            batch.assert_called_once_with([("eth_getBlockByNumber", ["0x2", False])])
            (cache / "checked-headers/000001.json").write_text(json.dumps(dict(self.one, hash="bad")))
            with self.assertRaisesRegex(ValueError, "RPC mismatch at height 1"):
                run()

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


class BeaconTest(unittest.TestCase):
    def test_confirmed_checkpoint(self):
        checkpoint = dict(number="0x10", slotNumber="0x21", hash="block", stateRoot="state")
        payload = dict(block_number="16", slot_number="33", block_hash="block", state_root="state")

        def verify(body=payload, optimistic=False, finalized=True):
            result = dict(execution_optimistic=optimistic, finalized=finalized,
                          data=dict(message=dict(payload=body)))
            with patch.object(orbit_sync.orbit, "download", return_value=json.dumps(result)) as fetch:
                orbit_sync.check_beacon(checkpoint)
                fetch.assert_called_once_with(orbit_sync.BEACON + "33")

        verify()
        for args in (dict(optimistic=True), dict(finalized=False), dict(optimistic=None)):
            with self.assertRaises(orbit_sync.BeaconPending):
                verify(**args)
        for field in payload:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                # Mismatches must fail immediately even if the node is optimistic.
                verify(dict(payload, **{field: "0"}), optimistic=True)


if __name__ == "__main__":
    unittest.main()
