#!/usr/bin/env python3
"""Compare warm, single-peer ETH/72 and Snap/2 service over identical RLPx exchanges."""
import argparse
from collections import defaultdict
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

import geth_snap as g
from peer_packets import data, encode, group, integer, packet, send, take

CLIENTS = ("cpp", "geth")
BUDGET = integer(2 << 20)
ROOT = Path(__file__).resolve().parents[1]


def require(cond, message):
    if not cond:
        raise ValueError(message)


def items(fields):
    while fields:
        raw, value, fields = take(fields)
        yield raw, value


def one(raw):
    _, value, rest = take(raw)
    require(not rest and raw[0] >= 192, "bad RLP list")
    return value


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


@contextmanager
def connection(helper, url, height, head):
    require(urlsplit(url).hostname == '127.0.0.1', 'non-loopback enode')
    parent, child = socket.socketpair()
    with parent, child, subprocess.Popen([helper, url, "--mux"], stdin=child, stdout=child) as proc:
        child.close()
        parent.settimeout(12)
        try:
            require(packet(parent) == (254, bytes([72, 2])), "expected ETH/72 and Snap/2")
            op, status = packet(parent)
            fields = [x[0] for x in items(one(status))]
            require(op == 0 and len(fields) == 7 and fields[0] == integer(72)
                    and fields[-2:] == [integer(height), encode(head)], "wrong remote head")
            send(parent, 0, status)
            yield parent, status
        finally:
            proc.terminate()


def hashes(rpc, keys):
    return {key: data(rpc("web3_sha3", key)) for key in sorted(set(keys))}


def workload(rpc, fixture, blocks, state, payloads):
    require(len(blocks) == 600, 'short replay')
    require(b''.join(data(b['Block']) for b in blocks) == fixture, 'noncanonical replay')
    plan = defaultdict(list)

    def add(name, kind, fields, n, expected=None):
        plan[name].append((kind, fields, n, expected))

    for i in range(0, len(blocks), 120):
        batch = blocks[i:i + 120]
        block_hashes = group(*(encode(data(pl['blockHash'])) for pl in payloads[i + 1:i + 121]))
        headers, bodies = [], []
        for n, b in enumerate(batch, i + 1):
            header, _, body = take(one(data(b['Block'])))
            require(header == data(b['Header']), 'wrong header')
            require(b['BAL'] == payloads[n].get('blockAccessList', '0x'), 'wrong BAL')
            headers.append(header)
            bodies.append(group(body))
        add('headers', 3, group(integer(i + 1), integer(len(batch)), integer(0), integer(0)),
            len(batch), group(*headers))
        add('bodies', 5, block_hashes, len(batch), group(*bodies))

    lists = [(data(payloads[i]['blockHash']), data(b['BAL'])) for i, b in enumerate(blocks, 1)
             if b['BAL'] != '0x']
    require(len(lists) == 565, 'missing lists')
    for pos in range(0, len(lists), 32):
        batch = lists[pos:pos + 32]
        add('access_lists', 0x28, group(*(encode(h) for h, _ in batch)) + BUDGET, len(batch),
            group(*(bal for _, bal in batch)))

    plan.update(state_workload(rpc, state, payloads[-1]['stateRoot']))
    return plan


def state_workload(rpc, state, state_root):
    """Pin bytecodes, slot values and account pages to the fixture's head."""
    plan = defaultdict(list)

    def add(name, kind, fields, n, expected):
        plan[name].append((kind, fields, n, expected))

    ordered = sorted(state['accounts'].values(), key=lambda v: v['key'])
    root = encode(data(state_root))
    require(len(ordered) == 48 and root == encode(bytes.fromhex(state['root'])), "bad state fixture")
    codes = sorted((data(v['codeHash']), data(v['code'])) for v in ordered if v.get('code'))
    add('bytecodes', 0x24, group(*(encode(h) for h, _ in codes)) + BUDGET, len(codes),
        group(*(encode(c) for _, c in codes)))

    zero, limit = encode(bytes(32)), encode(b'\xff' * 32)
    accounts = [v for v in ordered if v.get('storage')]
    paths = hashes(rpc, [k for v in accounts for k in v['storage']])
    ranges = []
    nslots = 0
    for v in accounts:
        values = sorted((paths[k], int(value, 16)) for k, value in v['storage'].items())
        nslots += len(values)
        # Snap slots carry the RLP integer inside a string. A single
        # byte below 0x80 is already its own canonical RLP encoding.
        ranges.append(group(*(group(encode(key), integer(value) if 0 < value < 128 else encode(integer(value)))
                              for key, value in values)))
    require(nslots == 1814, "bad storage fixture")
    owners = group(*(encode(data(v['key'])) for v in accounts))
    add('storage', 0x22, root + owners + zero + limit + BUDGET, nslots, group(*ranges) + group())

    origin = zero
    for i in range(0, len(ordered), 16):
        page = ordered[i:i + 16]
        end = data(page[-1]['key'])
        want = []
        for row in page:
            storage = data(row['root']) if row.get('storage') else b''
            code = data(row['codeHash']) if row.get('code') else b''
            value = group(integer(row['nonce']), integer(int(row['balance'])), encode(storage), encode(code))
            want.append(group(encode(data(row['key'])), value))
        add('accounts', 0x20, root + origin + encode(end) + BUDGET, len(page), group(*want))
        origin = encode((int.from_bytes(end, 'big') + 1).to_bytes(32, 'big'))
    return plan


