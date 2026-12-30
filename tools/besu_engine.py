#!/usr/bin/env python3
"""Replay Besu's pinned Engine acceptance JSON in isolated C++ nodes via stdio or authenticated HTTP."""
import argparse
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from besu_tests import diff
from upstream_vectors import read_blob, reference_pins

RESOURCES = "acceptance-tests/tests/src/acceptanceTest/resources"
ENGINE = RESOURCES + "/jsonrpc/engine"
COUNTS = {"paris": 9, "shanghai": 14, "cancun": 12, "prague": 18, "osaka": 26, "signed-division": 2}


def fixtures(repo, revision, suite):
    # Besu sorts by filename and reuses one node, except for the two signed
    # division workloads, which each start at the same fresh Prague genesis.
    division = suite == "signed-division"
    folder = f"{ENGINE}/{suite}"
    genesis = f"{RESOURCES}/dev/dev_prague.json" if division else folder + "/genesis.json"
    cases = folder if division else folder + "/test-cases"
    listing = subprocess.check_output(
        ["git", "-C", repo, "ls-tree", "-r", "--name-only", revision, "--", cases],
        text=True, env=dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL=""))
    paths = sorted(p for p in listing.splitlines() if p.endswith(".json"))
    if len(paths) != COUNTS[suite]:
        raise ValueError(f"{suite} expected {COUNTS[suite]} cases, found {len(paths)}")
    spec = json.loads(read_blob(repo, revision, genesis))
    cfg = spec["config"]
    if "chainID" in cfg:
        cfg["chainId"] = cfg.pop("chainID")
    if cfg.get("cancunTime") == 0:
        cfg.setdefault("shanghaiTime", 0)
    if "baseFeePerGas" in spec and spec["baseFeePerGas"] is None:
        del spec["baseFeePerGas"]
    for account in spec["alloc"].values():
        for slot, word in account.get("storage", {}).items():
            if re.fullmatch("[0-9a-fA-F]{64}", word):
                account["storage"][slot] = "0x" + word
    rows = [(Path(p).name, json.loads(read_blob(repo, revision, p))) for p in paths]
    return spec, ([[r] for r in rows] if division else [rows])


def rpc(proc, request):
    print(json.dumps(request), file=proc.stdin, flush=True)
    line = proc.stdout.readline()
    if not line:
        raise RuntimeError(f"client exited during {request['method']}")
    return json.loads(line)


def genesis_hash(rows):
    for _, row in rows:
        request = row["request"]
        if request["method"] == "eth_getBlockByNumber":
            return row["response"]["result"]["hash"]
        if request["method"].startswith("engine_forkchoiceUpdated"):
            return request["params"][0]["headBlockHash"]
        if request["method"].startswith("engine_newPayload"):
            return request["params"][0]["parentHash"]
    raise ValueError("no genesis anchor")


def block(call, key):
    return call(dict(jsonrpc="2.0", id=1, method="eth_getBlockByHash", params=[key, False]))["result"]


def controls(call, request):
    # Run only after the unmodified sequence. Each control changes one bit
    # of a known valid payload hash and leaves all signed bytes untouched.
    altered = deepcopy(request)
    payload = altered["params"][0]
    good = payload["blockHash"]
    bad = payload["blockHash"] = f"0x{int(good, 16) ^ 1:064x}"
    response = call(altered)["result"]
    # Besu's V2 overrides the Paris hash-mismatch status even for a V1 payload.
    expected = "INVALID_BLOCK_HASH" if request["method"] == "engine_newPayloadV1" else "INVALID"
    if (response["status"] != expected or response["latestValidHash"] is not None
            or block(call, bad) is not None):
        raise ValueError(f"altered payload hash accepted or stored at {bad}")
    stored = block(call, good)
    # Prague request 09 spells gasUsed with uppercase digits. Compare the
    # numeric input to the canonical quantity in the extra block lookup.
    if (not stored or stored["hash"] != good or stored["gasUsed"] != hex(int(payload["gasUsed"], 16))
            or any(stored[k] != payload[k] for k in ("stateRoot", "receiptsRoot", "parentHash"))):
        raise ValueError(f"stored payload mismatch at {good}")


def gas_limit_difference(actual, expected):
    # Diagnostic only. Compare the enclosing bundle as well as every payload
    # field other than the two differing fields. This still counts as a failure.
    a, b = deepcopy(actual), deepcopy(expected)

    def fields(body):
        result = body.get("result", {})
        return result.get("executionPayload", result) if isinstance(result, dict) else None

    got, want = fields(a), fields(b)
    if not isinstance(got, dict) or not isinstance(want, dict):
        return False
    for field in ("gasLimit", "blockHash"):
        if field not in got or field not in want or got.pop(field) == want.pop(field):
            return False
    return a == b


def without_error_data(response):
    if "error" not in response:
        return response
    error = response["error"].copy()
    error.pop("data", None)
    return dict(response, error=error)


def count_payload(method, result, counts):
    # Count only complete matches, including the exact signed transactions,
    # envelope fields and every byte of the commitments, proofs and blobs.
    counts[method.removeprefix("engine_")] += 1
    payload = result if method == "engine_getPayloadV1" else result["executionPayload"]
    for raw in payload["transactions"]:
        first = int(raw[2:4], 16)
        counts["legacy_txs" if first >= 0xc0 else f"type_{first}_txs"] += 1
    if "blobsBundle" in result:
        for field in ("blobs", "commitments", "proofs"):
            counts[field] += len(result["blobsBundle"][field])


