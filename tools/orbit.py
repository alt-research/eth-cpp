#!/usr/bin/env python3
"""Capture a finalized orb-devnet-1 prefix from public RPC and replay it locally."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import urllib.request
import zlib

RPC = "https://rpc.orb-devnet-1.ethpandaops.io/"
GENESIS = ("https://raw.githubusercontent.com/ethpandaops/ethereum-devnets/"
           "e6e9b85df258ad1d7903bd76199bbf8cf2eba274/networks/orb/devnet-1/config/network-config/genesis.json")
SPEC_SHA256 = "87995aeb28021a00f8024a15edd565eb08cf026892ea474b8912b3939cf1965a"
ANCHOR = "0x71bcf39917c62c8e80f6c63101812fa44dec06ce0482c1c48d8b63ab1d104eb6"
MAX_CAPTURE_BYTES = 512 << 20  # Same decompressed limit as the C++ read_file.


def read_bounded(stream, label):
    chunks = []
    size = 0
    while chunk := stream.read(1 << 20):
        size += len(chunk)
        if size > MAX_CAPTURE_BYTES:
            raise ValueError(f"oversized {label}")
        chunks.append(chunk)
    return b"".join(chunks)


def read_gzip(stream, label):
    # Read through the trailer to check the CRC even when a complete JSON
    # document was available before the last compressed chunk.
    try:
        with gzip.GzipFile(fileobj=stream, mode="rb") as decoded:
            return read_bounded(decoded, f"compressed capture: {label}")
    except (gzip.BadGzipFile, EOFError, zlib.error) as exc:
        raise ValueError(f"invalid gzip capture: {label}") from exc


def download(url, data=None):
    request = urllib.request.Request(url, data, {"Content-Type": "application/json",
                                               "User-Agent": "eth-cpp-orbit-check/1"})
    if data is not None:
        request.add_header("Accept-Encoding", "gzip")
    with urllib.request.urlopen(request, timeout=60) as response:
        if data is None:
            return response.read()
        return rpc_body(response)


def rpc_body(response):
    # Bound both wire and decoded bytes. A sized HTTPResponse.read()
    # can return a short body without raising IncompleteRead.
    encoding = response.headers.get("Content-Encoding", "identity").lower().strip()
    if encoding not in ("identity", "gzip"):
        raise ValueError("unsupported RPC content encoding")
    body = read_bounded(response, "RPC response")
    length = response.headers.get("Content-Length")
    if length is not None and int(length) != len(body):
        raise ValueError("incomplete RPC response")
    return read_gzip(io.BytesIO(body), "RPC") if encoding == "gzip" else body


class MissingHeight(ValueError):
    """An explicit null response to a numeric block lookup."""

    def __init__(self, height):
        self.height = height
        super().__init__(f"RPC block unavailable at height {height}")


def batch(calls, *, post=None):
    payload = [dict(jsonrpc="2.0", id=i, method=m, params=p) for i, (m, p) in enumerate(calls)]
    data = json.dumps(payload).encode()
    replies = json.loads(download(RPC, data) if post is None else post(data))
    if (not isinstance(replies, list) or len(replies) != len(calls) or
            any(not isinstance(r, dict) or type(r.get("id")) is not int for r in replies) or
            {r["id"] for r in replies} != set(range(len(calls)))):
        raise ValueError("incomplete or duplicate RPC responses")
    result = []
    missing = []
    for row in sorted(replies, key=lambda r: r["id"]):
        if "result" not in row or "error" in row:
            raise ValueError(f"RPC {calls[row['id']]} failed: {str(row.get('error'))[:200]}")
        if row["result"] is None:
            method, params = calls[row["id"]]
            if method != "eth_getBlockByNumber" or not params or not params[0].startswith("0x"):
                raise ValueError(f"RPC {calls[row['id']]} returned null")
            missing.append(int(params[0], 16))
        result.append(row["result"])
    if missing:
        raise MissingHeight(min(missing))
    return result


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(data)
    Path(f.name).replace(path)


def capture_path(root, height):
    """Prefer the original during archival. Fresh downloads always use .json."""
    path = root / f"{height:06d}.json"
    if path.is_file():
        return path
    archive = path.with_suffix(".json.gz")
    return archive if archive.is_file() else path


def capture_bytes(path):
    if path.suffix != ".gz":
        return path.read_bytes()
    # Read to EOF to check the gzip trailer. Never replace a damaged archive
    # with freshly fetched RPC data or hash the compressed representation.
    with path.open("rb") as stream:
        return read_gzip(stream, path)


def capture(folder, last, offline):
    root = folder / "blocks"
    root.mkdir(parents=True, exist_ok=True)
    spec = folder / "genesis-spec.json"
    source = spec.read_bytes() if spec.exists() or offline else download(GENESIS)
    if hashlib.sha256(source).hexdigest() != SPEC_SHA256:
        raise ValueError("genesis file differs from pinned orb-devnet-1 config")
    if not spec.exists():
        save(spec, source)
    paths = [capture_path(root, i) for i in range(last + 1)]
    if not offline:
        method = "eth_getBlockByNumber"
        chain, origin, finalized, end = batch([("eth_chainId", []), (method, ["0x0", False]),
                                               (method, ["finalized", False]), (method, [hex(last), False])])
        if int(chain, 16) != 708091751 or origin["hash"] != ANCHOR:
            raise ValueError("RPC network identity mismatch")
        if int(finalized["number"], 16) < last or int(end["number"], 16) != last:
            raise ValueError("requested range is beyond the RPC's finalized height")
        print(f"orb-devnet-1 RPC finalized height {int(finalized['number'], 16)}, "
              f"target {last} {end['hash']}", file=sys.stderr)
        needed = [i for i, p in enumerate(paths) if p.suffix == ".json" and not p.exists()]
        for i in range(0, len(needed), 4):
            heights = needed[i:i + 4]
            rows = batch([(method, [hex(n), True]) for n in heights])
            for height, block in zip(heights, rows):
                if int(block["number"], 16) != height:
                    raise ValueError(f"RPC returned wrong height for {height}")
                save(paths[height], json.dumps(block, separators=(",", ":")).encode())
            time.sleep(0.35)
        if json.loads(capture_bytes(paths[-1]))["hash"] != end["hash"]:
            raise ValueError("cached tip differs from public RPC")
    return spec, paths


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("client", type=Path)
    p.add_argument("--cache", type=Path, default=Path(".cache/orbit"))
    p.add_argument("--to", type=int, default=128, help="last height, inclusive")
    p.add_argument("--offline", action="store_true", help="require local inputs, no RPC comparison")
    p.add_argument("--jobs", type=int, default=4)
    args = p.parse_args()
    if args.to < 1 or not 1 <= args.jobs <= 64:
        p.error("need a positive last height and 1 to 64 jobs")
    spec, paths = capture(args.cache, args.to, args.offline)
    cmd = [str(args.client.resolve()), "orbit", "--jobs", str(args.jobs), "--genesis", str(spec)]
    return subprocess.run(cmd + list(map(str, paths))).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(str(exc))
