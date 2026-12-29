"""Persistent mainnet import, interrupted batches, duplicate segments and malformed input."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile


def test(client, work):
    genesis, segment = work / 'genesis.json', work / 'segment.rlp'
    subprocess.run(['python3', 'tools/era1.py', '--genesis', genesis, '--chain', segment,
                    '--end', '130'], check=True)
    spec = json.loads(genesis.read_bytes())
    raw = segment.read_bytes()
    rows = []
    while raw:
        width = raw[0] - 0xf7
        assert 1 <= width <= 4
        length = 1 + width + int.from_bytes(raw[1:1+width], 'big')
        rows.append(raw[:length])
        raw = raw[length:]
    assert len(rows) == 130

    def run(chunk, error=None):
        segment.write_bytes(chunk)
        res = subprocess.run([client, 'history', '--genesis', genesis, '--data', work / 'db',
                              '--jobs', '4', '--chain', segment], capture_output=True, text=True,
                             timeout=45)
        if error:
            assert res.returncode and error in res.stderr, (error, res.stderr, res.stdout)
            return
        assert res.returncode == 0, res.stderr
        return json.loads(res.stdout)

    genesis.write_text(json.dumps(dict(spec, nonce='0x43')))
    run(rows[0], 'wrong genesis')
    genesis.write_text(json.dumps(spec))
    run(b'', 'empty history')
    run(rows[0][:-1], 'truncated block')
    run(b'\xfb\xff\xff\xff\xff', 'invalid block size')
    run(rows[1], 'wrong parent')
    # A changed seal at the end of a group must prevent the entire group from committing.
    def corrupt_nonce(row):
        assert row.endswith(b'\xc0\xc0')
        return row[:-3] + bytes([row[-3] ^ 1]) + row[-2:]
    run(rows[0]+corrupt_nonce(rows[1]), 'Ethash seal')
    first = run(rows[0])
    assert first['number'] == first['imported'] == 1
    run(corrupt_nonce(rows[0]), 'disagrees with stored chain')
    run(rows[0]+rows[2], 'noncontiguous archive')
    run(b''.join(rows[1:-1])+rows[-1][:-2], 'truncated block')
    last = run(b''.join(rows))
    assert last['number'] == 130 and last['imported'] == 1 and last['alreadyPresent'] == 129, last
    replay = run(b''.join(rows))
    assert replay['alreadyPresent'] == 130 and replay['imported'] == 0
    for field in ('hash', 'totalDifficulty', 'stateRoot'):
        assert replay[field] == last[field]
    print('Mainnet history validated 130 blocks, interruption, invalid seals and idempotent restart')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('client', type=Path)
    with tempfile.TemporaryDirectory() as folder:
        test(parser.parse_args().client.resolve(), Path(folder))
