#!/usr/bin/env python3
"""Compare two eth-c++ builds and pinned Geth on state, transaction or block reads."""
import argparse
from contextlib import ExitStack
import hashlib
import itertools
import json
from pathlib import Path
from statistics import median, quantiles
import subprocess
import tempfile
import time

from geth_chain import SOURCE, check
from geth_rpc_bench import encode, launch, load_chain, queries, request
from upstream_vectors import read_blob, reference_pins

ROUNDS, REPEAT = 12, 96
DISTINCT = 32
SWEEP = "eth_getStorageAt.sweep"
NAMES = ("base", "fix", "geth")


def workloads(state, txs):
    methods = {"eth_getBalance", "eth_getCode", "eth_getStorageAt", "eth_getProof",
               "eth_getTransactionCount", "eth_getTransactionByHash", "eth_getBlockByNumber"}
    plans = {name: bodies for name, bodies in queries(state, txs).items() if name in methods}
    address, account = max(state["accounts"].items(), key=lambda kv: len(kv[1].get("storage", {})))
    address = address.lower()
    slots = list(account["storage"])
    plans["eth_getProof.one"] = [request("eth_getProof", address, [k], "latest")
                                 for k in slots[:32]]
    plans["eth_getProof.16"] = [request("eth_getProof", address, slots[i:i + 16], "latest")
                                for i in range(0, 64, 16)]
    sweep = [(request("eth_getStorageAt", address, k, "latest"), int(account["storage"][k], 16))
             for k in slots[:ROUNDS * REPEAT]]
    check("distinct sweep requests", len({body for body, _ in sweep}), ROUNDS * REPEAT)
    return plans, sweep


def result_digest(expected):
    digest = hashlib.sha256()
    for body in sorted(expected):
        digest.update(body + b"\n" + encode(expected[body]) + b"\n")
    return digest.hexdigest()


def measure(apis, plans, sweep):
    orders = list(itertools.permutations(apis))
    labels = [SWEEP, *plans]
    samples = {key: {n: [] for n in apis} for key in labels}
    expected = {}

    def group(label, rnd):
        bodies = plans.get(label)
        start = rnd * REPEAT
        # Establish connections outside the timer. The initial sweep primes
        # only the transport and uses a different storage key for each call.
        for api in apis.values():
            api.conn.close()
            if label == SWEEP:
                api.call("eth_blockNumber")
            else:
                body = bodies[start % len(bodies)]
                check(label, api.rpc(body)[0], expected[body])
        elapsed = dict.fromkeys(apis, 0)
        for j in range(REPEAT):
            index = start + j
            body = sweep[index][0] if label == SWEEP else bodies[index % len(bodies)]
            for name in orders[(rnd + j) % len(orders)]:
                api = apis[name]
                sock = api.conn.sock
                result, ns = api.rpc(body)
                elapsed[name] += ns
                if api.conn.sock is not sock:
                    raise ValueError("unexpected reconnect")
                if label == SWEEP:
                    check("sweep slot", int(result, 16), sweep[index][1])
                    expected.setdefault(body, result)
                check(label, result, expected[body])
        for name in apis:
            samples[label][name].append(elapsed[name] / REPEAT / 1000)

    for rnd in range(ROUNDS):
        group(SWEEP, rnd)
    # Warm every variant, then rotate the workload order between rounds.
    for label, bodies in plans.items():
        for body in bodies:
            for api in apis.values():
                result, _ = api.rpc(body)
                if result is None:
                    raise ValueError(f"unexpected null for {label}")
                check(label, result, expected.setdefault(body, result))
    for rnd in range(ROUNDS):
        for i in range(len(plans)):
            group(labels[1 + (rnd + i) % len(plans)], rnd)
    return dict(rounds=ROUNDS, repeat=REPEAT, per_client=len(labels) * ROUNDS * REPEAT,
                request_count=len(expected), digest=result_digest(expected), round_mean_us=samples)


def transaction_workloads(state, txs, *, blocks=False):
    rows = sorted((tx for group in txs.values() if isinstance(group, list) for tx in group),
                  key=lambda tx: int(tx["block"], 16))
    field = "block" if blocks else "txhash"
    check(f"fixture {field} count", len({tx[field] for tx in rows}), 407)
    keys = [tx[field] for tx in rows[:ROUNDS * DISTINCT]]
    check(f"distinct {field} requests", len(set(keys)), ROUNDS * DISTINCT)
    if blocks:
        sweep = {
            "eth_getBlockByNumber.full": [request("eth_getBlockByNumber", k, True) for k in keys],
            "eth_getBlockReceipts": [request("eth_getBlockReceipts", k) for k in keys],
        }
    else:
        sweep = {method: [request(method, k) for k in keys]
                 for method in ("eth_getTransactionByHash", "eth_getTransactionReceipt")}
    # Use the same 32 evenly spaced requests as the general RPC benchmark.
    plans = queries(state, txs)
    return {method: plans[method] for method in sweep}, sweep


