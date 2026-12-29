"""Loopback-only ENR, discovery and peer persistence integration test.

Requires eth-rlpx built from tools/geth/rlpx/*.go against the pinned Geth.
"""
import base64
import sys
import tempfile
import time
import zlib
from pathlib import Path

from engine import TO, ZERO, extended_genesis, fc, start
from frame import rlp
from peers import take


def wait_for(predicate):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("local peer connection timed out")


def record(info):
    text = info["enr"]
    assert text.startswith("enr:")
    _, fields, tail = take(base64.urlsafe_b64decode(text[4:] + "==="))
    assert not tail
    _, signature, fields = take(fields)
    assert len(signature) == 64
    _, sequence, fields = take(fields)
    entries = {}
    while fields:
        _, key, fields = take(fields)
        entries[key], _, fields = take(fields)
    return int.from_bytes(sequence, "big"), entries[b"eth"]


def rewind(root):
    flags = ("--p2p-port", "0", "--transport", sys.argv[2], "--local-discovery")
    spec = extended_genesis()
    spec["config"].update(pragueTime=12, osakaTime=12)
    for address in ("0x00000961ef480eb55e80d19ad83579a64c007002",
                    "0x0000bbddc7ce488642fb579f8b00f3a590007251"):
        spec["alloc"][address] = {"balance": "0x0", "code": "0x00"}
    for name in ("maker", "replica"):
        (root / name).mkdir()
    with start(root / "maker", genesis=spec, extra=flags) as a, \
            start(root / "replica", genesis=spec, extra=flags) as b:
        genesis = a("eth_getBlockByNumber", "earliest", False)["hash"]
        checksum = zlib.crc32(bytes.fromhex(genesis[2:]))
        before = rlp([[checksum.to_bytes(4, "big"), 12]])
        # Prague and Osaka share one timestamp, so the fork ID includes it once.
        checksum = zlib.crc32((12).to_bytes(8, "big"), checksum)
        after = rlp([[checksum.to_bytes(4, "big"), 0]])
        initial = [rpc("admin_nodeInfo") for rpc in (a, b)]
        assert all(record(info)[1] == before for info in initial)

        def refreshed(rpc, prior, expected):
            wait_for(lambda: record(rpc("admin_nodeInfo"))[1] == expected)
            info = rpc("admin_nodeInfo")
            assert info["id"] == prior["id"] and info["enode"] == prior["enode"]
            assert record(info)[0] > record(prior)[0]
            return info

        method = "engine_forkchoiceUpdatedV3"
        attrs = dict(timestamp="0xc", prevRandao=ZERO, suggestedFeeRecipient=TO,
                     parentBeaconBlockRoot=ZERO, withdrawals=[])
        built = a("engine_getPayloadV5", a(method, fc(genesis), attrs)["payloadId"])
        block = built["executionPayload"]
        for rpc in (a, b):
            assert rpc("engine_newPayloadV4", block, [], ZERO, built["executionRequests"])["status"] == "VALID"
        assert a(method, fc(block["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
        advanced = refreshed(a, initial[0], after)
        # A known payload does not change the advertised fork until canonical.
        assert b("admin_nodeInfo")["enr"] == initial[1]["enr"]
        assert b(method, fc(block["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
        remote = refreshed(b, initial[1], after)

        def negotiated(version):
            for rpc in (a, b):
                peers = rpc("admin_peers")
                if len(peers) != 1 or set(peers[0]["caps"]) != {f"eth/{version}", "snap/2"}:
                    return False
            return True

        # The discovery helper verifies the refreshed ENR signature on resolve.
        assert a("admin_addPeer", remote["enr"])
        wait_for(lambda: negotiated(72))
        # A new head on the same fork should not bump the ENR sequence.
        attrs["timestamp"] = "0x18"
        child = b("engine_getPayloadV5", b(method, fc(block["blockHash"]), attrs)["payloadId"])
        payload = child["executionPayload"]
        assert b("engine_newPayloadV4", payload, [], ZERO, child["executionRequests"])["status"] == "VALID"
        assert b(method, fc(payload["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
        # Only the dialer rewinds. Its automatic reconnect must cap ETH,
        # even though the remote peer can still accept 72.
        assert a(method, fc(genesis), None)["payloadStatus"]["status"] == "VALID"
        refreshed(a, advanced, before)
        wait_for(lambda: negotiated(71))
        assert b("admin_nodeInfo")["enr"] == remote["enr"]


def check(root):
    flags = ("--p2p-port", "0", "--transport", sys.argv[2], "--local-discovery")

    def node(name, *options):
        return start(root / name, extra=(*flags, *options))

    with node("A") as first:
        a = first("admin_nodeInfo")
        assert a["enode"].endswith("@" + a["listenAddr"]) and a["enr"].startswith("enr:")
        assert a["protocols"]["eth"]["network"] == 31337
        with node("B", "--local-seed", a["enode"]) as second:
            b = second("admin_nodeInfo")
            with node("C", "--local-seed", b["enr"]) as third:
                mesh = (first, second, third)
                wait_for(lambda: all(rpc("net_peerCount") == "0x2" for rpc in mesh))
                for rpc in mesh:
                    peers = rpc("admin_peers")
                    assert len(peers) == 2 and len({p["id"] for p in peers}) == 2
                    assert all(p["name"].startswith("eth-cpp/") for p in peers)
                    # The development genesis is Cancun. The ETH cap must leave
                    # Snap/2 and the local-node identity handshake intact.
                    assert all(set(p["caps"]) == {"eth/71", "snap/2"} for p in peers)
        for address in ("203.0.113.5", "203.0.113.5:9"):
            with node("hidden", "--advertise", address) as hidden:
                info = hidden("admin_nodeInfo")
                assert info["ip"] == "203.0.113.5"
                assert info["enode"].endswith("@" + info["listenAddr"])
                if ":" in address:
                    assert info["listenAddr"] == address
                first("admin_addPeer", info["enr"], error=-32602)

        with node("D") as fourth:
            assert fourth("net_peerCount") == "0x0"
            for invalid in ("enode://00@127.0.0.1:1", "enr:-IS4QHCYrYZbAKWCBRlAy5zz",
                            a["enode"].replace("127.0.0.1", "203.0.113.5"), a["enode"] + "?foo"):
                fourth("admin_addPeer", invalid, error=-32602)
            assert fourth("admin_addPeer", a["enr"])
            wait_for(lambda: fourth("net_peerCount") != "0x0")
            assert (root / "D" / "nodes").read_text().splitlines() == [a["enode"]]
            own_id = fourth("admin_nodeInfo")["id"]
        with node("D") as again:
            assert again("admin_nodeInfo")["id"] == own_id
            wait_for(lambda: again("net_peerCount") != "0x0")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check(Path(folder))
        rewind(Path(folder))
    print("Loopback discovery, signed ENRs, mesh, advertisement and Osaka rewind passed")
