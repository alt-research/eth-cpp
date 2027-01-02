#!/usr/bin/env python3
"""Measure warm serial RPC latency with Geth's pinned devp2p chain.

Use two local, newly initialized clients with public loopback HTTP and no
peers. Each timed request starts with a pre-encoded body and ends when the
response bytes arrive. Decode and compare every result outside that timer.
"""
import argparse
import base64
from contextlib import contextmanager, ExitStack
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import platform
import socket
import signal
import statistics
import subprocess
import tempfile
import time

from geth_chain import SOURCE, check
from upstream_vectors import read_blob, reference_pins


def encode(x):
    return json.dumps(x, separators=(",", ":"), sort_keys=True).encode()


def token(key):
    def part(data):
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    text = part(b'{"alg":"HS256","typ":"JWT"}') + b"." + part(encode(dict(iat=int(time.time()))))
    return "Bearer " + (text + b"." + part(hmac.digest(key, text, "sha256"))).decode()


def request(method, *params):
    return encode(dict(jsonrpc="2.0", id=1, method=method, params=params))


class Endpoint:
    def __init__(self, port, key=None):
        self.conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        self.headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        self.key = key

    def exchange(self, body):
        if self.key:
            self.headers["Authorization"] = token(self.key)
        start = time.perf_counter_ns()
        self.conn.request("POST", "/", body, self.headers)
        response = self.conn.getresponse()
        data = response.read()
        elapsed = time.perf_counter_ns() - start
        check("HTTP status", response.status, 200)
        obj = json.loads(data)
        check("RPC identifier", obj["id"], 1)
        return obj, elapsed

    def rpc(self, body):
        obj, elapsed = self.exchange(body)
        if "result" not in obj:
            raise ValueError(f"{body[:100]!r} failed with {str(obj)[:280]}")
        return obj["result"], elapsed

    def call(self, method, *params):
        return self.rpc(request(method, *params))[0]


def ports():
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket()) for _ in range(2)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in sockets]


def stop_with_usage(proc, usage, timeout=15):
    """Reap just this child. No Popen.wait/poll between signalling it and wait4."""
    os.kill(proc.pid, signal.SIGTERM)
    deadline = time.monotonic() + timeout
    while True:
        pid, status, stats = os.wait4(proc.pid, os.WNOHANG)
        if pid == proc.pid:
            # wait4 has reaped the process on Popen's behalf.
            proc.returncode = os.waitstatus_to_exitcode(status)
            if proc.returncode not in (0, -signal.SIGTERM):
                raise subprocess.CalledProcessError(proc.returncode, proc.args)
            usage.update(exit_code=proc.returncode, user_s=stats.ru_utime,
                         system_s=stats.ru_stime, cpu_s=stats.ru_utime + stats.ru_stime,
                         peak_rss_bytes=stats.ru_maxrss * (1024 if platform.system() == "Linux" else 1))
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            proc.kill()
            proc.wait()
            raise subprocess.TimeoutExpired(proc.args, timeout)
        time.sleep(min(.01, remaining))


@contextmanager
def launch(executable, name, root, genesis, pin, geth_cache, *, usage=None):
    work = root / name
    work.mkdir()
    auth, public = ports()
    key = os.urandom(32)
    secret = work / "jwt.hex"
    secret.write_text("0x" + key.hex())
    secret.chmod(0o600)
    env = dict(os.environ, GOMAXPROCS="2")
    if name == "geth":
        cmd = [executable, "--datadir", work, "--verbosity", "2"]
        if geth_cache is not None:
            cmd.extend(["--cache", str(geth_cache)])
        subprocess.run([*cmd, "init", genesis], env=env, timeout=30, check=True)
        cmd += ["--networkid", str(json.loads(genesis.read_bytes())["config"]["chainId"]),
                "--port", "0", "--maxpeers", "0", "--nodiscover", "--nat", "none",
                "--ipcdisable", "--syncmode", "full", "--http", "--http.port", str(public),
                "--http.addr", "127.0.0.1", "--authrpc.addr", "127.0.0.1",
                "--authrpc.port", str(auth), "--authrpc.jwtsecret", secret]
    else:
        cmd = [executable, "serve", "--data", work, "--genesis", genesis, "--jobs", "2",
               "--jwt", secret, "--port", str(auth), "--rpc-port", str(public)]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL)
    engine, api = Endpoint(auth, key), Endpoint(public)
    try:
        deadline = time.monotonic() + 20
        while True:
            if proc.poll() is not None:
                raise RuntimeError(f"{name} exited on startup with {proc.returncode}")
            try:
                version = api.call("web3_clientVersion")
                break
            except ConnectionRefusedError:
                api.conn.close()
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.05)
        version_data = engine.call("engine_getClientVersionV1",
                                   dict(code="RT", name="bench", version="1", commit="0x00000000"))
        if name == "geth":
            check("Geth pin", version_data[0]["commit"], "0x" + pin[:8])
        info = dict(client=version, engine=version_data, sha256=hashlib.sha256(executable.read_bytes()).hexdigest())
        yield engine, api, info
    finally:
        engine.conn.close()
        api.conn.close()
        if usage is not None and proc.returncode is None:
            stop_with_usage(proc, usage)
        elif proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                raise


