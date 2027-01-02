"""Paris ancestor recovery through Engine V1, the local ETH/69 relay, and the block cache."""
import gzip
from pathlib import Path
import shlex
import sys
import tempfile

from blobs import data, encode, group
from engine import RAW, TO, ZERO, extended_genesis, fc, start
from peers import await_value, integer, node, receive, send, take

FCU = 'engine_forkchoiceUpdatedV1'
NEW = 'engine_newPayloadV1'


def build(rpc, count=3):
    parent = rpc('eth_getBlockByNumber', 'latest', False)['hash']
    blocks = []
    for number in range(1, count + 1):
        attrs = dict(timestamp=hex(number * 12), prevRandao=ZERO, suggestedFeeRecipient=TO)
        proposal = rpc(FCU, fc(parent), attrs)
        payload = rpc('engine_getPayloadV1', proposal['payloadId'])
        assert not payload['transactions'] and rpc(NEW, payload)['status'] == 'VALID'
        parent = payload['blockHash']
        assert rpc(FCU, fc(parent), None)['payloadStatus']['status'] == 'VALID'
        blocks.append((payload, data(rpc('debug_getRawHeader', parent))))
    return blocks


def skeleton(root, client, spec):
    # Geth requests a full 512-header skeleton segment, starting at a hash.
    with node(root / 'skeleton', client, 71, genesis=spec, keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc('net_peerCount'), '0x1')
        blocks = build(rpc, 512)
        tip = encode(data(blocks[-1][0]['blockHash']))
        headers = [raw for _, raw in reversed(blocks)]
        send(peer, 3, group(integer(41), group(tip, integer(512), integer(0), integer(1))))
        assert receive(peer, 4) == group(integer(41), group(*headers))
        send(peer, 3, group(integer(42), group(tip, integer(512), integer(2**64 - 1), integer(1))))
        assert receive(peer, 4) == group(integer(42), group(headers[0]))

        # Displace a long branch without losing its retained headers. A
        # contiguous skeleton still works. Sparse walks share Geth's total
        # budget of 100 side-branch parent links per request.
        common = blocks[149][0]['blockHash']
        assert rpc(FCU, fc(common), None)['payloadStatus']['status'] == 'VALID'
        assert rpc('eth_getBlockByNumber', 'latest', False)['hash'] == common
        for request, skip, expected in ((43, 0, headers), (44, 1, headers[:101:2]),
                                        (45, 99, headers[:101:100]), (46, 100, headers[:1])):
            send(peer, 3, group(integer(request), group(tip, integer(512), integer(skip), integer(1))))
            assert receive(peer, 4) == group(integer(request), group(*expected))

        # A large stride that reaches the common ancestor in budget can
        # finish at the correct height via the canonical index.
        start = encode(data(blocks[199][0]['blockHash']))
        send(peer, 3, group(integer(47), group(start, integer(2), integer(100), integer(1))))
        assert receive(peer, 4) == group(integer(47), group(blocks[199][1], blocks[98][1]))


def change(rpc, block, index, field, value):
    payload, header = block
    _, rest, _ = take(header)
    items = []
    while rest:
        item, _, rest = take(rest)
        items.append(item)
    items[index] = integer(int(value, 16)) if field == 'timestamp' else encode(data(value))
    header = group(*items)
    digest = rpc('web3_sha3', '0x' + header.hex())
    return dict(payload, blockHash=digest, **{field: value}), header


def reply(peer, code, expected, item):
    _, fields, _ = take(receive(peer, code))
    request, _, query = take(fields)
    assert query == expected, (code, query.hex(), expected.hex())
    send(peer, code + 1, group(request, group(item)))


def compressed_cache(root, client, spec, blocks):
    (one, header1), (two, header2), (tip, _) = blocks
    folder = root / 'gzip'
    with node(folder, client, 69, genesis=spec, keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc('net_peerCount'), '0x1')
        cache = folder / 'blocks'
        cache.mkdir(exist_ok=True)
        first = cache / (one['blockHash'] + '.rlp')
        second = cache / (two['blockHash'] + '.rlp')
        # Each discarded entry must leave its sibling alone. Only block
        # two requires a peer, and its replacement must be ordinary RLP.
        first.write_bytes(b'bad')
        original = gzip.compress(group(header1, group(), group()))
        first.with_suffix('.rlp.gz').write_bytes(original)
        raw = group(header2, group(), group())
        corrupt = bytearray(gzip.compress(raw))
        corrupt[-8] ^= 1
        second.with_suffix('.rlp.gz').write_bytes(corrupt)
        assert rpc(NEW, tip)['status'] == 'SYNCING'
        assert rpc(FCU, fc(tip['blockHash']), None)['payloadStatus']['status'] == 'SYNCING'
        key = encode(data(two['blockHash']))
        reply(peer, 3, group(key, integer(1), integer(0), integer(1)), header2)
        reply(peer, 5, group(key), group(group(), group()))
        await_value(lambda: rpc('eth_getBlockByNumber', 'latest', False)['hash'], tip['blockHash'])
        assert not first.exists() and first.with_suffix('.rlp.gz').read_bytes() == original
        assert not second.with_suffix('.rlp.gz').exists() and second.read_bytes() == raw
        assert rpc('debug_getBadBlocks') == []