def plan_receipts(sock, plan, blocks, payloads):
    """Use the actual ETH/70+ split boundary and verify all receipts before timing."""
    pos = offset = 0
    receipt_count = 0
    queries = []
    while pos < len(blocks):
        stop = min(len(blocks), pos + 120)
        hashes = group(*(encode(data(v["blockHash"])) for v in payloads[pos + 1:stop + 1]))
        fields = integer(offset) + hashes
        ident = integer(1000 + len(queries))
        send(sock, 15, group(ident, fields))
        kind, raw = packet(sock)
        rid, _, reply = take(one(raw))
        require(kind == 16 and rid == ident, 'wrong receipt response')
        more, _, rest = take(reply)
        require(more in (integer(0), integer(1)), 'wrong continuation flag')
        rows = [sum(1 for _ in items(entry)) for _, entry in items(one(rest))]
        require(0 < len(rows) <= stop - pos, 'bad receipt response length')
        for i, count in enumerate(rows):
            expected = blocks[pos]["Transactions"] - offset
            if i == len(rows) - 1 and more == integer(1):
                require(0 < count < expected, "bad split receipt count")
                offset += count
            else:
                require(count == expected, "wrong receipt count")
                pos += 1
                offset = 0
        receipt_count += sum(rows)
        queries.append((15, fields, sum(rows), reply))
    require(receipt_count == 612, "wrong receipt total")
    plan["receipts"] = queries


def validate(name, reply, want):
    if name == "accounts":
        values, _, proof = take(reply)
        require(values == want and len(one(proof)) > 0, 'account page or proof differs')
    else:
        require(reply == want, f"{name} response differs from canonical fixture ({len(reply)} vs {len(want)})")


def round_trip(sock, raw):
    sock.sendall(raw)
    return packet(sock)


def request_order(order, width, repetitions, interleave):
    """Keep each socket's requests in order and balance who sees each query first."""
    if not interleave:
        for client in order:
            for i in range(width * repetitions):
                yield client, i
        return
    require(repetitions > 0 and repetitions % 2 == 0, "interleaving requires an even pass count")
    for repeat in range(repetitions):
        for i in range(width):
            first = (i + repeat) % 2
            for client in (order[first], order[1 - first]):
                yield client, repeat * width + i


def run_trial(sockets, plan, payloads, pair, repetitions, order, interleave=False):
    total_bytes = defaultdict(int)
    labels = list(plan)
    labels = labels[pair % len(labels):] + labels[:pair % len(labels)]
    stream = []
    token = 0x10000000 + (pair + 1) * 10000
    for _ in range(repetitions):
        for name in labels:
            for i, (kind, fields, _, want) in enumerate(plan[name]):
                token += 1
                user_id = integer(token)
                req = group(user_id, fields)
                wire = bytes([kind]) + len(req).to_bytes(4, 'big') + req
                stream.append((name, i, kind, user_id, wire, want))
    samples = {c: defaultdict(int) for c in order}
    width = len(stream) // repetitions
    for client, index in request_order(order, width, repetitions, interleave):
        sock = sockets[client]
        name, i, kind, user_id, wire, want = stream[index]
        # Prebuild each query. Time one outstanding request through
        # receipt of the entire RLP reply, then validate outside that interval.
        start = time.perf_counter_ns()
        typ, raw = round_trip(sock, wire)
        samples[client][name] += time.perf_counter_ns() - start
        require(typ == kind + 1, f"{client} unexpected response {typ} for {name}")
        rid, _, body = take(one(raw))
        require(rid == user_id, 'request id mismatch')
        key = name, i
        if key not in payloads:
            validate(name, body, want)
            payloads[key] = body
        require(body == payloads[key] and raw == group(user_id, payloads[key]),
                f"{client} non-identical RLP for {name} batch {i}")
        if client == order[0]:
            total_bytes[name] += len(raw)
    return dict(order=order, ns=samples, bytes=dict(total_bytes))


