"""Signed, sequential eth_callBundle simulations on the disposable RPC chain."""
import tempfile
from pathlib import Path

from engine import HASH_CALL, HASH_CONTRACT, RAW, SENDER, TO, ZERO, extended_genesis, start
from wallet import DEV_FILE, DYNAMIC, LEGACY


def check(rpc):
    method = "eth_callBundle"
    request = dict(txs=[RAW], blockNumber="0x1", stateBlockNumber="latest", coinbase=TO)
    tx_hash = rpc("web3_sha3", RAW)
    tip = 2_000_000_000 - 875_000_000
    fees = 21000 * tip
    change = fees + 123456
    expected = dict(coinbaseDiff=str(change), ethSentToCoinbase="123456", gasFees=str(fees))
    result = rpc(method, request)
    assert result == dict(**expected, bundleHash=rpc("web3_sha3", tx_hash),
                          bundleGasPrice=str(change // 21000), totalGasUsed=21000, stateBlockNumber=0,
                          results=[dict(**expected, txHash=tx_hash, fromAddress=SENDER, toAddress=TO,
                                        gasPrice=str(tip), gasUsed=21000, value="0x")]), result
    for tag in (0, "0", "0x0", "earliest", "LATEST"):
        assert rpc(method, dict(request, stateBlockNumber=tag, blockNumber=1, timeout=0,
                                blockOverrides=dict(number=1, coinbase=TO))) == result

    # Both transactions spend sequential nonces. A reverted first transaction
    # still pays gas and advances the nonce. A second request starts from scratch.
    second = rpc("eth_signTransaction", dict(DYNAMIC, nonce="0x1"))["raw"]
    # Ethrex's mixed-price case. The second priority fee is capped by
    # maxFeePerGas minus the child's base fee.
    legacy = dict(LEGACY, gasPrice=hex(3_000_000_000))
    capped = dict(DYNAMIC, nonce="0x1", maxFeePerGas=hex(1_500_000_000),
                  maxPriorityFeePerGas=hex(1_000_000_000))
    wires = [rpc("eth_signTransaction", tx)["raw"] for tx in (legacy, capped)]
    prices = rpc(method, dict(request, txs=wires, coinbase=HASH_CONTRACT))
    assert [r["gasPrice"] for r in prices["results"]] == ["2125000000", "625000000"]
    assert prices["totalGasUsed"] == 42000 and prices["bundleGasPrice"] == "1375000000"
    assert prices["gasFees"] == prices["coinbaseDiff"] == str(42000 * 1_375_000_000)

    first_hash = rpc("web3_sha3", HASH_CALL)
    second_hash = rpc("web3_sha3", second)
    overrides = {HASH_CONTRACT: dict(code="0x602a60005260206000fd")}
    plan = dict(request, txs=[HASH_CALL, second], revertingTxHashes=[first_hash],
                stateOverrides=overrides, gasLimit=110000)
    combined = rpc(method, plan)
    assert combined == rpc(method, dict(plan, revertingTxHashes=[]))
    assert combined["bundleHash"] == rpc("web3_sha3", first_hash + second_hash[2:])
    failed, success = combined["results"]
    assert failed["error"] == "execution reverted" and int(failed["revert"], 16) == 42, failed
    assert "value" not in failed and failed["gasPrice"] == str(tip)
    assert success["value"] == "0x" and "error" not in success and "revert" not in success
    assert success["gasPrice"] == "1" and success["gasFees"] == "21000"
    assert combined["totalGasUsed"] == failed["gasUsed"] + 21000
    assert int(combined["gasFees"]) == failed["gasUsed"] * tip + 21000
    assert combined["ethSentToCoinbase"] == "123456"
    assert rpc(method, dict(request, txs=[HASH_CALL]))["results"][0]["value"] == ZERO

    # Test the block context and overrides with NUMBER, TIMESTAMP and BASEFEE.
    for opcode, expected_word in (("43", 9), ("42", 123), ("48", 500)):
        env = dict(request, txs=[HASH_CALL], blockNumber=9, timestamp="123", baseFee="0x1f4",
                   stateOverrides={HASH_CONTRACT: dict(code="0x" + opcode + "60005260206000f3")})
        assert int(rpc(method, env)["results"][0]["value"], 16) == expected_word

    for fields in [dict(txs=[]), dict(txs=["0x"]), dict(txs=["0x80"]), dict(blockNumber=0),
                   dict(baseFee="0x10000000000000000"), dict(transactionIndex=1),
                   dict(revertingTxHashes=["0x01"]), dict(blockOverrides=dict(number=2)),
                   dict(blockOverrides=dict(withdrawals=[])), dict(blockOverrides=dict(blockHash=ZERO))]:
        rpc(method, dict(request, **fields), error=-32602)
    rpc(method, dict(request, txs=[RAW] * 257), error=-32005)
    rpc(method, dict(request, gasLimit=50000001), error=-32000)
    rpc(method, dict(request, txs=[RAW, second], gasLimit=70999), error=-32000)
    rpc(method, dict(request, txs=[RAW, RAW]), error=-32000)
    rpc(method, dict(request, stateOverrides={SENDER: dict(balance="0x0")}), error=-32000)
    rpc(method, dict(request, baseFee=2_000_000_001), error=-32000)
    # A contract creation reports a null recipient and the deployed bytecode.
    create = dict(DYNAMIC, nonce="0x0", to=None, value="0x0", gas="0x186a0",
                  input="0x604260005360016000f3")
    raw = rpc("eth_signTransaction", create)["raw"]
    created, = rpc(method, dict(request, txs=[raw]))["results"]
    assert created["toAddress"] is None and created["value"] == "0x42", created
    # Cancun allows six blobs per block. Each signed envelope is valid on
    # its own and the second one exceeds the remaining blob allowance.
    blob = dict(DYNAMIC, maxFeePerBlobGas="0x2a", blobVersionedHashes=["0x01" + "00" * 31] * 4)
    a, b = [rpc("eth_signTransaction", dict(blob, nonce=hex(i)))["raw"] for i in (0, 1)]
    assert rpc(method, dict(request, txs=[a]))["totalGasUsed"] == 21000
    rpc(method, dict(request, txs=[a, b]), error=-32003)
    assert rpc(method, request) == result
    assert rpc("eth_blockNumber") == "0x0"
    assert rpc("eth_getTransactionCount", SENDER, "pending") == "0x0"
    assert rpc("eth_getBalance", TO, "latest") == "0x0"
    assert rpc("eth_getTransactionByHash", tx_hash) is None


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        key = root / "dev"
        key.write_text(DEV_FILE)
        key.chmod(0o600)
        with start(root, genesis=extended_genesis(), extra=("--wallet-key", str(key))) as rpc:
            check(rpc)
