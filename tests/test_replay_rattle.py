"""Exercise the replay driver with synthetic block links and two fake clients."""
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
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
