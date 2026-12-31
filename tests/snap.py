"""Prove and import a multi-page Snap pivot from a live loopback EL.

Run with the RLPx helper built from this tree and the pinned Geth checkout.
The proxy injects invalid range, bytecode and BAL answers before a healthy peer is
allowed to finish the sync. No test-only execution or RPC paths are enabled.
"""
import argparse
from base64 import b64decode, b64encode
import json
from pathlib import Path
import select
import shlex
import socket
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import parse_qs, urlsplit

from ancestor import change
from engine import SENDER, TO, ZERO, extended_genesis, fc, start
from peer_packets import code_rows, data, encode, group, integer, packet, send, take
from wallet import DEV_FILE, DYNAMIC

HEIGHT = 384
PIVOT = HEIGHT - 64
BASE = PIVOT - 32
ACTIVATION = PIVOT - 60
HISTORY = 256
CONTRACT = "0x" + "d4" * 20
CREATED = "0xf2e246bb76df876cef8b38ae84130f4f55de395b"
FAULTS = ("wrong-bal", "shifted-bal", "wrapped-bal", "extra-bal", "gap", "proof", "code",
          "code-order", "code-duplicate", "code-placeholder", "storage")
MODES = (*FAULTS, "clean", "legacy", "missing", "old-root", "before", "cross", "bad-state",
         "snap-one", "no-state", "no-code", "sibling", "split", "repair", "sparse-bal", "empty-bal",
         "sparse-code", "short-code", "v1-code", "sparse-both", "split-storage", "empty-storage",
         "split-accounts")


def account_fields(request):
    _, _, fields = take(take(request)[1])  # skip request ID
    _, state, rest = take(fields)
    _, origin, _ = take(rest)
    return state, origin, fields


def storage_fields(request):
    _, packet, _ = take(request)
    _, _, fields = take(packet)
    _, _, rest = take(fields)  # state root
    _, _, rest = take(rest)  # account hashes
    _, origin, _ = take(rest)
    return fields, origin


def omit_second(entries):
    first, _, rest = take(entries)
    _, _, rest = take(rest)
    assert rest, "expected a range with interior leaves"
    return group(first, rest)


