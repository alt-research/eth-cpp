"""Isolate each upstream test, including its child processes and timeouts."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time

build = subprocess.run(["cargo", "test", "--locked", "-j4", "-p", "client", "--test", "engine",
                        "--no-run", "--message-format=json"], text=True, check=True, stdout=subprocess.PIPE)
binary, = [row["executable"] for row in map(json.loads, build.stdout.splitlines())
           if row["reason"] == "compiler-artifact" and row["target"]["name"] == "engine"
           and row.get("executable")]
# Cargo runs a package's tests with the package root as cwd.
cwd = Path("bin/client")
tests = subprocess.check_output([binary, "--list", "--format", "terse"], cwd=cwd, text=True)
failed = 0
names = [line[:-6] for line in tests.splitlines() if line.endswith(": test")]
selected = set(sys.argv[1:])
if selected.difference(names):
    sys.exit(f"unknown tests: {sorted(selected.difference(names))}")
if not names:
    sys.exit("no upstream tests found")
for name in names:
    if selected and name not in selected:
        continue
    with tempfile.TemporaryDirectory() as scratch:
        log = Path(scratch) / "output"
        env = dict(os.environ, TMPDIR=scratch, TMP=scratch, TEMP=scratch)
        start = time.monotonic()
        with log.open("wb") as f, log.open("rb") as reader, subprocess.Popen(
            [binary, "--exact", name, "--nocapture"], cwd=cwd, env=env,
            stdout=f, stderr=subprocess.STDOUT, start_new_session=True
        ) as proc:
            status = None
            # Upstream retries every boot error as a transient port conflict
            # for 60s. Stop early on unsupported CLI flags, preserving failure.
            while proc.poll() is None:
                if time.monotonic()-start > 95:
                    status = "timeout"
                else:
                    reader.seek(0)
                    if b"unrecognized arguments:" in reader.read(16384):
                        status = "unsupported arguments"
                if status:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait()
                    break
                time.sleep(0.12)
        status = status or ("failed" if proc.returncode else "passed")
        failed += (status != "passed")
        print(json.dumps(dict(test=name, status=status)), flush=True)
        if status != "passed":
            with log.open("rb") as reader:
                reader.seek(max(0, log.stat().st_size - 1600))
                print(name, reader.read().decode(errors="replace"), file=sys.stderr)
sys.exit(int(failed > 0))