def load_chain(engine, api, payloads, fcu, head):
    check("original height", api.call("eth_blockNumber"), "0x0")
    # Only the Engine connection is active during payload loading. Close
    # the idle public connection before the server's keep-alive expires.
    api.conn.close()
    for index, msg in enumerate(payloads[1:], 1):
        out = engine.call(msg["method"], *msg["params"])
        check(msg["id"], out["status"], "VALID")
        check(msg["id"], out["latestValidHash"], msg["params"][0]["blockHash"])
        # Keep both clients inside the unfinalized branch retention window.
        if not index % 64:
            tip = out["latestValidHash"]
            pointer = dict.fromkeys(fcu["params"][0], tip)
            progress = engine.call(fcu["method"], pointer, *fcu["params"][1:])["payloadStatus"]
            check("interim fork choice", progress["status"], "VALID")
            check("interim hash", progress["latestValidHash"], tip)
    result = engine.call(fcu["method"], *fcu["params"])["payloadStatus"]
    check("fork choice", result["status"], "VALID")
    check("canonical hash", result["latestValidHash"], head["hash"])
    actual = api.call("eth_getBlockByNumber", "latest", False)
    for key in ("number", "hash", "stateRoot", "transactionsRoot", "receiptsRoot"):
        check(key, actual[key], head[key])


