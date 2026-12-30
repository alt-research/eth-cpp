#!/usr/bin/env python3
"""Audit the published ETH frame comparisons or check a new set of raw trials."""
import argparse
import json
from pathlib import Path

from peer_rows_bench import DOCS, audit_geth, report, require


RUNS = {'combined': 14, 'repeat': 10, 'cpp': 14, 'go': 14}
QUERIES = ('headers', 'bodies')
CLIENTS = ('before', 'after')
COLUMNS = ['first'] + [c + '_' + q + '_ns' for q in QUERIES for c in CLIENTS]


def compact(folder):
    """Keep the request order and raw nanoseconds while storing constant fields once."""
    result = {'columns': COLUMNS}
    for case in RUNS:
        record = json.loads((folder / (case + '.json')).read_text())
        size = record['sessions'][0][0]['bytes']
        require(record['interleaved'], 'expected interleaved trials')
        sessions = []
        for rows in record['sessions']:
            session = []
            for row in rows:
                require(row['bytes'] == size and sorted(row['order']) == sorted(CLIENTS),
                        'different reply sizes or providers')
                session.append([row['order'][0]] + [row['ns'][c][q] for q in QUERIES for c in CLIENTS])
            sessions.append(session)
        result[case] = dict(fixture_sha256=record['fixture_sha256'], sha256=record['sha256'],
                            bytes=size, sessions=sessions, summary=record['summary'])
    return result


def audit(data, geth, *, published=True):
    require(data['columns'] == COLUMNS, 'wrong clock columns')
    binaries = geth['executables']
    before = data['combined']['sha256']['before']
    require(before != binaries['candidate'] and binaries['eth-rlpx'] != binaries['relay'],
            'expected distinct client and relay builds')
    size = {q: 5 * geth['per_trial'][q]['reply_bytes'] for q in QUERIES}
    pooled = {q: [] for q in QUERIES}
    print('workload                      old ns   new ns  Q1     median Q3     wins')
    for case, count in RUNS.items():
        run = data[case]
        require(run['fixture_sha256'] == geth['fixture_sha256'] and run['bytes'] == size,
                'different fixture or reply sizes')
        ids = run['sha256']
        client = before if case == 'go' else binaries['candidate']
        relay = binaries['eth-rlpx' if case == 'cpp' else 'relay']
        require(ids['before'] == before and ids['after'] == client and ids['helper'] == binaries['eth-rlpx']
                and ids.get('after_helper', ids['helper']) == relay, 'wrong client or relay')
        require([len(s) for s in run['sessions']] == [count, count], 'wrong trial count')
        for i, rows in enumerate(run['sessions']):
            for j, row in enumerate(rows):
                require(len(row) == len(COLUMNS) and row[0] == CLIENTS[(i + j) % 2],
                        'wrong direct trial order')
        for i, name in enumerate(QUERIES):
            pairs = [(r[1 + i * 2], r[2 + i * 2]) for rows in run['sessions'] for r in rows]
            q, wins = report(case + ' ' + name, pairs, 6000)
            require(run['summary'][name] == dict(quartiles=q, wins=wins), 'direct summary mismatch')
            if case in ('combined', 'repeat'):
                pooled[name].extend(pairs)
    for name, pairs in pooled.items():
        report('pooled ' + name, pairs, 6000)
    audit_geth(geth, pinned_helpers=published)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runs', type=Path, help='raw comparison directory instead of published records')
    args = parser.parse_args()
    if args.runs:
        data = compact(args.runs)
        geth = json.loads((args.runs / 'geth.json').read_text())
    else:
        data = json.loads((DOCS / 'peer-frames.json').read_text())
        geth = json.loads((DOCS / 'peer-frames-geth.json').read_text())
    audit(data, geth, published=args.runs is None)
