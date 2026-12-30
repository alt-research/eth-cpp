"""Exercise the replay driver with synthetic block links and two fake clients."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import replay_rattle as driver


def block_hash(n):
    return f"0x{n:064x}"


def source(n):
    # The driver reads the parent, while the client checks the whole header.
    return dict(block="0xf83af838a0" + block_hash(n - 1)[2:] + "80" * 23,
                witness={"height": n})


def encoded(n):
    return json.dumps(source(n), separators=(",", ":")).encode()


class Replay(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cache = self.root / "cache"
        self.cache.mkdir()
        self.a, self.b = self.root / "a", self.root / "b"
        self.a.touch()
        self.b.touch()
        self.pair = ["--compare-client", str(self.b)]
        self.calls, self.fetches = [], []
        self.output = lambda client, n: f"{n} {block_hash(n)} is valid, with {n + 100} gas\n"

    def request(self, port, method, params):
        self.assertEqual(port, 9001)
        self.fetches.append((method, params))
        if method == "eth_chainId":
            return "0x1"
        if method == "eth_getHeaderByHash":
            n = int(params[0], 16)
            return dict(number=hex(n), hash=params[0], parentHash=block_hash(n - 1))
        which = {"debug_getRawBlock": "block", "debug_executionWitness": "witness"}
        return source(int(params[0], 16))[which[method]]

    def client(self, command, **options):
        exe, path = command[0], command[-1]
        self.assertEqual(command[1:-1], ["replay", "--network", "mainnet", "--jobs", "2"])
        self.assertTrue(options["check"])
        n = json.loads(path.read_bytes())["witness"]["height"]
        self.calls.append((exe, n, path))
        return subprocess.CompletedProcess(command, 0, self.output(exe, n))

    def invoke(self, *flags, count=1, offline=False, free=1 << 40):
        argv = ["replay_rattle.py", str(self.a), "--cache", str(self.cache), "--end", "7",
                "--end-hash", block_hash(7), "--count", str(count), *flags]
        argv += ["--offline"] if offline else ["--port", "9001"]
        self.out, self.err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", argv), patch.object(driver, "request", self.request), \
                patch.object(subprocess, "run", self.client), patch.object(driver.shutil, "disk_usage") as usage, \
                redirect_stdout(self.out), redirect_stderr(self.err):
            if isinstance(free, list):
                usage.side_effect = [SimpleNamespace(free=n) for n in free]
            else:
                usage.return_value.free = free
            driver.main()
        return [json.loads(line) for line in self.out.getvalue().splitlines()]

    def test_cache_and_stream(self):
        rows = self.invoke()
        saved = self.cache / "7.json"
        self.assertEqual(saved.read_bytes(), encoded(7))
        inode = saved.stat().st_ino
        self.fetches.clear()
        self.assertEqual(self.invoke(*self.pair, offline=True), rows)
        self.assertFalse(self.fetches)
        self.calls.clear()
        result = self.invoke("--stream", *self.pair, count=3)
        self.assertEqual(result, [dict(number=n, hash=block_hash(n), gas=n + 100,
                                      parentHash=block_hash(n - 1),
                                      witnessFileSHA256=hashlib.sha256(encoded(n)).hexdigest())
                                  for n in (7, 6, 5)])
        self.assertEqual(self.fetches, [("eth_chainId", [])] +
                         [(method, [block_hash(n)]) for n in (6, 5)
                          for method in ("debug_getRawBlock", "debug_executionWitness")])
        self.assertEqual([(c, n) for c, n, _ in self.calls],
                         [(c, n) for n in (7, 6, 5) for c in (self.a, self.b)])
        for first, second in zip(self.calls[::2], self.calls[1::2]):
            self.assertEqual(first[2], second[2])
        self.assertEqual(list(self.cache.iterdir()), [saved])
        self.assertEqual(saved.stat().st_ino, inode)
        self.assertEqual(saved.read_bytes(), encoded(7))

    def test_failed_inputs_are_retained_separately(self):
        valid = self.output
        for wrong in (valid(self.b, 6), valid(self.b, 7).replace(block_hash(7), block_hash(6)),
                      valid(self.b, 7).replace("107 gas", "108 gas"), valid(self.b, 7) + "extra"):
            self.output = lambda c, n: wrong if c == self.b else valid(c, n)
            with self.assertRaises(ValueError):
                self.invoke("--stream", *self.pair)
            self.assertEqual(self.out.getvalue(), "")
            self.assertIn(str(self.calls[-1][2]), self.err.getvalue())
        self.output = valid
        self.assertEqual(len(self.invoke("--stream")), 1)
        self.assertEqual(len(list(self.cache.iterdir())), 4)
        for path in self.cache.iterdir():
            self.assertNotEqual(path.name, "7.json")
            self.assertEqual(path.read_bytes(), encoded(7))

    def test_link_to_verified_range(self):
        rows = self.invoke(*self.pair, "--parent-hash", block_hash(4), count=3)
        self.assertEqual(rows[-1]["parentHash"], block_hash(4))
        self.assertEqual(self.invoke("--parent-hash", block_hash(4), offline=True, count=3), rows)
        with self.assertRaisesRegex(ValueError, "block 5 does not extend pinned parent 4"):
            self.invoke("--parent-hash", block_hash(3), offline=True, count=3)
        self.assertEqual([json.loads(line)["number"] for line in self.out.getvalue().splitlines()], [7, 6])
        self.assertEqual((self.cache / "5.json").read_bytes(), encoded(5))

    def test_disconnected_stream_retains_oldest_witness(self):
        with self.assertRaisesRegex(ValueError, "pinned parent 6"):
            self.invoke("--stream", *self.pair, "--parent-hash", block_hash(5))
        self.assertEqual(self.out.getvalue(), "")
        pending, = self.cache.iterdir()
        self.assertTrue(pending.name.startswith("pending-7-"))
        self.assertEqual(pending.read_bytes(), encoded(7))
        self.assertIn(str(pending), self.err.getvalue())

    def test_oldest_first(self):
        (self.cache / "6.json").write_bytes(encoded(6))
        rows = self.invoke("--stream", *self.pair, "--oldest-first", "--parent-hash",
                           block_hash(4), count=3)
        self.assertEqual([row["number"] for row in rows], [5, 6, 7])
        self.assertEqual(self.fetches, [("eth_chainId", [])] +
                         [("eth_getHeaderByHash", [block_hash(n)]) for n in (7, 6, 5)] +
                         [(method, [block_hash(n)]) for n in (5, 7)
                          for method in ("debug_getRawBlock", "debug_executionWitness")])
        self.assertEqual(list(self.cache.iterdir()), [self.cache / "6.json"])
        self.assertEqual([n for _, n, _ in self.calls], [5, 5, 6, 6, 7, 7])

    def test_wrong_link_in_plan(self):
        with self.assertRaisesRegex(ValueError, "header range does not extend"):
            self.invoke("--oldest-first", "--parent-hash", block_hash(3), count=3)
        self.assertFalse(self.calls)
        self.assertFalse(list(self.cache.iterdir()))
        self.assertFalse(any(method.startswith("debug_") for method, _ in self.fetches))
        request = self.request

        def wrong_header(port, method, params):
            h = request(port, method, params)
            if method == "eth_getHeaderByHash":
                h["number"] = "0x6"
            return h

        self.request = wrong_header
        with self.assertRaisesRegex(ValueError, "unexpected header at 7"):
            self.invoke("--oldest-first", "--parent-hash", block_hash(4), count=3)
        self.assertFalse(self.calls)

    def test_oldest_first_checks_raw_parent(self):
        child = source(6)
        child["block"] = child["block"].replace(block_hash(5)[2:], block_hash(42)[2:])
        (self.cache / "6.json").write_text(json.dumps(child))
        with self.assertRaisesRegex(ValueError, "block 6 does not extend pinned parent 5"):
            self.invoke("--oldest-first", "--stream", "--parent-hash", block_hash(4), count=3)
        self.assertEqual([n for _, n, _ in self.calls], [5, 6])
        self.assertEqual(json.loads(self.out.getvalue())["number"], 5)

    def test_free_space_during_fetch(self):
        with self.assertRaisesRegex(OSError, "free space dropped"):
            self.invoke("--stream", free=[1 << 40, (20 << 30) + len(encoded(7)) - 1])
        self.assertFalse(self.calls)
        self.assertFalse(list(self.cache.iterdir()))

    def test_wrong_cached_parent(self):
        # A cache hit at the next height must match the raw child's parent.
        head = self.cache / "7.json"
        parent = self.cache / "6.json"
        child = source(7)
        child["block"] = child["block"].replace(block_hash(6)[2:], block_hash(42)[2:])
        head.write_text(json.dumps(child))
        parent.write_bytes(encoded(6))
        with self.assertRaisesRegex(ValueError, "pinned block 6 " + block_hash(42)):
            self.invoke("--stream", *self.pair, count=2)
        self.assertFalse(self.fetches)
        self.assertEqual(head.read_text(), json.dumps(child))
        self.assertEqual(parent.read_bytes(), encoded(6))

    def test_failed_client_and_publish_race(self):
        def fail(c, n):
            raise subprocess.CalledProcessError(1, str(c))

        valid, self.output = self.output, fail
        with self.assertRaises(subprocess.CalledProcessError):
            self.invoke("--stream")
        self.assertEqual(self.calls[-1][2].read_bytes(), encoded(7))
        saved = self.cache / "7.json"

        def concurrent(c, n):
            saved.write_bytes(b"another writer")
            return valid(c, n)

        self.output = concurrent
        with self.assertRaises(FileExistsError):
            self.invoke()
        self.assertEqual(saved.read_bytes(), b"another writer")
        self.assertEqual(self.calls[-1][2].read_bytes(), encoded(7))

    def test_replaced_input(self):
        valid = self.output

        def replace(client, n):
            # The next client must never verify a replacement file.
            src = self.calls[-1][2]
            new = self.root / "replacement"
            new.write_bytes(encoded(n))
            new.replace(src)
            return valid(client, n)

        self.output = replace
        with self.assertRaisesRegex(ValueError, "changed during replay"):
            self.invoke("--stream", *self.pair)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][2].read_bytes(), encoded(7))
        self.assertFalse((self.cache / "7.json").exists())

    def test_guards(self):
        with self.assertRaises(SystemExit):
            self.invoke("--oldest-first")
        with self.assertRaises(SystemExit):
            self.invoke("--oldest-first", "--parent-hash", block_hash(6), offline=True)
        with self.assertRaises(SystemExit):
            self.invoke("--parent-hash", "0x1234")
        with self.assertRaises(SystemExit):
            self.invoke("--stream", offline=True)
        with self.assertRaises(SystemExit):
            self.invoke("--compare-client", str(self.a))
        with self.assertRaises(OSError):
            self.invoke("--stream", free=(20 << 30) + driver.LIMIT - 1)
        self.assertEqual(self.fetches, [("eth_chainId", [])])
        saved = self.cache / "7.json"
        saved.symlink_to(self.root / "absent")
        with self.assertRaisesRegex(ValueError, "symlink"):
            self.invoke("--stream")
        self.assertTrue(saved.is_symlink())
        self.assertFalse(self.calls)


if __name__ == "__main__":
    unittest.main()
