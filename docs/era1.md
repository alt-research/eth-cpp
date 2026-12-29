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
