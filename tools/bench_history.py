#!/usr/bin/env python3
"""Compare eth-cpp history with pinned Geth archive insertion plus matching Ethash checks."""
import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sqlite3
from statistics import median
import subprocess
import sys
import tempfile
import time

from upstream_vectors import reference_pins

ROOT = Path(__file__).resolve().parents[1]
GETH_PIN = reference_pins()['ethereum/go-ethereum']
CPP = 'eth-cpp'
GETH = 'geth+ethash'
LAST_POW = 15_537_393


def digest(path):
    with path.open('rb') as source:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: source.read(1 << 20), b''):
            checksum.update(chunk)
        return checksum.hexdigest()


def build_geth(geth, verifier, work):
    revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=geth, text=True).strip()
    if revision != GETH_PIN or subprocess.check_output(['git', 'status', '--porcelain'], cwd=geth):
        raise ValueError(f'need a clean Geth checkout at {GETH_PIN}')
    # Use the exact upstream requirements and checksums in an isolated module.
    # The archive and its C++ header come from the same build as the client.
    pkg = work / 'adapter'
    shutil.copytree(ROOT / 'tools/geth/bench', pkg)
    shutil.copyfile(geth / 'go.sum', pkg / 'go.sum')
    shutil.copyfile(ROOT / 'src/ethash_verify.hpp', pkg / 'ethash_verify.hpp')
    shutil.copyfile(verifier, pkg / 'libethash_verifier.a')
    name = 'github.com/ethereum/go-ethereum'
    mod = (geth / 'go.mod').read_text().replace(f'module {name}', 'module local/ethcppbench', 1)
    mod += f'\nrequire {name} v0.0.0\nreplace {name} => {json.dumps(str(geth))}\n'
    (pkg / 'go.mod').write_text(mod)
    binary = work / 'geth-bench'
    subprocess.run(['go', 'build', '-mod=readonly', '-o', binary, '.'], cwd=pkg, check=True,
                   env=dict(os.environ, CGO_ENABLED='1', GOWORK='off'))
    return binary


def split_stream(paths, prefix, sample, first, last):
    """Split consecutive block RLPs outside the timer. Both clients validate the contents."""
    height = 0
    with prefix.open('wb') as seed, sample.open('wb') as measured:
        for path in paths:
            with path.open('rb') as source:
                while tag := source.read(1):
                    width = tag[0] - 0xf7
                    if not 1 <= width <= 4:
                        raise ValueError(f'invalid RLP prefix at block {height + 1}')
                    raw_size = source.read(width)
                    size = int.from_bytes(raw_size, 'big')
                    if len(raw_size) != width or not raw_size[0] or not 56 <= size <= 32 << 20:
                        raise ValueError(f'invalid RLP size at block {height + 1}')
                    block = source.read(size)
                    if len(block) != size:
                        raise ValueError(f'truncated block {height + 1}')
                    height += 1
                    target = seed if height < first else measured
                    target.write(tag + raw_size)
                    target.write(block)
                    if height == last:
                        return
    raise ValueError(f'expected blocks 1–{last}, found {height}')


def check_cpp(client, genesis, data, first, result):
    status = json.loads(subprocess.check_output(
        [client, 'history', '--genesis', genesis, '--data', data, '--status']))
    if status != {k: result[k] for k in ('number', 'hash', 'stateRoot', 'totalDifficulty')}:
        raise ValueError('eth-cpp persisted head mismatch')
    # The importer has exited and closed the WAL. Read the actual canonical
    # header and consensus receipt RLP at each height, including empty lists.
    checksum = hashlib.sha256()
    db = data / 'chain.sqlite'
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        def row(key):
            stored = conn.execute('select v from kv where k=?', (key,)).fetchone()
            if stored is None:
                raise ValueError(f'missing eth-cpp key {key.hex()}')
            return stored[0]
        for height in range(first, status['number'] + 1):
            block = row(f'n{height}'.encode())
            checksum.update(row(b'h' + block))
            checksum.update(row(b'r' + block))
    return checksum.hexdigest()


def import_range(args, binaries, backend, data, stream, first, count, parent_td):
    binary = binaries[backend]
    if backend == CPP:
        command = [binary, 'history', '--genesis', args.genesis, '--jobs', str(args.jobs)]
    else:
        command = [binary]
        if parent_td is not None:
            command += ['--parent-td', parent_td]
    if args.commit_interval is not None:
        command += ['--commit-interval', str(args.commit_interval)]
    command += ['--chain', stream, '--data', data]
    env = dict(os.environ, GOMAXPROCS=str(args.jobs))
    start = time.perf_counter()
    output = subprocess.check_output(command, env=env)
    elapsed = time.perf_counter() - start
    result = json.loads(output)
    stats = {'client': backend, 'seconds': round(elapsed, 6),
             'databaseBytes': sum(p.stat().st_size for p in data.iterdir() if p.is_file())}
    if (result['number'] != first + count - 1 or result['imported'] != count
            or result['alreadyPresent'] != 0):
        raise ValueError(f'unexpected import range in {backend}: {result}')
    if backend == CPP:
        fingerprint = check_cpp(binary, args.genesis, data, first, result)
    else:
        for key in ('sealSeconds', 'insertSeconds'):
            stats[key] = result.pop(key)
        check = json.loads(subprocess.check_output(
            [binary, '--data', data, '--check', str(first)], env=env))
        if any(result[key] != check[key] for key in ('number', 'hash', 'transactions')):
            raise ValueError('Geth persisted head or receipt count mismatch')
        fingerprint = check['sha256']
    result['headersReceiptsSHA256'] = fingerprint
    return result, stats