def stats(plan, results, reps):
    summary = {}
    for name, requests in plan.items():
        count = reps * sum(x[2] for x in requests)
        times = {c: [r['ns'][c][name] / 1e9 for r in results] for c in CLIENTS}
        ratios = [g / c for c, g in zip(times['cpp'], times['geth'])]
        summary[name] = dict(units=count, exchanges=len(requests) * reps,
                             reply_bytes=results[0]['bytes'][name],
                             cpp_wins=sum(r > 1 for r in ratios),
                             paired_cpp_over_geth=statistics.median(ratios))
        for label, v in times.items():
            rates = [count / t for t in v]
            summary[name][label] = dict(median=statistics.median(rates),
                                         quartiles=statistics.quantiles(rates, n=4, method="inclusive"))
    return summary


def benchmark(args, root):
    repo, pin = args.geth.resolve(), g.reference_pins()['ethereum/go-ethereum']
    require(subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True, cwd=repo).strip() == pin,
            'wrong pinned Geth checkout')

    def load(name):
        return g.read_blob(repo, pin, g.SOURCE + '/' + name, text=False)

    fixture = load("chain.rlp")
    spec, chain, data_dir = root / 'genesis.json', root / 'chain.rlp', root / 'cpp'
    data_dir.mkdir()
    spec.write_bytes(load("genesis.json"))
    chain.write_bytes(fixture)
    state = json.loads(load("headstate.json"))
    payloads = [p['params'][0] for p in json.loads(load("newpayload.json"))]
    head = payloads[-1]['blockHash']
    env = dict(os.environ, GOMAXPROCS="2", GOPROXY="off")
    relay = args.server_helper.resolve() if args.server_helper else args.helper
    flags = ['--testing', '--fixture-chain', chain, '--transport', relay,
             '--p2p-port', '0', '--jobs', '2']
    with ExitStack() as stack:
        geth = stack.enter_context(subprocess.Popen([args.snappeer, 'serve', root], text=True, env=env,
                                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE))
        stack.callback(geth.stdin.close)
        print(json.dumps(dict(Height=600, Missing=[])), file=geth.stdin, flush=True)
        require(select.select([geth.stdout], [], [], 40)[0], 'Geth import timeout')
        replay = json.loads(geth.stdout.readline())
        source = stack.enter_context(g.start(data_dir, args.client, spec, flags, keep_alive=True))
        tip = source('eth_getBlockByNumber', 'latest', False)
        require(tip['hash'] == head and tip['stateRoot'] == payloads[-1]['stateRoot'], 'wrong C++ head')
        plan = workload(source, fixture, replay['blocks'], state, payloads)
        urls = dict(cpp=source("admin_nodeInfo")['enode'], geth=replay['enode'])
        peers = {name: stack.enter_context(connection(args.helper, url, 600, data(head)))
                 for name, url in urls.items()}
        require(peers['cpp'][1] == peers['geth'][1], "different advertised status")
        sockets = {c: v[0] for c, v in peers.items()}
        plan_receipts(sockets['geth'], plan, replay['blocks'], payloads)
        cache = {}
        first = CLIENTS[::-1] if args.geth_first else CLIENTS
        warm = run_trial(sockets, plan, cache, -1, 1, first)
        print("Matched all seven warm-up workloads", warm["bytes"], file=sys.stderr, flush=True)
        results = []
        for i in range(args.pairs):
            # Remain below the C++ peer's 128 ETH requests/s and 128 MiB/s limits.
            time.sleep(1.15)
            order = first[::-1] if i % 2 else first
            results.append(run_trial(sockets, plan, cache, i, args.repetitions, order, args.interleave))
            print(f"Completed pair {i+1} of {args.pairs}", file=sys.stderr, flush=True)
        binaries = {p.name: digest(p.read_bytes()) for p in (args.client, args.helper, args.snappeer)}
        if args.server_helper:
            # Different builds may have the same executable name.
            key = relay.name if relay.name not in binaries else 'server/' + relay.name
            binaries[key] = digest(relay.read_bytes())
        info = dict(geth=pin, head=head, state_root=tip['stateRoot'], fixture_sha256=digest(fixture),
                    status=peers['cpp'][1].hex(), warmup=warm, rounds=results, repetitions=args.repetitions,
                    executables=binaries,
                    hashes={f'{n}/{i}': digest(b) for (n, i), b in cache.items()})
        if args.interleave:
            info["interleaved"] = True
        if len(results) > 1:
            info['summary'] = stats(plan, results, args.repetitions)
    require(geth.returncode == 0, 'abnormal Geth exit')
    return info