def inject(code, response, mode):
    _, fields, _ = take(response)
    request_id, _, fields = take(fields)
    raw, entries, proof = take(fields)
    if code == 8:
        if mode in ("sparse-bal", "sparse-both"):
            token, rows = code_rows(response)
            assert len(rows) == 32
            for index in (0, 12, 31):
                rows[index] = encode(b"")
            return group(token, group(*rows))
        if mode == "empty-bal":
            return group(request_id, group())
        first, _, rest = take(entries)
        if mode == "wrong-bal":
            return response[:-1] + bytes([response[-1] ^ 1])
        if mode == "wrapped-bal":
            return group(request_id, group(encode(first), rest))
        if mode == "extra-bal":
            return group(request_id, group(entries, first))
        if mode == "shifted-bal":
            return group(request_id, omit_second(entries))
        if mode == "missing":
            _, _, tail = take(rest)
            return group(request_id, group(first, encode(b""), tail))
        if mode == "split":
            return group(request_id, group(first))
    if mode in ("old-root", "no-state") and code == 0:
        return group(request_id, group(), group())
    if mode == "gap" and code == 0:
        return group(request_id, omit_second(entries), proof)
    if mode == "proof" and code == 0:
        # Keep wire encoding and both boundary leaves intact.
        _, nodes, _ = take(proof)
        root, _, rest = take(nodes)
        damaged = root[:-1] + bytes([root[-1] ^ 1])
        return group(request_id, raw, group(damaged, rest))
    if mode in ("sparse-code", "sparse-both") and code == 4:
        # Withhold the first, middle and last codes. The exact retry
        # contains at most three entries, so the same rule declines it.
        token, rows = code_rows(response)
        holes = (0, len(rows) // 2, len(rows) - 1)
        return group(token, group(*(row for i, row in enumerate(rows) if i not in holes)))
    if mode == "short-code" and code == 4:
        return group(request_id, group(take(entries)[0]))
    if mode == "code" and code == 4:
        return response[:-1] + bytes([response[-1] ^ 1])
    if mode in ("code-order", "code-duplicate") and code == 4:
        first, _, rest = take(entries)
        second, _, tail = take(rest)
        return group(request_id, group(second if mode == "code-order" else first, first, tail))
    if mode == "code-placeholder" and code == 4:
        _, _, rest = take(entries)
        return group(request_id, group(encode(b""), rest))
    if mode == "no-code" and code == 4:
        return group(request_id, group())
    if mode == "empty-storage" and code == 2:
        return group(request_id, group(), group())
    if mode == "storage" and code == 2 and proof != group():
        # In a multi-account reply only the final range can be partial.
        prior = b""
        while entries:
            row, slots, rest = take(entries)
            if not rest:
                return group(request_id, group(prior, omit_second(slots)), proof)
            prior += row
            entries = rest
    return response


def proxy(directory, helper):
    # Each enode uses the same loopback endpoint with a distinct discovery
    # port. Discovery is disabled. The port identifies the fault to inject.
    url, flags = sys.argv[1:]
    assert urlsplit(url).hostname == "127.0.0.1"
    index = int(parse_qs(urlsplit(url).query)["discport"][0]) - 30000
    mode = MODES[index]
    assert flags == ("--mux-one" if mode == "snap-one" else "--mux")
    if mode in ("legacy", "v1-code"):
        flags = "--mux-one"
    if mode == "repair":
        with (directory / "repair-sessions").open("a") as sessions:
            print(url, file=sessions)
    if mode in ("bad-state", "sibling"):
        altered = json.loads((directory / "branch").read_text())
        requests = [(data(new), data(old)) for old, new, _, _ in altered]
        headers = [(data(old), data(new)) for _, _, old, new in altered]
    node = socket.socket(fileno=0)
    parent, child = socket.socketpair()
    pending = {}
    retry_codes = None
    declined_account = False
    checked_codes = directory / f"{mode}-codes"
    bodies = 0
    # A short reply makes the number of interrupted sessions independent
    # of the downloader's own batch size.
    short = directory / "short-body"
    limit = int(short.read_text()) if mode == "snap-one" and short.exists() else None
    probed = False
    with node, parent, child, subprocess.Popen([helper, url, flags], stdin=child, stdout=child) as peer:
        child.close()
        try:
            while True:
                for sock in select.select([node, parent], [], [])[0]:
                    code, raw = packet(sock)
                    original = raw
                    if mode in ("bad-state", "sibling"):
                        if sock is node and code in (3, 5, 0x28):
                            for new, old in requests:
                                raw = raw.replace(new, old)
                        if sock is parent and code == 4:
                            for old, new in headers:
                                raw = raw.replace(old, new)
                    if sock is node:
                        if mode == "legacy" and code == 3 and not probed:
                            # Besu asks for our advertised head before answering our requests.
                            identity = (directory / "genesis-hash").read_bytes()
                            header = (directory / "genesis-header").read_bytes()
                            for i, (origin, count, expected) in enumerate((
                                (encode(identity), 1, header), (integer(0), 128, header),
                                (integer(1), 1, b""), (encode(bytes(32)), 1, b""),
                                (encode(identity), 0, b""),
                            )):
                                token = integer(1000 + i)
                                params = group(origin, integer(count), integer(0), integer(i % 2))
                                send(node, 3, group(token, params))
                                assert packet(node) == (4, group(token, group(expected)))
                            (directory / "head-checked").touch()
                            probed = True
                        if code == 5 and (directory / "interrupt").exists():
                            bodies += 1
                            if bodies == (1 if limit == 0 else 2):
                                if mode == "split-accounts":
                                    (directory / "account-bodies").touch()
                                (directory / "waiting").touch()
                                node.recv(1)
                                return
                        if code == 0x28:
                            assert mode not in ("legacy", "snap-one", "before", "v1-code")
                        if code in (0x20, 0x22, 0x24, 0x28):
                            pending[code + 1] = original
                        send(parent, code, raw)
                        continue
                    if mode == "clean" and code in (0x21, 6):
                        gate = directory / ("hold-range" if code == 0x21 else "hold-body")
                        if gate.exists():
                            gate.with_suffix(".ready").touch()
                            deadline = time.monotonic() + 6
                            while gate.exists():
                                assert time.monotonic() < deadline, "waiting for updated fork choice"
                                time.sleep(0.01)
                    if code == 254:
                        assert raw[1] == (1 if mode in ("legacy", "snap-one", "v1-code") else 2)
                    if code == 6 and limit:
                        token, rows = code_rows(raw)
                        assert len(rows) >= limit
                        raw = group(token, group(*rows[:limit]))
                    if code in pending:
                        request = pending.pop(code)
                        kind = code - 0x21
                        action = mode
                        if mode == "gap" and kind == 8 and not (directory / "split").exists():
                            action = "split"
                        if mode == "old-root" and (directory / mode).exists():
                            action = "clean"
                        if mode == "split-storage" and kind == 2 and any(storage_fields(request)[1]):
                            action = "empty-storage"
                        if mode == "split-accounts" and kind == 0 and not declined_account:
                            if any(account_fields(request)[1]):
                                declined_account = True
                                action = "no-state"
                        changed = inject(kind, raw, action)
                        if kind == 4 and mode in ("legacy", "cross") and not checked_codes.exists():
                            _, hashes = code_rows(request)
                            if retry_codes is None:
                                # Omit the first and third entries and truncate the remainder.
                                token, codes = code_rows(raw)
                                assert len(hashes) == len(codes) >= 5
                                changed = group(token, group(codes[1], codes[3]))
                                retry_codes = [hashes[0], hashes[2], *hashes[4:]]
                            else:
                                assert hashes == retry_codes, "retry only missing bytecodes"
                                checked_codes.touch()
                        if changed != raw:
                            (directory / action).touch()
                        if kind in (0, 2, 8) or (kind == 4 and (directory / "track-code").exists()):
                            record = dict(code=kind, mode=mode, request=b64encode(request).decode(),
                                          response=b64encode(changed).decode(),
                                          invalid=action in FAULTS and changed != raw)
                            with (directory / "ranges").open("a") as log:
                                print(json.dumps(record), file=log)
                        raw = changed
                    send(node, code, raw)
        except (EOFError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            peer.terminate()


def grow(source, gas_limit, tip=None):
    parent = source("eth_getBlockByNumber", "latest", False)["hash"]
    # Deploy a contract, set, delete and rewrite its storage during the
    # access-list window. Each block also credits the withdrawal address.
    calls = [(None, "0x666000356000550060005260076019f3"),
             (CREATED, "0x" + "ab" * 32), (CREATED, ZERO), (CREATED, "0x" + "cd" * 32)]
    for number in range(1, HEIGHT + 1):
        modern = number >= ACTIVATION
        method = "engine_forkchoiceUpdatedV4" if modern else "engine_forkchoiceUpdatedV3"
        i = number - BASE - 1
        if 0 <= i < len(calls):
            source(method, fc(parent), None)
            to, data = calls[i]
            tx = dict(DYNAMIC, to=to, input=data, value="0x0", nonce=hex(i), gas="0x600000")
            txid = source("eth_sendTransaction", tx)
        withdrawal = dict(index=hex(number), validatorIndex="0x1", address=TO, amount=hex(number))
        attrs = dict(timestamp=hex(number * 12), prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[withdrawal])
        if modern:
            attrs.update(slotNumber=hex(number), targetGasLimit=gas_limit)
        choice = source(method, fc(parent), attrs)
        proposal = source("engine_getPayloadV6" if modern else "engine_getPayloadV5", choice["payloadId"])
        payload = proposal["executionPayload"]
        if 0 <= i < len(calls):
            assert len(payload["transactions"]) == 1, (number, source("txpool_status"))
        submit = "engine_newPayloadV5" if modern else "engine_newPayloadV4"
        assert source(submit, payload, [], ZERO, proposal["executionRequests"])["status"] == "VALID"
        parent = payload["blockHash"]
        if 0 <= i < len(calls):
            source(method, fc(parent), None)
            receipt = source("eth_getTransactionReceipt", txid)
            assert receipt["status"] == "0x1", receipt
            if not i:
                assert receipt["contractAddress"] == CREATED, receipt
    assert source(method, fc(parent), None)["payloadStatus"]["status"] == "VALID"
    assert source("eth_getCode", CREATED, "latest") == "0x60003560005500"
    assert source("eth_getStorageAt", CREATED, "0x0", hex(BASE + 3)) == ZERO
    assert source("eth_getStorageAt", CREATED, "0x0", "latest") == "0x" + "cd" * 32
    if tip is not None:
        tip.extend([payload, [], ZERO, proposal["executionRequests"]])
    return parent


def moving_choice(source, root, client, genesis, options, tip):
    """Pin two different network phases while the CL reports newer heads."""
    method = "engine_forkchoiceUpdatedV4"

    def update(target, height):
        block = source("eth_getBlockByNumber", hex(height), False)
        reply = target(method, fc(block["hash"]), None)
        assert reply["payloadStatus"]["status"] == "SYNCING", reply
        return block

    for rewind in (False, True):
        folder = root / ("retarget-rewind" if rewind else "retarget-forward")
        folder.mkdir()
        first = HEIGHT if rewind else HEIGHT - 4
        last = HEIGHT - 6 if rewind else HEIGHT
        gates = [root / "hold-range", root / "hold-body"]
        for gate in gates:
            gate.with_suffix(".ready").unlink(missing_ok=True)
            gate.touch()
        with start(folder, client, genesis, options) as target:
            update(target, first)
            deadline = time.monotonic() + 30
            for index, gate in enumerate(gates):
                while not gate.with_suffix(".ready").exists():
                    assert time.monotonic() < deadline, "missing Snap/2 reply"
                    time.sleep(0.01)
                assert target("eth_blockNumber") == "0x0"
                if index and not rewind:
                    # The newest block is available from the CL before its parent.
                    pending = target("engine_newPayloadV5", *tip)
                    assert pending["status"] in ("SYNCING", "ACCEPTED"), pending
                block = update(target, last if index else first + (-2 if rewind else 2))
                gate.unlink()
            while target("eth_blockNumber") != hex(last):
                assert time.monotonic() < deadline, "changing forkchoice stalled bootstrap"
                time.sleep(0.05)
            caps = target("eth_capabilities")
            # A descendant preserves the original pivot. An older target
            # must select its own pivot and never publish the stale one.
            assert caps["state"]["oldestBlock"] == hex(min(first, last) - 64), caps
            assert target("eth_getBlockByNumber", "latest", False) == block
            assert target("eth_syncing") is False
            assert target("eth_getBlockReceipts", "latest") == source("eth_getBlockReceipts", hex(last))
    print("Snap retained its pivot across two head advances and rejected a stale pivot after rewind")


def shifted_restart(source, root, client, genesis, options, enode, peers, head, oracle):
    """Interrupt a Snap/2 download, then restart with a newer fork choice."""
    folder, sibling = root / "shifted", root / "shifted-sibling"
    folder.mkdir()
    transcript = root / "ranges"
    gap = 8
    method = "engine_forkchoiceUpdatedV4"

    def provider(mode):
        peers.write_text(f"{enode}?discport={30000 + MODES.index(mode)}\n")

    def records(offset):
        with transcript.open("rb") as stream:
            stream.seek(offset)
            return stream.read().splitlines()

    def traffic(offset):
        return [json.loads(line) for line in records(offset)]

    def requested(record):
        assert record["code"] == 8, record["code"]
        return code_rows(b64decode(record["request"]))[1]

    def interrupt(height):
        old = source("eth_getBlockByNumber", hex(height), False)["hash"]
        (root / "waiting").unlink(missing_ok=True)
        (root / "interrupt").touch()
        with start(folder, client, genesis, options) as target:
            target(method, fc(old), None)
            until = time.monotonic() + 30
            while not (root / "waiting").exists():
                assert time.monotonic() < until, "waiting for interrupted body download"
                time.sleep(0.02)
            assert target("eth_blockNumber") == "0x0"
            assert target("eth_getBlockByNumber", hex(height - 64), False) is None
        (root / "interrupt").unlink()

    provider("clean")
    beginning = transcript.stat().st_size
    (root / "track-code").touch()
    interrupt(HEIGHT - gap)
    # Resume at 378 and 380. The first two-hash request returns only the first
    # BAL. Both original request boundaries must survive the next restart.
    extension = [encode(data(source("eth_getBlockByNumber", hex(n), False)["hash"]))
                 for n in range(PIVOT - gap + 1, PIVOT + 1)]
    for mode, delta, expected in (("split", 2, [extension[:2], extension[1:2]]),
                                  ("clean", 4, [extension[2:4]])):
        provider(mode)
        offset = transcript.stat().st_size
        interrupt(HEIGHT - gap + delta)
        batches = [requested(row) for row in traffic(offset)]
        assert batches == expected, (delta, [len(batch) for batch in batches])
    shutil.copytree(folder, sibling)
    extension_fork = root / "shifted-extension-fork"
    shutil.copytree(folder, extension_fork)
    fallback = root / "shifted-fallback"
    shutil.copytree(folder, fallback)
    damaged = root / "shifted-damaged"
    shutil.copytree(folder, damaged)
    # Damage the second item in a two-BAL cached reply. Keep its RLP and
    # first item valid to exercise all-or-nothing packet admission.
    staged, = [row for row in traffic(beginning) if row["code"] == 8 and requested(row) == extension[2:4]]
    _, envelope, _ = take(b64decode(staged["response"]))
    _, _, fields = take(envelope)
    entry, = [f for f in (damaged / "snap").glob("*/8-*") if f.read_bytes() == fields]
    entry.write_bytes(fields[:-1] + bytes([fields[-1] ^ 1]))
    offset = transcript.stat().st_size
    extra = extension[4:]
    # A bad suffix must fail before any recovered state or receipts are published.
    provider("wrong-bal")
    with start(folder, client, genesis, options) as target:
        target(method, fc(head), None)
        until = time.monotonic() + 30
        while len(records(offset)) < 3:
            assert time.monotonic() < until, "failed extension was not retried"
            time.sleep(0.05)
        assert target("eth_blockNumber") == "0x0"
        assert target("eth_getBlockByNumber", hex(PIVOT), False) is None
        assert target("eth_getCode", CREATED, "latest") == "0x"
    failures = traffic(offset)
    assert len(failures) >= 3 and all(row["invalid"] for row in failures)
    retried = [requested(row) for row in failures]
    assert retried == [extra] * len(retried), [len(batch) for batch in retried]
    provider("clean")
    offset = transcript.stat().st_size
    with start(folder, client, genesis, options) as target:
        target(method, fc(head), None)
        until = time.monotonic() + 30
        while target("eth_blockNumber") != hex(HEIGHT):
            assert time.monotonic() < until, "shifted resume stalled"
            time.sleep(0.02)
        assert target("eth_capabilities")["state"]["oldestBlock"] == hex(PIVOT)
        assert target("eth_getBlockByNumber", "latest", False)["hash"] == head
        assert target("eth_getStorageAt", CREATED, "0x0", hex(PIVOT)) == source(
            "eth_getStorageAt", CREATED, "0x0", hex(PIVOT))
        for n in range(BASE - gap + 1, PIVOT + 1):
            assert target("debug_getRawBlockAccessList", hex(n)) == source("debug_getRawBlockAccessList", hex(n))
    resumed = traffic(offset)
    assert len(resumed) == 1 and requested(resumed[0]) == extra
    assert not list((folder / "snap").glob("*/*")), "installed snapshot left its staged replies"

    # Verify the first download and its extension as a single range with
    # the independent Geth wire decoders and EIP-7928 commitments.
    blocks = [source("eth_getBlockByNumber", hex(n), False) for n in range(BASE - gap, PIVOT + 1)]
    hashes = {b["hash"]: b["blockAccessListHash"] for b in blocks[1:]}
    wire = b"\n".join(line for line in records(beginning) if json.loads(line)["code"] != 4)
    subprocess.run([oracle, blocks[0]["stateRoot"], json.dumps(hashes)], input=wire, check=True)

    # A damaged local reply must not force a reconnect or affect the valid
    # prefix. The same peer should supply the exact bad batch, then the tail.
    provider("repair")
    offset = transcript.stat().st_size
    with start(damaged, client, genesis, options) as target:
        target(method, fc(head), None)
        until = time.monotonic() + 30
        while target("eth_blockNumber") != hex(HEIGHT):
            assert time.monotonic() < until, "local BAL recovery stalled"
            time.sleep(0.02)
        assert target("eth_getBlockByNumber", "latest", False)["hash"] == head
        for n in range(BASE - gap + 1, PIVOT + 1):
            assert target("debug_getRawBlockAccessList", hex(n)) == source("debug_getRawBlockAccessList", hex(n))
    assert len((root / "repair-sessions").read_text().splitlines()) == 1, "healthy peer was dropped"
    assert [requested(packet) for packet in traffic(offset)] == [extension[2:4], extra]
    assert not list((damaged / "snap").glob("*/*"))

    # Unlike an invalid commitment, an unavailable suffix permits direct
    # proofs at the *new* pivot. No part of the old BAL window is installed.
    provider("missing")
    offset = transcript.stat().st_size
    with start(fallback, client, genesis, options) as target:
        target(method, fc(head), None)
        until = time.monotonic() + 30
        while target("eth_blockNumber") != hex(HEIGHT):
            assert time.monotonic() < until, "missing extension blocked direct pivot"
            time.sleep(0.02)
        assert target("eth_capabilities")["state"]["oldestBlock"] == hex(PIVOT)
        assert target("eth_getBlockByNumber", "latest", False)["hash"] == head
        for n in (BASE, PIVOT - gap, PIVOT):
            target("debug_getRawBlockAccessList", hex(n), error=4444)
    packets = traffic(offset)
    assert requested(packets[0]) == extra and {p["code"] for p in packets[1:]} == {0, 2, 4}
    assert not list((fallback / "snap").glob("*/*"))

    # Preserve all state roots but fork at the original pivot, then inside
    # the extension. Only the second branch shares a usable BAL prefix.
    for replica, fork in ((sibling, PIVOT - gap), (extension_fork, PIVOT - gap + 3)):
        altered = []
        for n in range(fork, HEIGHT + 1):
            block = source("eth_getBlockByNumber", hex(n), False)
            header = source("debug_getRawHeader", block["hash"])
            mutation = (0, "parentHash", altered[-1][1]) if altered else (13, "prevRandao", "0x" + "42" * 32)
            changed, raw = change(source, ({}, data(header)), *mutation)
            altered.append((block["hash"], changed["blockHash"], header, "0x" + raw.hex()))
        (root / "branch").write_text(json.dumps(altered))
        provider("sibling")
        offset = transcript.stat().st_size
        with start(replica, client, genesis, options) as target:
            target(method, fc(altered[-1][1]), None)
            until = time.monotonic() + 30
            while target("eth_blockNumber") != hex(HEIGHT):
                assert time.monotonic() < until, "sibling branch stalled"
                time.sleep(0.02)
            assert target("eth_getBlockByNumber", "latest", False)["hash"] == altered[-1][1]
            assert target("eth_getBlockByHash", altered[0][0], False) is None
            if replica == sibling:
                target("debug_getRawBlockAccessList", hex(BASE), error=4444)
            else:
                method_name = "debug_getRawBlockAccessList"
                assert target(method_name, hex(BASE)) == source(method_name, hex(BASE))
        packets = traffic(offset)
        if replica == sibling:
            assert len(requested(packets[0])) == 32 and {p["code"] for p in packets} == {0, 2, 4, 8}
        else:
            # All six replacement hashes include the changed parent chain.
            suffix = [encode(data(row[1])) for row in altered[:PIVOT - fork + 1]]
            assert [requested(packet) for packet in packets] == [suffix]
    (root / "track-code").unlink()
    print("Snap/2 resumed with three interruptions, short BALs, local repair and two alternate branches")


def bad_intermediate_root(source, root, client, genesis, options, *,
                          first=PIVOT - 1, height=HEIGHT, staged=None):
    # Alter one *intermediate* state commitment, rehashing its descendants
    # while leaving every access list and the final pivot root untouched.
    # A downloader checking just the BAL hashes and final root would accept.
    altered = []
    for n in range(first, height + 1):
        old = source("eth_getBlockByNumber", hex(n), False)["hash"]
        header = source("debug_getRawHeader", old)
        mutation = (0, "parentHash", altered[-1][1]) if altered else (3, "stateRoot", ZERO)
        updated, raw = change(source, ({}, data(header)), *mutation)
        altered.append((old, updated["blockHash"], header, "0x" + raw.hex()))
    (root / "branch").write_text(json.dumps(altered))
    case = root / "bad-state"
    if staged is None:
        case.mkdir()
    else:
        shutil.copytree(staged, case)
    log, wrapper = case / "errors", case / "capture"
    wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(str(client))} "$@" 2>{shlex.quote(str(log))}\n')
    wrapper.chmod(0o700)
    with start(case, wrapper, genesis, options) as target:
        target("engine_forkchoiceUpdatedV4", fc(altered[-1][1]), None)
        deadline = time.monotonic() + 20
        while "snapshot access list state root mismatch" not in log.read_text():
            assert time.monotonic() < deadline, log.read_text()[-1200:]
            time.sleep(0.05)
        assert target("eth_blockNumber") == "0x0"
        assert target("eth_getBlockByHash", altered[1][1], False) is None
        assert target("eth_getCode", CREATED, "latest") == "0x"
    print("Rejected mismatched intermediate state root with valid BAL hashes and final root")


def repair_ranges(root, client, genesis, options, head, peers, enode, damaged):
    # Omit an interior account. Append garbage *after* a complete storage
    # trie, so retry must start from the original account and storage cursor.
    pages = damaged / "snap"
    account = max(pages.glob("*/0-*"), key=lambda p: p.stat().st_size)
    storage = next(p for p in pages.glob("*/2-*") if take(p.read_bytes())[2] == group())
    expected = {0: account.read_bytes(), 2: storage.read_bytes()}
    _, rows, proof = take(expected[0])
    account.write_bytes(omit_second(rows) + proof)
    _, ranges, proof = take(expected[2])
    storage.write_bytes(group(ranges, group()) + proof)

    sessions, transcript = root / "repair-sessions", root / "ranges"
    (root / "track-code").touch()
    peers.write_text(f"{enode}?discport={30000 + MODES.index('repair')}\n")
    before = transcript.stat().st_size
    with start(damaged, client, genesis, options, keep_alive=True) as target:
        target("engine_forkchoiceUpdatedV4", fc(head), None)
        deadline = time.monotonic() + 30
        while target("eth_blockNumber") != hex(HEIGHT):
            assert time.monotonic() < deadline, "damaged proof recovery stalled"
            time.sleep(0.05)
        assert target("eth_getBlockByNumber", "latest", False)["hash"] == head
        assert target("eth_capabilities")["state"]["oldestBlock"] == hex(PIVOT)
    assert len(sessions.read_text().splitlines()) == 1, "local proof damage dropped a healthy peer"
    sessions.unlink()
    (root / "track-code").unlink()
    with transcript.open("rb") as reader:
        reader.seek(before)
        for line in reader:
            reply = json.loads(line)
            _, fields, _ = take(b64decode(reply["response"]))
            assert take(fields)[2] == expected.pop(reply["code"])
    assert not expected and not list(pages.glob("*/*"))
    print("Repaired only the damaged account and storage pages on the same Snap session")


def recover_snap_one(source, root, client, genesis, head, peers, wrapper, helper, repeat=False):
    # The remote offers both versions. Only the downloader pins Snap/1.
    staged, full = root / "snap-one-staged", root / "snap-one-full"
    previous = source("eth_getBlockByNumber", hex(HEIGHT - 1), False)["hash"]
    options = ["--sync", "snap", "--snap-version", "1", "--peers", peers, "--transport", wrapper]
    full_options = ["--gossip", "--peers", peers, "--transport", helper]
    staged.mkdir()
    waiting, ranges = root / "waiting", root / "ranges"
    interrupted = root / "interrupt"
    interrupted.touch()
    prior = ranges.stat().st_size
    progress = [0, 0, *range(8, 129, 8)] if repeat else [64, 128]
    short = root / "short-body"
    for i, expected in enumerate(progress):
        if repeat:
            short.write_text("8" if expected else "0")
        waiting.unlink(missing_ok=True)
        with start(staged, client, genesis, options, kill_on_exit=repeat) as target:
            target("engine_forkchoiceUpdatedV4", fc(previous), None)
            deadline = time.monotonic() + 30
            while not waiting.exists():
                assert time.monotonic() < deadline, "waiting for interrupted Snap/1 download"
                time.sleep(0.05)
            assert target("eth_blockNumber") == "0x0"
            assert len(list((staged / "blocks").glob("*.rlp"))) == expected
        if i == 0:
            assert ranges.stat().st_size > prior
            prior = ranges.stat().st_size
        else:
            assert ranges.stat().st_size == prior
    interrupted.unlink()
    short.unlink(missing_ok=True)

    # A truncated block and a valid RLP envelope with the wrong withdrawal.
    originals = {}
    for number in (17, 99):
        block = source("eth_getBlockByNumber", hex(number), False)
        path = staged / "blocks" / (block["hash"] + ".rlp")
        raw = originals[path.name] = path.read_bytes()
        path.write_bytes(raw[:20] if number == 17 else raw[:-1] + bytes([raw[-1] ^ 1]))
    shutil.copytree(staged, full)
    for directory, flags, prefix in ((full, full_options, 16), (staged, options, 0)):
        with start(directory, client, genesis, flags) as target:
            assert target("eth_blockNumber") == hex(prefix)
            # The second fork choice opens an ordinary ETH connection
            # after the pivot. The proxy accepts only a Snap/1 offer.
            for height, block in ((HEIGHT - 1, previous), (HEIGHT, head)):
                target("engine_forkchoiceUpdatedV4", fc(block), None)
                deadline = time.monotonic() + 30
                while target("eth_blockNumber") != hex(height):
                    assert time.monotonic() < deadline, ("stalled recovery", directory, height)
                    time.sleep(0.05)
                assert target("eth_getBlockByNumber", "latest", False)["hash"] == block
            assert target("eth_getBlockByNumber", "latest", False) == source("eth_getBlockByNumber", "latest", False)
            assert target("eth_getBalance", TO, "latest") == source("eth_getBalance", TO, "latest")
            for name, raw in originals.items():
                assert (directory / "blocks" / name).read_bytes() == raw
    # Reopen at the verified head and negotiate a persistent outbound
    # session through the same Snap/1-only proxy.
    with start(staged, client, genesis, [*options, "--gossip"]) as target:
        deadline = time.monotonic() + 10
        while target("net_peerCount") != "0x1":
            assert time.monotonic() < deadline, "Snap/1 gossip reconnect stalled"
            time.sleep(0.05)
        assert target("eth_blockNumber") == hex(HEIGHT)
    assert ranges.stat().st_size == prior
    print(f"{len(progress)} Snap/1 interruptions, cached range reuse and damaged body recovery in both modes passed")


def pivot_reorg(source, root, client, genesis, helper, peers, staged, trimmed, original):
    """The Snap pivot is 320. Rewind and fork at 300 with finality at 298."""
    choice = "engine_forkchoiceUpdatedV4"
    payload = "engine_newPayloadV5"
    options = ["--sync", "snap", "--peers", peers, "--transport", helper]
    peers.write_text(source("admin_nodeInfo")["enode"] + "\n")

    def at(rpc, tag):
        return rpc("eth_getBlockByNumber", tag, False)["hash"]

    def wait(rpc):
        deadline = time.monotonic() + 30
        while rpc("eth_syncing") is not False:
            assert time.monotonic() < deadline, rpc("eth_syncing")
            time.sleep(0.02)

    def fork(parent, number):
        withdrawal = dict(index=hex(number), validatorIndex="0x1", address=TO, amount="0x1234")
        attrs = dict(timestamp=hex(number * 12), prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[withdrawal], slotNumber=hex(number),
                     targetGasLimit=genesis["gasLimit"])
        proposal = source("engine_getPayloadV6", source(choice, fc(parent), attrs)["payloadId"])
        args = [proposal["executionPayload"], [], ZERO, proposal["executionRequests"]]
        assert source(payload, *args)["status"] == "VALID"
        return args[0]["blockHash"], args

    early, final, common = [at(source, hex(n)) for n in (296, 298, 300)]
    with start(trimmed, client, genesis, options) as target:
        target(choice, fc(common), None, error=-38006)
        assert at(target, "latest") == original
    with start(staged, client, genesis, options) as target:
        assert target(choice, fc(original, final), None)["payloadStatus"]["status"] == "VALID"
    rewind, peer, invalid = root / "rewind", root / "peer-reorg", root / "invalid-reorg"
    for directory in (rewind, peer, invalid):
        shutil.copytree(staged, directory)

    # Force failure at the final publication after verified batches committed.
    # The prior head, checkpoints, query limits and payloads must remain intact.
    db = rewind / "chain.sqlite"
    with sqlite3.connect(db) as c:
        c.execute("""CREATE TRIGGER fail_publication BEFORE DELETE ON kv
                     WHEN old.k=CAST('snapshot' AS BLOB)
                     BEGIN SELECT RAISE(ABORT,'forced publication failure'); END""")
    c.close()
    log, capture = rewind / "errors", rewind / "capture"
    capture.write_text(f'#!/bin/sh\nexec {shlex.quote(str(client))} "$@" 2>{shlex.quote(str(log))}\n')
    capture.chmod(0o700)
    with start(rewind, capture, genesis, options) as target:
        assert target(choice, fc(common, final), None)["payloadStatus"]["status"] == "SYNCING"
        deadline = time.monotonic() + 30
        while "forced publication failure" not in log.read_text():
            assert time.monotonic() < deadline, log.read_text()[-1200:]
            time.sleep(0.02)
        assert at(target, "latest") == original and at(target, "finalized") == final
        assert target("eth_capabilities")["state"]["oldestBlock"] == hex(PIVOT)
        assert target("eth_getBlockReceipts", hex(289)) is None
        target("eth_getBalance", TO, hex(300), error=-32000)
        target("debug_getRawBlockAccessList", hex(270), error=4444)
        assert target(choice, fc(original, final), None)["payloadStatus"]["status"] == "VALID"
        assert target("eth_syncing") is False
    # A later prune makes an abandoned checkpoint unusable. It must remove
    # the staged state in the same transaction as advancing the state floor.
    abandon = root / "abandon"
    shutil.copytree(rewind, abandon)
    with start(abandon, client, genesis, [*options, "--retain-states", "2"]) as target:
        checkpoint = at(target, hex(380))
        assert target(choice, fc(original, checkpoint), None)["payloadStatus"]["status"] == "VALID"
        assert target("admin_prune")["oldestBlock"] == hex(380)
        target("eth_getBalance", TO, hex(300), error=-32000)
        assert at(target, "latest") == original
    with sqlite3.connect(abandon / "chain.sqlite") as c:
        assert not c.execute("SELECT 1 FROM kv WHERE k=? OR (k>=x'58' AND k<x'59')",
                             (b"snap-replay",)).fetchone()
    c.close()
    with sqlite3.connect(db) as c:
        progress, = c.execute("SELECT v FROM kv WHERE k=?", (b"snap-replay",)).fetchone()
        assert progress == data(at(source, hex(PIVOT - 8)))
        c.execute("DROP TRIGGER fail_publication")
        # Ensure restart resumes a durable checkpoint instead of recomputing it.
        first = (b"Xr" + data(at(source, "0x1"))).hex()
        c.execute(f"""CREATE TRIGGER no_duplicate BEFORE INSERT ON kv WHEN new.k=x'{first}'
                      BEGIN SELECT RAISE(ABORT,'replayed committed prefix'); END""")
    c.close()
    with start(rewind, client, genesis, options) as target:
        assert at(target, "latest") == original
        assert target(choice, fc(common, final), None)["payloadStatus"]["status"] == "SYNCING"
        wait(target)
        assert at(target, "latest") == common
    with start(rewind, client, genesis) as target:
        assert at(target, "latest") == common and at(target, "finalized") == final
        for name in ("state", "receipts", "blocks"):
            assert target("eth_capabilities")[name]["oldestBlock"] == "0x0"
        for method, args in (("eth_getBlockReceipts", [hex(289)]),
                             ("debug_getRawBlockAccessList", [hex(270)]),
                             ("eth_getProof", [CREATED, ["0x0"], hex(290)])):
            assert target(method, *args) == source(method, *args)

    bad, bad_args = fork(early, 297)
    # Return to the old branch to construct a competing branch above finality.
    assert source(choice, fc(original), None)["payloadStatus"]["status"] == "VALID"
    alternate, args = fork(common, 301)
    tip, _ = fork(alternate, 302)
    assert source(choice, fc(tip), None)["payloadStatus"]["status"] == "VALID"
    # The replacement branch still undergoes normal execution after recovery.
    raw = data(source("debug_getRawHeader", alternate))
    wrong, _ = change(source, (args[0], raw), 3, "stateRoot", ZERO)
    with start(invalid, client, genesis, options) as target:
        request = fc(wrong["blockHash"], final)
        assert target(payload, wrong, *args[1:])["status"] == "SYNCING"
        assert target(choice, request, None)["payloadStatus"]["status"] == "SYNCING"
        wait(target)
        result = target(choice, request, None)["payloadStatus"]
        assert result["status"] == "INVALID" and result["latestValidHash"] == common
        assert at(target, "latest") == original and at(target, "finalized") == final
    with start(staged, client, genesis, options) as target:
        for head, block, checkpoint, error in ((bad, bad_args, ZERO, -38006),
                                               (alternate, args, early, -38002)):
            assert target(payload, *block)["status"] == "SYNCING"
            assert target(choice, fc(head, checkpoint), None)["payloadStatus"]["status"] == "SYNCING"
            wait(target)
            target(choice, fc(head, checkpoint), None, error=error)
            assert at(target, "latest") == original and at(target, "finalized") == final
            assert target("eth_capabilities")["state"]["oldestBlock"] == hex(PIVOT)
            assert target("debug_getBadBlocks") == []
        # The valid newPayload is still buffered despite an inconsistent FCU.
        assert target(choice, fc(alternate, final), None)["payloadStatus"]["status"] == "SYNCING"
        wait(target)
        assert at(target, "latest") == alternate and at(target, "finalized") == final
        assert target(payload, *args)["status"] == "VALID"
    # This replica only sees the new head hash. It must fetch both missing blocks.
    with start(peer, client, genesis, options) as target:
        updated = dict(fc(tip, final), safeBlockHash=alternate)
        assert target(choice, updated, None)["payloadStatus"]["status"] == "SYNCING"
        wait(target)
        assert [at(target, k) for k in ("latest", "safe", "finalized")] == [tip, alternate, final]
        assert target("eth_getBalance", TO, "latest") == source("eth_getBalance", TO, "latest")
        assert target("eth_getBlockByHash", original, False)["number"] == hex(HEIGHT)
    print("Snap pivot rewind, publication rollback, restart, finalized protection and peer fork passed")


def long_resume(client, helper, oracle, root, genesis, wrapper, sparse=False, codes=False, shared=False):
    """Advance across multiple BAL windows after the source stops serving the base."""
    genesis["config"]["amsterdamTime"] = 0
    folder = root / "replica"
    transcript = root / "ranges"
    peers = root / "peers"
    options = ["--sync", "snap", "--peers", peers, "--transport", wrapper]
    empty = root / "empty.rlp"
    empty.touch()
    (root / "track-code").touch()
    first, last = 128, 352
    base, initial, pivot = first - 96, first - 64, last - 64
    if shared:
        # The small proxies share slot values but have different balances.
        # Two contracts also share a trie large enough for a continuation.
        proxies = [f"0x{0x30000 + n:040x}" for n in range(128)]
        slots = {hex(i): hex(i + 1000) for i in range(128)}
        for i, address in enumerate(proxies):
            genesis["alloc"][address] = dict(balance=hex(i), code="0x600100", storage=slots)
        different = "0x" + "e1" * 20
        altered = {**slots, "0x3f": "0x123456"}
        genesis["alloc"][different] = dict(balance="0x1", code="0x600100", storage=altered)
        twin = "0x" + "e2" * 20
        genesis["alloc"][twin] = dict(genesis["alloc"][CONTRACT], balance="0x1")
    limit = last if sparse or codes or shared else base + 64 + 1024
    # Build the fixture once over stdio. The loopback provider imports the
    # original RLP and exposes only the selected head to Snap at each step.
    spec, chain = root / "genesis.json", root / "chain.rlp"
    spec.write_text(json.dumps(genesis))
    messages = []

    def queue(method, *params):
        messages.append(json.dumps(dict(jsonrpc="2.0", id=len(messages), method=method, params=params)))

    direct_limit = first + 1024
    head = limit if sparse or codes or shared else direct_limit
    for n in range(1, head + 2):
        withdrawal = dict(index=hex(n), validatorIndex="0x1", address=TO, amount=hex(n))
        attrs = dict(timestamp=hex(12 * n), prevRandao=ZERO, suggestedFeeRecipient=TO,
                     withdrawals=[withdrawal], slotNumber=hex(n), parentBeaconBlockRoot=ZERO,
                     targetGasLimit=genesis["gasLimit"])
        queue("testing_commitBlockV1", attrs, [])
        queue("eth_getBlockByNumber", "latest", False)
        queue("debug_getRawBlock", "latest")
        queue("debug_getRawBlockAccessList", "latest")
    replies = subprocess.check_output([client, "rpc-fixtures", spec, empty], text=True, timeout=60,
                                      input="\n".join(messages) + "\n").splitlines()
    assert len(replies) == len(messages)
    answers = [json.loads(row)["result"] for row in replies]
    blocks, lists = {}, {}
    with chain.open("wb") as out:
        for n in range(1, head + 2):
            block, blocks[n], raw, lists[n] = answers[4 * (n - 1):4 * n]
            assert blocks[n]["hash"] == block
            out.write(data(raw))

    def select_head(height):
        reply = source("engine_forkchoiceUpdatedV4", fc(blocks[height]["hash"]), None)
        assert reply["payloadStatus"]["status"] == "VALID"
        assert source("eth_blockNumber") == hex(height)

    def provider(*modes):
        peers.write_text("".join(f"{enode}?discport={30000 + MODES.index(mode)}\n" for mode in modes))

    def sync(directory, height, pause=False, connections=3):
        offset = transcript.stat().st_size if transcript.exists() else 0
        gate, waiting = root / "interrupt", root / "waiting"
        if pause:
            waiting.unlink(missing_ok=True)
            gate.touch()
        then = time.monotonic()
        flags = [*options, "--connections", str(connections)]
        # A deliberate pause waits for a file instead of polling RPC. The
        # HTTP server can close an idle connection before that file appears.
        with start(directory, client, genesis, flags, keep_alive=not pause) as target:
            target("engine_forkchoiceUpdatedV4", fc(blocks[height]["hash"]), None)
            while not (waiting.exists() if pause else target("eth_blockNumber") == hex(height)):
                assert time.monotonic() < then + 30, "moving Snap/2 pivot stalled"
                time.sleep(0.02)
            if pause:
                assert target("eth_blockNumber") == "0x0"
                assert target("eth_getBlockByNumber", hex(height - 64), False) is None
                gate.unlink()
            else:
                assert target("eth_getBlockByNumber", "latest", False) == blocks[height]
                assert target("eth_capabilities")["state"]["oldestBlock"] == hex(height - 64)
                for method, args in (("eth_getBalance", [TO]), ("eth_getStorageAt", [CONTRACT, "0x3f"]),
                                     ("eth_getCode", [CONTRACT])):
                    selector = hex(height - 64)
                    assert target(method, *args, selector) == source(method, *args, selector)
        with transcript.open("rb") as f:
            f.seek(offset)
            records = [json.loads(line) for line in f]
        size = sum(len(b64decode(r["response"])) for r in records)
        print(f"Snap/2 target {height}: {len(records)} responses, {size} bytes", flush=True)
        return records

    def extension(rows, start, end):
        hashes = []
        for r in rows:
            assert r["code"] == 8, "old state was downloaded again"
            batch = code_rows(b64decode(r["request"]))[1]
            assert 0 < len(batch) <= 32
            hashes.extend(batch)
        assert hashes == [encode(data(blocks[n]["hash"])) for n in range(start, end + 1)]

    def check_codes():
        def requests(rows):
            return [(r["mode"], code_rows(b64decode(r["request"]))[1]) for r in rows if r["code"] == 4]

        def holes(batch):
            return [batch[0], batch[len(batch) // 2], batch[-1]]

        def damaged_copy(case, rows):
            copy = root / "damaged-code"
            shutil.copytree(case, copy)
            # Damage a complete ordered reply with a valid leading code.
            row = next(r for r in rows if r["code"] == 4 and r["mode"] == "clean")
            _, envelope, _ = take(b64decode(row["response"]))
            _, _, cached = take(envelope)
            entry, = [p for p in (copy / "snap").glob("*/4-*") if p.read_bytes() == cached]
            entry.write_bytes(cached[:-1] + bytes([cached[-1] ^ 1]))
            return copy, code_rows(b64decode(row["request"]))[1]

        for name, primary, alternates in (
            ("short", "sparse-code", ["short-code"]),
            ("order", "sparse-code", ["code-order", "code-placeholder", "clean"]),
            ("legacy", "sparse-code", ["no-code", "v1-code"]),
            ("partial", "sparse-code", ["code-duplicate", "code", "clean"]),
            # The second spare fills BALs but corrupts its last bytecode.
            ("shared", "sparse-both", ["wrong-bal", "code", "clean", "repair"]),
        ):
            case = root / name
            case.mkdir()
            provider(primary, *alternates)
            rows = sync(case, first, pause=name == "partial")
            assert not (root / "repair-sessions").exists(), "opened an extra session"
            assert all(r["mode"] == primary for r in rows if r["code"] in (0, 2))
            actual = requests(rows)
            batch = actual[0][1]
            assert len(batch) >= 5
            gaps = holes(batch)
            expected = [(primary, batch), (primary, gaps)]
            if name == "short":
                expected += [("short-code", gaps[i:]) for i in range(len(gaps))]
            else:
                providers = ["code", "clean"] if name == "shared" else alternates
                expected += [(mode, gaps) for mode in providers]
            assert actual[:len(expected)] == expected, name
            if name == "partial":
                damaged, missing = damaged_copy(case, rows)
                aged = root / "aged-code"
                shutil.copytree(damaged, aged)
                provider("clean")
                assert not sync(case, first), "re-downloaded staged state"
                repaired = sync(damaged, first)
                assert requests(repaired) == [("clean", missing)] and len(repaired) == 1
            with start(case, client, genesis, keep_alive=True) as reopened:
                for address, info in genesis["alloc"].items():
                    if info.get("code"):
                        assert reopened("eth_getCode", address, hex(initial)) == info["code"]
                assert reopened("debug_getRawBlockAccessList", hex(initial)) == lists[initial]

        # The old state is outside the provider's serving window. Its
        # verified account proof permits fetching code by hash. Drop the
        # Snap/1 code helper before filling subsequent Snap/2 BAL gaps.
        select_head(last)
        provider("sparse-both", "v1-code", "clean")
        rows = sync(aged, last)
        assert requests(rows) == [("sparse-both", missing), ("v1-code", missing)]
        extension([r for r in rows if r["mode"] == "sparse-both" and r["code"] != 4], initial + 1, pivot)
        assert all(r["code"] in (4, 8) for r in rows)
        repaired = [r for r in rows if r["mode"] == "clean"]
        assert len(repaired) == 7
        for i, r in enumerate(repaired):
            start_height = initial + 1 + 32 * i
            assert code_rows(b64decode(r["request"]))[1] == [
                encode(data(blocks[start_height + j]["hash"])) for j in (0, 12, 31)]
        print("Sparse bytecode repair, invalid alternatives, mixed Snap versions and expired base passed")

    def check_shared():
        provider("clean")
        rows = sync(folder, first, pause=True)
        # Shared proxy code occurs on several distinct account pages.
        # The dependency should be requested only once, even across flushes.
        assert sum(r["code"] == 0 for r in rows) > 1
        requested = [h for r in rows if r["code"] == 4
                     for h in code_rows(b64decode(r["request"]))[1]]
        proxy_hash = encode(data(source("web3_sha3", "0x600100")))
        print(f"Requested {len(requested)} code hashes, {len(set(requested))} distinct", flush=True)
        assert requested.count(proxy_hash) == 1, "shared proxy code downloaded again"
        assert len(requested) == len(set(requested)), "repeated code hash across account pages"
        lookups = []
        for row in rows:
            if row["code"] != 2:
                continue
            fields, origin = storage_fields(b64decode(row["request"]))
            _, _, fields = take(fields)  # skip the state root
            _, hashes, _ = take(fields)
            while hashes:
                _, owner, hashes = take(hashes)
                lookups.append(("0x" + owner.hex(), any(origin)))

        def owners(addresses):
            ids = {source("web3_sha3", a) for a in addresses}
            return [request for request in lookups if request[0] in ids]

        small, unique, large = owners(proxies), owners([different]), owners([CONTRACT, twin])
        print(f"Requested storage owners for proxies {len(small)}, changed trie {len(unique)}, large trie {len(large)}")
        assert len(small) == len(unique) == 1 and not small[0][1] and not unique[0][1]
        assert len(large) >= 2 and not large[0][1]
        assert all(owner == large[0][0] and continuation for owner, continuation in large[1:])
        # Older downloaders included repeated hashes in requests. Recreate
        # one such cache key with a sparse response containing only the new
        # codes. Every omitted hash was verified on an earlier account page.
        legacy = root / "mixed-code-cache"
        shutil.copytree(folder, legacy)

        def key(hashes):
            fields = group(*hashes) + integer(2 << 20)
            return "4-" + source("web3_sha3", "0x" + fields.hex())

        seen = set()
        for row in rows:
            if row["code"] == 0:
                page = set()
                for account in code_rows(b64decode(row["response"]))[1]:
                    _, _, slim = take(take(account)[1])
                    fields = take(slim)[1]
                    if slim[0] < 192:
                        fields = take(fields)[1]
                    for _ in range(3):
                        _, _, fields = take(fields)
                    if fields != encode(b""):
                        page.add(fields)
            elif row["code"] == 4:
                batch = code_rows(b64decode(row["request"]))[1]
                assert batch == sorted(page - seen)
                if proxy_hash in page & seen:
                    cached, = (legacy / "snap").glob("*/" + key(batch))
                    mixed = cached.with_name(key(sorted(page)))
                    assert not mixed.exists()
                    cached.rename(mixed)
                    break
                seen.update(batch)
        else:
            raise AssertionError("expected a mixed batch of previously seen and new contracts")
        assert not sync(legacy, first), "sparse cache retried previously verified code"
        assert not sync(folder, first), "shared storage was downloaded again"
        with start(folder, client, genesis, keep_alive=True) as restarted:
            for addr in [proxies[0], proxies[-1], different, CONTRACT, twin]:
                assert restarted("eth_getCode", addr, hex(initial)) == genesis["alloc"][addr]["code"]
            for addr in [*proxies, different, CONTRACT, twin]:
                expected = genesis["alloc"][addr]["storage"]["0x3f"]
                assert int(restarted("eth_getStorageAt", addr, "0x3f", hex(initial)), 16) == int(expected, 16)
            for addr in [proxies[0], proxies[-1], different, CONTRACT, twin]:
                params = (addr, ["0x0", "0x3f", "0x7f"], hex(initial))
                assert restarted("eth_getProof", *params) == source("eth_getProof", *params)
        print("Shared storage roots, a distinct slot value, split trie and restart passed")

    def check_accounts():
        # The primary loses only its second account page. One spare declines
        # it, one corrupts the boundary proof and Snap/1 proves the same page.
        modes = ["split-accounts", "no-state", "proof", "v1-code"]
        provider(*modes, "repair")
        case = root / "account-repair"
        case.mkdir()
        rows = sync(case, first, pause=True)
        pages = [r for r in rows if r["code"] == 0]
        retry = pages[1:5]
        assert [r["mode"] for r in retry] == modes
        assert [r["invalid"] for r in retry] == [False, False, True, False]
        for r in retry[:2]:
            token, _, _ = take(take(b64decode(r["request"]))[1])
            assert b64decode(r["response"]) == group(token, group(), group())
        # Every retry must keep the same root, cursor, end key and budget.
        fields = [account_fields(b64decode(r["request"])) for r in pages]
        assert len(set(fields[1:5])) == 1
        assert all(state == data(blocks[base]["stateRoot"]) for state, _, _ in fields)
        origins = [origin for _, origin, _ in fields[:1] + fields[4:]]
        assert len(origins) > 2 and origins[0] == bytes(32) and origins == sorted(set(origins))
        assert all(r["mode"] == modes[0] for r in rows if r not in retry)
        assert sum(r["code"] == 8 for r in rows) == 1
        assert (root / "account-bodies").exists() and not (root / "repair-sessions").exists()
        # A damaged first page on restart must not discard the BAL window
        # when another provider can still prove that same account range.
        damaged = root / "account-first-repair"
        shutil.copytree(case, damaged)
        first_reply = take(take(b64decode(pages[0]["response"]))[1])[2]
        page, = [p for p in (damaged / "snap").glob("*/0-*") if p.read_bytes() == first_reply]
        page.write_bytes(b"\xff")
        provider("no-state", "v1-code")
        repairs = sync(damaged, first)
        assert [(r["mode"], r["code"]) for r in repairs] == [("no-state", 0), ("v1-code", 0)]
        assert all(account_fields(b64decode(r["request"])) == fields[0] for r in repairs)
        with start(damaged, client, genesis, keep_alive=True) as restarted:
            for n in range(base + 1, initial + 1):
                assert restarted("debug_getRawBlockAccessList", hex(n)) == lists[n]
        provider("clean")
        assert not sync(case, first), "repaired account page was downloaded again"
        with start(case, client, genesis, keep_alive=True) as restarted:
            for n in range(base + 1, initial + 1):
                assert restarted("debug_getRawBlockAccessList", hex(n)) == lists[n]
        print("Snap/1 proved a declined Snap/2 account continuation and restart reused the full base")

    def check_storage():
        # The primary supplies the first page but declines the continuation.
        # Retry only that suffix. One alternate also lacks it, the next omits
        # an interior slot, and a Snap/1 peer finally proves the page.
        modes = ["split-storage", "empty-storage", "storage", "v1-code"]
        provider(*modes)
        case = root / "storage-repair"
        case.mkdir()
        rows = sync(case, first, pause=True)
        pages = [r for r in rows if r["code"] == 2 and any(storage_fields(b64decode(r["request"]))[1])]
        assert [r["mode"] for r in pages] == modes, [(r["mode"], r["code"]) for r in rows]
        assert len({storage_fields(b64decode(r["request"]))[0] for r in pages}) == 1
        for row in pages[:2]:
            token, _, _ = take(take(b64decode(row["request"]))[1])
            assert b64decode(row["response"]) == group(token, group(), group())
        assert [r["invalid"] for r in pages] == [False, False, True, False]
        assert all(r["mode"] == modes[0] for r in rows if r not in pages)
        assert sum(r["code"] == 8 for r in rows) == 1
        provider("clean")
        assert not sync(case, first), "repaired state was downloaded again"
        with start(case, client, genesis, keep_alive=True) as restarted:
            for n in range(base + 1, initial + 1):
                assert restarted("debug_getRawBlockAccessList", hex(n)) == lists[n]
        print("Snap/2 storage continuation repaired by Snap/1 and replayed from cache")

    def check_sparse():
        check_accounts()
        check_storage()
        whole = list(range(base + 1, initial + 1))
        gaps = [whole[i] for i in (0, 12, 31)]
        numbers = {encode(data(blocks[n]["hash"])): n for n in whole}

        def requests(rows):
            return [(r["mode"], [numbers[x] for x in code_rows(b64decode(r["request"]))[1]])
                    for r in rows if r["code"] == 8]

        # A short answer can continue on the same peer. A placeholder
        # goes to a new peer. An invalid final item disqualifies the packet.
        cases = (
            ("partial", ["missing", "clean"], [("missing", gaps), ("clean", gaps[1:2])]),
            ("short", ["split"], [("split", gaps[i:]) for i in range(len(gaps))]),
            ("bad-last", ["wrong-bal", "clean"], [("wrong-bal", gaps), ("clean", gaps)]),
            ("empty", ["empty-bal", "clean"], [("empty-bal", gaps), ("clean", gaps)]),
            ("legacy", ["legacy", "clean"], [("clean", gaps)]),
            ("unavailable", ["missing"], [("missing", gaps)]),
            ("single", ["repair"], []),
            ("limit", ["extra-bal", "wrong-bal", "empty-bal", "repair"],
             [("extra-bal", gaps), ("wrong-bal", gaps), ("empty-bal", gaps)]),
        )
        for name, alternates, expected in cases:
            provider("sparse-bal", *alternates)
            case = root / name
            case.mkdir()
            pause = name == "partial"
            rows = sync(case, first, pause=pause, connections=1 if name == "single" else 3)
            assert requests(rows) == [("sparse-bal", whole), *expected], name
            assert not (root / "repair-sessions").exists(), "alternate connection limit exceeded"
            fallback = name in ("single", "limit", "unavailable")
            for row in rows:
                if row["code"] in (0, 2, 4):
                    assert row["mode"] == "sparse-bal", "lost the original range session"
                if row["code"] in (0, 2):
                    _, fields, _ = take(b64decode(row["request"]))
                    _, _, fields = take(fields)
                    _, state, _ = take(fields)
                    assert state == data(blocks[initial if fallback else base]["stateRoot"])
            if pause:
                # Stage only the completed response. Reopen with no
                # alternates, then repeat with a damaged local placeholder.
                copy = root / "bad-local"
                shutil.copytree(case, copy)
                provider("clean")
                assert not sync(case, first)
                cached = next((copy / "snap").glob("*/8-*"))
                entries = [data(lists[n]) for n in whole]
                assert cached.read_bytes() == group(*entries)
                entries[-1] = encode(b"")
                cached.write_bytes(group(*entries))
                assert requests(sync(copy, first)) == [("clean", whole)]
            with start(case, client, genesis, keep_alive=True) as restarted:
                if fallback:
                    restarted("debug_getRawBlockAccessList", hex(initial), error=4444)
                else:
                    for n in whole:
                        assert restarted("debug_getRawBlockAccessList", hex(n)) == lists[n]
        print("Snap/2 sparse BAL repair, short replies, cache reuse and bounded fallback passed")

    flags = ["--p2p-port", "0", "--transport", helper, "--testing", "--fixture-chain", chain]
    with start(root / "source", client, genesis, flags) as source:
        select_head(first)
        enode = source("admin_nodeInfo")["enode"]
        if shared:
            return check_shared()
        if sparse:
            return check_sparse()
        if codes:
            return check_codes()
        # A direct pivot already has complete range proofs. Moving the
        # target across a restart only needs the intervening Snap/2 BALs.
        (root / "genesis-hash").write_bytes(data(source("eth_getBlockByNumber", "earliest", False)["hash"]))
        (root / "genesis-header").write_bytes(data(source("debug_getRawHeader", "earliest")))
        for mode in ("old-root", "legacy"):
            direct = root / ("direct-" + mode)
            direct.mkdir()
            select_head(first)
            provider(mode)
            proof = sync(direct, first, pause=True)
            assert any(r["code"] == 0 for r in proof)
            assert any(r["code"] == 2 for r in proof)
            assert any(r["code"] == 8 for r in proof) == (mode == "old-root")
            # The first base was refused, or the provider only spoke
            # Snap/1. In either case the state at the pivot itself is staged.
            assert any(r["code"] == 0 and data(blocks[initial]["stateRoot"]) in
                       b64decode(r["request"]) for r in proof)
            saved = root / ("saved-" + mode)
            shutil.copytree(direct, saved)
            provider("clean")
            if mode == "legacy":
                # A direct pivot has no initial BAL prefix, so the entire
                # 1,024-block catch-up allowance is available for extensions.
                for height in (direct_limit, direct_limit + 1):
                    copy = root / f"direct-bound-{height}"
                    shutil.copytree(saved, copy)
                    select_head(height)
                    rows = sync(copy, height)
                    if height == direct_limit:
                        extension(rows, initial + 1, height - 64)
                    else:
                        assert {r["code"] for r in rows} == {0, 2, 4, 8}
                        extension([r for r in rows if r["code"] == 8], height - 95, height - 64)
            select_head(last)
            # Reuse both the pivot and a short extension packet on restart.
            cut = first + 37
            extension(sync(direct, cut, pause=True), initial + 1, cut - 64)
            extra = sync(direct, last)
            extension(extra, cut - 63, pivot)
            assert not list((direct / "snap").glob("*/*"))
            with start(direct, client, genesis, keep_alive=True) as restarted:
                assert restarted("eth_getBlockByNumber", "latest", False) == blocks[last]
                restarted("debug_getRawBlockAccessList", hex(initial), error=4444)
                for i in range(initial + 1, pivot + 1):
                    assert restarted("debug_getRawBlockAccessList", hex(i)) == lists[i]
            # A missing proof or incorrect branch marker forces a fresh
            # window. No network request should refer to the expired root.
            if mode == "old-root":
                next((saved / "snap").glob("*/2-*")).unlink()
            else:
                entry = next((saved / "snap").glob("*/pivot-*"))
                entry.rename(entry.with_name("pivot-" + ZERO))
            rows = sync(saved, last)
            extension([r for r in rows if r["code"] == 8], last - 95, pivot)
            assert {r["code"] for r in rows} == {0, 2, 4, 8}
            for row in rows:
                if row["code"] in (0, 2):
                    assert data(blocks[last - 96]["stateRoot"]) in b64decode(row["request"])
            print(f"Resumed {mode} direct pivot, two extensions and cold fallback passed")
        select_head(first)
        provider("wrong-bal", "shifted-bal", "extra-bal", "clean")
        original = sync(folder, first, pause=True)
        assert sum(r["invalid"] for r in original) >= 3

        # A Snap/1-only peer can finish the bodies after a Snap/2 restart.
        # Every BAL must come from the cache. A missing suffix or proof
        # requires a direct pivot, even after a valid first BAL.
        provider("v1-code")
        for mode in ("complete", "code", "short", "bad-list", "storage"):
            copy = root / ("downgrade-" + mode)
            shutil.copytree(folder, copy)
            cache = copy / "snap"
            if mode == "code":
                next(cache.glob("*/4-*")).unlink()
            elif mode == "short":
                next(cache.glob("*/8-*")).write_bytes(group(data(lists[base + 1])))
            elif mode == "bad-list":
                packet = next(cache.glob("*/8-*"))
                raw = packet.read_bytes()
                packet.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
            elif mode == "storage":
                next(cache.glob("*/2-*")).unlink()
            rows = sync(copy, first)
            if mode == "complete":
                assert not rows, "Snap/1 redownloaded verified Snap/2 state"
            elif mode == "code":
                assert [r["code"] for r in rows] == [4]
            else:
                assert {r["code"] for r in rows} == {0, 2}
                for r in rows:
                    assert data(blocks[initial]["stateRoot"]) in b64decode(r["request"])
            assert not list(cache.glob("*/*"))
            with start(copy, client, genesis, keep_alive=True) as reopened:
                if mode in ("complete", "code"):
                    for i in range(base + 1, initial + 1):
                        assert reopened("debug_getRawBlockAccessList", hex(i)) == lists[i]
                else:
                    reopened("debug_getRawBlockAccessList", hex(initial), error=4444)
        print("Snap/1 resumed cached Snap/2 state, repaired code and rejected incomplete windows")
        staged = root / "later"
        shutil.copytree(folder, staged)
        select_head(last)
        provider("clean")
        # Exactly 256 access lists including the 32-list initial window.
        extra = sync(folder, last)
        extension(extra, initial + 1, pivot)
        assert not list((folder / "snap").glob("*/*"))

        def verify(rows, begin, end):
            # Pass the original proofs plus just this extension so the
            # commitment argument stays below Linux's single-argument limit.
            numbers = [*range(base + 1, initial + 1), *range(begin, end + 1)]
            commitments = {blocks[i]["hash"]: blocks[i]["blockAccessListHash"] for i in numbers}
            wire = b"\n".join(json.dumps(r).encode() for r in original + rows if r["code"] != 4)
            subprocess.run([oracle, blocks[base]["stateRoot"], json.dumps(commitments)],
                           input=wire, check=True, timeout=20)

        verify(extra, initial + 1, pivot)
        with start(folder, client, genesis, keep_alive=True) as restarted:
            assert restarted("eth_getBlockByNumber", "latest", False) == blocks[last]
            for i in range(base + 1, pivot + 1):
                assert restarted("debug_getRawBlockAccessList", hex(i)) == lists[i]

        # A second restart reuses both the initial 32 and a short 5-list
        # extension even though their state root has aged out of service.
        midway = root / "midway"
        shutil.copytree(staged, midway)
        cut = first + 37
        extension(sync(midway, cut, pause=True), initial + 1, cut - 64)
        extension(sync(midway, last), cut - 63, pivot)

        # Keep exact request boundaries across two more interrupted
        # downloads, including a one-entry suffix. Each restart must
        # transfer only the new hashes even when the pivot moves again.
        rolling = root / "rolling"
        shutil.copytree(staged, rolling)
        previous = initial
        for height in (last + 1, last + 257, limit):
            select_head(height)
            rows = sync(rolling, height, pause=height != limit)
            extension(rows, previous + 1, height - 64)
            verify(rows, previous + 1, height - 64)
            for row in rows:
                hashes = code_rows(b64decode(row["request"]))[1]
                values = code_rows(b64decode(row["response"]))[1]
                assert values == [data(lists[i]) for i in range(previous + 1, previous + len(hashes) + 1)]
                previous += len(hashes)
            assert previous == height - 64
        assert not list((rolling / "snap").glob("*/*"))
        with start(rolling, client, genesis, keep_alive=True) as restarted:
            assert restarted("eth_getBlockByNumber", "latest", False) == blocks[limit]
            restarted("debug_getRawBlockAccessList", hex(previous - 256), error=4444)
            for n in range(previous - 255, limit + 1):
                assert restarted("debug_getRawBlockAccessList", hex(n)) == lists[n]

        # Block 65 is just before the final retained 256 at pivot 321.
        # Rehash all descendants with a false intermediate root there.
        # The earlier verified state can never become canonical on failure.
        forged = last + 33
        select_head(forged)
        provider("bad-state")
        builder = root / "builder"
        builder.mkdir()
        with start(builder, client, genesis, ["--testing", "--fixture-chain", chain],
                   keep_alive=True) as local:
            bad_intermediate_root(local, root, client, genesis, options,
                                  first=initial + 1, height=forged, staged=staged)

        # Incomplete or damaged proofs trigger an ordinary fresh BAL window.
        # No request may target the aged base or penalize a healthy peer.
        provider("repair")
        cases = [(h, case) for h in (last, last + 1) for case in ("bal", "code", "missing", "damaged")]
        for height, mode in [*cases, (last + 1, "branch"), (limit + 1, "limit")]:
            case = root / f"{mode}-{height}"
            shutil.copytree(staged, case)
            select_head(height)
            if mode == "missing":
                next((case / "snap").glob("*/2-*")).unlink()
            elif mode == "branch":
                # A matching state root without a BAL request for this
                # exact branch must never authorize rolling forward.
                entry = next((case / "snap").glob("*/8-*"))
                entry.rename(entry.with_name("8-" + ZERO))
            elif mode == "code":
                # Drop an entire code packet while keeping the proofs.
                entry = max((case / "snap").glob("*/4-*"), key=lambda p: p.stat().st_size)
                wanted = entry.read_bytes()
                entry.unlink()
            elif mode in ("bal", "damaged"):
                entry = next((case / "snap").glob("*/8-*" if mode == "bal" else "*/0-*"))
                raw = entry.read_bytes()
                entry.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
            sessions = root / "repair-sessions"
            sessions.unlink(missing_ok=True)
            rows = sync(case, height)
            assert len(sessions.read_text().splitlines()) == 1
            if mode == "code":
                # The first request repairs only the missing contract
                # hashes. Neither account nor storage proofs are fetched.
                assert rows[0]["code"] == 4
                _, envelope, _ = take(b64decode(rows[0]["response"]))
                assert take(envelope)[2] == wanted
                extension(rows[1:], initial + 1, height - 64)
                continue
            if mode == "bal":
                # A corrupt local BAL can be repaired by hash even for an expired base.
                extension(rows, base + 1, height - 64)
                continue
            extension([r for r in rows if r["code"] == 8], height - 95, height - 64)
            assert {r["code"] for r in rows} == {0, 2, 4, 8}
            for row in rows:
                if row["code"] in (0, 2):
                    _, fields, _ = take(b64decode(row["request"]))
                    _, _, fields = take(fields)
                    _, state, _ = take(fields)
                    assert state == data(blocks[height - 96]["stateRoot"])
    print("Long Snap/2 restart, four windows, stale proof fallback and 1,024-list limit passed")


def check(client, helper, oracle, root, wide=False, sparse=False, codes=False, repeat=False, shared=False):
    genesis = extended_genesis()
    genesis["config"].update(pragueTime=0, osakaTime=0, bpo1Time=0, bpo2Time=0,
                             amsterdamTime=12 * ACTIVATION)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002", "0x0000bbddc7ce488642fb579f8b00f3a590007251",
                    "0x0000bff46984e3725691fa540a8c7589300d8282", "0x000064d678505ad48f8ccb093bc65613800e8282"):
        genesis["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    # Both account and storage ranges exceed a 256 KiB sync page.
    for i in range(8192):
        account = {"balance": hex(i + 1)}
        if i < 128:
            account["code"] = f"0x60{i:02x}00"
        genesis["alloc"][f"0x{0x10000+i:040x}"] = account
    genesis["alloc"][CONTRACT] = dict(balance="0x0", code="0xc080",
                                      storage={hex(i): hex(1 + i) for i in range(8192)})
    maker, replica = root / "source", root / "replica"
    maker.mkdir()
    replica.mkdir()
    wrapper = root / "transport"
    wrapper.write_text(f"""#!{sys.executable}
import sys
from pathlib import Path
sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})
from snap import proxy
proxy(Path({str(root)!r}), {str(helper)!r})
""")
    wrapper.chmod(0o700)
    if wide or sparse or codes or shared:
        return long_resume(client, helper, oracle, root, genesis, wrapper, sparse, codes, shared)
    key = maker / "wallet"
    key.write_text(DEV_FILE)
    key.chmod(0o600)
    with start(maker, client, genesis, ["--p2p-port", "0", "--transport", helper,
                                       "--wallet-key", key]) as source:
        (root / "genesis-hash").write_bytes(data(source("eth_getBlockByNumber", "earliest", False)["hash"]))
        (root / "genesis-header").write_bytes(data(source("debug_getRawHeader", "earliest")))
        tip = []
        head = grow(source, genesis["gasLimit"], tip)
        pivot = source("eth_getBlockByNumber", hex(PIVOT), False)
        base = source("eth_getBlockByNumber", hex(BASE), False)
        enode = source("admin_nodeInfo")["enode"]
        peers = root / "peers"
        if repeat:
            (root / "ranges").touch()
            peers.write_text(f"{enode}?discport={30000 + MODES.index('snap-one')}\n")
            return recover_snap_one(source, root, client, genesis, head, peers, wrapper, helper, True)
        peers.write_text("".join(f"{enode}?discport={30000+i}\n" for i in range(len(FAULTS) + 1)))
        options = ["--sync", "snap", "--peers", peers, "--transport", wrapper, "--history", str(HISTORY)]
        with start(replica, client, genesis, options) as target:
            reply = target("engine_forkchoiceUpdatedV4", fc(head), None)
            assert reply["payloadStatus"]["status"] == "SYNCING", reply
            deadline = time.monotonic() + 30
            while target("eth_blockNumber") != hex(HEIGHT):
                assert time.monotonic() < deadline, "snapshot import timed out"
                time.sleep(0.05)
            assert all((root / mode).exists() for mode in (*FAULTS, "split")), "invalid response accepted"
            assert target("eth_syncing") is False
            caps = target("eth_capabilities")
            for kind, n in (("state", PIVOT), ("receipts", PIVOT + 1), ("blocks", PIVOT - HISTORY)):
                assert caps[kind]["oldestBlock"] == hex(n), caps
            assert target("eth_getBlockByNumber", hex(PIVOT - HISTORY - 1), False) is None
            assert target("eth_getBlockByNumber", hex(PIVOT), False) == pivot
            target("eth_getBalance", TO, hex(PIVOT - 1), error=-32000)
        with start(replica, client, genesis) as reopened:
            assert reopened("eth_getBlockByNumber", "latest", False)["hash"] == head
            for n in range(BASE + 1, PIVOT + 1):
                method = "debug_getRawBlockAccessList"
                assert reopened(method, hex(n)) == source(method, hex(n))
            reopened(method, hex(BASE), error=4444)
            for method, params in (("eth_getCode", [CONTRACT]), ("eth_getBalance", [TO]),
                                   ("eth_getCode", [CREATED]), ("eth_getStorageAt", [CREATED, "0x0"]),
                                   ("eth_getTransactionCount", [SENDER]),
                                   ("eth_getStorageAt", [CONTRACT, "0x1ffe"]),
                                   ("eth_getProof", [CONTRACT, ["0x3", "0x1fff"]])):
                for tag in (hex(PIVOT), "latest"):
                    assert reopened(method, *params, tag) == source(method, *params, tag)
        blocks = [source("eth_getBlockByNumber", hex(n), False) for n in range(BASE + 1, PIVOT + 1)]
        hashes = {b["hash"]: b["blockAccessListHash"] for b in blocks}
        with (root / "ranges").open("rb") as transcript:
            subprocess.run([oracle, base["stateRoot"], json.dumps(hashes)], stdin=transcript, check=True)
        print(f"Snap pivot {PIVOT}, verified head {HEIGHT}, corrupt replies, history window and restart passed")
        # Stop between body batches, with all state ranges already proved.
        staged, full = root / "staged", root / "full"
        staged.mkdir()
        peers.write_text(f"{enode}?discport={30000 + len(FAULTS)}\n")
        (root / "interrupt").touch()
        with start(staged, client, genesis, options[:-2]) as target:
            target("engine_forkchoiceUpdatedV4", fc(head), None)
            deadline = time.monotonic() + 30
            while not (root / "waiting").exists():
                assert time.monotonic() < deadline, "interrupted sync never received the first batch"
                time.sleep(0.05)
            assert target("eth_blockNumber") == "0x0"
            assert target("eth_getBlockByHash", pivot["hash"], False) is None
            assert target("eth_getCode", CREATED, "latest") == "0x"
            target("debug_getRawBlockAccessList", pivot["hash"], error=-32001)
        (root / "interrupt").unlink()
        before = (root / "ranges").stat().st_size
        damaged = root / "damaged-ranges"
        shutil.copytree(staged, damaged)
        shutil.copytree(staged, full)
        with start(full, client, genesis, ["--gossip", "--peers", peers, "--transport", helper]) as target:
            n = int(target("eth_blockNumber"), 16)
            assert 0 < n < PIVOT, n
            assert target("eth_getBlockByNumber", "latest", False) == source("eth_getBlockByNumber", hex(n), False)
        with start(staged, client, genesis, options[:-2]) as target:
            target("engine_forkchoiceUpdatedV4", fc(head), None)
            deadline = time.monotonic() + 30
            while target("eth_blockNumber") != hex(HEIGHT):
                assert time.monotonic() < deadline, "resumed sync timed out"
                time.sleep(0.05)
            assert target("eth_getBlockByNumber", "latest", False)["hash"] == head
            assert before == (root / "ranges").stat().st_size
        print(f"Resumed Snap without downloading ranges again and full-sync replayed {n} cached blocks")
        repair_ranges(root, client, genesis, options[:-2], head, peers, enode, damaged)
        peers.write_text(f"{enode}?discport={30000 + MODES.index('snap-one')}\n")
        recover_snap_one(source, root, client, genesis, head, peers, wrapper, helper)
        for mode, height in (("legacy", HEIGHT), ("missing", HEIGHT), ("old-root", HEIGHT),
                             ("before", ACTIVATION - 1 + 64), ("cross", ACTIVATION + 7 + 64)):
            case = root / f"case-{mode}"
            case.mkdir()
            peers.write_text(f"{enode}?discport={30000 + MODES.index(mode)}\n")
            end = source("eth_getBlockByNumber", hex(height), False)
            tag = hex(height - 64)
            with start(case, client, genesis, options) as target:
                target("engine_forkchoiceUpdatedV4", fc(end["hash"]), None)
                deadline = time.monotonic() + 30
                while target("eth_blockNumber") != hex(height):
                    assert time.monotonic() < deadline, f"{mode} timed out"
                    time.sleep(0.05)
                assert target("eth_getBlockByNumber", "latest", False) == end
                assert target("eth_getBalance", TO, tag) == source("eth_getBalance", TO, tag)
                method = "debug_getRawBlockAccessList"
                if mode in ("legacy", "cross"):
                    assert (root / f"{mode}-codes").exists()
                    assert target("eth_capabilities")["state"]["oldestBlock"] == tag
                    assert target("eth_getCode", f"0x{0x10000:040x}", tag) == "0x600000"
                if mode == "legacy":
                    assert (root / "head-checked").exists()
                if mode == "cross":
                    for n in range(ACTIVATION, height - 64 + 1):
                        assert target(method, hex(n)) == source(method, hex(n))
                elif mode != "before":
                    target(method, tag, error=4444)
                if mode in ("missing", "old-root"):
                    assert (root / mode).exists()
        print("Snap/1 and Snap/2 sparse bytecode retries, BAL and stale-root fallback, mixed-fork windows passed")
        # A peer may lack the pivot state or all requested code. Prefer
        # another provider, otherwise verify the short chain from genesis.
        for unavailable, retry in (("no-state", False), ("no-state", True),
                                   ("no-code", False), ("no-code", True)):
            modes = [unavailable, "clean"] if retry else [unavailable]
            peers.write_text("".join(f"{enode}?discport={30000 + MODES.index(m)}\n" for m in modes))
            case = root / f"{unavailable}-{retry}"
            case.mkdir()
            (root / unavailable).unlink(missing_ok=True)
            with start(case, client, genesis, options[:-2]) as target:
                target("engine_forkchoiceUpdatedV4", fc(head), None)
                deadline = time.monotonic() + 30
                while target("eth_blockNumber") != hex(HEIGHT):
                    assert time.monotonic() < deadline, f"{modes} timed out"
                    time.sleep(0.05)
                assert (root / unavailable).exists()
                caps = target("eth_capabilities")
                assert caps["state"]["oldestBlock"] == hex(PIVOT if retry else 0), caps
                assert target("eth_getBlockByNumber", "latest", False)["hash"] == head
                if not retry:
                    assert target("eth_getBlockReceipts", "0x1") == source("eth_getBlockReceipts", "0x1")
        print("Empty account and bytecode replies switched provider or executed from genesis")
        peers.write_text(f"{enode}?discport={30000 + MODES.index('clean')}\n")
        moving_choice(source, root, client, genesis, options, tip)
        shifted_restart(source, root, client, genesis, options, enode, peers, head, oracle)
        peers.write_text(f"{enode}?discport={30000 + MODES.index('bad-state')}\n")
        bad_intermediate_root(source, root, client, genesis, options)
        pivot_reorg(source, root, client, genesis, helper, peers, staged, replica, head)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("client", type=Path)
    parser.add_argument("helper", type=Path)
    parser.add_argument("--geth", type=Path, default=Path(".cache/refs/go-ethereum"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--long-resume", action="store_true", help="test an expired snapshot base")
    mode.add_argument("--sparse-code", action="store_true", help="test bytecode recovery across Snap peers")
    mode.add_argument("--shared-storage", action="store_true", help="test storage trie reuse across accounts")
    mode.add_argument("--sparse-bal", action="store_true", help="test recovery from other Snap/2 peers")
    mode.add_argument("--repeat-interruptions", action="store_true",
                      help="kill and restart the Snap/1 replica before and during short body replies")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for switches in (["--snap-version", "1"], ["--sync", "snap", "--snap-version", "3"],
                         ["--sync", "snap", "--snap-version", "1", "--snap-version", "2"]):
            proc = subprocess.run([args.client, "serve", "--data", root, "--genesis",
                                   Path(__file__).with_name("genesis.json"), *switches],
                                  text=True, capture_output=True, timeout=5)
            assert proc.returncode and "--snap-version" in proc.stderr, proc
        oracle = root / "snap-check"
        source = Path(__file__).resolve().parents[1] / "tools/geth/snap/main.go"
        subprocess.run(["go", "build", "-mod=readonly", "-o", oracle, source], cwd=args.geth, check=True)
        check(args.client.resolve(), args.helper.resolve(), oracle, root, args.long_resume,
              args.sparse_bal, args.sparse_code, args.repeat_interruptions, args.shared_storage)