def bench(args, work):
    first, count = args.start, args.blocks
    last = first + count - 1
    verifier = args.verifier or args.client.parent / 'libethash_verifier.a'
    binaries = {CPP: args.client.resolve(strict=True), GETH: build_geth(
        args.geth.resolve(strict=True), verifier, work)}
    prefix, stream = work / 'prefix.rlp', work / 'measured.rlp'
    split_stream(args.chain, prefix, stream, first, last)
    seed = work / 'seed'
    seed.mkdir()
    parent = None
    if first > 1:
        for backend in binaries:
            print(f'Preparing {backend} through block {first - 1}', file=sys.stderr)
            result, _ = import_range(args, binaries, backend, seed / backend, prefix, 1, first - 1, None)
            if parent is not None and result != parent:
                raise ValueError(f'different seed outputs: {parent} vs {result}')
            parent = result
        prefix.unlink()
    expected, runs = None, []
    for i in range(args.runs):
        # Reopen a fresh copy for every run. No measured block can already
        # exist. Alternate which client goes first to reduce order effects.
        for backend in ([CPP, GETH] if i % 2 == 0 else [GETH, CPP]):
            with tempfile.TemporaryDirectory(dir=work) as temp:
                data = Path(temp) / 'db'
                if parent is not None:
                    shutil.copytree(seed / backend, data)
                result, stats = import_range(args, binaries, backend, data, stream, first, count,
                                             parent['totalDifficulty'] if parent else None)
                if expected is not None and result != expected:
                    raise ValueError(f'different import outputs: {expected} vs {result}')
                expected = result
                runs.append(stats)
                print(f"Run {i + 1} {backend} {stats['seconds']:.3f}s", file=sys.stderr)
    times = {b: median(r['seconds'] for r in runs if r['client'] == b) for b in binaries}
    return {'gethPin': GETH_PIN, 'gethBenchSHA256': digest(binaries[GETH]),
            'clientSHA256': digest(args.client), 'verifierSHA256': digest(verifier),
            'genesisSHA256': digest(args.genesis),
            'host': f'{platform.system()} {platform.machine()}',
            'go': subprocess.check_output(['go', 'version'], text=True).strip(),
            'jobs': args.jobs, 'groupLimit': args.commit_interval or 128,
            'first': first, 'last': last, 'inputSHA256': digest(stream),
            'seed': parent, 'result': expected, 'runs': runs, 'medianSeconds': times,
            'medianBlocksPerSecond': {b: round(count / t, 2) for b, t in times.items()},
            'storage': {CPP: 'SQLite WAL synchronous=FULL',
                        GETH: 'LevelDB hash archive, unsynchronized WAL writes'}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client', type=Path)
    parser.add_argument('--genesis', type=Path, required=True, help='mainnet genesis JSON')
    parser.add_argument('--chain', nargs='+', type=Path, required=True,
                        help='one or more consecutive mainnet RLP streams starting at block 1')
    parser.add_argument('--start', type=int, default=1, help='first timed block')
    parser.add_argument('--blocks', type=int, default=8192, help='number of timed blocks')
    parser.add_argument('--runs', type=int, default=3)
    parser.add_argument('--jobs', type=int, default=6)
    parser.add_argument('--commit-interval', type=int,
                        help='maximum blocks per C++ commit and Geth InsertChain (default 128)')
    parser.add_argument('--geth', type=Path, default=ROOT / '.cache/refs/go-ethereum')
    parser.add_argument('--verifier', type=Path, help='libethash_verifier.a next to client by default')
    parser.add_argument('--scratch', type=Path, help='existing parent for temporary databases')
    args = parser.parse_args()
    if args.commit_interval is not None and not 1 <= args.commit_interval <= 512:
        parser.error('--commit-interval must be in 1..512')
    if not (1 <= args.jobs <= 64 and args.runs >= 1 and args.blocks >= 1
            and 1 <= args.start <= LAST_POW - args.blocks + 1):
        parser.error('expected jobs 1–64, positive runs and a pre-Merge block range')
    try:
        with tempfile.TemporaryDirectory(dir=args.scratch) as work:
            print(json.dumps(bench(args, Path(work).resolve()), indent=2))
    except (OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as exc:
        raise SystemExit(f'history benchmark failed: {exc}') from None


if __name__ == '__main__':
    main()