def combine(paths):
    """Retain every paired observation, including the workload order and both clocks."""
    reports = [json.loads(path.read_text()) for path in paths]
    first = reports[0]
    keys = ('geth', 'head', 'state_root', 'fixture_sha256', 'status', 'executables', 'hashes', 'repetitions')
    result = {key: first[key] for key in keys}
    interleaved = first.get("interleaved", False)
    if interleaved:
        require(first["repetitions"] == 2, "interleaving requires two passes")
        result["interleaved"] = True
    names = list(first["summary"])
    trials = []
    work = {name: {key: item[key] for key in ('units', 'exchanges', 'reply_bytes')}
            for name, item in first["summary"].items()}
    for run, report in enumerate(reports):
        require(all(report[key] == result[key] for key in keys), "input, binary or response mismatch")
        require(report.get("interleaved", False) == interleaved, "different provider scheduling")
        require(list(report['summary']) == names, "different workload order")
        for name in names:
            require(all(report['summary'][name][key] == count for key, count in work[name].items()),
                    "different work per trial")
        for trial, row in enumerate(report['rounds']):
            order = tuple(row['order'])
            require(order in (CLIENTS, CLIENTS[::-1]), 'bad pair order')
            require(all(row['bytes'][name] == work[name]['reply_bytes'] for name in names),
                    'trial payload size mismatch')
            times = {c: [row['ns'][c][name] for name in names] for c in CLIENTS}
            require(all(t > 0 for column in times.values() for t in column), "bad timer")
            trials.append(dict(session=run, first=order[0], start=names[trial % len(names)], **times))
    require(len(trials) >= 2 and 2 * sum(t['first'] == 'cpp' for t in trials) == len(trials),
            'expected balanced pair order')
    result.update(per_trial=work, columns_ns=names, trials=trials)
    summary = {}
    for index, name in enumerate(names + ['mixed']):
        if name == 'mixed':
            units = sum(v['exchanges'] for v in work.values())
            size = sum(v['reply_bytes'] for v in work.values())
            times = {c: [sum(t[c]) / 1e9 for t in trials] for c in CLIENTS}
        else:
            units, size = work[name]['units'], work[name]['reply_bytes']
            times = {c: [t[c][index] / 1e9 for t in trials] for c in CLIENTS}
        ratios = [b / a for a, b in zip(times['cpp'], times['geth'])]
        # The second socket can benefit from scheduling and cache effects.
        # Preserve the direction of that effect even in a balanced sample.
        by_first = {}
        for first in CLIENTS:
            group = [r for r, trial in zip(ratios, trials) if trial['first'] == first]
            by_first[first] = dict(pairs=len(group), median_cpp_over_geth=statistics.median(group),
                                   cpp_wins=sum(r > 1 for r in group))
        summary[name] = dict(
            units_per_s={c: statistics.median(units / t for t in times[c]) for c in CLIENTS},
            MiB_per_s={c: statistics.median(size / (1 << 20) / t for t in times[c]) for c in CLIENTS},
            paired_quartiles=statistics.quantiles(ratios, n=4, method="inclusive"),
            cpp_wins=sum(value > 1 for value in ratios),
            by_first=by_first,
            second_starter_wins=sum(r < 1 if trial['first'] == 'cpp' else r > 1
                                     for r, trial in zip(ratios, trials)))
    result['summary'] = summary
    return result


if __name__ == '__main__':
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(required=True, dest="command")
    merge = commands.add_parser("combine", help="pool identical runs and retain all paired timings")
    merge.add_argument("inputs", type=Path, nargs="+")
    parser = commands.add_parser("run", help="measure two local providers on a fresh in-memory chain")
    parser.add_argument("client", type=Path)
    parser.add_argument("helper", type=Path)
    parser.add_argument("snappeer", type=Path)
    parser.add_argument("--geth", type=Path, default=ROOT / '.cache/refs/go-ethereum')
    parser.add_argument("--server-helper", type=Path,
                        help="alternate serving relay for C++ only, keeping the requester fixed")
    parser.add_argument("--pairs", type=int, default=14)
    parser.add_argument("--geth-first", action="store_true")
    parser.add_argument("--repetitions", type=int, choices=range(1, 4), default=3)
    parser.add_argument("--interleave", action="store_true",
                        help="pair each query, reversing the first provider on pass two")
    args = cli.parse_args()
    if args.command == "combine":
        print(json.dumps(combine(args.inputs), indent=2))
        sys.exit(0)
    require(not args.interleave or args.repetitions == 2, "use --interleave with --repetitions 2")
    for name in ("client", "helper", "snappeer"):
        setattr(args, name, getattr(args, name).resolve())
    require(2 <= args.pairs <= 100 and args.pairs % 2 == 0, 'expected an even pair count')
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(benchmark(args, Path(tmp)), indent=2))
