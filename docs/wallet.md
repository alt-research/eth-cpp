# Optional development wallet

Without `--wallet-key FILE`, `eth_accounts` returns `[]` and the signing methods return `-32601`. With the option, only the JWT-authenticated Engine HTTP listener exposes the wallet. The application HTTP and WebSocket endpoints keep their default behavior. The wallet has no effect on the block fee recipient.

**Use a disposable development account.** The file contains a plaintext key. Anyone with access to the Engine JWT can request signatures and submit transactions while the wallet is enabled. There is no interactive approval, spending limit or encrypted keystore. Keep this instance and its JWT isolated from production systems.

## Local example

This example uses public development key 1. Its address is funded in [the test genesis](../tests/genesis.json). Never send assets of value to it.

```sh
work=$(mktemp -d)
(
  umask 077
  printf 'eth-cpp-dev-wallet-v1:%064x\n' 1 > "$work/dev.wallet"
)
build/eth-cpp serve --data "$work/chain" --genesis tests/genesis.json \
  --port 8551 --wallet-key "$work/dev.wallet"
```

The file format is the literal prefix `eth-cpp-dev-wallet-v1:` followed by exactly 64 hex digits with an optional final newline. The file must be a regular file owned by the effective user, have one link and use mode `0400` or `0600`. A missing file, symlink, malformed value or invalid signing key stops startup. The client never generates or rewrites this file. It loads the key once. Restart without the option to disable signing.

Send a JSON-RPC request to `http://127.0.0.1:8551/` with the Engine bearer token. For example, this request signs the bytes of `hello world`.

```json
{"jsonrpc":"2.0","id":1,"method":"eth_sign","params":["0x7e5f4552091a69125d5dfcb7b8c2659029395bdf","0x68656c6c6f20776f726c64"]}
```

## Method behavior

- `eth_accounts` lists the single loaded address. Each signing request must identify that address explicitly.
- `eth_sign(address, data)` signs the EIP-191 Ethereum message prefix, decimal byte length and message bytes. The result is 65 bytes in `r || s || v` order, with `v` equal to 27 or 28.
- `eth_signTransaction(transaction)` returns `{raw, tx}` without submitting. Specify `from`, `gas`, `nonce` and either `gasPrice` or both `maxFeePerGas` and `maxPriorityFeePerGas`. The client signs for its own chain ID and rejects a conflicting one.
- `eth_sendTransaction(transaction)` fills missing gas, fee and pending nonce fields using the same path as `eth_fillTransaction`, signs and submits to the normal transaction pool. It returns the transaction hash.

Legacy transactions use EIP-155 replay protection. Types 1 and 2 support access lists and dynamic fees. Type 4 requires existing signed EIP-7702 authorizations with valid recovery and a matching or zero chain ID. The wallet does not create authorizations or sign frame transactions. Signatures use the linked libsecp256k1 implementation. The client decodes each signed transaction and checks its recovered sender before returning or submitting it.

Type 3 signing requires `maxFeePerBlobGas` and either `blobVersionedHashes`
or [raw blobs](rpc.md). Hashes alone return a signed envelope. Supplying
blobs returns a signed network wrapper ready for `eth_sendRawTransaction`.
The wallet checks supplied hashes and proofs before signing. As in
[Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/internal/ethapi/api.go#L1720-L1740),
`eth_sendTransaction` rejects blob transactions.

## Offline verification

```sh
python3 tests/wallet.py build/eth-cpp
```

The [test](../tests/wallet.py) creates temporary files and loopback nodes. It compares signatures and transaction hashes with [pinned Geth](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5) vectors generated with public development keys 1 and 2. It checks permission and authentication failures, rejects unsupported transaction formats, imports a Prague block containing signed transactions and restarts with signing disabled.
