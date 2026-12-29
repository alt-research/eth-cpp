"""Loopback-only ENR, discovery and peer persistence integration test.

Requires eth-rlpx built from tools/geth/rlpx/*.go against the pinned Geth.
"""
import sys
import tempfile
import time
from pathlib import Path

from engine import start


def wait_for(predicate):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("local peer connection timed out")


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
    print("Loopback discovery, signed ENRs, mesh, advertisement and reconnect passed")
