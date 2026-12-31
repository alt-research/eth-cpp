#!/usr/bin/env python3
"""Reproduce bounded peer body cache experiments outside the normal client build."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time

import peer_bodies_bench as bodies
import peer_serve_bench as bench
from peer_serve_bench import ROOT, digest, require

BASE = 'fa2f34ac922a5243f7472542ab456462d8d80574'
SIGNATURE = 'bytes Database::peer_body(const Hash &id) {'
# The discarded FIFO policy is retained only in the standalone comparison.
FIFO = """
    // The block row must still exist and match every byte checked on the
    // original read. A hash alone would miss a replaced or damaged body.
    bytes response;
    auto convert = [&](View raw) {
        // Keep several recent bodies per bucket so unrelated hashes do
        // not continually evict one another during overlapping range reads.
        constexpr size_t ways = 8;
        constexpr auto buckets = std::tuple_size_v<PeerBodies> / ways;
        const auto first = (std::hash<Hash>{}(id) % buckets) * ways;
        auto index = first;
        if (peer_bodies) {
            for (; index != first + ways; ++index) {
                const auto &hit = (*peer_bodies)[index];
                if (!hit)
                    break;
                if (hit->id != id)
                    continue;
                if (hit->block != raw)
                    break;
                response = hit->response;
                return;
            }
        }
        response = stored_block(id, raw, chain).encode_body();
        // Limit retained payloads to 8 MiB per serving database. Large
        // blocks still use the borrowed SQLite row without an input copy.
        if (raw.size() + response.size() <= 8192) {
            if (!peer_bodies)
                peer_bodies = std::make_unique<PeerBodies>();
            auto entry = std::make_unique<PeerBody>(id, bytes{raw}, response);
            if (index == first + ways) {
                auto begin = peer_bodies->begin() + first;
                std::move(begin + 1, begin + ways, begin);
                --index;
            }
            (*peer_bodies)[index] = std::move(entry);
        }
    };
    if (!read_value(key('b', id), convert))
        throw Missing("object unavailable in database");
    return response;"""


def source(base_path, linear_path, variant):
    """Print a scratch translation unit. Never modify a checkout."""
    before = base_path.read_text()
    require(digest(before.encode()) == '782b1d526c8e67c21485ec3251e0dc585da5c4ee00d07db3bf77ff84cff05c87',
            f'expected database.cpp from {BASE}')

    def body(text):
        start = text.index(SIGNATURE) + len(SIGNATURE)
        return text[start:text.index('\n}', start)]

    original = body(before)
    linear = body(linear_path.read_text())
    patched = before.replace(original, linear)
    require(digest(patched.encode()) == '4ecb91386cd053b079e6d84f006f5107c2d37c5ca179248b2f67f32617efaa28',
            'expected the measured eight-slot lookup')
    if variant == 'linear':
        return patched
    if variant == 'fifo':
        return before.replace(original, FIFO)
    # Compile all three measured functions into one isolated executable.
    # Mode -1 clears only the body cache outside the measured interval.
    combined = ('\n    if(cache_mode==-1){peer_bodies.reset();return {};}'
                '\n    if(cache_mode==2){' + linear + '\n    }'
                '\n    if(cache_mode==0){' + original + '\n    }\n' + FIFO)
    return before.replace(original, combined).replace(SIGNATURE, 'int cache_mode=0;\n' + SIGNATURE)


def wire(args):
    """Pair two servers, alternating provider and workload order."""
    ref, plan, head, genesis, fixture = bodies.inputs(args.geth)
    headers = [bench.take(block)[0] for _, block in bench.items(fixture)]
    plan['headers'] = []
    for i, start in enumerate(range(0, 600, 120)):
        expected = bench.group(*headers[start:start + 120])
        require(digest(expected) == ref['hashes'][f'headers/{i}'], 'header mismatch with Geth')
        origin = bench.group(*(bench.integer(n) for n in (start + 1, 120, 0, 0)))
        plan['headers'].append((3, origin, 120, expected))
    repetitions = 10
    if args.snap_access_lists:
        raw = bench.g.read_blob(args.geth, ref['geth'], bench.g.SOURCE + '/newpayload.json', text=False)
        blocks = [p['params'][0] for p in json.loads(raw)[1:]]
        lists = [(bench.data(b['blockHash']), bench.data(b['blockAccessList']))
                 for b in blocks if b.get('blockAccessList', '0x') != '0x']
        require(len(lists) == 565, 'missing block access lists')
        plan = {'access_lists': []}
        for start in range(0, len(lists), 32):
            batch = lists[start:start + 32]
            hashes = bench.group(*(bench.encode(h) for h, _ in batch))
            expected = bench.group(*(bal for _, bal in batch))
            plan['access_lists'].append((0x28, hashes + bench.BUDGET, len(batch), expected))
        repetitions = 6  # 18 requests per pass, under the 128-request rate limit.
    labels = ('before', 'after')
    clients = {k: getattr(args, k).resolve() for k in labels}
    helper = args.helper.resolve()
    after_helper = args.after_helper.resolve() if args.after_helper else helper
    sessions = []
    for first in (labels, labels[::-1]):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            spec, chain = root / 'genesis.json', root / 'chain.rlp'
            spec.write_bytes(genesis)
            chain.write_bytes(fixture)
            sockets = {}
            for name in first:
                # Vary the serving relay independently of the requester.
                relay = helper if name == 'before' else after_helper
                flags = ['--testing', '--fixture-chain', chain, '--transport', relay,
                         '--p2p-port', '0', '--jobs', '2']
                folder = root / name
                folder.mkdir()
                rpc = stack.enter_context(bench.g.start(folder, clients[name], spec, flags, keep_alive=True))
                tip = rpc('eth_getBlockByNumber', 'latest', False)
                require(tip['hash'] == ref['head'] and tip['stateRoot'] == ref['state_root'], 'wrong head')
                url = rpc('admin_nodeInfo')['enode']
                sock, status = stack.enter_context(bench.connection(helper, url, 600, head))
                require(status.hex() == ref['status'], 'status mismatch')
                sockets[name] = sock
            cache = {}
            if args.snap or args.snap_bytecodes:
                state = json.loads(bench.g.read_blob(args.geth, ref['geth'],
                                                       bench.g.SOURCE + '/headstate.json', text=False))
                queries = bench.state_workload(rpc, state, ref['state_root'])
                services = ('bytecodes',) if args.snap_bytecodes else ('storage', 'accounts')
                plan = {key: queries[key] for key in services}
            expected = {k: ref['per_trial'][k]['reply_bytes'] * repetitions // ref['repetitions']
                        for k in plan}
            bench.run_trial(sockets, plan, cache, -1, 1, first)
            for (name, i), body in cache.items():
                require(digest(body) == ref['hashes'][f'{name}/{i}'], f'{name} mismatch with Geth')
            rows = []
            for i in range(args.pairs):
                time.sleep(1.15)
                order = first[::-1] if i % 2 else first
                row = bench.run_trial(sockets, plan, cache, i, repetitions, order, args.interleave)
                require(row['bytes'] == expected, 'wrong reply bytes')
                rows.append(row)
            sessions.append(rows)
    pairs = [row['ns'] for session in sessions for row in session]
    summary = {}
    for name in plan:
        ratios = [t['before'][name] / t['after'][name] for t in pairs]
        summary[name] = dict(quartiles=statistics.quantiles(ratios, method='inclusive'),
                             wins=sum(v > 1 for v in ratios))
    binaries = {k: digest(p.read_bytes()) for k, p in dict(clients, helper=helper).items()}
    if args.after_helper:
        binaries['after_helper'] = digest(after_helper.read_bytes())
    result = dict(fixture_sha256=digest(fixture), sha256=binaries, sessions=sessions, summary=summary)
    if args.snap_access_lists:
        result.update(geth=ref['geth'], repetitions=repetitions, requests_per_pass=18, lists_per_pass=565)
    if args.interleave:
        result['interleaved'] = True
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    cli = parser.add_subparsers(dest='action', required=True)
    prepare = cli.add_parser('source')
    prepare.add_argument('variant', choices=['fifo', 'linear', 'combined'])
    prepare.add_argument('base', type=Path)
    prepare.add_argument('--linear', type=Path, default=ROOT / 'src/database.cpp')
    compare = cli.add_parser('wire')
    for name in ('before', 'after', 'helper'):
        compare.add_argument(name, type=Path)
    compare.add_argument('--geth', type=Path, default=ROOT / '.cache/refs/go-ethereum')
    compare.add_argument('--after-helper', type=Path,
                         help='alternate serving relay for the after client only')
    compare.add_argument('--pairs', type=int, default=14, help='even trial count per session')
    compare.add_argument('--interleave', action='store_true',
                         help='pair each request and reverse the first provider on every pass')
    service = compare.add_mutually_exclusive_group()
    service.add_argument('--snap-access-lists', action='store_true',
                         help='compare Snap/2 block access lists against the pinned Geth output')
    service.add_argument('--snap', action='store_true',
                         help='compare Snap storage and account ranges in place of block bodies and headers')
    service.add_argument('--snap-bytecodes', action='store_true',
                         help='compare Snap bytecodes against the pinned Geth output')
    args = parser.parse_args()
    if args.action == 'source':
        sys.stdout.write(source(args.base, args.linear, args.variant))
    else:
        require(2 <= args.pairs <= 100 and args.pairs % 2 == 0, 'expected an even pair count')
        print(json.dumps(wire(args), indent=2))
