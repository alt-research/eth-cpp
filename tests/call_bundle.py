"""Signed, sequential eth_callBundle simulations on the disposable RPC chain."""
import tempfile
from pathlib import Path

from engine import HASH_CALL, HASH_CONTRACT, RAW, SENDER, TO, ZERO, extended_genesis, start
from prune import head, proposal, submit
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
    assert rpc(method, dict(plan, stateOverrides={
        HASH_CONTRACT: {"CoDe": overrides[HASH_CONTRACT]["code"]}})) == combined
    rpc(method, dict(plan, stateOverrides={HASH_CONTRACT: dict(code="0x", Code="0x")}), error=-32602)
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


def check_transaction_index(rpc):
    method = "eth_callBundle"
    origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
    empty = submit(rpc, proposal(rpc, origin, 1, amount=0))
    signed = [RAW] + [rpc("eth_signTransaction", dict(LEGACY, nonce=hex(i)))["raw"] for i in (1, 2)]
    for raw in signed[:2]:
        rpc("eth_sendRawTransaction", raw)
    block = proposal(rpc, origin, 2)
    assert block["transactions"] == signed[:2]
    tip = submit(rpc, block)
    request = dict(txs=[RAW], stateBlockNumber="0x0", blockNumber="0x1", gasLimit=21000, coinbase=TO)
    baseline = rpc(method, request)
    # Imported children are not canonical until forkchoice selects them.
    rpc(method, dict(request, transactionIndex=0), error=-32602)
    for no_index in (None, "", -1):
        assert rpc(method, dict(request, transactionIndex=no_index)) == baseline
    head(rpc, tip)
    for index, nonce in ((0, 0), (1, 1), ("0x2", 2), ("0X02", 2), ("2", 2), (-1, 0)):
        result = rpc(method, dict(request, transactionIndex=index, txs=[signed[nonce]]))
        # No gas, fees or hashes from the canonical prefix enter the response.
        tx_hash = rpc("web3_sha3", signed[nonce])
        expected = dict(baseline, bundleHash=rpc("web3_sha3", tx_hash),
                        results=[dict(baseline["results"][0], txHash=tx_hash)])
        assert result == expected, (index, result)
    for index, nonce in ((0, 1), (2, 1)):
        rpc(method, dict(request, transactionIndex=index, txs=[signed[nonce]]), error=-32000)
    for invalid in (3, "x", "0x", "-1", "0x10000000000000000", 1.5, True, {}):
        rpc(method, dict(request, transactionIndex=invalid), error=-32602)
    rpc(method, dict(request, transactionIndex=0, stateBlockNumber="latest"), error=-32602)
    rpc(method, dict(request, transactionIndex=0, blockNumber=2), error=-32602)

    # Only the new transaction sees overrides. The canonical prefix pays
    # its original beneficiary, excludes withdrawals and precedes overrides.
    assert rpc(method, dict(request, transactionIndex=2,
                            stateOverrides={SENDER: dict(nonce="0x0")})) == baseline
    observe = rpc("eth_signTransaction", dict(DYNAMIC, nonce="0x2", to=HASH_CONTRACT, value="0x0"))["raw"]
    code = "0x73" + TO[2:] + "3160005260206000f3"  # BALANCE of the original fee recipient
    changed = dict(request, transactionIndex=2, txs=[observe], gasLimit=50000, coinbase="0x" + "55" * 20,
                   baseFee=1, stateOverrides={HASH_CONTRACT: dict(code=code)})
    expected = 2 * int(baseline["coinbaseDiff"])
    assert int(rpc(method, changed)["results"][0]["value"], 16) == expected
    assert int(rpc("eth_getBalance", TO, "latest"), 16) == expected + 10**9
    assert rpc("eth_getTransactionCount", SENDER, "latest") == "0x2"
    head(rpc, empty)
    assert rpc(method, dict(request, transactionIndex=0)) == baseline
    rpc(method, dict(request, transactionIndex=1), error=-32602)


