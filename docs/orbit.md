# Orbit execution replay

**The published genesis and the first 128 execution blocks of ethPandaOps orb-devnet-1 matched locally.** This is a comparison of execution commitments on a specific development network. The normal node still rejects a Bogota genesis.

On December 29, 2026, [the public EL RPC](https://rpc.orb-devnet-1.ethpandaops.io/) reported chain ID 708091751 and finalized execution height 6,239 when the captured tip was rechecked. [ethPandaOps' network specification](https://notes.ethereum.org/@ethpandaops/orb-devnet-1) activates Bogota at genesis and uses [hegota-devnet-1](https://notes.ethereum.org/@ethpandaops/hegota-devnet-1) EL images. The public gateway declined both raw block and execution witness debug calls. The runner reconstructs signed envelopes from public full-transaction responses and executes from the [published allocation](https://github.com/ethpandaops/ethereum-devnets/blob/e6e9b85df258ad1d7903bd76199bbf8cf2eba274/networks/orb/devnet-1/config/network-config/genesis.json). It needs no signing key or privileged RPC access.

| Observation | Result |
| --- | --- |
| Genesis hash | `0x71bcf39917c62c8e80f6c63101812fa44dec06ce0482c1c48d8b63ab1d104eb6` |
| Block 128 hash | `0x60d5f4e8f3c7a0cce92f2c8339c2f70986692254b77f910aed7a42e8fd55bdf6` |
| SHA-256 of concatenated binary header hashes, heights 0–128 | `73c7800860196a20a3be270ea6cdb79154aaa708d9cdb414aefbd7963063cbae` |
| Transactions | 13,206 including 12,325 dynamic-fee and 881 blob transactions |
| Total header gas used | 2,632,629,563 |
| Empty blocks | 12 |
| Withdrawals and nonempty request lists | 0 |

[The C++ runner](../src/orbit.cpp) checks the genesis hash, parent linkage, computed header and transaction hashes, sender recovery, ordered transaction and withdrawal roots, gas and blob gas, receipts root, logs bloom, requests hash, block access list hash and state root. The comparison uses an ephemeral SQLite database. Each block depends on the state computed for its predecessor. A mismatch or unsupported transaction type stops the run. The reported finalized height and reference hashes come from the RPC provider. The program does not independently verify consensus finality.

## Reproduce

[Build the client](../README.md#build-and-test), then run from the repository root with Python 3.9 or later.

```sh
python3 tools/orbit.py build/eth-cpp --jobs 6 --to 128
python3 tools/orbit.py build/eth-cpp --offline --jobs 1 --to 128
python3 tests/orbit.py build/eth-cpp
```

The [fetcher](../tools/orbit.py) verifies the pinned genesis file digest and network identity, checks the target against the finalized height, fetches missing blocks four at a time, and checks the cached target hash against the RPC. The default cache is `.cache/orbit`. Use `--cache DIR` for a separate capture. Offline mode requires the cached genesis and every requested block. It makes no network calls.

The integration test compares sequential and parallel results through block 10, then checks rejection of a changed state root, altered input, incorrect sender, unsupported transaction type, missing parent, wrong genesis and use of this fork through `serve`. The 128-block output matched byte for byte between single-worker and six-worker runs on arm64 macOS, an eight-worker run on x86-64 Linux and a macOS AddressSanitizer and UndefinedBehaviorSanitizer build. A separate live fetch reproduced heights 0–10.

## What changed

- The original client refused the devnet genesis. The isolated runner now executes the validator and builder registration queues after the Amsterdam requests. The addresses follow [Ethrex's devnet branch](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a519d10958c0822286b0fba4cd/crates/vm/system_contracts.rs#L75). The order matches [Geth's state processor](https://github.com/ethereum/go-ethereum/blob/137e737c1d3b6083061ea351ffdc3e70f5c1b934/core/state_processor.go#L240) and eth-rattle's `crates/chain/src/block.rs`. The access list limit includes 12,000 extra system items for this devnet.
- Initial execution matched through height 9. At height 10, transaction index 19 used 14,500 less gas than the RPC receipt. [EIP-8151](https://github.com/ethereum/EIPs/blob/70b153fe/EIPS/eip-8151.md) adds a raw account code read after successful recovery. Five cold reads explained the difference. The [Orbit adapter](../include/orbit_evm.hpp) charges before loading state, journals warmth and includes the paid read in the access list. It reuses the existing signature implementation. [CMake](../cmake/Dependencies.cmake) generates a host dispatch hook against pinned evmone in the build directory. Ordinary execution uses the original precompile.
- The [unit tests](../tests/core.cpp) use Geth's [ValidKey vector](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/core/vm/testdata/precompiles/ecRecover.json). They cover invalid input, gas boundaries, reverting a warm access, delegation length and isolation from ordinary Amsterdam execution.

## Compatibility limits

This is a **partial Bogota implementation**. It uses Amsterdam VM semantics with the specific changes above. It lacks frame transactions, the new PQ verification precompiles, VOUCH and its storage, SETSELFDELEGATE, and SENDALL semantics. An unimplemented opcode can produce a different execution outcome. Matching commitments on these blocks gives no assurance about blocks exercising other rules. This sample includes no registration request output or withdrawals. Blob sidecars, P2P sync, fork transitions and Orbit consensus were outside the test. Keep the runner separate from validator and production use.
