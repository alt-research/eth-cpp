# eth-c++

A C++23 Ethereum execution client for **local post-Merge chains, execution fixtures and stateless replay**. It runs a persistent, authenticated Engine API, executes blocks, builds proposals and tracks competing branches. The EVM, precompiles and transaction transition come from [evmone](https://github.com/ipsilon/evmone). The block pipeline, sparse trie, storage, fork choice, witness handling, RPC server and fixture drivers live here.

**Experimental and unaudited.** Use an isolated test chain. There is no peer discovery, network sync, production pruning or blob sidecar pool. Do not connect this client to a funded validator. The [design notes](docs/design.md) describe where validation stops.

[Orbit devnet test](docs/orbit.md) · [Performance changes and measurements](docs/performance.md) · [Validation and earlier benchmarks](docs/results.md) · [Pinned references](references.lock)

On 115 mainnet witnesses, ordered replay reached **371 Mgas/s** on eight logical CPUs. Independent batch replay reached **1,561 Mgas/s**. These are offline measurements on a shared Linux VM. See the [paired results and variability](docs/performance.md#overlapping-transaction-recovery).

## Build and test

Use a C++23 compiler, CMake 3.24+, Python 3.9+, OpenSSL, SQLite3 and zlib development files. The first build downloads sources checked against the hashes in [Dependencies.cmake](cmake/Dependencies.cmake). Only the comparison tools use Go or Rust. On macOS with Homebrew, add `-DOPENSSL_ROOT_DIR="$(brew --prefix openssl@3)"` if needed.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DNATIVE=ON
cmake --build build -j 6
ctest --test-dir build --output-on-failure
```

Leave `NATIVE` off for binaries that need to work on other CPUs. The local tests cover cache collisions and eviction, trie updates, malformed inputs, authenticated Engine sessions, signed calls and transfers, filtered logs, reorgs, restart and simulation. They also export witnesses from both sides of a fork and replay them without the database.

## Run an isolated node

```sh
build/eth-cpp serve --data data/dev --genesis tests/genesis.json --jobs 4 --port 8551
```

The sample genesis is a Cancun development chain with ID 31337 and public test accounts. Keep the same genesis and configuration on restart. A new data directory gets a SQLite database and an owner-only `jwt.hex`. The server binds to IPv4 loopback and requires an HS256 JWT with a recent `iat` on **every** request. Configure a local consensus driver with that file, or pass an existing secret file with `--jwt FILE`. Never publish the secret.

[tests/engine.py](tests/engine.py) is a runnable example using Python's standard library. It supplies the fork choice, obtains a proposal, submits it for validation, then selects it as the canonical head. Running it creates a disposable node on a free port.

```sh
python3 tests/engine.py build/eth-cpp
```

## Verify existing blocks

```sh
build/eth-cpp replay --network mainnet --jobs 8 blocks/*.json
build/eth-cpp replay --network sepolia --batch --jobs 8 sepolia/*.json.gz
build/eth-cpp replay --genesis tests/genesis.json dev-witness.json
```

Each file contains the raw RLP block in `block` and the result of `debug_executionWitness` in `witness`. The latter contains `headers` from oldest to parent, `codes` and `state`. The client also exports these inputs with `debug_getRawBlock` and `debug_executionWitness`.

Replay defaults to one worker. Ordered mode with multiple workers prepares the next witness while executing the current block. Batch mode distributes independent files across workers and prints results in input order. Memory scales with concurrent witnesses. Both modes validate each witness independently. Neither asserts that the given files make a canonical chain. Use an independently trusted hash manifest for that comparison.

```sh
python3 tools/check_replay.py build/eth-cpp mainnet-blocks.csv blocks/ old/ --jobs 8
```

The manifest has `number,hash,gas` columns. Files are named by decimal height followed by `.json` or `.json.gz`. A missing input, missing trie node, incorrect commitment or manifest mismatch fails the check.

## Test the Orbit devnet

```sh
python3 tools/orbit.py build/eth-cpp --to 128 --jobs 6
python3 tests/orbit.py build/eth-cpp
```

The first command fetches a finalized prefix of ethPandaOps orb-devnet-1 from public RPC and executes it from the pinned genesis. Add `--offline` to repeat from the cache. The second command checks serial and parallel execution and rejects altered inputs. [The Orbit runner](docs/orbit.md) implements only part of Bogota. It cannot serve this devnet or perform consensus sync.

## Reproduce conformance results

```sh
build/eth-cpp fixtures --jobs 4 fixtures/blockchain_tests_engine_reorg
python3 tools/eest.py build/eth-cpp fixtures --jobs 8
```

The second command enforces the expected counts of six suites from [execution-specs tests@v21.0.3](https://github.com/ethereum/execution-specs/releases/tag/tests%40v21.0.3). See [results](docs/results.md) for the archive digest, coverage, limitations and comparison commands.

## Download the reference sources

```sh
python3 tools/references.py
```

The downloader checks out 28 revisions in `.cache/refs` and checks each HEAD and working tree. Access to the private eth-rattle reference requires an authorized Git credential. The build is independent of those checkouts. Chain data, keys, reference sources and binaries stay outside Git.
