#!/usr/bin/env python3
"""Check pending execution against the pinned OpenRPC schemas and optional in-process Geth."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from upstream_vectors import reference_pins

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from engine import LOG_CALLS, LOG_CONTRACT, SENDER, ZERO

# Both clients choose max(now, parent timestamp + 1). Fix the parent in 2106.
TIME = 1 << 32
ZERO_ADDRESS = "0x" + "00" * 20
SLOT = "0x" + "00" * 31 + "01"
WORD = "0x" + "00" * 31 + "2a"
RAW = LOG_CALLS[0][1]
# Empty calldata stores 42 then emits one LOG1. Nonempty calldata reads slot 1.
CODE = "0x36601057602a6001553360006000a1005b60015460005260206000f3"
ATTRS = dict(timestamp=hex(TIME + 1), prevRandao=ZERO, suggestedFeeRecipient=ZERO_ADDRESS,
             withdrawals=[])


def genesis():
    forks = ("homestead", "eip150", "eip155", "eip158", "byzantium", "constantinople",
             "petersburg", "istanbul", "berlin", "london", "mergeNetsplit")
    cfg = {name + "Block": 0 for name in forks}
    cfg.update(chainId=31337, terminalTotalDifficulty=0, shanghaiTime=0)
    alloc = {sender: dict(balance=hex(10**18)) for sender, _ in LOG_CALLS}
    alloc[LOG_CONTRACT] = dict(code=CODE, balance="0x0")
    return dict(config=cfg, timestamp=hex(TIME), nonce="0x0", difficulty="0x0", gasLimit=hex(30_000_000),
                baseFeePerGas=hex(10**9), alloc=alloc)


def queries(tag):
    call = {"from": SENDER, "to": LOG_CONTRACT, "input": "0x01"}
    return [
        ("eth_getBlockByNumber", tag, False),
        ("eth_getBlockByNumber", tag, True),
        ("eth_getHeaderByNumber", tag),
        ("eth_getBlockTransactionCountByNumber", tag),
        ("eth_getTransactionByBlockNumberAndIndex", tag, "0x0"),
        ("eth_getTransactionByBlockNumberAndIndex", tag, "0x1"),
        ("eth_getBlockReceipts", tag),
        ("eth_getBlockAccessList", tag),
        ("debug_getRawBlockAccessList", tag),
        ("debug_getRawHeader", tag),
        ("debug_getRawBlock", tag),
        ("debug_getRawReceipts", tag),
        ("eth_getBalance", SENDER, tag),
        ("eth_getBalance", ZERO_ADDRESS, tag),
        ("eth_getTransactionCount", SENDER, tag),
        ("eth_getStorageAt", LOG_CONTRACT, SLOT, tag),
        ("eth_getStorageValues", {LOG_CONTRACT: [SLOT, ZERO]}, tag),
        ("eth_getCode", LOG_CONTRACT, tag),
        ("eth_getProof", LOG_CONTRACT, [SLOT, "0x01", ZERO], tag),
        ("eth_call", call, tag),
        ("eth_estimateGas", call, tag),
        ("eth_createAccessList", call, tag),
        ("eth_feeHistory", "0x1", tag, [0, 50, 100]),
        ("eth_feeHistory", "0x2", tag, [0, 50, 100]),
        ("eth_feeHistory", "0x1", tag, []),
    ]


def request(i, args):
    return dict(jsonrpc="2.0", id=i, method=args[0], params=args[1:])


def require(ok, description):
    if not ok:
        raise ValueError(description)


def same(label, got, expected):
    if json.dumps(got, sort_keys=True) != json.dumps(expected, sort_keys=True):
        raise ValueError(f"{label}: got {str(got)[:180]}, expected {str(expected)[:180]}")


def compile_tools(root, api, geth):
    pins = reference_pins()
    env = dict(os.environ, GOPROXY="off", GOWORK="off", GOMAXPROCS="2", GIT_OPTIONAL_LOCKS="0",
               GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")

    def pinned(repo, project):
        rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, env=env, text=True)
        same(project, rev.strip(), pins[project])
        subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=repo, env=env, check=True)

    def build(repo, out, source):
        subprocess.run(["go", "build", "-p", "2", "-mod=readonly", "-o", root / out, source],
                       cwd=repo, env=env, check=True)

    pinned(api, "ethereum/execution-apis")
    build(api / "tools", "specgen", "./cmd/specgen")
    build(api / "tools", "validate", ROOT / "tools/rpc-spec/pending/main.go")
    subprocess.run([root / "specgen", "-o", root / "schema.json", "-schemas", "src/schemas",
                    "-schemas", "src/engine/openrpc/schemas", "-methods", "src/eth",
                    "-methods", "src/debug", "-methods", "src/txpool",
                    "-methods", "src/engine/openrpc/methods", "-methods", "src/testing",
                    "-error-groups", "src/error-groups"], cwd=api, env=env, check=True)
    if geth:
        pinned(geth, "ethereum/go-ethereum")
        build(geth, "geth-reference", ROOT / "tools/geth/pendingrpc/main.go")


def lines(command, inputs):
    data = "".join(json.dumps(row) + "\n" for row in inputs)
    output = subprocess.check_output(command, input=data, text=True, timeout=60)
    return [json.loads(line) for line in output.splitlines()]


def validate(root, transcript):
    errors = lines([root / "validate", root / "schema.json"], transcript)
    same("schema checker response count", len(errors), len(transcript))
    return [f"{req['method']} {error[:280]}" for (req, _), error in zip(transcript, errors) if error]


@contextmanager
def node(root, client, transcript):
    with subprocess.Popen([client, "rpc-fixtures", root / "genesis.json", root / "empty.rlp"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
        def rpc(*args, error=None, setup=False):
            msg = request(len(transcript) + 1, args)
            print(json.dumps(msg), file=proc.stdin, flush=True)
            reply = json.loads(proc.stdout.readline())
            same("RPC id", reply["id"], msg["id"])
            if not setup:
                transcript.append((msg, reply))
            if error is not None:
                same(args[0], reply.get("error", {}).get("code"), error)
                return
            require("result" in reply, f"{args[0]} failed: {str(reply)[:240]}")
            return reply["result"]

        try:
            yield rpc
        finally:
            proc.stdin.close()
        same("fixture exit", proc.wait(timeout=10), 0)


HEADER = "eth_getHeaderByNumber"
BAL = "eth_getBlockAccessList"
RAW_BAL = "debug_getRawBlockAccessList"


def reference(root, client, transcript):
    # Execute the signed transaction on a separate canonical fixture chain.
    # Compare full RPC objects, including receipt and log metadata.
    with node(root, client, transcript) as rpc:
        head = rpc("testing_commitBlockV1", ATTRS, [RAW], setup=True)
        answers = []
        for q in queries("latest"):
            if q[0] in (HEADER, BAL, RAW_BAL):
                answers.append(None)
            else:
                answers.append(rpc(*q))
        block = answers[0]
        same("committed head", block["hash"], head)
        same("committed height", block["number"], "0x1")
        same("committed timestamp", block["timestamp"], hex(TIME + 1))
        same("single storage write", rpc("eth_getStorageAt", LOG_CONTRACT, SLOT, "latest"), WORD)
        [receipt] = rpc("eth_getBlockReceipts", "latest")
        same("successful transaction", receipt["status"], "0x1")
        same("single event", len(receipt["logs"]), 1)
        return answers


def canonical(rpc, txid, head):
    # Query by number, hash and transaction ID so an inadvertently published
    # side block is caught even if "latest" didn't change.
    for method, args in [("eth_getBlockByHash", [head, False]),
                         ("eth_getHeaderByHash", [head]),
                         ("eth_getBlockByNumber", ["0x1", False]),
                         ("eth_getBlockReceipts", [head]),
                         ("eth_getTransactionByBlockHashAndIndex", [head, "0x0"]),
                         ("eth_getTransactionReceipt", [txid])]:
        same(method, rpc(method, *args), None)
    tx = rpc("eth_getTransactionByHash", txid)
    same("pending transaction", tx["hash"], txid)
    for key in ("blockHash", "blockNumber", "transactionIndex"):
        same(f"unmined {key}", tx[key], None)
    same("canonical height", rpc("eth_blockNumber"), "0x0")
    same("canonical storage", rpc("eth_getStorageAt", LOG_CONTRACT, SLOT, "latest"), ZERO)
    same("canonical nonce", rpc("eth_getTransactionCount", SENDER, "latest"), "0x0")
    same("pool counts", rpc("txpool_status"), {"pending": "0x1", "queued": "0x0"})
    return (rpc("eth_getBlockByNumber", "latest", True), rpc("eth_getBlockReceipts", "latest"),
            rpc("eth_getBalance", SENDER, "latest"), rpc("eth_getProof", LOG_CONTRACT, [SLOT], "latest"),
            rpc("txpool_content"), tx)


def exercise(root, client, transcript, expected):
    head = expected[0]["hash"]
    [txid] = expected[0]["transactions"]
    with node(root, client, transcript) as rpc:
        empty = rpc("eth_getBlockByNumber", "pending", False)
        same("empty sample", empty["transactions"], [])
        same("empty receipt list", rpc("eth_getBlockReceipts", "pending"), [])
        same("admission", rpc("eth_sendRawTransaction", RAW), txid)
        initial = canonical(rpc, txid, head)
        same("parent", empty["parentHash"], initial[0]["hash"])
        begin = len(transcript)
        for q, answer in zip(queries("pending"), expected):
            if q[0] == RAW_BAL:
                rpc(*q, error=-32001)
            else:
                same(q[0], rpc(*q), answer)
        sample = transcript[begin:]
        # Reading the storage-changing contract through a speculative call
        # must not persist anything or populate canonical transaction indexes.
        read = {"from": SENDER, "to": LOG_CONTRACT, "input": "0x01"}
        same("pending read", rpc("eth_call", read, "pending"), WORD)
        same("canonical read", rpc("eth_call", read, "latest"), ZERO)
        same("repeated sample", rpc("eth_getBlockByNumber", "pending", True), expected[1])
        same("unchanged canonical state and pool", canonical(rpc, txid, head), initial)
        # The sample only becomes addressable by hash after an explicit commit.
        same("published sample", rpc("testing_commitBlockV1", ATTRS, [RAW], setup=True), head)
        same("canonicalized", rpc("eth_getBlockByHash", head, True), expected[1])
        same("pool after commit", rpc("txpool_status"), {"pending": "0x0", "queued": "0x0"})
        same("mined transaction", rpc("eth_getTransactionReceipt", txid)["blockHash"], head)
        following = rpc("eth_getBlockByNumber", "pending", False)
        same("new parent", following["parentHash"], head)
        same("new sample", following["transactions"], [])
        same("new sample number", following["number"], "0x2")
        same("head unchanged", rpc("eth_blockNumber"), "0x1")
        return sample


def differential(root, sample):
    # Geth's RPC getters can read different sources. Compare the actual
    # builder bytes separately and keep every RPC difference visible.
    proof = next(a["result"] for q, a in sample if q["method"] == "eth_getProof")
    same("proof account", proof["address"], LOG_CONTRACT)
    same("storage proof values", [s["value"] for s in proof["storageProof"]], ["0x2a", "0x2a", "0x0"])
    same("storage proof keys", [s["key"] for s in proof["storageProof"]], [SLOT, "0x1", ZERO])
    data = dict(genesis=genesis(), raw=RAW, proof=proof, requests=[q for q, _ in sample])
    direct, *responses = lines([root / "geth-reference"], [data])
    same("Geth response count", len(responses), len(sample))
    raw = ("debug_getRawHeader", "debug_getRawBlock", "debug_getRawReceipts")
    expected = {q["method"]: r["result"] for q, r in sample if q["method"] in raw}
    same("Geth miner data", direct, dict(expected, hash=sample[0][1]["result"]["hash"]))
    differences = []
    for (q, ours), theirs in zip(sample, responses):
        method = q["method"]
        if json.dumps(ours, sort_keys=True) == json.dumps(theirs, sort_keys=True):
            continue
        if method == "eth_getBlockByNumber":
            # Preserve and count Geth's three null fields. They conflict
            # with the pinned schema. All other fields must match.
            same(method, theirs["result"], dict(ours["result"], hash=None, miner=None, nonce=None))
            differences.append(f"{method} full={q['params'][1]} null hash/miner/nonce")
        elif method in (RAW_BAL, "eth_getProof", "debug_getRawBlock", "debug_getRawHeader"):
            code = -32601 if method == RAW_BAL else -32000
            same(method, theirs["error"]["code"], code)
            differences.append(f"{method} Geth error {code}")
        elif method == "debug_getRawReceipts":
            same(method, theirs["result"], [])
            differences.append(f"{method} Geth empty")
        elif method == "eth_feeHistory":
            # Keep the wire difference visible. Only normalize the two
            # numeric ratio arrays, never quantities or percentile rewards.
            result = theirs["result"]
            ratios = {}
            for key in ("gasUsedRatio", "blobGasUsedRatio"):
                require(all(type(x) in (int, float) for x in result[key]), f"non-numeric {key}")
                ratios[key] = [float(x) for x in result[key]]
            same(method, ours, dict(theirs, result=dict(result, **ratios)))
            differences.append(f"{method} {q['params']} equal values, ratio number formatting differs")
        elif method == "eth_estimateGas":
            differences.append(f"{method} C++ {ours['result']} Geth {theirs['result']}")
        else:
            same(method, ours, theirs)
    schema = validate(root, [(q, answer) for (q, _), answer in zip(sample, responses)])
    return dict(exact=len(sample)-len(differences), total=len(sample), differences=differences,
                schema_failures=[e.split()[0] for e in schema], sample_hash=direct["hash"],
                raw_block_header_receipts=True, verified_storage_proofs=len(proof["storageProof"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--api", type=Path, default=ROOT / ".cache/refs/execution-apis")
    parser.add_argument("--geth", type=Path, help="also compare the pinned Geth working tree offline")
    parser.add_argument("--strict-geth", action="store_true", help="fail on any Geth RPC difference")
    args = parser.parse_args()
    if args.strict_geth and not args.geth:
        parser.error("--strict-geth requires --geth")
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        compile_tools(root, args.api.resolve(), args.geth.resolve() if args.geth else None)
        (root / "genesis.json").write_text(json.dumps(genesis()))
        (root / "empty.rlp").write_bytes(b"")
        transcript = []
        oracle = reference(root, args.client.resolve(), transcript)
        sample = exercise(root, args.client.resolve(), transcript, oracle)
        errors = validate(root, transcript)
        require(not errors, "\n".join(errors))
        pins = reference_pins()
        report = dict(api=pins["ethereum/execution-apis"], schema_pairs=len(transcript),
                      pending_cases=len(sample), sample_hash=oracle[0]["hash"], isolated=True)
        if args.geth:
            report["geth"] = pins["ethereum/go-ethereum"]
            report["comparison"] = differential(root, sample)
        print(json.dumps(report, indent=2))
        if args.strict_geth and report["comparison"]["differences"]:
            return 1


if __name__ == "__main__":
    sys.exit(main())
