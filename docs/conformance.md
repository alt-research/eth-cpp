# Execution conformance and cross-client tests

On December 29, 2026, the C++ client passed **925,991 execution-spec case runs** across two pinned releases on a Linux x86-64 dev VM. That count includes overlapping releases and two encodings of Engine tests. The external client checks below have outstanding failures. The results establish coverage of specific fixtures. Complete feature parity remains open.

[Machine-readable results](conformance.json) include method counts, every eth-rattle test outcome, the Reth and legacy failures, Erigon gas comparisons and a Linux peer import. [Source pins](../references.lock) identify the 28 reference checkouts. The [Orbit report](orbit.md) covers live sync. [Performance](performance.md) reports separate benchmarks.

## Execution specifications

| Fixture format | [v21.0.3](https://github.com/ethereum/execution-specs/releases/tag/tests%40v21.0.3) | [Hegotá devnet 1](https://github.com/ethereum/execution-specs/releases/tag/tests-hegota-devnet%40v1.0.0) |
| --- | ---: | ---: |
| Transaction | 750 | 960 |
| State | 83,559 | 135,241 |
| Blockchain | 104,901 | 166,861 |
| Engine | 83,694 | 132,679 |
| Engine X | 83,694 | 132,679 |
| Engine reorg | 416 | 512 |
| Sync | 18 | 27 |
| **Passed** | **357,032** | **568,959** |
| Failed or skipped | 0 | 0 |

[The runner](../tools/eest.py) requires each count and fails on skipped cases. [The fixture driver](../src/fixtures.cpp) checks transaction acceptance, sender, hash and intrinsic gas, state roots and logs, block commitments, rejection and the selected final hash as applicable. Basic Engine and Engine X use the payload decoder and transition directly. They check acceptance versus rejection without requiring exact error strings. Engine X validates each allocation's root, isolates writes per graph and checks the supplied post-state changes. There were 2,575 shared groups in v21 and 4,003 in Hegotá. The optional Engine X sync announcements are outside this replay path, as described in the [upstream format](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/fixtures/blockchain.py#L1193).

Reorg tests use RPC dispatch and check permitted results. The dedicated sync fixtures provide ancestry locally. Peer retrieval was tested separately. The Bogota build uses embedded Ethrex LEVM. The standalone evmone build still lacks complete frame and verifier execution.

## RPC, tracing and node behavior

| Suite | Passed / attempted | What ran |
| --- | ---: | --- |
| [ethereum/execution-apis](https://github.com/ethereum/execution-apis/tree/074c220c6a19b89f5c75642c23a44e036c35a60c/tests) | 470 / 470 | All pinned IO files, including 148 tracing and 107 simulation cases |
| [Besu](../tools/besu_tests.py) | 377 / 377 | Every debug-geth response on its supplied 41-block chain. 40 selector, 90 call, 47 flat call and 200 prestate traces |
| Besu eth/simulateV1 | 2 / 17 | Strict comparison, including wording, on a separate 45-block chain |
| Besu testing_buildBlockV1 | 11 blocked | Incompatible archival Amsterdam header |
| [Geth native tracer fixtures](../tools/trace_vectors.py) | 53 / 81 | Call, call with logs, flat call, prestate and prestate diff |
| [Erigon native tracer fixtures](../tools/trace_vectors.py) | 52 / 77 | Same five categories, with overlap between the two repositories |
| Reth rpc-compat | 20 / 24 | Strict response comparison on its 45-block chain |
| Ethrex EF runner fixtures | 11 / 11 | Five JSON files including block access lists and rejected blocks |
| [eth-rattle](../tools/rattle_tests.sh) | 17 / 42 | Complete pinned client Engine integration target. 17 failed, 8 stopped on unsupported CLI arguments |

The [RPC checker](../tools/rpc-spec/main.go) generates OpenRPC from the pinned execution-apis sources and uses the upstream script runner. It checks response schemas, fixture values and error codes, ignoring error message wording. Successful `speconly` cases use schema and script checks. Inputs can deliberately violate request schemas. The isolated in-memory driver executes each fixture chain and applies the supplied fork choice. Only this driver enables `testing_buildBlockV1` and `testing_commitBlockV1`. Tracing and multi-block simulation on Bogota are unsupported.

Besu's simulation genesis uses the spelling `chainID`. The test adapter maps it to `chainId` in a temporary copy. Differences include synthetic block hashes, error text, delegation and override handling, and transfer log order. The older block-building chain omits the Amsterdam slot field. The [upstream test](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/java/org/hyperledger/besu/ethereum/api/jsonrpc/bonsai/TestingBuildBlockJsonRpcHttpBySpecTest.java#L54) explicitly skips header validation. This driver verifies the chain before issuing test requests, so those cases stopped at the first block.

The additional [trace driver](../tests/trace_vectors.cpp) runs the signed transactions on their supplied pre-states. It evaluates fork activation for each isolated block and omits flat trace metadata excluded from the upstream structs. The remaining comparison is stricter than Go struct decoding. In each repository 11 flat trace differences disappear when omitted fields receive Go zero values. They remain failures here. Other differences involve failed calls, error descriptions, log indices, precompiles, code removal and account lifecycle. The vector runner excludes JavaScript legacy tracers and the ERC-7562 tracer.

All four Reth failures report an extra `blockTimestamp` in `eth_getLogs`. The [pinned execution API schema](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/receipt.yaml#L29) includes that field. A [separate diagnostic](../tools/reth_logs.py) checked the block hash and timestamp of every returned log against the corresponding canonical block. After removing only that key in the diagnostic, all four responses matched the archived expectations, covering 25 log entries. The strict results above retain the failures.

The eth-rattle tests drive real HTTP clients with a [CLI translator](../tools/rattle_client.py). Responses are unmodified. Passing cases include JWT authentication, competing branches, invalid ancestry, recovery, a 200-block peer catch-up, [synchronous transaction receipts](https://eips.ethereum.org/EIPS/eip-7966) and blob exchange. Remaining differences include ETH/71 and Snap negotiation, discovery, filtering and subscriptions, block access list RPCs, inclusion lists, and client-specific flags for Snap, HTTP hosts and testing. Two restart tests depend on eth-rattle's own files. They could not directly manipulate this client's SQLite layout. The C++ [live sync test](../tests/sync.py) separately covers interrupted import, restart and corrupted data.

## Client and legacy vectors

The [vector adapter](../tools/client_vectors.py) feeds selected upstream data and ported assertions to [the C++ VM, decoder and trie](../tests/vectors.cpp). Counts refer to adapter cases. The native language test suites and every integration environment of each project were outside this run.

| Source | Passed / attempted | Coverage |
| --- | ---: | --- |
| Geth | 3,584 / 3,584 | Opcode and precompile vectors |
| Erigon | 2,812 / 2,880 | Opcode and precompile vectors |
| Nimbus | 2,190 / 2,190 | Precompile fixtures |
| Nethermind | 151 / 151 | BLS vectors |
| EthereumJS | 160 / 160 | BLS vectors |
| ETH2030 | 3,584 / 3,584 | Linked Geth templates, duplicated coverage |
| Aleth | 8 / 8 | Modular exponentiation |
| Silkworm | 4 / 4 | ECRecover, SHA-256 and RIPEMD-160 |
| py-evm | 76 / 76 | Ropsten header round trips and modular exponentiation under two gas schedules |
| OpenEthereum | 11 / 11 | Block round trips, transaction trie, count and header hash |
| Trinity | 3 / 3 | Early mainnet blocks, including the linked pair |
| EthereumJ | 1 / 1 | 215 historical trie node hashes and two account lookups |
| Ethrex | 1 / 1 | 20 linked blocks and three pinned hashes |
| ethereum/tests | 68 / 68 | RLP and secure trie |

All 68 Erigon mismatches occurred after output validation. The older BLS `-eip` files account for 63 gas discrepancies. For example G1 addition expects 500 versus 375 under [EIP-2537](https://eips.ethereum.org/EIPS/eip-2537). Five P-256 cases expect 3,450 versus 6,900 under [EIP-7951](https://eips.ethereum.org/EIPS/eip-7951). Erigon’s [active BLS tests](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/vm/contracts_test.go#L350) read the files without the older suffix. Its [P-256 tests](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/vm/contracts_test.go#L393) distinguish two implementations. The Ethereum client implements EIP-7951. The runner preserves both sides of each comparison. The py-evm vector with a 256-bit modulus length checks out-of-gas under each fork. The adapter removes a trailing comma from one Nimbus input before parsing.

| Additional input | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| ethereum/tests TransactionTests | 2,966 | 0 | 0 |
| GeneralStateTests | 37,724 | 0 | 0 |
| BlockchainTests | 38,906 | 4 | 6 |
| evmone CLI blockchaintest | 0 | 8 | 0 |
| evmone CLI statetest | 0 | 1 | 7 |

The four legacy blockchain failures come from `InvalidBlocks/bcExpectSection`. The fixture comments identify retesteth self-tests. They supply a wrong genesis RLP, a wrong last hash or an unexpected exception expectation in two forks. The six skips are fields of the archive's `.meta/index.json`. Running just that metadata file reproduced the six skips. Historical transaction tests check the isolated envelope, without balance validation. The legacy Constantinople label uses Petersburg rules. Historical imports do not check Ethash seals.

The evmone CLI inputs exercise its own test loader. Some omit chain configuration or signed transaction bytes, use placeholder roots or incomplete headers, or intentionally supply invalid and empty files. The raw attempts above failed to run as full execution fixtures. No missing state or signatures were fabricated. Full Hive, GraphQL, benchmarkoor workloads, an independent consensus client and full mainnet sync remain unverified.

## Reproduce

Build with `BOGOTA=ON` using the [Orbit guide](orbit.md). Download the archives with the digests in [v21 results](results.md#execution-fixtures) and [Hegotá coverage](orbit.md#fork-coverage-and-limits). Extract to separate directories. The two paths below must each contain the seven suite directories, including `blockchain_tests_engine_x/pre_alloc`. Use an authorized checkout for the private reference.

```sh
python3 tools/references.py
cmake --build build --target eth-cpp el-vectors trace-vectors -j 6
ctest --test-dir build --output-on-failure
python3 tools/eest.py build/eth-cpp path/to/v21/fixtures --jobs 10
python3 tools/eest.py build/eth-cpp path/to/hegota/fixtures --hegota --jobs 12
bash tools/rpc-spec/run.sh build/eth-cpp
python3 tools/besu_tests.py build/eth-cpp
build/eth-cpp fixtures .cache/refs/ethrex/tooling/ef_tests/runners/tests/fixtures
ETHCPP_RLPX="$PWD/.cache/rpc-spec/eth-rlpx" bash tools/rattle_tests.sh build/eth-cpp --all
```

Run the following checks individually. The strict Reth, vector, additional Besu, full eth-rattle, evmone and legacy blockchain commands exit nonzero on the differences described above.

```sh
refs=.cache/refs
.cache/rpc-spec/check build/eth-cpp .cache/rpc-spec/refs-openrpc.json \
    "$refs/reth/crates/rpc/rpc-e2e-tests/testdata/rpc-compat"
python3 tools/reth_logs.py build/eth-cpp
python3 tools/client_vectors.py build/el-vectors
python3 tools/trace_vectors.py build/trace-vectors
python3 tools/besu_tests.py build/eth-cpp --suite eth/simulateV1
python3 tools/besu_tests.py build/eth-cpp --suite testing_buildBlockV1
build/eth-cpp fixtures --jobs 4 "$refs/tests/TransactionTests"
mkdir -p .cache/legacy
tar xzf "$refs/tests/fixtures_general_state_tests.tgz" -C .cache/legacy
tar xzf "$refs/tests/fixtures_blockchain_tests.tgz" -C .cache/legacy
build/eth-cpp fixtures --jobs 4 .cache/legacy/GeneralStateTests
build/eth-cpp fixtures --jobs 4 .cache/legacy/BlockchainTests
build/eth-cpp fixtures "$refs/evmone/test/integration/evmone-cli/test/blockchaintest"
build/eth-cpp fixtures "$refs/evmone/test/integration/evmone-cli/test/statetest"
```

Release CTest passed on arm64 macOS and x86-64 Linux. A separate macOS evmone build with AddressSanitizer and UndefinedBehaviorSanitizer passed CTest, four mainnet witnesses, 416 reorg cases, the 470 execution API cases and 377 Besu comparisons. The sanitizer runs exclude the Rust backend. The local suite also tested Geth proof verification, two independent RLPx connections and interrupting and resuming a live 201-block sync.
