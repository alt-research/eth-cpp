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

### Check the embedded revision

A local build reads Git HEAD each time it runs. A changed revision recompiles
one small generated object and relinks the client. The
[Engine identification method](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/identification.md#L58)
reports the first four bytes of that commit, including on a detached
worktree. Uncommitted changes keep their base commit.

```sh
ETHCPP_TEST_COMMIT="0x$(git rev-parse HEAD | cut -c1-8)" python3 tests/engine.py build-dev/eth-cpp
```

The SSH helper passes the same eight hex digits to CMake without copying
the Git directory. For a source archive, use `-DETHCPP_ARCHIVE_REVISION=1234abcd`
with the actual revision. The fallback for an unidentified archive is
`00000000`. CTest checks the reported revision automatically for archives.

## Cache unchanged compilations

To use [sccache](https://github.com/mozilla/sccache), install it and put it on PATH. The opt-in setting adds C and C++ compiler launchers and sets `RUSTC_WRAPPER` for the optional Bogota Cargo build. Nothing is required for the default configuration.

```sh
cmake -S . -B build-cache -G Ninja -DBOGOTA=ON -DETHCPP_SCCACHE=ON
cmake --build build-cache --target check-fast -j 6
sccache --show-stats
python3 tools/compile_bench.py build-cache --jobs 6 --rounds 3
```

Use a trusted, current Ninja build for this measurement. The [benchmark](../tools/compile_bench.py) reruns the execution library's C++ compilation commands in temporary output directories, first directly and then through the launcher. It checks each object against the original and requires exactly one cache hit per cached object. Avoid concurrent builds using the same cache server while reading its counters.

At `77ba2e9`, 31 translation units with six jobs took 17.522 seconds to recompile without the launcher on arm64 macOS. Warm runs with sccache 0.22.0 took 0.084, 0.076 and 0.075 seconds, with 93 of 93 hits. The median ratio was 229× for unchanged object retrieval. A Linux x86-64 run also returned 31 hits with identical object bytes. The benchmark excludes linking, modified sources, Rust builds and tests. Ninja normally skips up-to-date objects altogether.

With the 40-unit library, three warm runs gave these [measurements](compiler-cache.json).
All 120 restored objects on each host matched the build byte for byte.

| Host and source | Jobs | sccache | Direct compile | Median warm restore | Direct / warm |
| --- | ---: | --- | ---: | ---: | ---: |
| arm64 macOS, a824b7a | 6 | 0.22.0 | 22.350 s | 0.121 s | 184× |
| x86-64 Linux, dc2ac00 | 4 | 0.7.7 | 141.495 s | 0.312 s | 454× |

The first Mac attempt missed twice and failed the all-hits check. We warmed
the cache before repeating. A separate Linux build with changed inputs and
paths found 211 hits among 367 cacheable requests, including 143 Rust hits.
The warm restore ratios describe only the cost of recreating unchanged C++
objects. They exclude linking, tests and changes that invalidate objects.

### Reuse compiled Geth test dependencies

The [trace comparison](../tools/geth_trace_chain.py) and
[preimage comparison](../tools/geth_preimages.py) accept multiple client
binaries per run. They compile the pinned Go reference once and run it
against each client. Pass `--build-cache` to reuse Go objects across runs.
The source copy, extracted modules, test chain and results still use
temporary directories. Go reads module archives from the local cache.

```sh
python3 tools/geth_trace_chain.py build/eth-cpp build-native/eth-cpp --raw-blocks --build-cache .cache/go-objects
python3 tools/geth_preimages.py build/eth-cpp build-native/eth-cpp --build-cache .cache/go-objects
```

## Incremental builds over SSH

[remote_build.py](../tools/remote_build.py) uses your local SSH configuration. The remote host needs Python 3.9+, CMake, Ninja, sccache and the normal compiler and library dependencies. Use an SSH alias and a separate workspace name for each toolchain.

```sh
python3 tools/remote_build.py build-host --name native -j 6 -D NATIVE=ON --target eth-cpp
python3 tools/remote_build.py build-host --name native -j 6 -D NATIVE=ON --test '^(core|engine)$'
```

The script copies the working versions of tracked files, including staged additions and unstaged edits. It skips untracked files and Git metadata. Stage new source files before running it. A deletion removes the corresponding previously synced file. When contents match, the remote file keeps its timestamp so Ninja can skip it. Each run transfers a compressed snapshot. The remote build uses `~/.cache/eth-cpp-build/native/{src,build}` in this example and refuses an existing unmarked workspace. Runs sharing a name take turns.

Repeat `--target` for individual build targets or omit it to build all default targets. Use `--test` alone for the full CTest suite. The helper defaults to `ETHCPP_SCCACHE=ON`. CMake cache settings persist between builds, so reset a setting explicitly with `-D NAME=VALUE`.

Choose a writable, executable remote filesystem with enough free space.
For an isolated compiler cache, repeat the same root, name and size on
each invocation. The size limits the sccache object store only. Source,
build outputs, dependency caches and temporary files need additional space.

```sh
python3 tools/remote_build.py build-host --workspace-root /work/eth-cpp \
  --name native --sccache-mib 700 -j 5 -D NATIVE=ON --target eth-cpp
```

The workspace keeps its objects between runs. Its private sccache server
runs while the helper holds the workspace lock. In a two-run Linux check
at `fa93abd`, a cache copied from a previous tree supplied 31 of 96 C/C++
requests. Repeating in place transferred no changed files, issued zero
compiler requests and passed the five selected CTest targets.

After a header change, the helper checks Ninja's dependency records for
tracked C and C++ sources. On Linux with sccache 0.7.7, Ninja once listed
zero dependencies for a cached object that used `node.hpp`. The old object
survived a change to the database layout and 18 tests failed. Recompiling
that source restored the core test. The helper now touches the affected
source in the remote workspace when it sees a zero count. A Linux check
with a deliberately missing dependency file rebuilt after a header edit,
returned the updated value and did no work on the next unchanged build.

For a custom toolchain, prepend remote search paths and reuse previously verified FetchContent source trees. Quote remote home paths so the remote machine expands `~`. The helper passes arguments directly to CMake.

```sh
python3 tools/remote_build.py build-host --name native -j 6 \
  --bin-dir '~/toolchain/bin' --lib-dir '~/toolchain/lib' \
  --deps '~/verified-build/_deps' -D 'CMAKE_PREFIX_PATH=~/sqlite' \
  -D NATIVE=ON --target eth-cpp
```

`--deps` sets the corresponding `FETCHCONTENT_SOURCE_DIR_<NAME>` overrides for `*-src` directories. These bypass downloads and their hash checks. Use trees from a trusted build with the same dependency pins. For an individual dependency, pass a definition such as `-D 'FETCHCONTENT_SOURCE_DIR_EVMONE=~/verified-build/_deps/evmone-src'`.

On the x86-64 Linux dev VM, two incremental `--target eth-cpp` runs with
unchanged C++ inputs completed with zero Ninja actions, taking 11.68 and
12.46 seconds including SSH. A local reproduction of the old tar staging
step triggered 49 object compilations by resetting modification times.
With the new helper, touching unchanged inputs compiled zero objects and
editing one translation unit compiled one. The VM also passed 18/18 CTests.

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

At `c837cec` on arm64 macOS with AppleClang 21, an incremental build with no source changes and nine fast tests took 0.88, 0.83 and 0.78 seconds wall time. All eleven tests took 11.83 seconds in CTest. The selected v21 command above passed 1,184 cases in 1.61 seconds. These are different test sets. The release counts in the test matrix come from separate full execution runs.

Three serial `-O3` object rebuild trials gave the following medians. Each trial compiled the translation unit again without a compiler cache. Linking was excluded.

| Translation unit | Default | Dependency headers precompiled |
| --- | ---: | ---: |
| `query.cpp` | 2.447 s | 1.798 s |
| `receipts.cpp` | 2.690 s | 1.997 s |

The precompiled header took 2.04 seconds to build. Both object files were byte-identical between configurations in this comparison. Changes to project headers leave the dependency header reusable. The option defaults to off.


## Fixture scheduling

The runner orders larger files first and gives each available worker the next file. Single-worker runs remain in path order. Rows of a state fixture share an immutable starting trie and write into separate overlays. The [regression test](../tests/fixture_states.py) checks independent allocations and deliberate wrong roots across worker counts.

In five alternating local trials with four workers, the median v21 sync run fell from 1.234 to 0.695 seconds. Peak resident memory rose from 675 to 924 MiB. Median reorg time fell from 0.531 to 0.451 seconds. On the shared Linux VM, scheduler-only trials on 83,559 state cases took a median 11.32 seconds against 12.58 seconds previously on the same eight logical CPUs. Adding overlays had little effect on this v21 sample.