def measure_transactions(apis, plans, sweep):
    orders = list(itertools.permutations(apis))
    expected, samples = {}, {}

    def lookup(body, offset, elapsed=None):
        for name in orders[offset % len(orders)]:
            api = apis[name]
            sock = api.conn.sock
            result, ns = api.rpc(body)
            if elapsed is not None:
                if api.conn.sock is not sock:
                    raise ValueError("unexpected reconnect")
                elapsed[name] += ns
            if result is None:
                raise ValueError(f"unexpected null for {body!r}")
            check(body, result, expected.setdefault(body, result))

    for mode, group, count in (("distinct", sweep, DISTINCT), ("warm", plans, REPEAT)):
        # Do the entire first pass before priming all the repeated reads.
        if mode == "warm":
            for bodies in group.values():
                for i, body in enumerate(bodies):
                    lookup(body, i)
        methods = list(group)
        for rnd in range(ROUNDS):
            for i in range(len(methods)):
                method = methods[(rnd + i) % len(methods)]
                bodies = group[method]
                for api in apis.values():
                    api.conn.close()
                    api.call("eth_blockNumber")
                elapsed = dict.fromkeys(apis, 0)
                for j in range(count):
                    lookup(bodies[(rnd * count + j) % len(bodies)], rnd + j, elapsed)
                label = f"{method}.{mode}"
                series = samples.setdefault(label, {name: [] for name in apis})
                for name in apis:
                    series[name].append(elapsed[name] / count / 1000)
    return dict(rounds=ROUNDS, repeat=dict(warm=REPEAT, distinct=DISTINCT),
                per_client=len(plans) * ROUNDS * (DISTINCT + REPEAT), request_count=len(expected),
                digest=result_digest(expected), round_mean_us=samples)


def run(root, programs, order, source, pin, transactions=False, blocks=False):
    def load(file):
        return read_blob(source, pin, f"{SOURCE}/{file}", text=False)

    head, payloads, fcu, state, txs = [json.loads(load(file + ".json"))
                                      for file in ("headblock", "newpayload", "headfcu",
                                                   "headstate", "txinfo")]
    check("fixture height", len(payloads), 601)
    check("state root", head["stateRoot"], "0x" + state["root"])
    if transactions or blocks:
        plans, sweep = transaction_workloads(state, txs, blocks=blocks)
        benchmark = measure_transactions
    else:
        plans, sweep = workloads(state, txs)
        benchmark = measure
    genesis = root / "genesis.json"
    genesis.write_bytes(load("genesis.json"))
    clients, apis = {}, {}
    with ExitStack() as stack:
        for name in order:
            engine, api, info = stack.enter_context(launch(programs[name], name, root, genesis, pin, None))
            load_chain(engine, api, payloads, fcu, head)
            clients[name] = info
            apis[name] = api
        time.sleep(1.5)
        for api in apis.values():
            api.conn.close()
        return dict(clients=clients, order=list(order), head=head["hash"], stateRoot=head["stateRoot"],
                    **benchmark(apis, plans, sweep))


def summarize(runs, pin):
    orders = [list(p) for p in itertools.permutations(NAMES)]
    check("startup orders", [r["order"] for r in runs], orders)
    common = ("clients", "head", "stateRoot", "rounds", "repeat", "per_client",
              "request_count", "digest")
    report = {k: runs[0][k] for k in common}
    for row in runs:
        for key in common:
            check(key, row[key], report[key])
    report.update(geth_revision=pin, orders=orders, calls_per_client=report.pop("per_client") * len(runs))
    medians, times = {}, {}
    for label in runs[0]["round_mean_us"]:
        values = {n: [v for row in runs for v in row["round_mean_us"][label][n]] for n in NAMES}
        for series in values.values():
            check("sample length", len(series), ROUNDS * len(runs))
        pairs = list(zip(values["base"], values["fix"]))
        gains = [a / b for a, b in pairs]
        reference = [a / b for a, b in zip(values["geth"], values["fix"])]
        medians[label] = dict(
            median_round_mean_us={n: round(median(v), 2) for n, v in values.items()},
            median_paired_base_over_fix=round(median(gains), 4),
            median_paired_elapsed_reduction_pct=round(median((a - b) / a * 100 for a, b in pairs), 2),
            median_paired_geth_over_fix=round(median(reference), 4),
            fix_faster_than_base_rounds=sum(x > 1 for x in gains),
            fix_faster_than_geth_rounds=sum(x > 1 for x in reference),
            base_over_fix_medians_by_start=[round(median(gains[i:i + ROUNDS]), 4)
                                            for i in range(0, len(gains), ROUNDS)],
            base_over_fix_iqr=[round(x, 4) for x in quantiles(gains, n=4, method="inclusive")[::2]],
        )
        # Each consecutive span of ROUNDS entries represents one startup order.
        times[label] = {n: [round(x, 3) for x in v] for n, v in values.items()}
    report.update(summary=medians, round_mean_us=times)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base", type=Path, help="baseline C++ executable")
    parser.add_argument("fix", type=Path, help="candidate C++ executable")
    parser.add_argument("geth", type=Path, help="Geth built from the pinned checkout")
    parser.add_argument("--source", type=Path, default=Path(".cache/refs/go-ethereum"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--transactions", action="store_true",
                      help="compare first and repeated transaction and receipt lookups by hash")
    mode.add_argument("--blocks", action="store_true",
                      help="compare full blocks and block receipts by number at the same heights")
    args = parser.parse_args()
    programs = {n: getattr(args, n).resolve() for n in NAMES}
    pin = reference_pins()["ethereum/go-ethereum"]
    version = subprocess.check_output([programs["geth"], "version"], text=True)
    fields = dict(line.split(": ", 1) for line in version.splitlines() if ": " in line)
    check("Geth revision", fields.get("Git Commit"), pin)
    rows = []
    for order in itertools.permutations(NAMES):
        with tempfile.TemporaryDirectory() as tmp:
            rows.append(run(Path(tmp), programs, order, args.source, pin, args.transactions, args.blocks))
    print(json.dumps(summarize(rows, pin), indent=2))


if __name__ == "__main__":
    main()
