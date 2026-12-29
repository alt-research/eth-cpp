# Mainnet history from local archives

The C++ history importer reads a concatenated RLP stream of Ethereum blocks.
The optional archive converter uses the [pinned Geth readers](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/era)
for Snappy, Era1 and ERE. Go is needed to build the converter. A temporary
Go source overlay gives it access to Geth's internal packages and leaves the
reference checkout clean. The C++ client has no Go dependency for RLP import.

## Reproduce the first 24,575 children

Run from the repository root with a configured build directory. The first
reference fetch and Go build may need network access. Set `GOPROXY=off`
for subsequent offline builds once the Go module cache is populated.

```sh
python3 tools/references.py --only ethereum/go-ethereum \
    --only NethermindEth/nethermind --only status-im/nimbus-eth1
cmake --build build --target eth-cpp pow-tests
python3 tools/era1.py --genesis .cache/history/genesis.json \
    --chain .cache/history/blocks.rlp
build/eth-cpp history --genesis .cache/history/genesis.json \
    --chain .cache/history/blocks.rlp --data .cache/history/db --jobs 6
```

With no archive arguments the converter checks the three pinned
[Nethermind Era1 samples](https://github.com/NethermindEth/nethermind/tree/c53abeaf17c18e16d3fcb19d8d1a3ebc3d5fa878/src/Nethermind/Nethermind.Era1.Test/testdata/mainnet).
It writes Geth's 8,893-account genesis allocation, preserving terminal total
difficulty as a hex string, and exports blocks 1 through 24,575. Block zero
is checked against mainnet genesis and omitted from the RLP file.

The sample imported from genesis to
`0x6e06861fcf5b367431b78f3bd12e496abe0602a6760db756c37a6445742faae3`.
It covers 24,575 blocks and 2,547 ommers, totaling 27,122 Ethash seals. These
blocks predate the first transaction. Repeating the import against the same
database checks the stored prefix and reports already present blocks.

## Replay through block 106,495

The macOS run continued with Era1 files 00003 through 00012 from the
[ethPandaOps archive](https://data.ethpandaops.io/era1/mainnet/), checked against
the published SHA-256 list. A fresh Linux run repeated the entire range.
Both matched the archive's block hash, the state root and total difficulty.
The two runs cover the same 106,495 descendants, 30,215 transactions and
9,311 ommers. This range ends before Homestead. The DAO and later fork tests
are separate checks.

| Field | Value at 106,495 |
| --- | --- |
| Hash | `0xa5a013e663319d8fed2fc069555b195b237ca4b97195b49160e2a51ae67f3cd6` |
| State root | `0xa517b945f542d42a887fc947773a63b6acaa35a6c95bdb73394cb8731fd79f74` |
| Total difficulty | `0x2b9352b0ff86f09` |

## Use other archives

Pass consecutive local files in ascending order. The optional `--start` and
`--end` heights are inclusive. Every supplied file is checked in full before
any output file is replaced. A later segment requires a database containing
its parent. The example starts after the three sample archives.

```sh
python3 tools/era1.py --chain .cache/history/next.rlp --start 24576 \
    /path/to/mainnet-00003-*.ere
build/eth-cpp history --genesis .cache/history/genesis.json \
    --chain .cache/history/next.rlp --data .cache/history/db --jobs 6
```

* Era1 inputs contain pre-Merge blocks. ERE files can cover the Merge or
  post-Merge history. The converter checks block numbers, parent links,
  transaction and ommer commitments, withdrawals when present, and receipt
  roots. It checks total difficulty and recomputes the SSZ accumulator over
  PoW headers when the archive starts before the Merge.
* ERE profiles without receipts require `--allow-no-receipts`. The converter
  reports `receipts=false` for those files. C++ execution still derives and
  checks receipt roots for imported blocks.
* Archive consistency alone cannot establish canonicality. Use trusted files
  and compare the resulting head with an independently trusted block hash.
  The converter does not verify ERE proof records or consensus-layer finality.
  The C++ importer checks ancestry, fork rules, execution and PoW seals with
  [chfast/ethash v1.1.0](https://github.com/chfast/ethash/tree/83bd5ad51acf7d7fdba215347cc805d51a194d2b).
  The normal fixture runner retains its simulated PoW behavior.

## Offline checks

```sh
ctest --test-dir build --output-on-failure -R '^pow-seals$'
build/pow-tests --nimbus .cache/refs/nimbus-eth1/tests/test_stateless
python3 tests/era1.py
```

The seal test embeds mainnet blocks 1–3 including a real ommer, and a London
header at 15,515,648. It rejects changes to the nonce, mix, difficulty, extra
data and London base fee. The [Nimbus witness check](https://github.com/status-im/nimbus-eth1/tree/3aff763823ae669b5f832daabe73abe4c985f773/tests/test_stateless)
executes blocks 100 and 73,141 independently using the supplied state and
checks seals on each child and parent. Block 73,141 executed three transactions
using 231,648 gas with hash
`0xd24707ed7813e6fdbd8bdf8bbb9847639884f5fe72c3cbe2b3f754f4d58799fd`.

The offline converter regression checks the exact sample stream, substitutes
Nimbus's first ERE for Nethermind's first Era1 and compares bytes. It also
checks a range spanning two archives, damaged and missing records, and a
synthetic Geth ERE round trip through the Merge boundary.

## Query imported mainnet history

Stop the importer and point the archive server at the same genesis file and
data directory. This starts a loopback HTTP JSON-RPC listener.

```sh
build/eth-cpp serve --mainnet-archive --data .cache/history/db \
    --genesis .cache/history/genesis.json --rpc-port 18545
```

For example, query the first block's miner balance after the block reward.

```sh
curl -s http://127.0.0.1:18545/ -H 'Content-Type: application/json' \
    -d '{"jsonrpc":"2.0","id":1,"method":"eth_getBalance","params":["0x05a56e2d52c817161883f50c441c3228cfe54d9f","0x1"]}'
```

The expected result is `0x4563918244f40000`, or 5 ETH. The same address has
zero balance at genesis. Other reads include canonical blocks and their
`totalDifficulty`, ommers, transactions, receipts, logs, state proofs, and
raw headers and blocks. `latest` is the imported head. A local history import
supplies no consensus checkpoints, so `safe` and `finalized` block queries
return null.

The server checks the stored genesis and fork schedule, canonical tip,
total difficulty and endpoint state roots on startup. It opens SQLite
read-only in one snapshot. SQLite may create a WAL shared-memory sidecar
(`chain.sqlite-shm`). Stop the server before appending more blocks, then
restart it to see the new head. Engine API, wallet signing, transaction
submission, P2P, pruning, filters, simulation and tracing are disabled in this
mode. No JWT or node key is generated.

Run `python3 tests/history.py build/eth-cpp` to check interrupted imports,
restart, historical queries and the read-only restrictions on a disposable
130-block database.
