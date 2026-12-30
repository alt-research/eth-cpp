"""Offline checks for peer-import row and Orbit RPC comparison."""
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import hashlib
import json
import sys
import tempfile
from types import SimpleNamespace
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

    def test_invalid_audit_jobs(self):
        for value in ("0", "-1", "65"):
            with self.subTest(value=value), patch.object(sys, "argv", [
                    "orbit_sync.py", "eth-cpp", "--audit-jobs", value]), \
                    patch.object(orbit_sync, "prepare") as prepare, redirect_stderr(StringIO()) as err:
                with self.assertRaises(SystemExit) as exc:
                    orbit_sync.main()
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("1 to 64 audit jobs", err.getvalue())
                prepare.assert_not_called()

    def test_matches(self):
        self.check(self.origin, self.one, self.two)

    def test_live_snap_page_repair_controls(self):
        from orbit_live_snap import damage_pages, restored

        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            files = {name: directory / name for name in
                     ("0-0x01", "2-0x02", "2-0x03.part", "8-0x04", "4-0x05")}
            for name, page in files.items():
                page.write_bytes(name.encode())
            changed = damage_pages(directory)
            self.assertEqual(set(changed), {files["0-0x01"], files["2-0x02"]})
            self.assertFalse(restored(changed))
            files["0-0x01"].unlink()
            self.assertFalse(restored(changed))
            for page, original in changed.items():
                page.write_bytes(page.name.encode())
                self.assertEqual(hashlib.sha256(page.read_bytes()).hexdigest(), original)
            self.assertTrue(restored(changed))
            self.assertTrue(all(page.read_bytes() == name.encode() for name, page in files.items()))

    def test_interrupted_snap_requires_unpublished_head(self):
        from orbit_live_snap import ensure_unpublished

        def at(height):
            def call(method):
                self.assertEqual(method, "eth_blockNumber")
                return hex(height)
            return call

        ensure_unpublished(at(0), 9942)
        for n in (9878, 9942):
            with self.assertRaisesRegex(AssertionError, f"published block {n} before"):
                ensure_unpublished(at(n), 9942)

    def test_ordered_transaction_hashes(self):
        a, b = "0x" + "17" * 32, "0x" + "28" * 32
        expected = hashlib.sha256(bytes.fromhex(a[2:] + b[2:])).hexdigest()
        self.snapshot.update(transactions=2, sha256OfOrderedTransactionHashes="0x" + expected)
        self.rows = self.rows.replace("first 1", "first 2")
        for txs in ([a, b], [{"hash": a}, {"hash": b}]):
            self.check(self.origin, dict(self.one, transactions=txs), self.two)
        for txs in ([b, a], [a, a], [a, "0x" + "00" * 32]):
            with self.subTest(txs=txs), self.assertRaisesRegex(ValueError, "ordered RPC"):
                self.check(self.origin, dict(self.one, transactions=txs), self.two)
        for bad in (None, {}, {"hash": "0x11"}, "0x" + "xx" * 32, "0x" + "  " * 32):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "invalid RPC transaction hash"):
                self.check(self.origin, dict(self.one, transactions=[a, bad]), self.two)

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

    def test_compact_checked_transactions(self):
        tx = "0x" + "17" * 32
        digest = "0x" + hashlib.sha256(bytes.fromhex(tx[2:])).hexdigest()
        snapshot = dict(self.snapshot, chainId=708091751)
        with tempfile.TemporaryDirectory() as folder, patch.object(orbit_sync.orbit, "ANCHOR", "genesis"), \
                patch.object(orbit_sync.orbit, "batch") as batch, redirect_stdout(StringIO()):
            cache = Path(folder)
            full = cache / "blocks"
            full.mkdir()
            checked = cache / "checked-headers"
            raw = json.dumps(dict(self.one, transactions=[dict(hash=tx, input="0x1234")]))
            (full / "000000.json").write_text(json.dumps(dict(self.origin, transactions=[])))
            (full / "000001.json").write_text(raw)
            (full / "000002.json").write_text("unfinalized data must never be used")
            batch.return_value = [self.two]

            def run(left="", right="", save=True):
                compare_rpc(snapshot, StringIO(self.rows + left), StringIO(self.rows + right), cache, save)

            run()
            self.assertFalse(list(checked.iterdir()))  # A count-only snapshot cannot certify hashes.
            snapshot["sha256OfOrderedTransactionHashes"] = "0x" + "00" * 32
            with self.assertRaisesRegex(ValueError, "ordered RPC"):
                run()
            self.assertFalse(list(checked.iterdir()))
            snapshot["sha256OfOrderedTransactionHashes"] = digest
            for left, right in (("extra", ""), ("", "extra")):
                with self.assertRaisesRegex(ValueError, "trailing audit"):
                    run(left, right)
                self.assertFalse(list(checked.iterdir()))
            run(save=False)
            self.assertFalse(list(checked.iterdir()))
            run()
            self.assertEqual((full / "000001.json").read_text(), raw)
            compact = checked / "000001.json"
            self.assertEqual(json.loads(compact.read_text()), dict(self.one, transactions=[tx]))
            self.assertFalse((checked / "000002.json").exists())
            batch.reset_mock()
            run()
            batch.assert_called_once_with([("eth_getBlockByNumber", ["0x2", False])])
            compact.write_text(json.dumps(dict(self.one, transactions=["0x" + "28" * 32])))
            with self.assertRaisesRegex(ValueError, "ordered RPC"):
                run()

    def test_replay_uses_separate_storage(self):
        with tempfile.TemporaryDirectory() as work:
            primary, other = Path(work) / "primary", Path(work) / "second"
            for folder in (primary, other):
                folder.mkdir()
            orbit_sync.separate_databases(primary, other)
            with self.assertRaisesRegex(ValueError, "separate"):
                orbit_sync.separate_databases(primary, primary)
            (primary / "chain.sqlite").touch()
            (other / "chain.sqlite").symlink_to(primary / "chain.sqlite")
            with self.assertRaisesRegex(ValueError, "separate"):
                orbit_sync.separate_databases(primary, other)

    def test_shorter_head_needs_positive_confirmation(self):
        orbit = orbit_sync.orbit
        def response(*values):
            return json.dumps([dict(id=i, result=v) for i, v in enumerate(values)])
        with patch.object(orbit, "download") as rpc:
            rpc.side_effect = [response(None, self.one), response(self.one)]
            self.assertFalse(orbit_sync.tip_matches(self.snapshot, latest=True))
            rpc.side_effect = [response(None), response(self.two)]
            with self.assertRaises(orbit.MissingHeight):
                orbit_sync.tip_matches(self.snapshot)
            rpc.side_effect = [response(None), response(self.origin)]
            with self.assertRaises(orbit.MissingHeight):
                orbit_sync.tip_matches(self.snapshot)
            for bad in (dict(id=1), dict(id=1, error={}), dict(id=1, result=None),
                        dict(id=True, result=self.one)):
                rpc.side_effect = [json.dumps([dict(id=0, result=None), bad])]
                with self.assertRaises(ValueError) as failure:
                    orbit_sync.tip_matches(self.snapshot, latest=True)
                self.assertNotIsInstance(failure.exception, orbit.MissingHeight)

    def test_verified_replay(self):
        report = dict(self.snapshot, chainId=708091751)
        rows = self.rows
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            spec = root / "genesis.json"
            spec.write_text("{}")
            args = SimpleNamespace(client=root / "peer", data=root, verify_with=root / "replay",
                                   verify_data=root / "other", jobs=2, audit_jobs=3, commit_interval=32,
                                   rpc_cache=None, cache=None)

            def run(cmd, **options):
                if cmd[1] == "sync":
                    self.assertNotIn("--peers", cmd)
                    self.assertEqual(cmd[cmd.index("--db") + 1], args.verify_data / "chain.sqlite")
                    return
                self.assertEqual((cmd[1], cmd[-3:]), ("audit", ["--jobs", "3", "--rows"]))
                options["stdout"].write((rows if cmd[0] == args.verify_with.resolve() else self.rows).encode())
                return SimpleNamespace(stderr=json.dumps(report).encode())

            output = root / "verified.rows"
            with patch.object(orbit_sync.subprocess, "run", side_effect=run), \
                    patch.object(orbit_sync.orbit, "batch") as batch, \
                    patch.object(orbit_sync.orbit, "ANCHOR", "genesis"), redirect_stderr(StringIO()):
                snapshot = deepcopy(self.snapshot)
                batch.return_value = [dict(self.two, hash="replacement")]
                self.assertFalse(orbit_sync.verify_replay(args, snapshot, spec))
                self.assertFalse(output.exists())
                self.assertEqual(snapshot, self.snapshot)
                replacement = dict(self.two, hash="replacement")
                for tail in (self.two, replacement):
                    batch.side_effect = [[self.two], [self.origin, self.one, tail], [replacement]]
                    self.assertFalse(orbit_sync.verify_replay(args, snapshot, spec))
                    self.assertFalse(output.exists())
                batch.side_effect = [[self.two], [self.origin, self.one, replacement], [self.two]]
                with self.assertRaisesRegex(ValueError, "RPC mismatch"):
                    orbit_sync.verify_replay(args, snapshot, spec)
                self.assertFalse(output.exists())
                batch.side_effect = [[self.two], [self.origin, self.one, self.two], [self.two]]
                self.assertTrue(orbit_sync.verify_replay(args, snapshot, spec))
                self.assertEqual(output.read_text(), self.rows)
                self.assertEqual(snapshot["matchingImportRowsSha256"],
                                 hashlib.sha256(self.rows.encode()).hexdigest())
                self.assertEqual(snapshot["rpcVerifiedThrough"], 2)
                # A stale target can vanish during the per-height comparison.
                # Missing finalized data or a hole below a stable head is fatal.
                missing = orbit_sync.orbit.MissingHeight
                batch.side_effect = [[self.two], missing(2), missing(2), [self.one]]
                self.assertFalse(orbit_sync.verify_replay(args, snapshot, spec))
                for replies in ([[self.two], missing(1)], [[self.two], missing(2), [self.two]]):
                    batch.side_effect = replies
                    with self.assertRaises(missing):
                        orbit_sync.verify_replay(args, snapshot, spec)
                    self.assertEqual(output.read_text(), self.rows)
                # A valid previous report survives a backend disagreement.
                rows = self.rows.replace("root1", "wrong")
                batch.side_effect = [[self.two], [self.origin, self.one, self.two]]
                with self.assertRaisesRegex(ValueError, "mismatched import"):
                    orbit_sync.verify_replay(args, snapshot, spec)
                self.assertEqual(output.read_text(), self.rows)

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
    @staticmethod
    def command(folder, rounds):
        return ["orbit_sync.py", "peer", "--data", str(folder), "--rounds", str(rounds),
                "--transport", "transport", "--peers", "peers", "--verify-with", "replay",
                "--verify-data", str(folder / "second")]

    @staticmethod
    def choice(height, finalized):
        return dict(observed="now", latest=dict(number=hex(height), hash=f"tip-{height}"),
                    safe=dict(hash=finalized), finalized=dict(hash=finalized))

    def test_checkpoint_rejection_preserves_previous_report(self):
        choice = self.choice(13870, "final")
        for failure in (orbit_sync.BeaconPending("optimistic"), ValueError("wrong hash")):
            for after in (False, True):
                checks = [None, failure] if after else [failure]
                with self.subTest(failure=failure, after=after), tempfile.TemporaryDirectory() as tmp:
                    folder = Path(tmp)
                    report = folder / "synced.json"
                    report.write_text("previous")
                    with patch.object(sys, "argv", self.command(folder, 1)), \
                            patch.object(orbit_sync, "prepare", return_value=folder / "genesis.json"), \
                            patch.object(orbit_sync, "snapshot", return_value=deepcopy(choice)), \
                            patch.object(orbit_sync, "check_beacon", side_effect=checks), \
                            patch.object(orbit_sync.subprocess, "run") as run, \
                            patch.object(orbit_sync.orbit, "batch", return_value=[choice["latest"]] * 2), \
                            patch.object(orbit_sync, "verify_replay") as replay, redirect_stderr(StringIO()):
                        with self.assertRaisesRegex(type(failure), str(failure)):
                            orbit_sync.main()
                        self.assertEqual(run.call_count, int(after))
                        replay.assert_not_called()
                        self.assertEqual(report.read_text(), "previous")

    def test_refreshes_checkpoint_before_each_import(self):
        # A resumed run first sees optimistic finality. By the time the
        # confirmed fork choice is installed, latest has advanced again.
        choices = [self.choice(13870, "optimistic"), self.choice(13870, "first"),
                   self.choice(13871, "second")]
        old, new = (c["latest"] for c in choices[1:])
        events = []

        def beacon(checkpoint):
            events.append(("check", checkpoint["hash"]))
            if checkpoint["hash"] == "optimistic":
                raise orbit_sync.BeaconPending("optimistic")

        def sync(cmd, check):
            self.assertTrue(check)
            events.append((cmd[1], cmd[cmd.index("--finalized") + 1]))

        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with patch.object(sys, "argv", self.command(folder, 3)), \
                    patch.object(orbit_sync, "prepare", return_value=folder / "genesis.json"), \
                    patch.object(orbit_sync, "snapshot", side_effect=choices), \
                    patch.object(orbit_sync, "check_beacon", side_effect=beacon), \
                    patch.object(orbit_sync.subprocess, "run", side_effect=sync), \
                    patch.object(orbit_sync.orbit, "batch", side_effect=[[old, new], [new, new]]), \
                    patch.object(orbit_sync.time, "sleep"), redirect_stderr(StringIO()), \
                    patch.object(orbit_sync, "verify_replay", return_value=True) as replay:
                orbit_sync.main()
                self.assertEqual(events, [("check", "optimistic"), ("check", "first"),
                                          ("sync", "first"), ("check", "second"),
                                          ("sync", "second"), ("check", "second")])
                replay.assert_called_once()
                self.assertEqual(replay.call_args.args[1]["latest"], new)
                self.assertEqual(json.loads((folder / "synced.json").read_bytes())["latest"], new)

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
