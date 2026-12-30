"""Request limits shared by Geth, Ethrex and the two simulation backends."""
from pathlib import Path
import tempfile

from engine import ZERO, start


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
