# Validation and benchmarks

See [current conformance results](conformance.md) and [performance changes](performance.md) for the subsequent comparisons. This page records the earlier build.

Measured 29 December 2026. The benchmark source revision is [fb860ef](https://github.com/alt-research/eth-cpp/commit/fb860ef37b18a3081ff453c6d83b0c728d54ea9b). The six-suite run used the client sources in [19a7a38](https://github.com/alt-research/eth-cpp/commit/19a7a38), which add the transaction and sync drivers, execution witness export and historical signature rules.

The [Orbit build](https://github.com/alt-research/eth-cpp/commit/c9109aaee1b1eae3bd448b4fd806534223fb068f) repeated all six suites on Linux with zero failures or skips. The 767 mainnet and 64 Sepolia successes matched previous height, hash and gas records. The same four incomplete witnesses remained unchecked. The initial 128-block comparison has since been extended to [genesis-to-head peer sync and Hegotá conformance](orbit.md).

## Execution fixtures

The input was the [execution-specs tests@v21.0.3](https://github.com/ethereum/execution-specs/releases/tag/tests%40v21.0.3) archive `fixtures.tar.gz`, SHA-256 `46bd48fb71a23da084218fe856fe442ab0c8d00c85c1c1aead0d2a965804fd24`. An existing copy was available on the development VM. Run the following from the repo root with the archive in the current directory.

```sh
echo '46bd48fb71a23da084218fe856fe442ab0c8d00c85c1c1aead0d2a965804fd24  fixtures.tar.gz' | shasum -a 256 -c -
mkdir -p .cache/v21
tar xzf fixtures.tar.gz -C .cache/v21
python3 tools/eest.py build/eth-cpp .cache/v21/fixtures --jobs 10
```

| Suite | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| State | 83,559 | 0 | 0 |
| Blockchain | 104,901 | 0 | 0 |
| Engine payloads | 83,694 | 0 | 0 |
| Reorg | 416 | 0 | 0 |
| Sync payloads | 18 | 0 | 0 |
| Standalone transactions | 750 | 0 | 0 |
| **Total** | **273,338** | **0** | **0** |

These are cases as counted by [the runner](../tools/eest.py). State cases compare acceptance, post-state and logs. Blockchain and Engine cases check block acceptance or rejection, execution commitments and final block hash. The basic Engine suite drives the payload decoder and transition directly. It does not require exact rejection strings or JSON-RPC error codes. Reorg scenarios drive the RPC dispatcher and compare permitted responses, including specified codes, hash labels and subsequent state, log and transaction assertions. Sync cases submit a child with an unknown parent, supply the ancestors, then resubmit and select the child. Transaction cases check acceptance, sender, hash and intrinsic gas for accepted inputs. The separate `blockchain_tests_engine_x` representation is excluded. These counts do not represent a live sync, a full Hive run or six independent sets of distinct blocks.

Native Release builds passed CTest on arm64 macOS and x86-64 Linux. AddressSanitizer and UndefinedBehaviorSanitizer on macOS passed both CTest tests, the four local mainnet examples, 416 reorg scenarios and the 768 transaction and sync cases. An optional Geth proof checker verified a stored slot, an absent slot and an absent account against the header's state root. It rejected a deliberately changed slot value.

## Chain data

At [247f66b](mainnet-retained-247f66b.json), both Linux builds reused
the existing 620 mainnet files from the [pinned eth-rattle manifest](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/docs/mainnet-blocks.csv).
Each verified 154,702 transactions and 18,900,208,822 gas. The extra
file at block 21,304,397 is outside that manifest. Both builds returned
failure on that input. A supplied branch refers to a missing trie node.
The report records the compressed file digest, branch bytes and missing
hash. The [linked recent blocks](stateless.md#code-produced-during-a-transaction)
use a separate input set across multiple revisions.

At [ebede0b](mainnet-retained-ebede0b.json) and again at
[81065d5](mainnet-retained-81065d5.json), both Linux release builds
matched every height, hash and gas count in the same 620-file manifest.
The extra file at 21,304,397 still returned exit code 1 with the same
missing node on each build. These results exclude it from the 620
and record its failure separately.

The [historical storage proofs](mainnet-storage-21304397.json) isolate
the failure at **21,304,397**. A slot changed from `0xa70` to zero.
The parent proof shows a two-child storage branch. Removing the slot
leaves the child at prefix `76b0fe59`. The client needs the child's RLP
to decide how to collapse the branch. The post-state exclusion proof
ends in an extension that refers to the same child by hash.

The [Geth proof checker](../tools/geth/proof/main.go) verified both
proofs against the canonical roots and rejected altered slot values.
A search of 9,954,934 objects in 621 retained files found no copy of
the child. The historical block remains **unchecked**. The supplementary
proofs leave the original input unchanged.

| Input | Verified | Invalid | Unchecked |
| --- | ---: | ---: | ---: |
| Mainnet 26,664,172–26,664,771 and historical samples | 620 | 0 | 1 |
| Mainnet 26,687,119–26,687,265 | 147 | 0 | 0 |
| Sepolia witnesses | 64 | 0 | 3 |

All 620 manifest heights, hashes and gas counts matched `eth-rattle/docs/mainnet-blocks.csv`. The extra historical witness at 21,304,397 lacked a required trie object. The Sepolia witnesses at 12,371,243, 12,371,263 and 12,371,283 also lacked trie data. Replay returned a failure status for incomplete inputs. The remaining rows describe successful execution against the supplied parents. They have no independent consensus-chain anchor in this test. The Hoodi genesis hash computed from a local genesis file matched Geth's `0xbbe312868b376a3001692a646dd2d7d1e4406380dfd86b98aa8a34d1557c971b`. These older witness checks cover neither Hoodi sync nor Hegotá. See the [Orbit results](orbit.md) for the later Hegotá run.

```sh
python3 tools/check_replay.py build/eth-cpp .cache/refs/eth-rattle/docs/mainnet-blocks.csv blocks/ old/ --jobs 6
```

## Paired throughput

The [raw results](benchmarks.json) include all five measured times per executable, binary digests and the input digest. These tests used 32 uncompressed mainnet witnesses at heights 26,687,119–26,687,150, totalling 944,145,290 gas. Each comparison had its own C++ run. Throughput divides total gas by median wall time in seconds, in millions of gas per second.

| Mode | Reference | C++ Mgas/s | Reference Mgas/s | C++ / reference |
| --- | --- | ---: | ---: | ---: |
| Ordered | eth-rattle stateless | 241.61 | 220.38 | 1.096× |
| Ordered | Geth adapter | 239.30 | 74.11 | 3.229× |
| Batch | eth-rattle stateless | 1,142.53 | 996.98 | 1.146× |
| Batch | Geth adapter | 1,131.72 | 196.44 | 5.761× |

The shared Linux VM ran Ubuntu 24.04.5 on an Intel Xeon reported at 2.20 GHz. Each invocation was confined to logical CPUs 4–11. The C++ build used GCC 13.3, Release and `NATIVE=ON`. The eth-rattle binary was built with Cargo's release profile. Geth used its [Go adapter](../tools/geth/main.go), which calls `core.ExecuteStateless` and compares state and receipt roots. The compared CLIs differ in input handling and validation work.

The harness alternates launch order, discards one warmup per executable and requires identical ordered height, hash and gas output on every pass. Wall time includes process startup, local file reads, parsing and validation. Ordered runs launch one process per client invocation. C++ can overlap input preparation with execution. Batch runs use eight C++ worker threads and eight independent reference processes, one pinned per CPU. Each reference process gets a fixed shard balanced by input bytes. C++ dynamically schedules the next largest file. Startup overhead, shard balance, cached files and other VM activity can affect the ratios.

These figures measure offline witness replay on one corpus. They do not measure network sync, persistent block import, validator latency, RPC throughput or a comparison with every client.

## Reproduce the comparison

Obtain the same uncompressed witnesses locally and set `BLOCKS` to their directory. The script hashes the ordered file digests and compares all client output. Use Bash on Linux with `taskset` installed. Set `--cpus` to a permitted set on the test machine.

```bash
python3 tools/references.py
cargo build --manifest-path .cache/refs/eth-rattle/Cargo.toml --release --locked \
  --target-dir .cache/cargo -p stateless
(
  cd .cache/refs/go-ethereum
  go build -mod=readonly -o ../../geth-check ../../../tools/geth/main.go
  go build -mod=readonly -o ../../geth-proof ../../../tools/geth/proof/main.go
)
python3 tests/engine.py build/eth-cpp .cache/geth-proof

files=("$BLOCKS"/266871{19..50}.json)
for mode in ordered batch; do
  options=()
  if [[ "$mode" = batch ]]; then options=(--batch --shard-reference); fi
  for ref in eth-rattle geth; do
    exe=.cache/cargo/release/stateless
    if [[ "$ref" = geth ]]; then exe=.cache/geth-check; fi
    python3 tools/compare.py "${options[@]}" --reference-name "$ref" \
      --jobs 8 --cpus 4,5,6,7,8,9,10,11 --rounds 5 \
      build/eth-cpp "$exe" "${files[@]}"
  done
done
```
