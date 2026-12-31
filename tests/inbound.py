#!/usr/bin/env python3
"""Dial and query a real inbound loopback RLPx session, including reconnect."""
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

from engine import TO, fc, start
from peers import (await_value, data, encode, group, integer, peer_genesis, receive,
                   send, sibling_chains, take)


def bytecodes(parent, query, alloc):
    # Use two deployed contracts whose RLP length prefixes exceed one byte.
    contracts = {data(v["code"]) for v in alloc.values() if "code" in v}
    a, b = sorted((c for c in contracts if len(c) >= 56), key=len)[:2]
    ka, kb, empty = (data(query("web3_sha3", "0x" + v.hex())) for v in (a, b, b""))
    # An unknown key sharing the same last byte must not reuse ka's result.
    missing = bytes([ka[0] ^ 1]) + ka[1:]

    def check(keys, budget, codes):
        request = group(integer(18), group(*(encode(h) for h in keys)), integer(budget))
        send(parent, 0x24, request)
        expected = group(integer(18), group(*(encode(c) for c in codes)))
        assert receive(parent, 0x25) == expected, (len(keys), budget)

    check([missing] * 256, 0, [])
    check([missing, ka, kb], 0, [a])
    # Geth charges the raw code size. The second contract still fits the
    # soft limit policy even though the first one's RLP exceeds the budget.
    check([ka, missing, kb, ka], len(a) + 1, [a, b])
    check([empty, missing, ka, missing, ka, kb, ka], 1 << 20, [b"", a, a, b, a])
    check([ka] * 4, len(a), [a, a])
    check([ka, kb] * 513, 1 << 20, [a, b] * 512)
    print("Sparse, repeated and byte-limited Snap code replies passed")


def trie_nodes(parent, query, alloc, state, root_node):
    def check(reqid, paths, nodes, budget=1 << 20):
        send(parent, 0x26, group(integer(reqid), encode(state), group(*paths), integer(budget)))
        assert receive(parent, 0x27) == group(integer(reqid), group(*(encode(n) for n in nodes)))

    known = group(b"\x00")
    check(14, [known], [root_node], 256)
    # A missing storage owner invalidates the whole reply in either order.
    missing = group(encode(bytes(32)), b"\x00")
    check(19, [known, missing], [])
    check(20, [missing, known], [])
    # A known account with no slots retains its position in a mixed reply.
    address = next(a for a, entry in alloc.items() if set(entry) == {"balance"})
    address = "0x" + address.removeprefix("0x")
    proof = query("eth_getProof", address, [], "latest")
    assert proof["storageHash"] == query("web3_sha3", "0x80")
    empty = group(encode(data(query("web3_sha3", address))), b"\x00")
    check(21, [empty, known], [b"", root_node])
    check(22, [known], [root_node], 256)
    blank = group(encode(b""))
    check(23, [blank, known, empty], [root_node, root_node, b""])
    check(24, [blank, known], [root_node], 1)


def branch_sync(client, helper):
    """Fetch a displaced branch from a peer advertising a shorter canonical chain."""
    spec = peer_genesis(72)
    with tempfile.TemporaryDirectory() as tmp:
        source, target = Path(tmp) / "source", Path(tmp) / "target"
        source.mkdir()
        target.mkdir()
        with start(source, client, spec, ["--p2p-port", "0", "--transport", helper]) as provider:
            left, right = sibling_chains(provider, True)
            peers = source / "peers"
            peers.write_text(provider("admin_nodeInfo")["enode"] + "\n")
            flags = ["--gossip", "--connections", "1", "--peers", peers, "--transport", helper]
            with start(target, client, spec, flags) as replica:
                await_value(lambda: replica("net_peerCount"), "0x1")
                choice = "engine_forkchoiceUpdatedV3"
                for branch in (left, right):
                    status = replica(choice, fc(branch[-1], branch[2]), None)["payloadStatus"]
                    assert status["status"] == "SYNCING", status
                    await_value(lambda: replica("eth_getBlockByNumber", "latest", False)["hash"],
                                branch[-1])
                    assert replica("eth_getBlockByNumber", "finalized", False)["hash"] == branch[2]
                    balance = provider("eth_getBalance", TO, {"blockHash": branch[-1]})
                    assert replica("eth_getBalance", TO, "latest") == balance
                    for h in branch[3:]:
                        assert replica("debug_getRawBlock", h) == provider("debug_getRawBlock", h)
                    assert provider("eth_getBlockByNumber", "latest", False)["hash"] == right[-1]
        with start(target, client, spec) as restored:
            assert restored("eth_getBlockByNumber", "latest", False)["hash"] == right[-1]
            assert restored("eth_getBlockByHash", left[-1], False)["hash"] == left[-1]
    print("RLPx replica executed a retained side branch, reorged at the shared final block and restarted")


