"""Interrupt a local Engine importer on both sides of fork choice on Geth's pinned chain."""
import argparse
import json
from pathlib import Path
import sys
import tempfile

from engine import fc, start

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from geth_chain import SOURCE, check
from upstream_vectors import read_blob, reference_pins


def valid(result, block_hash):
    check("status", result["status"], "VALID")
    check("latest valid hash", result["latestValidHash"], block_hash)


def choose(rpc, message):
    block_hash = message["params"][0]["blockHash"]
    version = {"engine_newPayloadV2": 2, "engine_newPayloadV3": 3,
               "engine_newPayloadV4": 3, "engine_newPayloadV5": 4}[message["method"]]
    response = rpc(f"engine_forkchoiceUpdatedV{version}", fc(block_hash, block_hash), None)
    valid(response["payloadStatus"], block_hash)


def labels(rpc, height, payloads):
    for tag in ("latest", "safe", "finalized"):
        block = rpc("eth_getBlockByNumber", tag, False)
        check(tag, (block["number"], block["hash"]), (hex(height), payloads[height]["blockHash"]))


def recover(client, directory, genesis, messages):
    payloads = [msg["params"][0] for msg in messages]
    # Cover both sides of every Engine version transition, then spread
    # restarts across later checkpoints and the final block.
    stops = {1, 128, 257, 396, 511, len(messages) - 1}
    for i in range(2, len(messages)):
        if messages[i]["method"] != messages[i - 1]["method"]:
            stops.update((i - 1, i))
    last = 0
    for stop in sorted(stops):
        with start(directory, client, genesis, keep_alive=True, kill_on_exit=True) as rpc:
            if last:
                labels(rpc, last, payloads)
            for i in range(last + 1, stop + 1):
                msg = messages[i]
                valid(rpc(msg["method"], *msg["params"]), payloads[i]["blockHash"])
                if i != stop:
                    choose(rpc, msg)

        # The acknowledged payload must survive SIGKILL without becoming
        # canonical prematurely. Do not resubmit it after restarting.
        with start(directory, client, genesis, keep_alive=True, kill_on_exit=True) as rpc:
            if stop > 1:
                labels(rpc, stop - 1, payloads)
            else:
                check("genesis height", rpc("eth_blockNumber"), "0x0")
            choose(rpc, messages[stop])
            labels(rpc, stop, payloads)
        last = stop

    count = 0
    with start(directory, client, genesis, keep_alive=True) as rpc:
        labels(rpc, last, payloads)
        for i, expected in enumerate(payloads[1:], 1):
            block = rpc("eth_getBlockByNumber", hex(i), False)
            check(f"block {i}", block["hash"], expected["blockHash"])
            for key in ("stateRoot", "receiptsRoot"):
                check(f"block {i} {key}", block[key], expected[key])
            receipts = rpc("eth_getBlockReceipts", hex(i))
            check(f"receipt count {i}", len(receipts), len(expected["transactions"]))
            check(f"transaction hashes {i}", [r["transactionHash"] for r in receipts], block["transactions"])
            for j, row in enumerate(receipts):
                check(f"receipt {i}/{j}", (row["blockHash"], row["transactionIndex"]), (block["hash"], hex(j)))
            count += len(receipts)
    check("transactions", count, 612)
    return dict(blocks=last, transactions=count, interruptions=2 * len(stops), heights=sorted(stops),
                head=payloads[last]["blockHash"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    parser.add_argument("--work-dir", type=Path, default=Path.cwd())
    args = parser.parse_args()
    if not __debug__:
        parser.error("the Engine test harness requires Python assertions")
    pin = reference_pins()["ethereum/go-ethereum"]
    messages = json.loads(read_blob(args.geth, pin, f"{SOURCE}/newpayload.json", text=False))
    check("payload count", len(messages), 601)
    with tempfile.TemporaryDirectory(dir=args.work_dir.resolve()) as tmp:
        directory = Path(tmp)
        genesis = directory / "genesis.json"
        genesis.write_bytes(read_blob(args.geth, pin, f"{SOURCE}/genesis.json", text=False))
        report = recover(args.client.resolve(), directory, genesis, messages)
    print(json.dumps(dict(geth=pin, **report), indent=2))


if __name__ == "__main__":
    main()
