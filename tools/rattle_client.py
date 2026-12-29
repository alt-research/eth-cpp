#!/usr/bin/env python3
"""Translate eth-rattle's CLIENT test arguments without rewriting any RPC."""
import argparse
import os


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
args = p.parse_args()
program = os.environ["ETH_CPP"]
os.execv(program, [program, "serve", "--genesis", args.genesis, "--data", args.data,
                   "--port", args.engine, "--rpc-port", args.rpc])
