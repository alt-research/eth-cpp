#!/usr/bin/env python3
"""Dial and query a real inbound loopback RLPx session, including reconnect."""
import json
from pathlib import Path
import socket
import subprocess
import sys
from peers import await_value, data, encode, group, integer, receive, send, take


def main(client, helper, root):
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
            for _ in range(2):
                parent, child = socket.socketpair()
                with parent, child, subprocess.Popen([helper, url], stdin=child, stdout=child) as dialer:
                    child.close()
                    parent.settimeout(10)
                    try:
                        status = receive(parent, 0)
                        _, fields, rest = take(status)
                        assert not rest
                        assert fields.startswith(integer(69) + integer(int(config["chainId"], 16)) +
                                                 encode(data(genesis)) +
                                                 group(encode(data(config["forkId"])), integer(0)))
                        send(parent, 0, status)
                        await_value(lambda: query("net_peerCount"), "0x1")
                        send(parent, 3, group(integer(12), group(integer(60), integer(1), integer(0), integer(0))))
                        assert receive(parent, 4) == group(integer(12), group(raw))
                    finally:
                        dialer.terminate()
                await_value(lambda: query("net_peerCount"), "0x0")
        finally:
            node.stdin.close()
            node.wait(timeout=10)
            assert node.returncode == 0


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], Path(sys.argv[3]) if len(sys.argv)>3 else Path(".cache/refs/execution-apis/tests"))
