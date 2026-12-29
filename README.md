# eth-c++

Experimental C++23 Ethereum execution client. The client uses evmone for the EVM, precompiles
and transaction transitions. Its block pipeline, authenticated sparse state, witness reader,
batch updates and fixture driver live in this repository. Do not use it with a funded validator.

## Build

Use a C++23 compiler, CMake 3.24 or later, OpenSSL, SQLite and zlib development files.
The first configure fetches the dependencies pinned in [Dependencies.cmake](cmake/Dependencies.cmake).
On macOS with Homebrew, add `-DOPENSSL_ROOT_DIR="$(brew --prefix openssl@3)"` if needed.

```sh
cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DNATIVE=ON
cmake --build build -j 6
ctest --test-dir build --output-on-failure
```

Leave NATIVE off for binaries intended for other CPUs.

## Replay and test

```sh
build/eth-cpp replay --network mainnet --jobs 8 blocks/*.json
build/eth-cpp replay --batch --jobs 8 blocks/*.json.gz
build/eth-cpp fixtures --jobs 6 fixtures/blockchain_tests/for_osaka
build/eth-cpp fixtures --jobs 6 fixtures/blockchain_tests_engine/for_amsterdam
python3 tools/references.py
```

Replay accepts eth-rattle JSON files with a raw block from `debug_getRawBlock` and
a `witness` object with `headers` in ascending order, `codes` and `state`. The header
chain binds the supplied state to the block's parent. An independent source must anchor
the block hash to establish canonicality. An incomplete witness exits nonzero.
The default is one worker. With multiple workers, replay parallelizes witness hashing
and sender recovery. Batch mode assigns independent files to workers instead, keeping
results in input order. It requires memory for several witnesses at once.

Presets cover mainnet, Hoodi and Sepolia after the Merge through Amsterdam. The fixture
runner checks genesis state, block acceptance or rejection, execution commitments and
the last block hash. It does not match precise exception strings or JSON-RPC error codes.
It returns failure if no test ran. Reference checkouts, local data and build products stay
out of git. See [references.lock](references.lock) for exact revisions.