def check_system_calls(root, key):
    # Runtime bytecode from EIP-4788 and EIP-2935, without the deployment prefix.
    beacon = "0x000f3df6d732807ef1319fb7b8bb8522d0beac02"
    history = "0x0000f90827f1c53a10cb7a02335b175320002935"
    sender = "0x3373" + "ff" * 19 + "fe14"
    spec = extended_genesis()
    spec["alloc"][beacon] = dict(balance="0x0", code=sender +
        "604d57602036146024575f5ffd5b5f35801560495762001fff810690815414603c575f5ffd5b"
        "62001fff01545f5260205ff35b5f5ffd5b62001fff42064281555f359062001fff015500")
    spec["alloc"][history] = dict(balance="0x0", code=sender +
        "604657602036036042575f35600143038111604257611fff81430311604257611fff9006545f5260205ff35b"
        "5f5ffd5b5f35611fff60014303065500")
    spec["config"]["pragueTime"] = 24
    inherited = spec["parentBeaconBlockRoot"] = "0x" + "22" * 32
    override = "0x" + "11" * 32
    method = "eth_callBundle"
    root.mkdir()
    with start(root, genesis=spec, extra=("--wallet-key", str(key))) as rpc:
        def signed(to, nonce, word):
            call = dict(DYNAMIC, nonce=hex(nonce), to=to, gas=hex(100000), value="0x0",
                        input=f"0x{word:064x}")
            return rpc("eth_signTransaction", call)["raw"]

        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        request = dict(txs=[signed(history, 0, 0), signed(beacon, 1, 24)], blockNumber=1,
                       stateBlockNumber="0x0", timestamp=24)
        for name in ("beaconRoot", "BeaconRoot", "parentBeaconBlockRoot", "ParentBeaconBlockRoot"):
            result = rpc(method, dict(request, blockOverrides={name: override}))
            assert [row["value"] for row in result["results"]] == [origin, override]
            assert result["totalGasUsed"] == sum(row["gasUsed"] for row in result["results"])
        assert rpc(method, request)["results"][1]["value"] == inherited
        # EIP-2935 receives the actual parent's hash at a synthetic height.
        future = dict(request, blockNumber=30, txs=[signed(history, 0, 29)])
        assert rpc(method, future)["results"][0]["value"] == origin
        assert rpc("eth_getStorageAt", history, "0x0", "latest") == ZERO
        assert rpc("eth_getStorageAt", beacon, "0x18", "latest") == ZERO
        for fields in (dict(beaconRoot="0x01"), dict(beaconRoot=override, BeaconRoot=override)):
            rpc(method, dict(request, blockOverrides=fields), error=-32602)

        # The canonical child is Cancun at time 12. A synthetic Prague
        # header at time 24 must not trigger a second pair of system calls.
        head(rpc, submit(rpc, proposal(rpc, origin, 1, amount=0)))
        indexed = dict(request, transactionIndex=0, txs=[signed(history, 0, 0), signed(beacon, 1, 12)])
        assert [row["value"] for row in rpc(method, indexed)["results"]] == [ZERO, ZERO]
        rpc(method, dict(indexed, blockOverrides=dict(beaconRoot=ZERO)), error=-32602)
        # For a non-indexed bundle the system writes follow state overrides.
        # Indexed replay applies overrides to the result of the mined prefix.
        slot = f"0x{8191 + 12:064x}"
        env = dict(indexed, timestamp=12, stateOverrides={beacon: dict(stateDiff={slot: override})})
        assert rpc(method, env)["results"][1]["value"] == override
        assert rpc(method, dict(env, transactionIndex=-1))["results"][1]["value"] == inherited

    # The chosen state predates Cancun. Without an explicit beacon root
    # EIP-4788 must leave the overridden slot intact. EIP-2935 still runs.
    del spec["parentBeaconBlockRoot"]
    spec["config"]["cancunTime"] = 12
    before = root / "before"
    before.mkdir()
    with start(before, genesis=spec, extra=("--wallet-key", str(key))) as rpc:
        origin = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        slot = f"0x{8191 + 24:064x}"
        stamp = f"0x{24:064x}"
        probe = dict(request, stateOverrides={beacon: dict(stateDiff={stamp: stamp, slot: override})})
        assert [row["value"] for row in rpc(method, probe)["results"]] == [origin, override]
        explicit = dict(probe, blockOverrides=dict(beaconRoot=inherited))
        assert rpc(method, explicit)["results"][1]["value"] == inherited


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        key = root / "dev"
        key.write_text(DEV_FILE)
        key.chmod(0o600)
        with start(root, genesis=extended_genesis(), extra=("--wallet-key", str(key))) as rpc:
            check(rpc)
            check_transaction_index(rpc)
        check_system_calls(root / "system", key)