def queries(state, txs):
    accounts = state["accounts"]
    code = [a.lower() for a, obj in accounts.items() if obj.get("code")]
    slots = [(a.lower(), list(obj["storage"])) for a, obj in accounts.items() if obj.get("storage")]
    address, keys = max(slots, key=lambda row: len(row[1]))
    emit = txs["tx-emit-eip1559"]
    tx = sorted((t for v in txs.values() if isinstance(v, list) for t in v),
                key=lambda item: int(item["block"], 16))
    head = "latest"
    keys = keys[::max(len(keys) // 32, 1)][:32]
    call = {"to": txs["deploy-callenv"]["contract"]}
    target = txs["deploy-callme"]["contract"]
    tx = [tx[i * len(tx) // 32] for i in range(32)]
    return {
        "eth_chainId": [request("eth_chainId")],
        "eth_blockNumber": [request("eth_blockNumber")],
        "eth_getBalance": [request("eth_getBalance", a.lower(), head) for a in accounts],
        "eth_getTransactionCount": [request("eth_getTransactionCount", a.lower(), head) for a in accounts],
        "eth_getCode": [request("eth_getCode", a, head) for a in code],
        "eth_getStorageAt": [request("eth_getStorageAt", address, k, head) for k in keys],
        "eth_getProof": [request("eth_getProof", address, keys[i:i + 4], head)
                         for i in range(0, len(keys), 4)],
        "eth_getBlockByNumber": [request("eth_getBlockByNumber", t["block"], False) for t in tx],
        "eth_getBlockByNumber.full": [request("eth_getBlockByNumber", t["block"], True) for t in tx],
        "eth_getTransactionByHash": [request("eth_getTransactionByHash", t["txhash"]) for t in tx],
        "eth_getTransactionReceipt": [request("eth_getTransactionReceipt", t["txhash"]) for t in tx],
        "eth_getBlockReceipts": [request("eth_getBlockReceipts", t["block"]) for t in tx],
        "eth_getLogs.range": [request("eth_getLogs", dict(fromBlock="0x1", toBlock=head,
                                                         topics=[emit[0]["logtopic0"]]))],
        "eth_getLogs.selective": [request("eth_getLogs", dict(fromBlock="0x1", toBlock=head,
                                                             topics=[t["logtopic0"], t["logtopic1"]]))
                                  for t in emit[:32]],
        "eth_feeHistory": [request("eth_feeHistory", "0x40", head, [0, 50, 100])],
        "eth_call": [request("eth_call", call, head)],
        "eth_call.callme": [request("eth_call", dict(to=target, input="0xff01"), head)],
        "eth_estimateGas.transfer": [request("eth_estimateGas", {"to": tx[0]["sender"]}, head)],
        "eth_estimateGas": [request("eth_estimateGas", call, head)],
        "eth_createAccessList": [request("eth_createAccessList", call, head)],
    }


def validate(nodes, plans):
    """Fail on any difference, except for the separately reported estimate."""
    expected = {}
    excluded = {}
    for label, bodies in list(plans.items()):
        for body in bodies:
            results = {name: api.rpc(body)[0] for name, api in nodes.items()}
            if results["cpp"] is None:
                raise ValueError(f"unexpected null for {label}")
            if label == "eth_estimateGas":
                # Replay every distinct quote on both clients, even if they agree.
                call, tag = json.loads(body)["params"]
                check("callenv request", [call, tag], json.loads(plans["eth_call"][0])["params"])
                for api in nodes.values():
                    for gas in dict.fromkeys(results.values()):
                        check("estimate replay", api.call("eth_call", dict(call, gas=gas), tag),
                              expected[plans["eth_call"][0]])
                if results["cpp"] != results["geth"]:
                    excluded[label] = results
                    del plans[label]
                    continue
            check(label, results["cpp"], results["geth"])
            expected[body] = results["cpp"]
    return expected, excluded


def callenv_boundary(nodes, plans, expected):
    # The pinned callenv bytecode is straight-line code without refunds,
    # subcalls or access-list entries. Its measured cost can fund the call.
    # Test the boundary before timing. This is not a general estimate rule.
    body = plans["eth_call"][0]
    call, tag = json.loads(body)["params"]
    measured = expected[plans["eth_createAccessList"][0]]
    check("callenv access list", measured["accessList"], [])
    gas = int(measured["gasUsed"], 16)
    for name, api in nodes.items():
        check(name + " callenv at cost", api.call("eth_call", dict(call, gas=hex(gas)), tag),
              expected[body])
        below, _ = api.exchange(request("eth_call", dict(call, gas=hex(gas - 1)), tag))
        check(name + " callenv one below", below.get("error"), dict(code=-32000, message="out of gas"))
    return dict(minimum=hex(gas), out_of_gas=hex(gas - 1))


def measure(args, nodes, plans):
    for api in nodes.values():
        api.conn.close()
    expected, excluded = validate(nodes, plans)
    boundary = callenv_boundary(nodes, plans, expected)
    labels = list(plans)
    samples = {k: {n: [] for n in nodes} for k in labels}
    reconnects = {n: 0 for n in nodes}
    names = list(nodes)
    for rnd in range(args.rounds):
        # Rotate groups to distribute time-dependent load across methods.
        for i in range(len(labels)):
            label = labels[(rnd + i) % len(labels)]
            bodies = plans[label]
            start = rnd * args.repeat
            # Fresh connection per group. Prime both transports outside timing.
            for n in names:
                api = nodes[n]
                api.conn.close()
                body = bodies[start % len(bodies)]
                check(label, api.rpc(body)[0], expected[body])
            elapsed = dict.fromkeys(nodes, 0)
            for j in range(args.repeat):
                body = bodies[(start + j) % len(bodies)]
                for n in names[::1 if (rnd + j) % 2 == 0 else -1]:
                    api = nodes[n]
                    before = api.conn.sock
                    result, ns = api.rpc(body)
                    elapsed[n] += ns
                    reconnects[n] += api.conn.sock is not before
                    check(label, result, expected[body])
            for n in nodes:
                samples[label][n].append(elapsed[n] / args.repeat / 1000)
    summaries = {}
    for label, rows in samples.items():
        ratios = [g / c for g, c in zip(rows["geth"], rows["cpp"])]
        summaries[label] = dict(variants=len(plans[label]),
                                 median_us={n: statistics.median(row) for n, row in rows.items()},
                                 paired_geth_over_cpp=statistics.median(ratios),
                                 cpp_faster_rounds=sum(r > 1 for r in ratios))
    digest = hashlib.sha256()
    for body in sorted(expected):
        digest.update(body + b"\n" + encode(expected[body]) + b"\n")
    hit_count = {k: [len(expected[body]) for body in bodies] for k, bodies in plans.items()
                 if k.startswith("eth_getLogs")}
    return dict(rounds=args.rounds, repeat=args.repeat, client_order=names,
                calls_per_client=len(plans) * args.rounds * args.repeat,
                reconnects=reconnects, log_counts=hit_count,
                expected_sha256=digest.hexdigest(), excluded=excluded, callenv_boundary=boundary,
                workloads=summaries, round_mean_us=samples)


def run(args, root, measurement=measure):
    pin = reference_pins()["ethereum/go-ethereum"]
    version = subprocess.check_output([args.geth.resolve(), "version"], text=True)
    fields = dict(line.split(": ", 1) for line in version.splitlines() if ": " in line)
    check("Geth revision", fields.get("Git Commit"), pin)

    def fixture(file):
        return read_blob(args.source, pin, f"{SOURCE}/{file}", text=False)

    head, payloads, fcu, state, txs = [json.loads(fixture(file + ".json"))
                                      for file in ("headblock", "newpayload", "headfcu", "headstate", "txinfo")]
    check("fixture height", len(payloads), 601)
    check("state root", head["stateRoot"], "0x" + state["root"])
    genesis = root / "genesis.json"
    genesis.write_bytes(fixture("genesis.json"))
    nodes, clients = {}, {}
    with ExitStack() as stack:
        for name in (("geth", "cpp") if args.geth_first else ("cpp", "geth")):
            usage = {} if getattr(args, "process_usage", False) else None
            handle = launch(getattr(args, name).resolve(), name, root, genesis, pin, args.geth_cache,
                            usage=usage)
            engine, api, info = stack.enter_context(handle)
            load_chain(engine, api, payloads, fcu, head)
            clients[name] = info
            if usage is not None:
                # ExitStack reaps the child and fills this mapping on exit.
                info["process_usage"] = usage
            nodes[name] = api
        # Allow post-import background work to progress before warming.
        time.sleep(2)
        plans = queries(state, txs)
        if width := getattr(args, "topic_width", 0):
            # Hold the block range and width constant. A null in a topic
            # group must match any first topic, even in the last position.
            event = txs["tx-emit-eip1559"][0]
            block = event["block"]
            misses = [f"0x{i:064x}" for i in range(1, width)]
            groups = {"wildcardFirst": [None, *misses], "wildcardLast": [*misses, None],
                      "concreteLast": [*misses, event["logtopic0"]]}
            for label, group in groups.items():
                params = dict(fromBlock=block, toBlock=block, topics=[group])
                plans["eth_getLogs." + label] = [request("eth_getLogs", params)]
        report = measurement(args, nodes, plans)
        if width:
            counts = report["log_counts"]
            if any(counts["eth_getLogs." + label][0] == 0 for label in groups):
                raise ValueError("expected nonempty log fixtures")
            report["topic_width"] = width
        for api in nodes.values():
            api.conn.close()
            check("final height", api.call("eth_blockNumber"), head["number"])
        return dict(clients=clients, head=head["hash"], state_root=head["stateRoot"], geth=pin,
                    geth_cache_mb=args.geth_cache, blocks=len(payloads) - 1,
                    transactions=sum(len(m["params"][0]["transactions"]) for m in payloads[1:]),
                    system=platform.system(), machine=platform.machine(), python=platform.python_version(),
                    **report)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("cpp", type=Path)
    p.add_argument("geth", type=Path)
    p.add_argument("--source", type=Path, default=Path(".cache/refs/go-ethereum"))
    p.add_argument("--rounds", type=int, default=12)
    p.add_argument("--repeat", type=int, default=96)
    p.add_argument("--geth-first", action="store_true")
    p.add_argument("--topic-width", type=int, default=0,
                   help="include single-block topic filters with 2 to 1000 alternatives")
    p.add_argument("--process-usage", action="store_true",
                   help="measure each server's lifetime CPU time and peak RSS with wait4")
    p.add_argument("--geth-cache", type=int, help="set Geth cache in MB instead of its default")
    args = p.parse_args()
    if args.topic_width and not 2 <= args.topic_width <= 1000:
        p.error("use 0 or 2 to 1000 topic alternatives")
    if args.process_usage and (platform.system() not in ("Darwin", "Linux") or not hasattr(os, "wait4")):
        p.error("--process-usage requires Linux or macOS wait4")
    if args.geth_cache is not None and args.geth_cache < 1:
        p.error("Geth cache must be positive")
    if args.rounds < 1 or not 1 <= args.repeat <= 96:
        p.error("require positive rounds and 1 to 96 requests per group")
    with tempfile.TemporaryDirectory() as tmp:
        result = run(args, Path(tmp))
        if args.process_usage:
            for info in result["clients"].values():
                usage = info["process_usage"]
                if usage["cpu_s"] <= 0 or usage["peak_rss_bytes"] <= 0:
                    raise RuntimeError("missing process measurements")
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
