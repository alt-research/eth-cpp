"""Offline checks for geth_batch_bench.py. No node or fixture is required."""
import json
from pathlib import Path
import unittest

from geth_batch_bench import WIDTHS, encode, stream, summarize, verify


class BatchReplyTest(unittest.TestCase):
    def setUp(self):
        self.a = dict(jsonrpc="2.0", id=1, result=[{"ok": True}])
        self.b = dict(jsonrpc="2.0", id=2, result="0x1234")
        self.expected = {obj["id"]: encode(obj["result"]) for obj in (self.a, self.b)}

    def test_shuffled(self):
        verify(encode([self.b, self.a]), self.expected, True)
        verify(encode([self.a, self.b]), self.expected, True)
        verify(encode(self.a), {1: self.expected[1]}, False)

    def test_numbers(self):
        # Fee-history ratios are JSON numbers. Integers and floats may spell
        # the same number differently, unlike booleans or string quantities.
        ratio = dict(self.a, result={"gasUsedRatio": [0, 1, 0.25]})
        want = {1: encode({"gasUsedRatio": [0.0, 1.0, 0.25]})}
        verify(encode([ratio]), want, True)
        for changed in ([0, 1, 0.251], [False, 1, 0.25], ["0", 1, 0.25], [1, 0, 0.25]):
            with self.assertRaises(ValueError):
                verify(encode([dict(ratio, result={"gasUsedRatio": changed})]), want, True)

    def test_bad_batches(self):
        a, b = self.a, self.b
        for replies in (a, [], [a], [a, a], [a, b, a], [a, dict(b, id=3)],
                        [dict(a, id="1"), b], [dict(a, id=True), b], [dict(a, id=1.0), b],
                        [dict(a, jsonrpc="1.0"), b], [dict(a, error={}), b], [a, None],
                        [dict(a, result=[{"ok": 1}]), b], [dict(a, id=2), dict(b, id=1)]):
            with self.subTest(replies=replies), self.assertRaises(ValueError):
                verify(encode(replies), self.expected, True)
        with self.assertRaises(ValueError):
            verify(encode([a, b]).replace(b'"id":1', b'"id":2,"id":1'), self.expected, True)

    def test_stream_ids(self):
        plans = {"one": [b'{"id":1}'], "two": [b'{"id":2}']}
        results = {b'{"id":1}': b'1', b'{"id":2}': b'2'}
        seq = stream(plans, results, 0)
        self.assertEqual([r[1] for r in seq], list(range(1, 65)))
        self.assertEqual([r[2] for r in seq], [b'1', b'2'] * 32)


class BatchRecordTest(unittest.TestCase):
    def test_records(self):
        docs = Path(__file__).resolve().parents[1] / "docs"
        reference = json.loads((docs / "geth-rpc-fa2f34a.json").read_bytes())
        digests = None
        for suffix, cache in (("", None), ("-64", 64)):
            report = json.loads((docs / f"rpc-batches{suffix}.json").read_bytes())
            runs = report["runs"]
            self.assertEqual(len(runs), 2)
            self.assertEqual(report["summary"], summarize(runs))
            for run in runs:
                self.assertEqual(run["geth_cache_mb"], cache)
                for key in ("geth", "state_root", "head", "expected_sha256", "excluded"):
                    self.assertEqual(run[key], reference[key])
                self.assertEqual(run["calls_per_width"], 608)
                self.assertEqual(run["distinct_requests"], 357)
                self.assertEqual(len(run["rounds"]), 10)
                for i, row in enumerate(run["rounds"]):
                    self.assertEqual(row["first"], run["client_order"][i % 2])
                    self.assertEqual(set(row["ns"]), set(map(str, WIDTHS)))
                    for pair in row["ns"].values():
                        self.assertEqual(set(pair), {"cpp", "geth"})
                        self.assertTrue(all(type(n) is int and n > 0 for n in pair.values()))
                hashes = [r["request_sha256"] for r in run["rounds"]]
                if digests is None:
                    digests = hashes
                self.assertEqual(hashes, digests)


if __name__ == "__main__":
    unittest.main()
