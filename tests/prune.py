"""Explicit state retention, finality, old receipts and restart."""
from pathlib import Path
from tempfile import TemporaryDirectory
from engine import ZERO, TO, fc, start


def check(root):
    contract = '0x' + '09' * 20
    with start(root) as rpc:
        assert rpc('admin_prune') == 'Disabled'
    with start(root, extra=['--retain-states', '2']) as rpc:
        ids = [rpc('eth_getBlockByNumber', 'latest', False)['hash']]
        for n in range(1, 9):
            attrs = dict(timestamp=hex(12 * n), prevRandao=ZERO, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO,
                         withdrawals=[dict(index=hex(n), validatorIndex='0x1', address=TO, amount='0x1')])
            choice = rpc('engine_forkchoiceUpdatedV3', fc(ids[-1]), attrs)
            block = rpc('engine_getPayloadV3', choice['payloadId'])['executionPayload']
            assert rpc('engine_newPayloadV3', block, [], ZERO)['status'] == 'VALID'
            ids.append(block['blockHash'])
        rpc('engine_forkchoiceUpdatedV3', fc(ids[-1], ids[5]), None)
        result = rpc('admin_prune')
        assert result['oldestBlock'] == '0x5' and int(result['removed'], 16) > 0, result
        assert rpc('admin_prune')['removed'] == '0x0'
        rpc('engine_forkchoiceUpdatedV3', fc(ids[-1], ids[-1]), None)
        assert rpc('admin_prune')['oldestBlock'] == '0x7'
    with start(root) as rpc:
        assert rpc('eth_getBlockByNumber', '0x1', False)['hash'] == ids[1]
        assert rpc('eth_getBlockReceipts', '0x1') == []
        assert rpc('eth_capabilities')['state']['oldestBlock'] == '0x7'
        rpc('eth_getBalance', TO, '0x6', error=-32000)
        assert rpc('eth_getBalance', TO, '0x7') == hex(7 * 10**9)
        assert rpc('eth_getBalance', TO, 'latest') == hex(8 * 10**9)
        assert int(rpc('eth_getStorageAt', contract, '0x0', '0x7'), 16) == 42
        assert rpc('eth_getCode', contract, 'latest') == '0x60005460005260206000f3'


if __name__ == '__main__':
    with TemporaryDirectory() as tmp:
        check(Path(tmp))