def buffered(root, client, spec, blocks, case):
    # Peers only have block one. The CL already supplied both descendants.
    (one, header), (two, _), (tip, _) = blocks
    with node(root / case, client, 69, genesis=spec, keep_alive=True) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc('net_peerCount'), '0x1')
        if case == 'invalid':
            two, _ = change(rpc, blocks[1], 3, 'stateRoot', ZERO)
            tip, _ = change(rpc, blocks[2], 0, 'parentHash', two['blockHash'])
        # A stale, disconnected submission at the same height is not a parent.
        stale, _ = change(rpc, blocks[1], 0, 'parentHash', '0x' + 'ab' * 32)
        for block in (stale, tip, two):
            assert rpc(NEW, block)['status'] == 'SYNCING'
        choice = dict(fc(tip['blockHash'], one['blockHash']), safeBlockHash=two['blockHash'])
        assert rpc(FCU, choice, None)['payloadStatus']['status'] == 'SYNCING'
        key = encode(data(one['blockHash']))
        reply(peer, 3, group(key, integer(1), integer(0), integer(1)), header)
        if case == 'switch':
            # Change forkchoice while the ancestor download is still in flight.
            choice = fc(two['blockHash'], one['blockHash'])
            assert rpc(FCU, choice, None)['payloadStatus']['status'] == 'SYNCING'
        reply(peer, 5, group(key), group(group(), group()))
        await_value(lambda: rpc('eth_syncing'), False)
        assert rpc('eth_getBlockByHash', stale['blockHash'], False) is None
        if case == 'invalid':
            assert rpc('eth_blockNumber') == '0x0'
            for block in (two, tip):
                status = rpc(NEW, block)
                assert status['status'] == 'INVALID' and status['latestValidHash'] == one['blockHash']
                assert rpc('eth_getBlockByHash', block['blockHash'], False) is None
        else:
            for tag, field in (('latest', 'head'), ('safe', 'safe'), ('finalized', 'finalized')):
                assert rpc('eth_getBlockByNumber', tag, False)['hash'] == choice[field + 'BlockHash']
            assert rpc('eth_getBlockByHash', tip['blockHash'], False)['number'] == '0x3'


def check(root, client, spec, blocks, case):
    (one, header1), (two, header2), (tip, _) = blocks
    # Wait for the cache error itself before resubmitting the correct body.
    # This prevents a fast Engine call from winning a race with the importer.
    if case == 'body':
        log = root / 'errors'
        wrapper = root / 'capture'
        wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(str(client))} "$@" 2>{shlex.quote(str(log))}\n')
        wrapper.chmod(0o700)
        client = wrapper
    with node(root / case, client, 69, genesis=spec) as (rpc, peer):
        send(peer, 0, receive(peer, 0))
        await_value(lambda: rpc('net_peerCount'), '0x1')
        cache = root / case / 'blocks'
        cache.mkdir(exist_ok=True)
        (cache / (one['blockHash'] + '.rlp')).write_bytes(group(header1, group(), group()))
        if case == 'body':
            # This valid header commits to an empty transaction trie.
            (cache / (two['blockHash'] + '.rlp')).write_bytes(group(header2, group(data(RAW)), group()))
        else:
            mutation = (3, 'stateRoot', ZERO) if case == 'state' else (11, 'timestamp', one['timestamp'])
            two, header2 = change(rpc, blocks[1], *mutation)
            tip, _ = change(rpc, blocks[2], 0, 'parentHash', two['blockHash'])

        assert rpc(NEW, tip)['status'] == 'SYNCING'
        assert rpc(FCU, fc(tip['blockHash']), None)['payloadStatus']['status'] == 'SYNCING'
        if case == 'body':
            await_value(lambda: 'peer sync: transactions root' in log.read_text(), True)
            assert rpc('debug_getBadBlocks') == []
            assert rpc(NEW, tip)['status'] == 'SYNCING'
            assert rpc(NEW, two)['status'] == 'VALID'
            assert rpc('eth_getBlockByNumber', 'latest', False)['hash'] == tip['blockHash']
        else:
            key = encode(data(two['blockHash']))
            reply(peer, 3, group(key, integer(1), integer(0), integer(1)), header2)
            if case == 'state':
                reply(peer, 5, group(key), group(group(), group()))
            await_value(lambda: rpc('eth_syncing'), False)
            assert rpc('eth_blockNumber') == '0x0'
            if case == 'state':
                assert [b['hash'] for b in rpc('debug_getBadBlocks')] == [two['blockHash']]
            assert rpc('eth_getBlockByHash', one['blockHash'], False)['number'] == '0x1'
            for block in (tip, two):
                assert rpc('eth_getBlockByHash', block['blockHash'], False) is None
                status = rpc(FCU, fc(block['blockHash']), None)['payloadStatus']
                for result in (status, rpc(NEW, block)):
                    assert result['status'] == 'INVALID', result
                    assert result['latestValidHash'] == one['blockHash'], result
        assert rpc('eth_syncing') is False


if __name__ == '__main__':
    client = Path(sys.argv[1]).resolve()
    genesis = extended_genesis()
    del genesis['config']['shanghaiTime'], genesis['config']['cancunTime']
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        with start(root, client, genesis) as source:
            blocks = build(source)
        skeleton(root, client, genesis)
        compressed_cache(root, client, genesis, blocks)
        for case in ('buffered', 'switch', 'invalid'):
            buffered(root, client, genesis, blocks, case)
        for case in ('state', 'header', 'body'):
            check(root, client, genesis, blocks, case)
    print('Paris invalid ancestor propagation and retryable mismatched body passed')
