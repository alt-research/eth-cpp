# Fast development checks

Configure once. Ninja tracks header changes. Precompiling two stable dependency headers is optional. Use a separate build directory to keep normal release and development binaries available.

```sh
cmake -S . -B build-dev -G Ninja -DBOGOTA=ON -DETHCPP_PCH=ON
cmake --build build-dev -j 6 --target check-fast
cmake --build build-dev -j 6 --target check
```

Both targets incrementally build the client and the core tests before running CTest. The default parallelism is four tests. Set `-DETHCPP_TEST_JOBS=2` at configure time on smaller machines.

* `check-fast` runs all local tests except the `integration` label. That includes the Engine, RPC, pruning and tracing tests. Bogota builds also exercise inclusion lists and frame-aware simulation.
* `check` runs every local CTest, including peer sessions and blob proofs. It still needs the separate [external test runs](conformance.md#reproduce) for release evidence.

## Focus a fixture run

```sh
python3 tools/eest.py --list-suites
python3 tools/eest.py --hegota --list-suites
python3 tools/eest.py build-dev/eth-cpp /path/to/v21/fixtures --jobs 6 \
  --suite transaction_tests --suite blockchain_tests_sync \
  --suite blockchain_tests_engine_reorg
```

Each selected suite must meet its pinned count with no failures or skips. Repeated names run once. The result states how many suites and cases ran. For the full v21 release omit all `--suite` flags. For Hegotá, use its own fixture directory and add `--hegota`.

## Local measurements

On arm64 macOS with AppleClang 21, an incremental build with no source changes and nine fast tests took 0.88, 0.83 and 0.78 seconds wall time. All eleven tests took 11.83 seconds in CTest. The selected v21 command above passed 1,184 cases in 1.61 seconds. These are different test sets. The release counts in the test matrix come from separate full execution runs.

Three serial `-O3` object rebuild trials gave the following medians. Each trial compiled the translation unit again without a compiler cache. Linking was excluded.

| Translation unit | Default | Dependency headers precompiled |
| --- | ---: | ---: |
| `query.cpp` | 2.447 s | 1.798 s |
| `receipts.cpp` | 2.690 s | 1.997 s |

The precompiled header took 2.04 seconds to build. Both object files were byte-identical between configurations in this comparison. Changes to project headers leave the dependency header reusable. The option defaults to off.