def main(client, helper, root):
    alloc = json.loads((root / "genesis.json").read_text())["alloc"]
    with subprocess.Popen([client, "rpc-fixtures", root / "genesis.json", root / "chain.rlp", helper],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True) as node:
        try:
            def query(method, *params):
                req = dict(jsonrpc="2.0", id=1, method=method, params=list(params))
                node.stdin.write(json.dumps(req) + "\n")
                node.stdin.flush()
                return json.loads(node.stdout.readline())["result"]

            for line in node.stderr:
                if line.startswith("RLPx listening enode://"):
                    url = line.split()[2]
                    break
            else:
                raise RuntimeError("listener did not start")
            assert query("net_listening") is True
            assert query("net_peerCount") == "0x0"
            config = query("eth_config")["current"]
            genesis = query("eth_getBlockByNumber", "earliest", False)["hash"]
            raw = data(query("debug_getRawHeader", "latest"))
            for extra, eth, snap in [([], 69, 0), (["--mux-one"], 71, 1),
                                     (["--mux", "--eth71"], 71, 2), (["--mux"], 72, 2)]:
                # Exercise the Snap offset after both ETH/71 and ETH/72.
                parent, child = socket.socketpair()
                with parent, child, subprocess.Popen([helper, url, *extra], stdin=child, stdout=child) as dialer:
                    child.close()
                    parent.settimeout(10)
                    try:
                        if extra:
                            assert receive(parent, 254) == bytes((eth, snap))
                        status = receive(parent, 0)
                        _, fields, rest = take(status)
                        assert not rest
                        assert fields.startswith(integer(eth) + integer(int(config["chainId"], 16)) +
                                                 encode(data(genesis)) +
                                                 group(encode(data(config["forkId"])), integer(0)))
                        send(parent, 0, status)
                        await_value(lambda: query("net_peerCount"), "0x1")
                        send(parent, 3, group(integer(12), group(integer(60), integer(1), integer(0), integer(0))))
                        assert receive(parent, 4) == group(integer(12), group(raw))
                        if snap:
                            bytecodes(parent, query, alloc)
                            state = data(query("eth_getBlockByNumber", "latest", False)["stateRoot"])
                            zero, limit = encode(bytes(32)), encode(b"\xff" * 32)
                            # Zero soft limit still returns the first account and
                            # both edge proofs. GetTrieNodes must agree on the root.
                            send(parent, 0x20, group(integer(13), encode(state), zero, limit, integer(0)))
                            _, reply, rest = take(receive(parent, 0x21))
                            reqid, _, reply = take(reply)
                            assert not rest and reqid == integer(13)
                            _, accounts, reply = take(reply)
                            _, account, rest = take(accounts)
                            assert account and not rest
                            _, proof, rest = take(reply)
                            assert proof and not rest
                            _, root_node, _ = take(proof)
                            if snap == 1:
                                trie_nodes(parent, query, alloc, state, root_node)
                            else:
                                # BAL replies use the same positional RLP as ETH/71.
                                send(parent, 18, group(integer(15), group(zero)))
                                send(parent, 0x28, group(integer(15), group(zero), integer(256)))
                                missing = group(integer(15), group(encode(b"")))
                                assert receive(parent, 19) == missing
                                assert receive(parent, 0x29) == missing
                            if eth >= 72:
                                # Cells is the final ETH/72 code. The next wire
                                # code belongs to Snap GetAccountRange.
                                mask = encode(bytes([255] * 16))
                                send(parent, 20, group(integer(17), group(zero), mask))
                                assert receive(parent, 21) == group(integer(17), group(), group(), mask)
                            send(parent, 0x20, group(integer(16), zero, zero, limit, integer(256)))
                            assert receive(parent, 0x21) == group(integer(16), group(), group())
                    finally:
                        dialer.terminate()
                await_value(lambda: query("net_peerCount"), "0x0")
        finally:
            node.stdin.close()
            node.wait(timeout=10)
            assert node.returncode == 0


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], Path(sys.argv[3]) if len(sys.argv)>3 else Path(".cache/refs/execution-apis/tests"))
    branch_sync(sys.argv[1], sys.argv[2])
