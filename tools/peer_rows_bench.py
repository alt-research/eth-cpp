#!/usr/bin/env python3
"""Generate the isolated peer benchmark or check its published measurements."""
import argparse
import json
from pathlib import Path
import statistics
import sys

DOCS = Path(__file__).resolve().parents[1] / 'docs'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def generate(base, updated):
    """Keep production functions intact inside test-only selector branches."""
    def body(text, name):
        pos = text.index('bytes Database::' + name + '(')
        start = text.index('{', pos) + 1
        return text[start:text.index('\n}', start)]

    def inject(text, name, patch):
        old = body(text, name)
        require(text.count(old) == 1, 'ambiguous function')
        return text.replace(old, patch + '\n' + old)

    # Isolate the body serialization change from the indexed lookup change.
    start = updated.index('        // Validate the entire stored block before borrowing')
    end = updated.index('        // Limit retained payloads', start)
    previous = '        response = stored_block(id, raw, chain).encode_body();\n'
    require(base.count(previous) == 1, 'wrong baseline')
    suffix = base.replace(previous, updated[start:end])
    updated = inject(updated, 'peer_headers', '''
    if(bench_mode==-1) {
        for(auto &h : headers) h.reset();
        header_hints.fill(0);
        peer_bodies.reset();
        return {};
    }
    if(bench_mode==0){''' + body(base, 'peer_headers') + '''
    }''')
    updated = inject(updated, 'peer_body', '''
    if (bench_mode<2 && check_available && !body_available(id)) return {};
    if (bench_mode==0) {''' + body(base, 'peer_body') + '''
    }
    if (bench_mode==1) {''' + body(suffix, 'peer_body') + '''
    }''')
    return updated.replace('namespace eth {', 'namespace eth {\nint bench_mode=0;', 1)


def report(name, samples, units):
    require(all(old > 0 and new > 0 for old, new in samples), 'invalid timer')
    ratios = [old / new for old, new in samples]
    old, new = [statistics.median(col) / units for col in zip(*samples)]
    quartiles = statistics.quantiles(ratios, method='inclusive')
    wins = sum(ratio > 1 for ratio in ratios)
    print(f'{name:28s} {old:8.1f} {new:8.1f}', *(f'{q:.4f}' for q in quartiles),
          f'{wins}/{len(ratios)}')
    return quartiles, wins


def audit():
    data = json.loads((DOCS / 'peer-rows.json').read_text())
    geth = json.loads((DOCS / 'peer-rows-geth.json').read_text())
    wire, micro = data['direct'], data['in_process']
    require(wire['fixture_sha256'] == geth['fixture_sha256'] and micro['head'] == geth['head'],
            'different fixture')
    require(wire['sha256']['after'] == geth['executables']['candidate2'] and
            wire['sha256']['helper'] == geth['executables']['eth-rlpx'], 'different clients')
    print('workload                      old ns   new ns  Q1     median Q3     wins')
    require(micro['pairs'] == 30 and micro['passes'] == 8, 'unexpected trial count')
    for name, case in micro['results'].items():
        require(case['n'] == (120 if name.startswith('tiny_') else 600), 'wrong batch size')
        require(len(case['times']) == micro['pairs'], 'missing trials')
        for old, middle, new in case['times']:
            require(middle > 0 if 'bodies' in name else middle == 0, 'wrong intermediate mode')
        report(name, [(a, c) for a, _, c in case['times']], case['n'] * micro['passes'])

    require(wire['interleaved'] and [len(s) for s in wire['sessions']] == [14, 14],
            'wrong direct schedule')
    for name in ('headers', 'bodies'):
        pairs = []
        for session, rows in enumerate(wire['sessions']):
            for i, row in enumerate(rows):
                require(row['order'][0] == ('before', 'after')[(session + i) % 2], 'wrong order')
                require(row['bytes'][name] == 5 * geth['per_trial'][name]['reply_bytes'],
                        'different reply sizes')
                pairs.append((row['ns']['before'][name], row['ns']['after'][name]))
        q, wins = report('direct ' + name, pairs, 6000)
        require(wire['summary'][name] == dict(quartiles=q, wins=wins), 'direct summary mismatch')

    audit_geth(geth)


def audit_geth(geth, *, pinned_helpers=True):
    ref = json.loads((DOCS / 'peer-serving.json').read_text())
    for key in ('head', 'state_root', 'fixture_sha256', 'geth', 'status', 'hashes'):
        require(geth[key] == ref[key], 'unexpected ' + key)
    if pinned_helpers:
        for key in ('eth-rlpx', 'snappeer'):
            require(geth['executables'][key] == ref['executables'][key], 'different ' + key)
    names = list(ref['per_trial'])
    require(geth['columns_ns'] == names and geth['repetitions'] == 2, 'unexpected Geth workload')
    for name in names:
        for key, count in ref['per_trial'][name].items():
            require(geth['per_trial'][name][key] * ref['repetitions'] == count * 2,
                    'unexpected ' + name + ' ' + key)
    for i, row in enumerate(geth['trials']):
        session, trial = divmod(i, 14)
        require(row['session'] == session and row['first'] == ('cpp', 'geth')[(session + trial) % 2]
                and row['start'] == names[trial % len(names)], 'wrong Geth trial order')
        require(all(len(row[c]) == len(names) for c in ('geth', 'cpp')), 'wrong timer count')
    require(geth['interleaved'] and len(geth['trials']) == 28 and len(geth['hashes']) == 39 and
            sum(case['exchanges'] for case in geth['per_trial'].values()) == 78 and
            sum(t['first'] == 'cpp' for t in geth['trials']) == 14, 'wrong Geth schedule')
    for i, name in enumerate(geth['columns_ns'] + ['mixed']):
        def elapsed(row, client):
            return sum(row[client]) if name == 'mixed' else row[client][i]
        pairs = [(elapsed(row, 'geth'), elapsed(row, 'cpp')) for row in geth['trials']]
        n = 78 if name == 'mixed' else geth['per_trial'][name]['units']
        size = (sum(c['reply_bytes'] for c in geth['per_trial'].values()) if name == 'mixed'
                else geth['per_trial'][name]['reply_bytes'])
        q, wins = report('Geth / C++ ' + name, pairs, n)
        recorded = geth['summary'][name]
        require(wins == recorded['cpp_wins'] and len(recorded['paired_quartiles']) == 3 and
                all(abs(a - b) < 1e-12 for a, b in zip(q, recorded['paired_quartiles'])),
                'Geth summary mismatch')
        for client in ('cpp', 'geth'):
            rate = statistics.median(n / (elapsed(t, client) / 1e9) for t in geth['trials'])
            mib = statistics.median(size / (1 << 20) / (elapsed(t, client) / 1e9)
                                    for t in geth['trials'])
            require(rate == recorded['units_per_s'][client] and mib == recorded['MiB_per_s'][client],
                    'Geth rate mismatch')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    source = commands.add_parser('source')
    source.add_argument('base', type=Path)
    source.add_argument('updated', type=Path)
    commands.add_parser('audit')
    args = parser.parse_args()
    if args.command == 'source':
        sys.stdout.write(generate(args.base.read_text(), args.updated.read_text()))
    else:
        audit()
