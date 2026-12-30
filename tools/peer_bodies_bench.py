#!/usr/bin/env python3
"""Compare block body serving by two eth-c++ binaries on the same loopback workload."""
import argparse
from contextlib import ExitStack
import json
from pathlib import Path
import statistics
import tempfile
import time

import peer_serve_bench as bench
from peer_serve_bench import ROOT, digest, require


def inputs(repo):
    pin = bench.g.reference_pins()['ethereum/go-ethereum']
    reference = json.loads((ROOT / 'docs/peer-serving.json').read_text())
    require(reference['geth'] == pin, 'Geth reference mismatch')

    def load(name):
        return bench.g.read_blob(repo, pin, bench.g.SOURCE + '/' + name, text=False)

    fixture = load('chain.rlp')
    require(digest(fixture) == reference['fixture_sha256'], 'wrong fixture')
    ids = [bench.data(p['params'][0]['blockHash']) for p in json.loads(load('newpayload.json'))[1:]]
    bodies = [bench.group(bench.take(block)[2]) for _, block in bench.items(fixture)]
    require(len(ids) == len(bodies) == 600, 'expected 600 blocks')
    plan = {'bodies': []}
    for i, start in enumerate(range(0, 600, 120)):
        hashes = bench.group(*(bench.encode(h) for h in ids[start:start + 120]))
        expected = bench.group(*bodies[start:start + 120])
        require(digest(expected) == reference['hashes'][f'bodies/{i}'], 'body mismatch with Geth')
        plan['bodies'].append((5, hashes, 120, expected))
    return reference, plan, ids[-1], load('genesis.json'), fixture


def run(args):
    reference, plan, head, genesis, fixture = inputs(args.geth)
    labels = ('before', 'after')
    clients = {key: getattr(args, key).resolve() for key in labels}
    helper = args.helper.resolve()
    report = {key: reference[key] for key in ('head', 'fixture_sha256', 'geth')}
    report['sha256'] = {k: digest(p.read_bytes()) for k, p in dict(clients, helper=helper).items()}
    report.update(repetitions=20, blocks_per_pass=600, requests_per_pass=5, sessions=[])
    expected_size = reference['per_trial']['bodies']['reply_bytes'] * 20 // reference['repetitions']
    for first in (labels, labels[::-1]):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            spec, chain = root / 'genesis.json', root / 'chain.rlp'
            spec.write_bytes(genesis)
            chain.write_bytes(fixture)
            flags = ['--testing', '--fixture-chain', chain, '--transport', helper,
                     '--p2p-port', '0', '--jobs', '2']
            sockets = {}
            for name in first:
                folder = root / name
                folder.mkdir()
                rpc = stack.enter_context(bench.g.start(folder, clients[name], spec, flags, keep_alive=True))
                tip = rpc('eth_getBlockByNumber', 'latest', False)
                require(tip['hash'] == reference['head'], 'wrong head')
                url = rpc('admin_nodeInfo')['enode']
                sock, status = stack.enter_context(bench.connection(helper, url, 600, head))
                require(status.hex() == reference['status'], 'status mismatch')
                sockets[name] = sock
            cache = {}
            warm = bench.run_trial(sockets, plan, cache, -1, 1, first)
            rounds = []
            for i in range(14):
                time.sleep(1.15)  # Keep each 100-packet burst within the peer rate limit.
                order = first[::-1] if i % 2 else first
                sample = bench.run_trial(sockets, plan, cache, i, 20, order)
                require(sample['bytes']['bodies'] == expected_size, 'reply byte count')
                rounds.append(sample)
            report['sessions'].append(dict(warm=warm, rounds=rounds))
    rows = [row['ns'] for session in report['sessions'] for row in session['rounds']]
    ratios = [row['before']['bodies'] / row['after']['bodies'] for row in rows]
    report['paired_quartiles'] = statistics.quantiles(ratios, method='inclusive')
    report['after_wins'] = sum(v > 1 for v in ratios)
    return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('before', 'after', 'helper'):
        parser.add_argument(name, type=Path)
    parser.add_argument('--geth', type=Path, default=ROOT / '.cache/refs/go-ethereum')
    print(json.dumps(run(parser.parse_args()), indent=2))
