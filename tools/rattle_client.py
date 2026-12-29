#!/usr/bin/env python3
"""Translate eth-rattle's CLIENT test arguments without rewriting any RPC."""
import argparse
import os
from pathlib import Path
from urllib.parse import urlsplit


def loopback(value):
    ip, port = value.split(":")
    if ip != "127.0.0.1" or not 1 <= int(port) <= 65535:
        raise ValueError("the integration tests use loopback TCP ports")
    return port


p = argparse.ArgumentParser()
p.add_argument("--engine", required=True, type=loopback)
p.add_argument("--rpc", required=True, type=loopback)
p.add_argument("--genesis", required=True)
p.add_argument("--data", required=True)
p.add_argument("--listen")
p.add_argument("--public")
p.add_argument("--peers")
p.add_argument("--testing", choices=["on","off"])
p.add_argument("--hosts")
p.add_argument("--sync", choices=["full", "snap"])
p.add_argument("--history", type=int)
args = p.parse_args()
program = os.environ["ETH_CPP"]
cmd = [program, "serve", "--genesis", args.genesis, "--data", args.data,
       "--port", args.engine, "--rpc-port", args.rpc, "--legacy-engine"]
cmd.extend(["--metrics-prefix", "eth_rattle_"])
if args.sync:
    cmd.extend(["--sync", args.sync])
    if args.sync == "snap":
        # eth-rattle's fresh downloader offers snap::VERSIONS_TO_SYNC = [1].
        cmd.extend(["--snap-version", "1"])
if args.history is not None:
    cmd.extend(["--history", str(args.history)])
if args.hosts:
    cmd.extend(["--hosts", args.hosts])
if args.testing == "on":
    cmd.append("--testing")
if args.listen or args.peers:
    cmd.extend(["--transport", os.environ["ETHCPP_RLPX"]])
if args.listen:
    cmd.append("--allow-loopback-admin")
    cmd.extend(["--p2p-port", "0" if args.listen == "127.0.0.1:0" else loopback(args.listen)])
if args.listen and args.sync != "snap":
    cmd.append("--local-discovery")
    if args.public:
        cmd.extend(["--advertise", args.public])
    for seed in args.peers.split(",") if args.peers else []:
        cmd.extend(["--local-seed", seed])
elif args.peers:
    nodes = args.peers.split(",")
    if any(urlsplit(x).scheme != "enode" or urlsplit(x).hostname != "127.0.0.1" for x in nodes):
        p.error("peer tests require loopback enodes")
    directory = Path(args.data)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "test-peers.txt"
    path.write_text("\n".join(nodes)+"\n")
    cmd.extend(["--gossip", "--peers", str(path)])
os.execv(program, cmd)
