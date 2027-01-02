"""Request limits shared by Geth, Ethrex and the two simulation backends."""
from pathlib import Path
import tempfile

from engine import LOG_CONTRACT, SENDER, TO, ZERO, start


def check_simulation_options(rpc):
    method = "eth_simulateV1"
    missing = dict(blockHash=ZERO, requireCanonical=True)
    # Ethrex SimulatePayload and BlockStateCall reject misspelled fields
    # before the base lookup. Besu's returnTrieLog extension stays available.
    for invalid in ({"validate": True}, {"traceTransfer": False}, {"returnFullTransaction": True},
                    {"validation": 1}, {"returnTrieLog": None}, {"returnFullTransactions": "true"}):
        rpc(method, dict(blockStateCalls=[{}], **invalid), missing, error=-32602)
    for invalid in ({"call": []}, {"stateOverride": {}}, {"blockOverride": {}},
                    {"stateOverrides": []}, {"blockOverrides": False}):
        rpc(method, dict(blockStateCalls=[{}, invalid]), missing, error=-32602)
    empty = rpc(method, dict(blockStateCalls=[{}], returnTrieLog=True), "earliest")
    row = dict(blockOverrides=None, stateOverrides=None)
    assert rpc(method, dict(blockStateCalls=[row], returnTrieLog=True), "earliest") == empty
    # Compare trie logs as well as roots. No transaction touches the slot,
    # so the logger must also recognize the mixed-case storage override.
    slot, value = "0x" + "ab" * 32, "0x" + "12" * 32
    def patch(name):
        row = dict(stateOverrides={LOG_CONTRACT: {name: {slot: value}}})
        return rpc(method, dict(blockStateCalls=[row], returnTrieLog=True), "earliest")
    changed = patch("stateDiff")
    assert changed[0]["stateRoot"] != empty[0]["stateRoot"]
    assert patch("StAtEdIfF") == changed

    # Ethrex BlockOverrideSet aliases must take effect before gap insertion
    # and fork selection. Read BLOBBASEFEE in the VM as well as the header.
    random, root = "0x" + "19" * 32, "0x" + "ab" * 32
    fields = dict(number="0x2", time="0x19", gasLimit="0x1c9c380", feeRecipient=TO,
                  prevRandao=random, baseFeePerGas="0x7", blobBaseFee="0x123",
                  withdrawals=[], beaconRoot=root)

    def run(overrides, error=None):
        state = {LOG_CONTRACT: {"code": "0x4a60005260206000f3"}}
        tx = {"from": SENDER, "to": LOG_CONTRACT, "gas": "0x30000"}
        block = dict(blockOverrides=overrides, stateOverrides=state, calls=[tx])
        return rpc(method, dict(blockStateCalls=[block]), "earliest", error=error)

    expected = run(fields)
    gap, child = expected
    assert gap["number"] == "0x1" and child["number"] == "0x2" and child["timestamp"] == "0x19"
    assert child["miner"] == TO and child["mixHash"] == random and child["parentBeaconBlockRoot"] == root
    assert int(child["calls"][0]["returnData"], 16) == 0x123
    for names in (("blockNumber", "timestamp", "GasLimit", "coinbase", "random", "baseFee",
                   "blobBaseFeePerGas", "Withdrawals", "parentBeaconBlockRoot"),
                  ("Number", "Time", "GasLimit", "FeeRecipient", "PrevRandao", "BaseFeePerGas",
                   "BlobBaseFee", "Withdrawals", "BeaconRoot"),
                  ("BlockNumber", "Timestamp", "GasLimit", "Coinbase", "Random", "BaseFee",
                   "BlobBaseFee", "Withdrawals", "ParentBeaconBlockRoot")):
        assert run(dict(zip(names, fields.values()))) == expected
    for alias, value in (("timestamp", "0x19"), ("blockNumber", "0x3"), ("coinbase", TO),
                         ("BaseFee", "0x1"), ("blobBaseFeePerGas", "0x2"), ("Difficulty", "0x0"),
                         ("slotNumber", "0x5"), ("blockHash", {})):
        run(dict(fields, **{alias: value}), error=-32602)
    run({"timestamp": "0x0"}, error=-38021)
    run({"blockNumber": "0x0"}, error=-38020)


def check_simulation_limits(rpc):
    method = "eth_simulateV1"
    missing = dict(blockHash=ZERO, requireCanonical=True)
    head = rpc("eth_getBlockByNumber", "latest", False)
    full = {"calls": [{}] * 5000}

    # Ethrex parse_rejects_too_many_block_state_calls and parse_rejects_too_many_calls.
    # Check both individual limits and which limit failed on a later block.
    excess = {"calls": [{}] * 5001}
    cases = [
        ([{}] * 257, "too many blocks"),
        ([excess], "too many calls in block: 5001 > 5000"),
        ([full, full, {"calls": [{}]}], "too many calls: 10001 > 10000"),
        ([full, excess], "too many calls in block: 5001 > 5000"),
    ]
    for blocks, message in cases:
        for strict, base in ((False, "latest"), (True, missing)):
            plan = dict(blockStateCalls=blocks, validation=strict)
            err = rpc(method, plan, base, error=-38026)
            assert err["message"] == message, err

    # The inclusive limits must reach the base lookup. An unknown hash
    # makes that observable without executing ten thousand transactions.
    at_limit = [full, full] + [{}] * 254
    rpc(method, dict(blockStateCalls=at_limit), missing, error=-32001)
    for malformed in ([], [None], [{"calls": None}], [{"calls": {}}]):
        rpc(method, dict(blockStateCalls=malformed), missing, error=-32602)

    # Empty blocks inserted for a number gap still count toward the height cap.
    target = hex(int(head["number"], 16) + 257)
    rpc(method, dict(blockStateCalls=[dict(blockOverrides=dict(number=target))]), error=-38026)
    assert rpc("eth_getBlockByNumber", "latest", False) == head
    print("Simulation block, per-block call and total call limits passed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder, start(Path(folder), keep_alive=True) as rpc:
        check_simulation_limits(rpc)