def compare(call, rows, bind, counts):
    anchor = genesis_hash(rows)
    if not (genesis := block(call, anchor)) or genesis["hash"] != anchor or genesis["number"] != "0x0":
        raise ValueError(f"expected genesis {anchor}")
    counts["genesis"] += 1
    tokens, accepted = {}, []
    for name, row in rows:
        request, expected = row["request"], row["response"]
        method, params = request["method"], request["params"]
        if bind and method.startswith("engine_getPayloadV") and params[0] in tokens:
            request = dict(request, params=[tokens[params[0]], *params[1:]])
        if row.get("waitTime"):
            time.sleep(row["waitTime"] / 1000)
        actual = call(request)
        if bind and method.startswith("engine_forkchoiceUpdated"):
            old = expected.get("result", {}).get("payloadId")
            new = (actual.get("result") or {}).get("payloadId")
            if old and isinstance(new, str) and re.fullmatch("0x[0-9a-f]{16}", new):
                # Compare opaque handles by identity, preserving both null
                # and distinct IDs. No response fields besides this ID change.
                if tokens.get(old) == new or (old not in tokens and new not in tokens.values()):
                    tokens[old] = new
                    actual["result"]["payloadId"] = old
        if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
            reason = diff(actual, expected) or "different JSON types"
            detail = actual.get("error") or (actual.get("result") or {})
            if method.startswith("engine_getPayloadV") and gas_limit_difference(actual, expected):
                counts["gas_limit_hash_only"] += 1
                reason = "only gasLimit and blockHash differ"
            elif ("error" in actual and
                  json.dumps(without_error_data(actual), sort_keys=True) ==
                  json.dumps(without_error_data(expected), sort_keys=True)):
                # A different error message is a separate discrepancy, even
                # if the code agrees. All discrepancies still fail the row.
                counts["error_data_only"] += 1
            elif isinstance(detail, dict):
                detail = detail.get("payloadStatus", detail)
                error = detail.get("validationError") or detail.get("message")
                if error and error not in reason:
                    reason += " " + error
            print(f"{name} {reason[:260]}", file=sys.stderr)
            counts["failed"] += 1
        else:
            counts["passed"] += 1
            if method.startswith("engine_getPayloadV") and "result" in actual:
                count_payload(method, actual["result"], counts)
            if method.startswith("engine_newPayload") and expected.get("result", {}).get("status") == "VALID":
                accepted.append(request)
    for request in accepted:
        controls(call, request)
        counts["payload_controls"] += 1


@contextmanager
def driver(client, spec, options, jwt):
    # Keep a node alive through one ordered group, including repeated Osaka
    # payload handles. Never share pending transactions between groups.
    with tempfile.TemporaryDirectory() as folder:
        directory = Path(folder)
        if jwt:
            # Reuse the same isolated loopback server as the integration
            # suite. Post whole envelopes to preserve the fixture IDs.
            from engine import start
            with start(directory, client, spec, options, keep_alive=True) as server:
                yield lambda request: server.post(json.dumps(request))
            return
        config, chain = directory / "genesis.json", directory / "empty.rlp"
        config.write_text(json.dumps(spec))
        chain.touch()
        command = [client, "rpc-fixtures", config, chain, "--builder", *options]
        with subprocess.Popen(command, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            yield lambda request: rpc(proc, request)
            proc.stdin.close()
            if proc.wait():
                raise RuntimeError("fixture driver failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", type=Path)
    parser.add_argument("--besu", type=Path, default=Path(".cache/refs/besu"))
    parser.add_argument("--jwt", action="store_true",
                        help="run each group through a fresh JWT-authenticated loopback server")
    parser.add_argument("--suite", choices=COUNTS, help="default: all six suites")
    parser.add_argument("--bind-payload-ids", action="store_true",
                        help="use returned payload handles for subsequent getPayload requests")
    parser.add_argument("--builder-gas-limit", type=int, metavar="N",
                        help="set the client's proposal target (Besu's test harness uses 60000000)")
    args = parser.parse_args()
    if args.builder_gas_limit is not None and not 5000 <= args.builder_gas_limit <= 2**63 - 1:
        parser.error("--builder-gas-limit must be between 5000 and 9223372036854775807")
    revision = reference_pins()["besu-eth/besu"]
    results = {}
    client = args.client.resolve(strict=True)
    if args.jwt:
        if not __debug__:
            parser.error("--jwt requires assertions for HTTP checks")
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    options = []
    if args.builder_gas_limit is not None:
        options.extend(["--builder-gas-limit", str(args.builder_gas_limit)])
    for suite in [args.suite] if args.suite else COUNTS:
        spec, groups = fixtures(args.besu, revision, suite)
        counts = results[suite] = Counter()
        for rows in groups:
            with driver(client, spec, options, args.jwt) as call:
                compare(call, rows, args.bind_payload_ids, counts)
    totals = sum(results.values(), Counter())
    summary = dict(besu=revision, bind_payload_ids=args.bind_payload_ids, suites=results, totals=totals)
    if args.builder_gas_limit is not None:
        summary["builder_gas_limit"] = args.builder_gas_limit
    if args.jwt:
        summary["transport"] = "jwt-http"
    print(json.dumps(summary, indent=2))
    return int(any(row["failed"] for row in results.values()))


if __name__ == "__main__":
    sys.exit(main())
