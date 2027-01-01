"""Offline checks for peer-import row and Orbit RPC comparison."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from copy import deepcopy
from io import BytesIO, StringIO
from pathlib import Path
import gzip
import hashlib
import json
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from compare_orbit import compare, compare_rpc, rpc_blocks
import devnet_head
import orbit_finality
import orbit_sync
import public_devnet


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

    def test_rpc_compression(self):
        orbit = orbit_sync.orbit
        calls = [("eth_chainId", []), ("eth_blockNumber", [])]
        raw = json.dumps([{"id": 1, "result": "0x1"}, {"id": 0, "result": "0x2"}]).encode()

        def query(data, encoding=None, length=None):
            reply = BytesIO(data)
            reply.headers = {}
            if length is not None:
                reply.headers["Content-Length"] = str(length)
            if encoding is not None:
                reply.headers["Content-Encoding"] = encoding
            with patch.object(orbit.urllib.request, "urlopen", return_value=reply) as fetch:
                rows = orbit.batch(calls)
                self.assertEqual(fetch.call_args.args[0].get_header("Accept-encoding"), "gzip")
                return rows

        packed = gzip.compress(raw)
        for data, encoding in ((raw, None), (raw, "identity"), (packed, "GZip")):
            self.assertEqual(query(data, encoding, len(data)), ["0x2", "0x1"])
        with self.assertRaisesRegex(ValueError, "invalid gzip"):
            query(packed[:-1], "gzip")
        with self.assertRaisesRegex(ValueError, "invalid gzip"):
            query(packed[:-8] + bytes(8), "gzip")
        with self.assertRaisesRegex(ValueError, "incomplete RPC"):
            query(packed, "gzip", len(packed) + 1)
        with self.assertRaisesRegex(ValueError, "unsupported RPC"):
            query(raw, "br")
        with patch.object(orbit, "MAX_CAPTURE_BYTES", 100):
            with self.assertRaisesRegex(ValueError, "oversized RPC"):
                query(raw + b" " * 100)
            with self.assertRaisesRegex(ValueError, "oversized compressed"):
                query(gzip.compress(raw + b" " * 100), "gzip")
        with self.assertRaisesRegex(ValueError, "duplicate RPC"):
            query(gzip.compress(raw.replace(b'"id": 1', b'"id": 0')), "gzip")

    def test_receipt_connection(self):
        calls = [("eth_getBlockReceipts", ["0x2"])]
        raw = b'[{"id":0,"result":[]}]'
        def reply(data=raw, *, status=200, encoding="identity", size=None):
            response = BytesIO(data)
            response.status = status
            response.headers = {"Content-Encoding": encoding, "Content-Length": str(
                len(data) if size is None else size)}
            return response

        network = "orb-devnet-2"
        with patch.object(orbit_sync.urllib.request, "getproxies", return_value={}), \
                patch.object(orbit_sync.http.client, "HTTPSConnection") as connect:
            conn = connect.return_value
            conn.getresponse.side_effect = [reply(), orbit_sync.http.client.RemoteDisconnected(),
                                            reply(gzip.compress(raw), encoding="gzip")]
            with orbit_sync.receipt_batches(network, True) as fetch:
                self.assertEqual(fetch(calls), [[]])
                self.assertEqual(fetch(calls), [[]])
            connect.assert_called_once_with("rpc.orb-devnet-2.ethpandaops.io", timeout=60)
            self.assertEqual(conn.request.call_count, 3)
            self.assertEqual(conn.request.call_args_list[1], conn.request.call_args_list[2])
            self.assertEqual(conn.request.call_args.kwargs["headers"]["Accept-Encoding"], "gzip")
            self.assertEqual(conn.close.call_count, 2)

            for response, error in ((reply(status=429), "HTTP 429"),
                                    (reply(size=len(raw) + 1), "incomplete RPC"),
                                    (reply(gzip.compress(raw)[:-1], encoding="gzip"), "invalid gzip"),
                                    (reply(b'[{"id":1,"result":[]}]'), "incomplete or duplicate")):
                conn.reset_mock()
                conn.getresponse.side_effect = [response]
                with orbit_sync.receipt_batches(network, True) as fetch:
                    with self.assertRaisesRegex(ValueError, error):
                        fetch(calls)
                conn.request.assert_called_once()
                conn.close.assert_called_once()
            conn.reset_mock()
            conn.sock = None
            conn.getresponse.side_effect = ConnectionResetError
            with self.assertRaises(ConnectionResetError), orbit_sync.receipt_batches(network, True) as fetch:
                fetch(calls)
            conn.request.assert_called_once()
            conn.close.assert_called_once()
        with patch.object(orbit_sync.urllib.request, "getproxies", return_value={"https": "proxy"}), \
                patch.object(orbit_sync, "rpc_batch", return_value=[[]]) as batch:
            with orbit_sync.receipt_batches(network, True) as fetch:
                self.assertEqual(fetch(calls), [[]])
            batch.assert_called_once_with(network, calls)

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

    def test_live_snap_checks_audit_before_pivot(self):
        from orbit_live_snap import inputs

        def block(i):
            return dict(number=hex(i), hash=f"block{i}", stateRoot=f"root{i}")

        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            rows = [f"{i} block{i} 1 21000 root{i}\n" for i in range(1, 101)]
            snapshot = dict(genesis=orbit_sync.orbit.ANCHOR, chainId=708091751,
                            latest=block(100), safe=block(90), finalized=block(80),
                            rpcVerifiedThrough=100, blocksAfterGenesis=100,
                            transactions=100, gasUsed=2100000)

            def read(first):
                raw = (first + "".join(rows[1:])).encode("ascii")
                (directory / "verified.rows").write_bytes(raw)
                snapshot["matchingImportRowsSha256"] = hashlib.sha256(raw).hexdigest()
                (directory / "synced.json").write_text(json.dumps(snapshot))
                return inputs(directory, 3)

            self.assertEqual(read(rows[0])[0], snapshot)
            for bad in ("1 block1 2 21000 root1\n", "1 block1 1 21001 root1\n"):
                with self.assertRaisesRegex(ValueError, "audit totals"):
                    read(bad)
            for bad in ("1 block1 1 21000\n", "1 block1 -1 21000 root1\n"):
                with self.assertRaisesRegex(ValueError, "audit row at block 1"):
                    read(bad)

    def test_concurrent_snap_requires_matching_audit(self):
        from orbit_live_snap import staging_targets, await_audit

        def block(i):
            return dict(number=hex(i), hash=f"block{i}", stateRoot=f"root{i}")

        pending = dict(observed="start", rechecked="target", genesis=orbit_sync.orbit.ANCHOR,
                       latest=block(100), safe=block(90), finalized=block(80))
        blocks = [block(i) for i in (33, 97, 99, 100)]
        network = "orb-devnet-2"
        current = dict(pending, genesis=orbit_sync.pins(network)[1], network=network, chainId=708091751)
        with patch.object(orbit_sync, "rpc_batch", return_value=blocks) as rpc:
            with self.assertRaisesRegex(ValueError, "missing provisional chain ID"):
                staging_targets(pending, 3, 2, network)
            for invalid in (dict(pending, chainId=708091751), dict(current, network="orb-devnet-1"),
                            dict(current, chainId=1)):
                with self.assertRaisesRegex(ValueError, "different network"):
                    staging_targets(invalid, 3, 2, network)
            rpc.assert_not_called()
            self.assertEqual(list(staging_targets(current, 3, 2, network)), [33, 97, 99, 100])
            self.assertEqual(rpc.call_args.args[0], network)
        with patch.object(orbit_sync.orbit, "batch", return_value=blocks):
            targets = staging_targets(pending, 3, 2)
            self.assertEqual(list(targets), [33, 97, 99, 100])
            blocks[-1]["hash"] = "reorg"
            with self.assertRaisesRegex(ValueError, "head changed"):
                staging_targets(pending, 3, 2)
            blocks[0]["number"] = "0x20"
            with self.assertRaisesRegex(ValueError, "height"):
                staging_targets(pending, 3, 2)
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            raw = "".join(f"{i} block{i} 1 21000 root{i}\n" for i in range(1, 101)).encode()
            (directory / "verified.rows").write_bytes(raw)
            snap = dict(pending, chainId=708091751, blocksAfterGenesis=100, rpcVerifiedThrough=100,
                        transactions=100, gasUsed=2100000, matchingImportRowsSha256=hashlib.sha256(raw).hexdigest())
            report = directory / "synced.json"
            report.write_text(json.dumps(dict(snap, rechecked="old")))
            with patch("time.monotonic", side_effect=[0, 2]), patch("time.sleep"):
                with self.assertRaises(TimeoutError):
                    await_audit(directory, pending, targets, 3, 1)
            report.write_text(json.dumps(snap))
            self.assertEqual(await_audit(directory, pending, targets, 3, time.monotonic() + 5)[0], snap)
            with self.assertRaisesRegex(ValueError, "safe changed"):
                await_audit(directory, dict(pending, safe=block(89)), targets, 3, time.monotonic() + 5)
            for i in targets:
                for wrong in [("wrong", f"root{i}"), (f"block{i}", "wrong")]:
                    with self.assertRaisesRegex(ValueError, f"block {i} changed"):
                        await_audit(directory, pending, {**targets, i: wrong}, 3, time.monotonic() + 5)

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

    def test_sparse_finalized_cache(self):
        snapshot = dict(self.snapshot, chainId=708091751)
        with tempfile.TemporaryDirectory() as folder, patch.object(orbit_sync.orbit, "ANCHOR", "genesis"), \
                patch.object(orbit_sync.orbit, "batch") as batch, redirect_stdout(StringIO()):
            cache = Path(folder)
            checked = cache / "checked-headers"
            checked.mkdir()
            # Missing genesis must not invalidate later finalized captures.
            # A cached entry beyond finality is never eligible.
            one = checked / "000001.json"
            one.write_text(json.dumps(self.one))
            (checked / "000002.json").write_text("stale")
            batch.return_value = [self.origin, self.two]
            compare_rpc(snapshot, StringIO(self.rows), StringIO(self.rows), cache, True)
            batch.assert_called_once_with([("eth_getBlockByNumber", [n, False]) for n in ("0x0", "0x2")])
            genesis = checked / "000000.json"
            self.assertEqual(json.loads(genesis.read_bytes()), self.origin)
            genesis.unlink()
            one.write_text(json.dumps(dict(self.one, parentHash="wrong")))
            with self.assertRaisesRegex(ValueError, "RPC mismatch at height 1"):
                compare_rpc(snapshot, StringIO(self.rows), StringIO(self.rows), cache, True)
            self.assertFalse(genesis.exists())

    def test_sparse_rpc_batch_boundaries(self):
        snapshot = dict(self.snapshot, chainId=708091751, blocksAfterGenesis=289,
                        finalized=dict(number=hex(272)))
        with tempfile.TemporaryDirectory() as folder, patch.object(orbit_sync.orbit, "ANCHOR", "genesis"), \
                patch.object(orbit_sync.orbit, "batch") as batch, patch("compare_orbit.time.sleep") as wait:
            cache = Path(folder)
            checked = cache / "checked-headers"
            checked.mkdir()
            for height in range(273):
                if height != 256:
                    (checked / f"{height:06d}.json").write_text(json.dumps(height))
            batch.side_effect = lambda calls: [int(params[0], 16) for _, params in calls]
            self.assertEqual(list(rpc_blocks(snapshot, cache)), list(range(290)))
            self.assertEqual([len(c.args[0]) for c in batch.call_args_list], [16, 2])
            wait.assert_called_once_with(0.35)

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

    def test_single_audit_rpc(self):
        tx = "0x" + "17" * 32
        digest = "0x" + hashlib.sha256(bytes.fromhex(tx[2:])).hexdigest()
        report = dict(self.snapshot, chainId=708091751, sha256OfOrderedTransactionHashes=digest)
        one = dict(self.one, transactions=[tx])
        with tempfile.TemporaryDirectory() as tmp, patch.object(orbit_sync.orbit, "ANCHOR", "genesis"), \
                patch.object(orbit_sync.orbit, "batch") as batch, redirect_stderr(StringIO()), \
                patch.object(orbit_sync.subprocess, "run") as audit:
            root = Path(tmp)
            output = root / "verified.rows"
            output.write_text("previous")
            args = SimpleNamespace(client=root / "client", data=root, audit_jobs=2, verify_with=None,
                                   check_receipts=False, rpc_cache=root / "cache",
                                   network=orbit_sync.DEFAULT_NETWORK)
            full = args.rpc_cache / "blocks"
            full.mkdir(parents=True)
            (full / "000000.json").write_text(json.dumps(self.origin))
            checked = args.rpc_cache / "checked-headers"

            def run(cmd, **kwargs):
                self.assertEqual(cmd[1], "audit")
                self.assertEqual(cmd[-1], "--rows")
                kwargs["stdout"].write(self.rows.encode())
                return SimpleNamespace(stderr=json.dumps(report))

            audit.side_effect = run
            snap = deepcopy(self.snapshot)
            batch.side_effect = [[self.two], [one, self.two], [dict(self.two, hash="reorg")]]
            self.assertFalse(orbit_sync.check_rpc_history(args, snap))
            self.assertEqual(output.read_text(), "previous")
            self.assertEqual(snap, self.snapshot)
            self.assertEqual([p.name for p in checked.iterdir()], ["000001.json"])
            batch.side_effect = [[self.two], [self.two], [self.two]]
            report["sha256OfOrderedTransactionHashes"] = "0x" + "23" * 32
            with self.assertRaisesRegex(ValueError, "ordered RPC"):
                orbit_sync.check_rpc_history(args, snap)
            self.assertEqual(output.read_text(), "previous")
            self.assertEqual(snap, self.snapshot)
            del report["sha256OfOrderedTransactionHashes"]
            batch.side_effect = [[self.two]]
            with self.assertRaisesRegex(ValueError, "ordered transaction digest"):
                orbit_sync.check_rpc_history(args, snap)
            report["sha256OfOrderedTransactionHashes"] = digest
            batch.side_effect = [[self.two], [self.two], [self.two]]
            self.assertTrue(orbit_sync.check_rpc_history(args, snap))
            self.assertEqual(snap["rpcVerifiedThrough"], 2)
            self.assertEqual(snap["rpcAuditDatabases"], 1)
            self.assertNotIn("matchingImportRowsSha256", snap)
            self.assertEqual(output.read_text(), self.rows)
            self.assertEqual(snap["auditRowsSha256"], hashlib.sha256(self.rows.encode()).hexdigest())
            with self.assertRaisesRegex(ValueError, "recorded digest"):
                compare(dict(snap, auditRowsSha256="bad"), StringIO(self.rows), None,
                        iter([self.origin, one, self.two]))

    def test_gzip_rpc_capture_still_checks_hashes_and_finality(self):
        tx = "0x" + "17" * 32
        digest = "0x" + hashlib.sha256(bytes.fromhex(tx[2:])).hexdigest()
        snap = dict(self.snapshot, chainId=708091751, sha256OfOrderedTransactionHashes=digest)
        with tempfile.TemporaryDirectory() as tmp, patch.object(orbit_sync.orbit, "ANCHOR", "genesis"), \
                patch.object(orbit_sync.orbit, "batch", return_value=[self.two]) as batch, \
                redirect_stdout(StringIO()):
            cache = Path(tmp)
            full = cache / "blocks"
            full.mkdir()
            checked = cache / "checked-headers"
            (full / "000000.json").write_text(json.dumps(dict(self.origin, transactions=[])))
            block = dict(self.one, transactions=[dict(hash=tx, input="0x1234")])
            archive = full / "000001.json.gz"
            archive.write_bytes(gzip.compress(json.dumps(block).encode()))
            (full / "000002.json.gz").write_bytes(b"unfinalized archive must not be read")
            expected = compare_rpc(snap, StringIO(self.rows), None, cache, True)
            bad = dict(snap, sha256OfOrderedTransactionHashes="0x" + "00" * 32)
            with self.assertRaisesRegex(ValueError, "ordered RPC"):
                compare_rpc(bad, StringIO(self.rows), StringIO(self.rows), cache, True, jobs=2)
            self.assertFalse(list(checked.iterdir()))
            self.assertEqual(compare_rpc(snap, StringIO(self.rows), StringIO(self.rows),
                                         cache, True, jobs=2), expected)
            plain = checked / "000001.json"
            self.assertEqual(json.loads(plain.read_bytes())["transactions"], [tx])
            compact = checked / "000001.json.gz"
            compact.write_bytes(gzip.compress(plain.read_bytes()))
            plain.unlink()
            archive.write_bytes(b"the checked header takes precedence")
            self.assertEqual(compare_rpc(snap, StringIO(self.rows), StringIO(self.rows), cache), expected)
            compact.write_bytes(compact.read_bytes()[:-1])
            with self.assertRaisesRegex(ValueError, "invalid gzip"):
                compare_rpc(snap, StringIO(self.rows), StringIO(self.rows), cache)
            self.assertTrue(all(call.args[0] == [("eth_getBlockByNumber", ["0x2", False])]
                                for call in batch.call_args_list))

    def test_gzip_prefix_preserves_original_bytes_and_link_checks(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(orbit_sync.orbit, "batch") as batch:
            root = Path(tmp)
            origin = dict(self.origin, transactions=[], gasUsed="0x0")
            (root / "000000.json").write_text(json.dumps(origin))
            path = root / "000001.json"
            raw = json.dumps(self.one, indent=1).encode() + b"\n"
            path.write_bytes(raw)
            archive = root / "000001.json.gz"
            archive.write_bytes(b"prefer the original")
            before = public_devnet.prefix(root, 1, "genesis", self.one)
            self.assertEqual(before[0][-1], path)
            archive.write_bytes(gzip.compress(raw))
            path.unlink()
            after = public_devnet.prefix(root, 1, "genesis", self.one)
            self.assertEqual(after[0][-1], archive)
            self.assertEqual(after[1:], before[1:])
            with patch.object(orbit_sync.orbit, "MAX_CAPTURE_BYTES", len(raw) - 1):
                with self.assertRaisesRegex(ValueError, "oversized"):
                    public_devnet.prefix(root, 1, "genesis", self.one)
            archive.write_bytes(gzip.compress(json.dumps(dict(self.one, parentHash="wrong")).encode()))
            with self.assertRaisesRegex(ValueError, "canonical chain"):
                public_devnet.prefix(root, 1, "genesis", self.one)
            archive.write_bytes(gzip.compress(raw)[:-4])
            with self.assertRaisesRegex(ValueError, "invalid gzip"):
                public_devnet.prefix(root, 1, "genesis", self.one)
            batch.assert_not_called()

    def test_parallel_capture_order_and_failure(self):
        ids = ["0x" + byte * 32 for byte in ("17", "28")]
        digest = hashlib.sha256(bytes.fromhex("17" * 32 + "28" * 32)).hexdigest()
        snap = dict(self.snapshot, chainId=708091751, transactions=2, finalized=self.two,
                    safe=self.two, sha256OfOrderedTransactionHashes="0x" + digest)
        rows = self.rows.replace("second 0", "second 1")
        with tempfile.TemporaryDirectory() as tmp, patch.object(orbit_sync.orbit, "ANCHOR", "genesis"), \
                patch.object(orbit_sync.orbit, "batch") as batch, redirect_stdout(StringIO()):
            cache = Path(tmp)
            full = cache / "blocks"
            full.mkdir()
            (full / "000000.json").write_text(json.dumps(self.origin))
            for i, (block, tx) in enumerate(zip((self.one, self.two), ids), 1):
                (full / f"{i:06d}.json").write_text(json.dumps(dict(block, transactions=[dict(hash=tx)])))
            expected = compare_rpc(snap, StringIO(rows), None, cache, True, jobs=1)
            self.assertEqual(compare_rpc(snap, StringIO(rows), None, cache, True, jobs=2), expected)
            checked = cache / "checked-headers"
            self.assertFalse(list(checked.iterdir()))
            path = full / "000002.json"
            path.write_text(path.read_text().replace(ids[1], ids[0]))
            with self.assertRaisesRegex(ValueError, "ordered RPC"):
                compare_rpc(snap, StringIO(rows), StringIO(rows), cache, True, jobs=2)
            self.assertFalse(list(checked.iterdir()))
            path.write_text(json.dumps(dict(self.two, transactions=[dict(hash=dict(hash=ids[1]))])))
            for jobs in (1, 2):
                with self.assertRaisesRegex(ValueError, "invalid RPC transaction hash"):
                    compare_rpc(snap, StringIO(rows), StringIO(rows), cache, True, jobs=jobs)
                self.assertFalse(list(checked.iterdir()))
            path.write_text("{")
            with self.assertRaises(json.JSONDecodeError):
                compare_rpc(snap, StringIO(rows), StringIO(rows), cache, True, jobs=2)
            self.assertFalse(list(checked.iterdir()))
            batch.assert_not_called()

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
                                   rpc_cache=None, cache=None, network=orbit_sync.DEFAULT_NETWORK,
                                   check_receipts=False)

            def run(cmd, **options):
                self.assertNotIn("--network", cmd)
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
    def test_receipt_check_requires_audit(self):
        for flags in (["--check-receipts"], ["--receipt-checkpoint", "prior.json"],
                      ["--audit", "--receipt-checkpoint-sha256", "f" * 64],
                      ["--audit", "--receipt-checkpoint", "prior.json", "--receipt-window", "3"]):
            with self.subTest(flags=flags), patch.object(sys, "argv", ["orbit_sync.py", "client", *flags]), \
                    patch.object(orbit_sync, "prepare") as prepare, redirect_stderr(StringIO()), \
                    self.assertRaises(SystemExit):
                orbit_sync.main()
            prepare.assert_not_called()

    def test_reopened_devnet_receipts(self):
        name = "hegota-devnet-1"
        chain, anchor, _, _ = orbit_sync.pins(name)
        args = SimpleNamespace(network=name, client="peer", data="first", verify_with="replay",
                               verify_data="second")
        genesis = dict(hash=anchor, number="0x0", slotNumber="0x0", stateRoot="root", parentHash="zero",
                       gasUsed="0x0", logsBloom="0x" + "00" * 256, receiptsRoot="empty", transactions=[])
        head = dict(genesis, hash="head", number="0x1", slotNumber="0x1", parentHash=anchor,
                    gasUsed="0x20", receiptsRoot="receipts", transactions=["tx"])
        body = dict(head, transactions=[dict(hash="tx", type="0x6", frames=[{}])])
        snap = dict(network=name, chainId=chain, latest=head, finalized=genesis)
        frame = dict(status="0x1", gasUsed="0x24", executionGasUsed="0x20", stateGasUsed="0x4",
                     logs=[{"removed": False, "data": "0x01"}, {"removed": False, "data": "0x02"}])
        rows = [dict(type="0x6", status="0x1", gasUsed="0x24", cumulativeGasUsed="0x24",
                     transactionHash="tx", transactionIndex="0x0", blockHash="head", blockNumber="0x1",
                     payer="0x" + "ab" * 20, frameReceipts=[frame], logs=[], logsBloom=head["logsBloom"])]

        overrides = {}

        def reader(client, data, network):
            self.assertEqual(network, name)
            def call(method, *params):
                if method == "eth_chainId":
                    return hex(chain)
                if method == "eth_getBlockByNumber":
                    return snap[params[0]]
                self.assertEqual(method, "eth_getBlockReceipts")
                return overrides.get((client, params[0]), rows if params[0] in ("head", "0x1") else [])
            return nullcontext(call)

        original = [head, body, rows, rows]
        tail = [[genesis, genesis, [], []], [head]]
        with patch.object(orbit_sync, "receipt_reader", side_effect=reader) as opened, \
                patch.object(orbit_sync, "rpc_batch") as rpc:
            rpc.side_effect = [original, *tail]
            evidence = orbit_sync.verify_receipts(args, snap)
            self.assertEqual(evidence["databases"], 2)
            self.assertEqual(opened.call_count, 2)
            self.assertEqual(evidence["latest"]["sha256"], public_devnet.digest(public_devnet.encode(rows)))
            self.assertEqual(evidence["finalized"]["count"], 0)
            self.assertEqual(rpc.call_args_list[0].args[1][-2:],
                             [("eth_getBlockReceipts", ["head"]), ("eth_getBlockReceipts", ["0x1"])])
            reordered = dict(reversed(list(rows[0].items())))
            overrides["replay", "0x1"] = [reordered]
            rpc.side_effect = [original, *tail]
            self.assertEqual(orbit_sync.verify_receipts(args, snap), evidence)
            # A single bad source must fail, even if Python considers the
            # values equal or only the order within a nested array differs.
            for source in ("peer", "replay"):
                for tag in ("head", "0x1"):
                    for changed in (dict(frame, logs=[dict(frame["logs"][0], removed=0), frame["logs"][1]]),
                                    dict(frame, logs=frame["logs"][::-1]), dict(frame, extra=None)):
                        overrides.clear()
                        overrides[source, tag] = [dict(rows[0], frameReceipts=[changed])]
                        rpc.side_effect = [original, *tail]
                        with self.subTest(source=source, tag=tag, changed=changed), \
                                self.assertRaisesRegex(ValueError, "receipt 0 field frameReceipts"):
                            orbit_sync.verify_receipts(args, snap)
            overrides.clear()
            args.verify_with = None
            for bad in ([head, body, None, rows], [head, body, rows, []],
                        [dict(head, hash="other"), body, rows, rows],
                        [head, body, rows, [dict(rows[0], status="0x0")]],
                        [head, body, [dict(rows[0], frameReceipts=[])], rows]):
                rpc.side_effect = [bad, *tail]
                with self.assertRaises(ValueError):
                    orbit_sync.verify_receipts(args, snap)
            rpc.side_effect = [original, tail[0], [dict(head, hash="replacement")]]
            with self.assertRaisesRegex(ValueError, "canonical head"):
                orbit_sync.verify_receipts(args, snap)
            # Even agreement between two incomplete rows cannot pass.
            del frame["stateGasUsed"]
            rpc.side_effect = [original, *tail]
            with self.assertRaisesRegex(ValueError, "incomplete frame"):
                orbit_sync.verify_receipts(args, snap)

    def test_receipt_window_follows_parents_and_reuses_finalized(self):
        name = "orb-devnet-2"
        chain, anchor, _, _ = orbit_sync.pins(name)
        args = SimpleNamespace(network=name, client="peer", data="first", verify_with=None,
                               receipt_window=10)
        blocks = [dict(hash=f"h{i}", number=hex(i), slotNumber=hex(i), stateRoot=f"s{i}",
                       parentHash=f"h{i-1}" if i > 1 else anchor, transactions=[], gasUsed="0x0",
                       logsBloom="0x" + "00" * 256, receiptsRoot="empty") for i in range(1, 4)]
        snap = dict(network=name, chainId=chain, genesis=anchor, latest=blocks[2], finalized=blocks[0])

        def call(method, *params):
            if method == "eth_chainId":
                return hex(chain)
            if method == "eth_getBlockByNumber":
                return blocks[1] if params[0] == "0x2" else snap[params[0]]
            self.assertEqual(method, "eth_getBlockReceipts")
            return []

        def capture(i):
            return [blocks[i], blocks[i], [], []]

        with patch.object(orbit_sync, "receipt_reader", return_value=nullcontext(call)), \
                patch.object(orbit_sync, "rpc_batch") as rpc:
            rpc.side_effect = [capture(2), capture(0), capture(1), [blocks[2]]]
            result = orbit_sync.verify_receipts(args, snap)
            self.assertEqual([r["number"] for r in result["window"]], ["0x1", "0x2", "0x3"])
            self.assertEqual(rpc.call_count, 4)
            args.receipt_window = 1
            rpc.side_effect = [capture(2), capture(0), [blocks[2]]]
            self.assertEqual(orbit_sync.verify_receipts(args, snap)["window"], [result["latest"]])
            args.receipt_window = 3
            rpc.side_effect = [capture(2), capture(0), [*capture(1)[:3], None]]
            with self.assertRaisesRegex(ValueError, "incomplete"):
                orbit_sync.verify_receipts(args, snap)
            for i in (0, 1, 2):
                previous = blocks[i]["parentHash"]
                blocks[i]["parentHash"] = "stale"
                rpc.side_effect = [capture(2), capture(0), capture(1)]
                with self.assertRaisesRegex(ValueError, "disagrees"):
                    orbit_sync.verify_receipts(args, snap)
                blocks[i]["parentHash"] = previous

    def test_receipt_batches_cross_finality_and_check_every_parent(self):
        name = "orb-devnet-2"
        chain, anchor, _, _ = orbit_sync.pins(name)
        args = SimpleNamespace(network=name, client="peer", data="first", verify_with=None,
                               receipt_window=10, receipt_batch=4)
        blocks = {hex(i): dict(hash=f"h{i}", number=hex(i), slotNumber=hex(i), stateRoot=f"s{i}",
                               parentHash=f"h{i-1}" if i > 1 else anchor, transactions=[], gasUsed="0x0",
                               logsBloom="0x" + "00" * 256, receiptsRoot="empty") for i in range(1, 11)}
        snap = dict(network=name, chainId=chain, genesis=anchor, latest=blocks["0xa"], finalized=blocks["0x4"])

        def call(method, *params):
            if method == "eth_chainId":
                return hex(chain)
            if method == "eth_getBlockByNumber":
                return blocks.get(params[0]) or snap[params[0]]
            self.assertEqual(method, "eth_getBlockReceipts")
            return []

        def batch(network, calls):
            self.assertEqual(network, name)
            if len(calls) == 1:
                return [snap["latest"]]
            replies = []
            for i in range(0, len(calls), 4):
                number = calls[i][1][0]
                block = blocks[number]
                key = block["hash"]
                self.assertEqual(calls[i:i + 4], [
                    ("eth_getBlockByNumber", [number, False]), ("eth_getBlockByHash", [key, True]),
                    ("eth_getBlockReceipts", [key]), ("eth_getBlockReceipts", [number])])
                replies.extend([block, block, [], []])
            return replies

        with patch.object(orbit_sync, "receipt_reader", return_value=nullcontext(call)), \
                patch.object(orbit_sync, "rpc_batch", side_effect=batch) as rpc:
            grouped = orbit_sync.verify_receipts(args, snap)
            self.assertEqual([len(c.args[1]) for c in rpc.call_args_list], [4, 4, 16, 4, 12, 1])
            self.assertEqual([r["number"] for r in grouped["window"]], list(blocks))
            args.receipt_batch = 1
            self.assertEqual(orbit_sync.verify_receipts(args, snap), grouped)
            args.receipt_batch = 0
            with self.assertRaisesRegex(ValueError, "per batch"):
                orbit_sync.verify_receipts(args, snap)
            args.receipt_batch = 4
            blocks["0x8"]["parentHash"] = "stale"
            with self.assertRaisesRegex(ValueError, "parent"):
                orbit_sync.verify_receipts(args, snap)

    def test_exhaustive_receipt_checkpoint(self):
        name = "orb-devnet-2"
        chain, anchor, _, _ = orbit_sync.pins(name)
        blocks, bodies, receipts, summaries = {}, {}, {}, []
        parent = anchor
        for i in range(1, 7):
            tag, key = hex(i), f"0x{i:064x}"
            tx = dict(hash=f"tx{i}", type="0x2")
            header = dict(number=tag, hash=key, parentHash=parent, slotNumber=tag, stateRoot=f"s{i}",
                          transactions=[tx["hash"]], gasUsed="0x20", logsBloom="0x" + "00" * 256,
                          receiptsRoot=f"0x{100 + i:064x}")
            rows = [dict(type="0x2", status="0x1", gasUsed="0x20", cumulativeGasUsed="0x20",
                         transactionHash=tx["hash"], transactionIndex="0x0", blockHash=key,
                         blockNumber=tag, logs=[], logsBloom=header["logsBloom"])]
            blocks[tag] = header
            bodies[key] = dict(header, transactions=[tx])
            receipts[tag] = receipts[key] = rows
            summaries.append(public_devnet.compare_receipts(header, [tx], rows, rows))
            parent = key
        snap = dict(network=name, chainId=chain, genesis=anchor, transactions=6, blocksAfterGenesis=6,
                    latest=blocks["0x6"], finalized=blocks["0x2"], rechecked="2027-01-01T00:00:00+00:00")
        prior = dict(network=name, chainId=chain, genesis=anchor, sourceSHA256="a" * 64, databases=2,
                     transactions=3, logs=0, window=summaries[:3], latest=summaries[2],
                     finalized=summaries[0], rechecked=snap["rechecked"])
        public, local = [], []
        overrides = {}

        def reader(client, data, network):
            def call(method, *params):
                if method == "eth_chainId":
                    return hex(chain)
                tag = params[0]
                if method == "eth_getBlockByNumber":
                    return overrides.get((client, tag), blocks.get(tag) or snap[tag])
                self.assertEqual(method, "eth_getBlockReceipts")
                local.append((client, tag))
                return receipts[tag]
            return nullcontext(call)

        def batch(network, calls):
            result = []
            for method, params in calls:
                tag = params[0]
                if method == "eth_getBlockByNumber":
                    result.append(overrides.get(("rpc", tag), blocks[tag]))
                elif method == "eth_getBlockByHash":
                    result.append(bodies[tag])
                else:
                    self.assertEqual(method, "eth_getBlockReceipts")
                    public.append(tag)
                    result.append(receipts[tag])
            return result

        with tempfile.TemporaryDirectory() as tmp, patch.object(orbit_sync, "receipt_reader", side_effect=reader), \
                patch.object(orbit_sync, "rpc_batch", side_effect=batch):
            path = Path(tmp) / "all.json"
            args = SimpleNamespace(network=name, client="peer", data="first", verify_with="replay",
                                   verify_data="second", receipt_checkpoint=path, receipt_batch=4)
            raw = json.dumps(prior).encode()
            path.write_bytes(raw)
            args.receipt_checkpoint_sha256 = hashlib.sha256(raw).hexdigest()
            extended = orbit_sync.verify_receipts(args, snap)
            self.assertEqual(extended["window"], summaries)
            self.assertEqual(extended["checkpoint"], dict(through=3, hash=blocks["0x3"]["hash"],
                                                          sha256=args.receipt_checkpoint_sha256))
            # Only the new suffix and selected finalized block need fresh receipts.
            self.assertEqual(public, [item for n in ("0x6", "0x2", "0x5", "0x4")
                                      for item in (blocks[n]["hash"], n)])
            for client in ("peer", "replay"):
                self.assertCountEqual([tag for source, tag in local if source == client], public)
            # A complete synced.json is itself reusable even with an unchanged head.
            public.clear()
            path.write_text(json.dumps(dict(snap, receiptChecks=extended)) + "\n")
            with self.assertRaisesRegex(ValueError, "SHA256"):
                orbit_sync.verify_receipts(args, snap)
            args.receipt_checkpoint_sha256 = None
            self.assertEqual(orbit_sync.verify_receipts(args, snap)["window"], summaries)
            self.assertEqual(public, [blocks["0x6"]["hash"], "0x6", blocks["0x2"]["hash"], "0x2"])

            for bad in (dict(prior, network="orb-devnet-1"), dict(prior, chainId=chain + 1),
                        dict(prior, genesis="other"), dict(prior, databases=1),
                        dict(prior, sourceSHA256="broken"), dict(prior, transactions=4), dict(prior, logs=True),
                        dict(prior, window=summaries[1:3]), dict(prior, window=summaries[:1] * 3),
                        dict(prior, latest=summaries[1]), dict(prior, finalized=summaries[3]),
                        dict(snap, receiptChecks=extended, blocksAfterGenesis=5)):
                path.write_text(json.dumps(bad))
                with self.assertRaises(ValueError):
                    orbit_sync.verify_receipts(args, snap)
            for field, value in (("matchedExecution", False), ("sha256", "bad"), ("count", True),
                                 ("cumulativeGasUsed", -1), ("sha256", "b" * 64)):
                bad = deepcopy(prior)
                bad["window"][1][field] = value
                path.write_text(json.dumps(bad))
                with self.subTest(field=field), self.assertRaises(ValueError):
                    orbit_sync.verify_receipts(args, snap)
            path.write_bytes(raw)
            for source, tag in (("rpc", "0x3"), ("replay", "0x1")):
                overrides[source, tag] = dict(blocks[tag], hash="different")
                with self.assertRaisesRegex(ValueError, "canonical block"):
                    orbit_sync.verify_receipts(args, snap)
                overrides.clear()
            with self.assertRaisesRegex(ValueError, "audited totals"):
                orbit_sync.verify_receipts(args, dict(snap, transactions=5))
            # Even agreeing public and local suffixes must join the exact prefix.
            blocks["0x4"]["parentHash"] = bodies[blocks["0x4"]["hash"]]["parentHash"] = "other"
            with self.assertRaisesRegex(ValueError, "checkpoint boundary"):
                orbit_sync.verify_receipts(args, snap)

    def test_receipt_progress_restart(self):
        name = "orb-devnet-2"
        chain, genesis, _, _ = orbit_sync.pins(name)
        blocks, summaries = {}, []
        parent = genesis
        for n in range(1, 71):
            block = dict(number=hex(n), hash=f"0x{n:064x}", parentHash=parent, slotNumber=hex(n),
                         stateRoot=f"s{n}", transactions=[], gasUsed="0x0", logsBloom="0x" + "00" * 256,
                         receiptsRoot="0x" + "11" * 32)
            blocks[n] = block
            summaries.append(public_devnet.compare_receipts(block, [], [], []))
            parent = block["hash"]
        snap = dict(network=name, chainId=chain, genesis=genesis, transactions=0, blocksAfterGenesis=70,
                    latest=blocks[70], safe=blocks[50], finalized=blocks[40])
        prior = dict(network=name, chainId=chain, genesis=genesis, sourceSHA256="a" * 64, databases=2,
                     transactions=0, logs=0, window=summaries[:1], latest=summaries[0],
                     finalized=summaries[0], rechecked="2027-01-01T00:00:00+00:00")
        requests, saved = [], []

        def call(method, *params):
            if method == "eth_chainId":
                return hex(chain)
            if method == "eth_getBlockReceipts":
                return []
            tag = params[0]
            return snap[tag] if tag in snap else blocks[int(tag, 16)]

        def batch(network, calls):
            requests.extend(int(p[0], 16) for m, p in calls if m == "eth_getBlockReceipts")
            return [call(m, *p) for m, p in calls]

        def interrupt(path, digest):
            saved.append((path, digest))
            raise InterruptedError

        with tempfile.TemporaryDirectory() as tmp, patch.object(orbit_sync, "receipt_reader",
                side_effect=lambda *a: nullcontext(call)), patch.object(orbit_sync, "rpc_batch", side_effect=batch):
            path, directory = Path(tmp) / "prior.json", Path(tmp) / "progress"
            path.write_text(json.dumps(prior))
            args = SimpleNamespace(network=name, client="a", data="one", verify_with="b", verify_data="two",
                                   receipt_checkpoint=path, receipt_batch=4, receipt_progress_dir=directory)
            with self.assertRaisesRegex(ValueError, "SHA256-pinned"):
                orbit_sync.verify_receipts(args, snap)
            args.receipt_checkpoint_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
            blocks[33]["parentHash"] = "wrong"
            with self.assertRaisesRegex(ValueError, "parent"):
                orbit_sync.verify_receipts(args, snap)
            blocks[33]["parentHash"] = blocks[32]["hash"]
            with patch.object(orbit_sync, "tip_matches", return_value=False), self.assertRaisesRegex(
                    ValueError, "canonical head"):
                orbit_sync.verify_receipts(args, snap)
            self.assertFalse(directory.exists())

            # A process may exit immediately after atomic publication.
            log = StringIO()
            clock = orbit_sync.datetime
            with patch.object(orbit_sync, "datetime", wraps=clock) as now, redirect_stderr(log):
                now.now.return_value = clock.fromisoformat(prior["rechecked"])
                with self.assertRaises(InterruptedError):
                    orbit_sync.verify_receipts(args, snap, on_progress=interrupt)
                # Identical bytes must not replace an existing checkpoint.
                with self.assertRaises(FileExistsError):
                    orbit_sync.verify_receipts(args, snap)
            first, digest = saved[0]
            self.assertEqual(first, directory / (digest + ".json"))
            self.assertEqual(hashlib.sha256(first.read_bytes()).hexdigest(), digest)
            self.assertIn(digest, log.getvalue())
            partial = json.loads(first.read_bytes())
            self.assertEqual(partial["window"], summaries[:33])
            self.assertEqual(partial["finalized"], prior["finalized"])
            self.assertEqual(partial["sourceSHA256"], args.receipt_checkpoint_sha256)
            args.receipt_checkpoint = first
            with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
                orbit_sync.verify_receipts(args, snap)
            args.receipt_checkpoint_sha256 = args.receipt_progress_dir = None
            with self.assertRaisesRegex(ValueError, "trusted SHA256"):
                orbit_sync.verify_receipts(args, snap)
            args.receipt_progress_dir, args.receipt_checkpoint_sha256 = directory, digest
            requests.clear()
            with self.assertRaises(InterruptedError):
                orbit_sync.verify_receipts(args, snap, on_progress=interrupt)
            self.assertEqual(min(requests), 34)
            second, digest = saved[1]
            partial = json.loads(second.read_bytes())
            self.assertEqual(partial["window"], summaries[:65])
            self.assertEqual(partial["finalized"], summaries[39])
            args.receipt_checkpoint, args.receipt_checkpoint_sha256 = second, digest
            requests.clear()
            result = orbit_sync.verify_receipts(args, snap)
            self.assertEqual(result["window"], summaries)
            self.assertCountEqual(requests, [40, 66, 67, 68, 69, 70] * 2)
            self.assertCountEqual(directory.iterdir(), [first, second])

    def test_orbit_two_genesis_replay_without_peers(self):
        name = "orb-devnet-2"
        subdir, chain, _, anchor = public_devnet.NETWORKS[name]
        origin = dict(number="0x0", slotNumber="0x0", stateRoot="root", hash=anchor)
        report = dict(chainId=chain, genesis=anchor, finalized=origin, safe=origin, latest=origin,
                      blocksAfterGenesis=0, transactions=0, gasUsed=0)
        spec = b"{}"
        network = (subdir, chain, public_devnet.digest(spec), anchor)
        old_url = orbit_sync.orbit.RPC

        def rpc(calls):
            self.assertEqual(orbit_sync.orbit.RPC, "https://rpc.orb-devnet-2.ethpandaops.io/")
            return [hex(chain) if method == "eth_chainId" else origin for method, _ in calls]

        def run(cmd, **options):
            self.assertIn(cmd[1], ("sync", "audit"))
            self.assertEqual(cmd[cmd.index("--network") + 1], name)
            self.assertNotIn("--transport", cmd)
            self.assertNotIn("--peers", cmd)
            return SimpleNamespace(stderr=json.dumps(report).encode())

        with tempfile.TemporaryDirectory() as tmp, patch.dict(public_devnet.NETWORKS, {name: network}), \
                patch.object(orbit_sync.orbit, "download", return_value=spec) as download, \
                patch.object(orbit_sync.orbit, "batch", side_effect=rpc), \
                patch.object(orbit_sync.subprocess, "run", side_effect=run) as client, \
                patch.object(orbit_sync.subprocess, "check_output", side_effect=AssertionError), \
                redirect_stderr(StringIO()):
            data = Path(tmp)
            args = ["orbit_sync.py", "peer", "--network", name, "--data", tmp,
                    "--verify-with", "second", "--verify-data", str(data / "other")]
            with patch.object(sys, "argv", args):
                orbit_sync.main()
            self.assertEqual(orbit_sync.orbit.RPC, old_url)
            download.assert_called_once_with(orbit_sync.pins(name)[2])
            self.assertEqual([call.args[0][1] for call in client.call_args_list],
                             ["sync", "sync", "audit", "audit"])
            saved = json.loads((data / "synced.json").read_bytes())
            self.assertEqual(saved["network"], name)
            self.assertEqual(saved["beaconFinality"], {"status": "genesis"})
            self.assertEqual(saved["rpcVerifiedThrough"], 0)
            for change in (dict(genesis=orbit_sync.orbit.ANCHOR), dict(chainId=1),
                           dict(network="hegota-devnet-1")):
                with self.subTest(change=change), self.assertRaisesRegex(ValueError, "different network"):
                    list(rpc_blocks(dict(saved, **change), network=name))

    def test_hegota_network_routing(self):
        name = "hegota-devnet-1"
        _, chain, _, anchor = public_devnet.NETWORKS[name]
        origin = dict(number="0x0", slotNumber="0x0", stateRoot="root", hash=anchor)
        head = dict(number="0x1", slotNumber="0x2", stateRoot="state", hash="head")
        with patch.object(orbit_sync.orbit, "batch") as batch:
            batch.return_value = [hex(chain), origin, origin, head, head]
            snap = orbit_sync.snapshot(name)
            self.assertEqual(snap["chainId"], chain)
            batch.return_value = [hex(chain), origin, origin, head, dict(head, hash="other")]
            with self.assertRaisesRegex(ValueError, "forkchoice"):
                orbit_sync.snapshot(name)
        with patch.object(orbit_sync.orbit, "download", side_effect=OSError("unavailable")) as download:
            with self.assertRaises(OSError):
                orbit_sync.check_beacon(head, name)
            download.assert_called_once_with(
                "https://beacon.hegota-devnet-1.ethpandaops.io/eth/v1/beacon/execution_payload_envelopes/2")
            for bad in (dict(origin, hash="other"), dict(origin, slotNumber="0x1")):
                with self.assertRaisesRegex(ValueError, "invalid genesis"):
                    orbit_sync.check_beacon(bad, name)
        with tempfile.TemporaryDirectory() as tmp, redirect_stderr(StringIO()):
            args = ["orbit_sync.py", "client", "--network", name, "--discv4", "--data", tmp]
            with patch.object(sys, "argv", args), patch.object(orbit_sync, "prepare") as prepare, \
                    self.assertRaises(SystemExit):
                orbit_sync.main()
            prepare.assert_not_called()
            options = SimpleNamespace(network=name, data=Path(tmp), transport="transport", peers=None,
                                      discv4=False)
            with patch.object(orbit_sync.orbit, "download", return_value=b"") as download, \
                    self.assertRaisesRegex(ValueError, "no public EL"):
                orbit_sync.prepare_peers(options)
            download.assert_called_once_with("https://dora.hegota-devnet-1.ethpandaops.io/clients/execution")

    def test_devnet_target_arguments(self):
        args = ["public_devnet.py", "client", "--network", "orb-devnet-2", "--cache", ".", "--to"]
        for value in ("latest", "safe", "-1", "1.5", "0x12", ""):
            with self.subTest(value=value), patch.object(sys, "argv", args + [value]), \
                    patch.object(public_devnet, "run") as run, redirect_stderr(StringIO()), \
                    self.assertRaises(SystemExit) as exc:
                public_devnet.main()
            self.assertEqual(exc.exception.code, 2)
            run.assert_not_called()
        self.assertEqual(public_devnet.target_height("0"), 0)
        self.assertEqual(public_devnet.target_height("21000"), 21000)

    def test_devnet_finalized_pins_prefix_and_shortens_arguments(self):
        name = "orb-devnet-2"
        subdir, chain, _, anchor = public_devnet.NETWORKS[name]
        spec = json.dumps({"config": {"chainId": chain}}).encode()
        network = (subdir, chain, public_devnet.digest(spec), anchor)
        genesis = dict(hash=anchor, number="0x0", parentHash="zero", stateRoot="root0",
                       transactions=[], gasUsed="0x0", logsBloom="0x" + "00" * 256, receiptsRoot="empty")
        first = dict(genesis, hash="0x" + "11" * 32, parentHash=anchor, number="0x1", stateRoot="root1")
        second = dict(first, hash="0x" + "22" * 32, parentHash=first["hash"], number="0x2", stateRoot="root2")
        replies = [[hex(chain), genesis, first, second],
                   [hex(chain), genesis, second, second, first],
                   [second, second], [[]], [first, second, second]]
        lines = "".join(f"{i} {b['hash']} matched, 0 transactions, 0 gas\n"
                        for i, b in enumerate((genesis, first)))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(public_devnet.NETWORKS, {name: network}), \
                patch.object(public_devnet.orbit, "batch", side_effect=replies) as batch, \
                patch.object(public_devnet.orbit, "download", side_effect=AssertionError), \
                patch.object(public_devnet.subprocess, "run") as replay:
            cache = Path(tmp).resolve() / ("long-cache-path-" * 8)
            root = cache / name
            blocks = root / "blocks"
            blocks.mkdir(parents=True)
            (root / "genesis.json").write_bytes(spec)
            for i, block in enumerate((genesis, first)):
                (blocks / f"{i:06d}.json").write_bytes(public_devnet.encode(block))
            replay.return_value = SimpleNamespace(returncode=0, stdout=lines + "tip-receipts []\n")
            args = SimpleNamespace(network=name, cache=cache, client=Path(__file__), jobs=4,
                                   to=public_devnet.target_height("finalized"), check_receipts=True, in_memory=True)
            result = public_devnet.run(args)
            self.assertEqual(result["prefix"]["executedBlocks"], 1)
            self.assertEqual(result["targetReceipts"]["count"], 0)
            self.assertEqual(result["targetReceipts"]["hash"], first["hash"])
            self.assertEqual(batch.call_args_list[3].args[0], [("eth_getBlockReceipts", [first["hash"]])])
            self.assertEqual(result["headerBodySamples"]["finalized"]["hash"], second["hash"])
            self.assertEqual(batch.call_args_list[1].args[0][-1], ("eth_getBlockByNumber", ["0x1", False]))
            self.assertEqual(replay.call_args.kwargs["cwd"], blocks)
            cmd = replay.call_args.args[0]
            self.assertIn("--tip-receipts", cmd)
            self.assertIn("--in-memory", cmd)
            self.assertTrue(result["inMemory"])
            self.assertEqual(cmd[-2:], ["000000.json", "000001.json"])
            for path in [cmd[0]] + [cmd[i + 1] for i, arg in enumerate(cmd) if arg in ("--genesis", "--sample")]:
                self.assertTrue(Path(path).is_absolute() and Path(path).is_file())
            args.check_receipts = False
            args.in_memory = False
            batch.side_effect = replies[:3] + replies[4:]
            replay.return_value = SimpleNamespace(returncode=0, stdout=lines)
            self.assertNotIn("targetReceipts", public_devnet.run(args))
            self.assertNotIn("--tip-receipts", replay.call_args.args[0])
            self.assertNotIn("--in-memory", replay.call_args.args[0])

    def test_dual_head_discards_volatile_blocks_and_checks_both_builds(self):
        net = "orb-devnet-2"
        directory, chain, _, anchor = public_devnet.NETWORKS[net]
        spec = json.dumps({"config": {"chainId": chain}}).encode()
        pins = (directory, chain, public_devnet.digest(spec), anchor)
        origin = dict(hash=anchor, number="0x0", slotNumber="0x0", parentHash="zero", stateRoot="root0",
                      transactions=[], gasUsed="0x0", logsBloom="0x" + "00" * 256, receiptsRoot="empty")
        tip = dict(origin, hash="0x" + "11" * 32, parentHash=anchor, number="0x1", slotNumber="0x2")
        replies = [[hex(chain), origin, origin, origin, tip], [tip], [tip], [[]], [[], tip, tip]]
        output = ("".join(f"{i} {b['hash']} matched, 0 transactions, 0 gas\n"
                          for i, b in enumerate((origin, tip))) + "tip-receipts []\n").encode()
        with tempfile.TemporaryDirectory() as tmp, patch.dict(public_devnet.NETWORKS, {net: pins}), \
                patch.object(public_devnet.orbit, "batch", side_effect=replies) as batch, \
                patch.object(public_devnet.time, "sleep"), \
                patch.object(devnet_head.subprocess, "check_output", return_value=output) as execute:
            root = Path(tmp).resolve() / net
            blocks = root / "blocks"
            blocks.mkdir(parents=True)
            (root / "genesis.json").write_bytes(spec)
            (blocks / "000000.json").write_bytes(public_devnet.encode(origin))
            stale = blocks / "000001.json"
            stale.write_text("orphaned")
            args = SimpleNamespace(network=net, cache=root.parent, jobs=2, native=Path(__file__),
                                   levm=Path(devnet_head.__file__))
            evidence = devnet_head.run(args)
            self.assertEqual(evidence["rpcVerifiedThrough"], 1)
            self.assertEqual(stale.read_text(), "orphaned")
            self.assertEqual(execute.call_count, 2)
            for call in execute.call_args_list:
                cmd = call.args[0]
                self.assertFalse((blocks / cmd[-1]).exists())
                self.assertEqual(cmd[-2], "000000.json")
                self.assertEqual(call.kwargs["env"].get("ETHCPP_NATIVE_BOGOTA"),
                                 "1" if cmd[0] == args.native.resolve() else None)
            for other, error in ((output + b"extra\n", "outputs differ"),
                                 (output.split(b"\n", 1)[1], "complete prefix")):
                batch.side_effect = replies
                execute.side_effect = [output, other]
                with self.assertRaisesRegex(ValueError, error):
                    devnet_head.run(args)
            execute.side_effect = None
            for last, error in (([[{}], tip, tip], "receipt count"),
                                ([[], dict(tip, stateRoot="reorg"), tip], "head changed")):
                batch.side_effect = replies[:-1] + [last]
                with self.assertRaisesRegex(ValueError, error):
                    devnet_head.run(args)
            args.levm = args.native
            batch.side_effect = replies
            with self.assertRaisesRegex(ValueError, "distinct"):
                devnet_head.run(args)

    def test_devnet_receipt_consistency(self):
        target = dict(number="0x1", hash="block", stateRoot="state", parentHash="parent",
                      transactions=["a", "b"], gasUsed="0x20", receiptsRoot="root",
                      logsBloom=f"0x{3:0512x}")
        block = dict(target, transactions=[dict(hash="a", type="0x2"), dict(hash="b", type="0x6")])
        rows = []
        for i, tx in enumerate(target["transactions"]):
            pos = dict(blockNumber="0x1", blockHash="block", transactionHash=tx, transactionIndex=hex(i))
            rows.append(dict(pos, type=block["transactions"][i]["type"], status="0x1", gasUsed="0x12",
                             cumulativeGasUsed=hex(18 * (i + 1)), logsBloom=f"0x{1 << i:0512x}",
                             logs=[dict(pos, logIndex=hex(i), removed=False, data="0xab", topics=[])]))
        rows[1].update(payer="payer", frameReceipts=[dict(status="0x1", logs=rows[1]["logs"])])
        line = "tip-receipts " + json.dumps(rows) + "\n"
        with patch.object(public_devnet.orbit, "batch", return_value=[rows]) as batch:
            result = public_devnet.check_receipts(target, block, line)
            batch.assert_called_once_with([("eth_getBlockReceipts", ["block"])])
            self.assertEqual((result["count"], result["logs"], result["cumulativeGasUsed"]), (2, 2, 36))
            with self.assertRaisesRegex(ValueError, "receipt target"):
                public_devnet.check_receipts(dict(target, transactions=["b", "a"]), block, line)
            for text in ("", line + line, "tip-receipts []", "tip-receipts ["):
                with self.assertRaises(ValueError):
                    public_devnet.check_receipts(target, block, text)
            for bad in (None, [], rows[::-1], rows[:1], rows + rows):
                batch.return_value = [bad]
                with self.assertRaises(ValueError):
                    public_devnet.check_receipts(target, block, line)
            for change in (dict(blockHash="other"), dict(blockNumber="0x2"), dict(transactionIndex="0x0"),
                           dict(type="0x3"), dict(status="0x0"), dict(gasUsed="0x012"),
                           dict(payer="other"), dict(frameReceipts=[]),
                           dict(cumulativeGasUsed="0x20"), dict(logsBloom=rows[0]["logsBloom"]),
                           dict(logs=[dict(rows[1]["logs"][0], removed=True)]),
                           dict(logs=[dict(rows[1]["logs"][0], data="0xcd")]),
                           dict(logs=[dict(rows[1]["logs"][0], logIndex="0x0")])):
                batch.return_value = [[rows[0], dict(rows[1], **change)]]
                with self.subTest(change=change), self.assertRaises(ValueError):
                    public_devnet.check_receipts(target, block, line)
            incomplete = [rows[0], dict(rows[1])]
            del incomplete[1]["payer"]
            batch.side_effect = [[incomplete], [target, rows]]
            with self.assertRaisesRegex(ValueError, "missing frame receipt fields.*by number match execution"):
                public_devnet.check_receipts(target, block, line)
            self.assertEqual(batch.call_args.args[0], [("eth_getBlockByNumber", ["0x1", False]),
                                                       ("eth_getBlockReceipts", ["0x1"])])
            for reply in ([dict(target, hash="other"), rows], [target, incomplete], OSError("offline")):
                batch.side_effect = [[incomplete], reply]
                with self.assertRaisesRegex(ValueError, "^missing frame receipt fields at index 1$"):
                    public_devnet.check_receipts(target, block, line)

    def test_orbit_networks_share_chain_id_but_not_genesis(self):
        name = "orb-devnet-2"
        _, chain, _, anchor = public_devnet.NETWORKS[name]
        genesis = dict(hash=anchor, number="0x0", parentHash="zero", stateRoot="state")
        with patch.object(public_devnet.orbit, "batch") as batch:
            batch.return_value = [hex(chain), genesis, genesis, genesis, genesis]
            self.assertEqual(public_devnet.snapshot(name, 0), (genesis,) * 3)
            old = dict(genesis, hash=orbit_sync.orbit.ANCHOR)
            batch.return_value = [hex(chain), old, old, old, old]
            with self.assertRaisesRegex(ValueError, "genesis mismatch"):
                public_devnet.snapshot(name, 0)

    def test_public_devnet_requires_finalized_prefix(self):
        name = "hegota-devnet-1"
        _, chain, _, anchor = public_devnet.NETWORKS[name]
        origin = dict(hash=anchor, number="0x0", parentHash="zero", stateRoot="state")
        head = dict(hash="head", number="0x1", parentHash=anchor, stateRoot="root")
        with patch.object(public_devnet.orbit, "batch") as batch:
            batch.return_value = [hex(chain), origin, origin, head, head]
            with self.assertRaisesRegex(ValueError, "beyond finality"):
                public_devnet.snapshot(name, 1)
            batch.return_value = [hex(chain), origin, head, head, dict(head, stateRoot="other")]
            with self.assertRaisesRegex(ValueError, "conflicting RPC"):
                public_devnet.snapshot(name, 1)
        with patch.object(orbit_sync, "check_beacon", side_effect=orbit_sync.BeaconPending("optimistic")):
            with self.assertRaises(orbit_sync.BeaconPending):
                public_devnet.beacon(dict(head, slotNumber="0x1"))

    def test_snapshot_rejects_conflicting_forkchoice_tags(self):
        origin = dict(hash=orbit_sync.orbit.ANCHOR, number="0x0")
        head = dict(hash="head", number="0x20", slotNumber="0x24", stateRoot="state")
        chain = hex(708091751)
        with patch.object(orbit_sync.orbit, "batch") as batch:
            batch.return_value = [chain, origin, head, head, head]
            self.assertEqual(orbit_sync.snapshot()["safe"], head)
            for changed in (dict(hash="other"), dict(stateRoot="other"), dict(slotNumber="0x25"),
                            dict(number="0x21")):
                conflict = dict(head, **changed)
                for pair in ([head, head, conflict], [head, conflict, conflict]):
                    batch.return_value = [chain, origin, *pair]
                    with self.subTest(tags=pair), self.assertRaisesRegex(ValueError, "forkchoice"):
                        orbit_sync.snapshot()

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

    def test_snap_target_cannot_replace_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for path in (folder / "synced.json", folder / "verified.rows", folder / "existing"):
                if path.name == "existing":
                    path.write_text("prior target")
                cmd = self.command(folder, 1) + ["--stage-snap", str(path)]
                with patch.object(sys, "argv", cmd), patch.object(orbit_sync, "prepare") as prepare, \
                        redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    orbit_sync.main()
                prepare.assert_not_called()
            self.assertEqual(path.read_text(), "prior target")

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
            candidate = folder / "candidate"
            with patch.object(sys, "argv", self.command(folder, 3) + ["--stage-snap", str(candidate)]), \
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
                self.assertEqual(json.loads(candidate.read_bytes()), replay.call_args.args[1])
                self.assertEqual(replay.call_args.args[1]["latest"], new)
                self.assertEqual(json.loads((folder / "synced.json").read_bytes())["latest"], new)

    def test_recorded_head_finality(self):
        head = dict(number="0x10", slotNumber="0x21", hash="block", stateRoot="state")
        report = dict(chainId=708091751, genesis=orbit_sync.orbit.ANCHOR, latest=head,
                      blocksAfterGenesis=16, rpcVerifiedThrough=16)
        raw = json.dumps(report).encode()
        current = dict(finalized=head, safe=head, latest=dict(head, number="0x11"))
        with patch.object(orbit_sync, "snapshot", return_value=current) as snapshot, \
                patch.object(orbit_sync.orbit, "batch", return_value=[head, head]) as batch, \
                patch.object(orbit_sync, "check_beacon") as beacon:
            for bad in (dict(chainId=1), dict(genesis="other"), dict(rpcVerifiedThrough=15)):
                with self.assertRaises(ValueError):
                    orbit_finality.confirm(json.dumps(dict(report, **bad)).encode())
            snapshot.assert_not_called()
            result = orbit_finality.confirm(raw)
            self.assertEqual(result["previousSHA256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(result["slot"], 33)
            batch.assert_called_once_with([("eth_getBlockByNumber", ["0x10", False]),
                                           ("eth_getBlockByHash", ["block", False])])
            beacon.assert_called_once_with(head)
            beacon.reset_mock()
            for key in head:
                wrong = dict(head, **{key: "other"})
                for pair in ([wrong, head], [head, wrong], [wrong, wrong]):
                    batch.return_value = pair
                    with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                        orbit_finality.confirm(raw)
            batch.return_value = [head, head]
            snapshot.return_value = dict(current, finalized=dict(head, hash="other"))
            with self.assertRaisesRegex(ValueError, "finalized tag"):
                orbit_finality.confirm(raw)
            beacon.assert_not_called()
            snapshot.return_value = current
            beacon.side_effect = orbit_sync.BeaconPending("optimistic")
            with self.assertRaisesRegex(orbit_sync.BeaconPending, "optimistic"):
                orbit_finality.confirm(raw)

    def test_public_devnet_finality(self):
        for name in public_devnet.NETWORKS:
            chain, anchor, _, _ = orbit_sync.pins(name)
            origin = dict(number="0x0", slotNumber="0x0", hash=anchor, stateRoot="genesis")
            head = dict(number="0x10", slotNumber="0x21", hash="block", stateRoot="state")
            report = dict(network=name, chainId=chain, genesis=anchor, latest=head,
                          blocksAfterGenesis=16, rpcVerifiedThrough=16)
            raw = json.dumps(report).encode()
            payload = dict(block_number="16", slot_number="33", block_hash="block", state_root="state")
            envelope = dict(execution_optimistic=False, finalized=True, data=dict(message=dict(payload=payload)))

            def rpc(calls):
                self.assertEqual(orbit_sync.orbit.RPC, f"https://rpc.{name}.ethpandaops.io/")
                if calls[0][0] == "eth_chainId":
                    return [hex(chain), origin, head, head, head]
                self.assertEqual(calls, [("eth_getBlockByNumber", ["0x10", False]),
                                         ("eth_getBlockByHash", ["block", False])])
                return [head, head]

            with self.subTest(network=name), tempfile.TemporaryDirectory() as folder, \
                    patch.object(orbit_sync.orbit, "batch", side_effect=rpc) as batch, \
                    patch.object(orbit_sync.orbit, "download") as fetch, redirect_stderr(StringIO()):
                for bad in (dict(network="orb-devnet-1"), dict(chainId=1),
                            dict(genesis=orbit_sync.orbit.ANCHOR)):
                    with self.assertRaisesRegex(ValueError, "different network"):
                        orbit_finality.confirm(json.dumps(dict(report, **bad)).encode(), name)
                with self.assertRaisesRegex(ValueError, "different network"):
                    orbit_finality.confirm(raw)
                batch.assert_not_called()
                path = Path(folder) / "synced.json"
                path.write_bytes(raw)
                fetch.return_value = json.dumps(envelope)
                args = ["orbit_finality.py", str(path), "--network", name]
                with patch.object(sys, "argv", args), redirect_stdout(StringIO()) as out:
                    orbit_finality.main()
                result = json.loads(out.getvalue())
                self.assertEqual((result["network"], result["chainId"]), (name, chain))
                self.assertIs(result["beaconFinalized"], True)
                self.assertIs(result["executionOptimistic"], False)
                fetch.assert_called_once_with(
                    f"https://beacon.{name}.ethpandaops.io/eth/v1/beacon/execution_payload_envelopes/33")
                fetch.return_value = json.dumps(dict(envelope, execution_optimistic=True))
                with self.assertRaises(orbit_sync.BeaconPending):
                    orbit_finality.confirm(raw, name)
                payload["state_root"] = "other"
                fetch.return_value = json.dumps(envelope)
                with self.assertRaisesRegex(ValueError, "state_root"):
                    orbit_finality.confirm(raw, name)

    def test_genesis_finality_is_rpc_only(self):
        name = "orb-devnet-2"
        chain, anchor, _, _ = orbit_sync.pins(name)
        origin = dict(number="0x0", slotNumber="0x0", hash=anchor, stateRoot="root")
        report = dict(network=name, chainId=chain, genesis=anchor, latest=origin,
                      blocksAfterGenesis=0, rpcVerifiedThrough=0)
        raw = json.dumps(report).encode()
        responses = [[hex(chain), origin, origin, origin, origin], [origin, origin]]
        with patch.object(orbit_sync.orbit, "batch", side_effect=responses) as batch, \
                patch.object(orbit_sync, "check_beacon") as beacon:
            for bad in (dict(hash="other"), dict(slotNumber="0x1")):
                changed = dict(report, latest=dict(origin, **bad))
                with self.assertRaisesRegex(ValueError, "genesis"):
                    orbit_finality.confirm(json.dumps(changed).encode(), name)
            batch.assert_not_called()
            result = orbit_finality.confirm(raw, name)
            self.assertEqual(batch.call_count, 2)
            self.assertTrue(result["rpcMatchedByHashAndHeight"])
            self.assertEqual(result["beaconFinality"], {"status": "genesis"})
            self.assertIsNone(result["beaconFinalized"])
            self.assertIsNone(result["executionOptimistic"])
            beacon.assert_not_called()

    def test_wait_for_original_head(self):
        head = dict(number="0x10", slotNumber="0x21", hash="block", stateRoot="state")
        raw = json.dumps(dict(chainId=708091751, genesis=orbit_sync.orbit.ANCHOR, latest=head,
                              blocksAfterGenesis=16, rpcVerifiedThrough=16)).encode()
        later = dict(finalized=head, safe=head, latest=head)
        earlier = dict(later, finalized=dict(head, number="0xf"))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "synced.json"
            path.write_bytes(raw)
            with patch.object(sys, "argv", ["orbit_finality.py", str(path), "--attempts", "2"]), \
                    patch.object(orbit_sync, "snapshot", side_effect=[earlier, later]), \
                    patch.object(orbit_sync.orbit, "batch", return_value=[head, head]) as batch, \
                    patch.object(orbit_sync, "check_beacon"), redirect_stdout(StringIO()) as out, \
                    patch.object(orbit_finality.time, "sleep", side_effect=lambda _: path.write_bytes(b"{}")):
                orbit_finality.main()
                batch.assert_called_once()
                self.assertEqual(json.loads(out.getvalue())["head"], head)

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
