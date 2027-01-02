# Offline client execution and vector checks

Use the local reference checkouts at the revisions in [references.lock](../references.lock). The adapters read the pinned Git objects with automatic fetching disabled. They leave the fixtures unchanged. Run from the project root with a configured build.

```sh
cmake --build build --target eth-cpp el-vectors
python3 tools/geth_chain.py build/eth-cpp
python3 tools/upstream_vectors.py build/el-vectors --overlap
python3 tools/ethrex_vectors.py build/eth-cpp --overlap --ethereum
```

The default input directory is `.cache/refs`. Pass `--geth PATH_TO_GETH` to the first adapter or `--refs PATH_TO_REFS` to the other two. Omit `--overlap` to skip comparisons with earlier vectors. Omit `--ethereum` to run only Ethrex data in the final command. Each command exits nonzero on a mismatch.

## Ethrex

On Linux the [extended adapter](../tools/ethrex_vectors.py) ran all
the checks in the table below, plus 1,030 precompile vectors from
[Ethrex's guest EVM](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/guest-program-v2/crates/evm/tests/precompiles.rs).
The [two builds](linux-vectors-e85f089.json) used client revision
`27fb73f` and vector runner revision `e85f089`. Both used the same C++
EVMC host for the precompile probes. The separate Bogota frame checks
exercised the native and LEVM backends.

| Gas supplied to each call | Passed per build |
| --- | ---: |
| 2⁶² | 1,030 / 1,030 |
| Exact charge in the fixture | 1,030 / 1,030 |
| One less than a positive charge | 963 / 963 |

The 3,023 probes cover 18 precompile addresses. The 743 successful
inputs require exact output bytes and gas use. For the 222 charged
errors, the probes distinguish a precompile failure at the charge from
an out-of-gas result one unit below it. The remaining 65 errors occur
before a debit in the source fixtures. EVMC exposes the frame result,
output and remaining gas. It cannot reveal every internal exception
type or the balance just before an exceptional halt. All 11 negative
controls rejected the altered expectations or inputs.

The [Ethrex adapter](../tools/ethrex_vectors.py) reads [guest-program v2 inputs](https://github.com/lambdaclass/ethrex/tree/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/guest-program-v2/crates) and a Hoodi witness. The following checks passed on macOS arm64. The counts describe separate formats and overlap existing execution tests.

| Pinned input | Passed | Checked by the C++ client |
| --- | ---: | --- |
| `primitives/tests/data/u256.json` | 5,320 / 5,320 | All 256 output bits from 26 arithmetic, comparison and bitwise opcodes under Osaka |
| `evm/tests/data/executed.json` | 36 / 36 | Amsterdam transaction acceptance, post-state root and log hash |
| `evm/tests/data/state-tests.json` | 2 / 2 | Rejection, unchanged state root and log hash |
| `evm/tests/data/post-states.json` | 2 / 2 | Already applied transactions rejected against the supplied post-state |
| `trie/tests/data/roots.json` | 71 / 71 | Raw-key mutations, lookups, strict neighbors, proof replay and batch roots |
| `fixtures/cache/rpc_prover/cache_hoodi_1265656.json` | 1 / 1 | Stateless execution of 11 signed transactions and 16 withdrawals |

The opcode inputs include 5,319 distinct programs. The pinned Geth and Erigon opcode rows in [client_vectors.py](../tools/client_vectors.py) contain 475 of those programs. The other 4,844 are additional inputs relative to that comparison. The [EVMT state inputs](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/guest-program-v2/crates/evm/tests/fixture_vectors.rs) derive from Ethereum execution-spec tests. The adapter decodes their original signed transactions, allocations, block environments and 66-byte expected results. The client runs them through `fixtures` with zero skips.

Hoodi block 1,265,656 used 4,402,947 gas. The adapter re-encodes the supplied Prague header, signed type-2 and type-3 transactions and withdrawals as RLP. The client replays them using the six supplied ancestor headers, 1,705 state nodes and 22 pieces of code. The computed block hash matched the [separate Ethrex assertion](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/test/tests/l2/storage/prover_input_compat_tests.rs#L55-L61) of `0xac77c202b2b33da757f785a4c240333c7d148bc2558f19c483e42fe3ca1ce6db`. This checks execution against the supplied witness. It establishes neither consensus finality nor blob data availability.

Four negative controls require the client to reject an incorrect arithmetic result, an altered trie root, an altered state root and a witness missing its trie nodes. They operate on temporary copies.

## Raw trie roots

The [vector runner](../tests/vectors.cpp) applies each write or deletion in order and immediately looks up the affected key. At the final root it checks every distinct key again, including deleted keys, and repeats each lookup with only its proof nodes. It also builds a fresh trie in one batch from the final values and compares the root. All 71 Ethrex cases run by default. They cover 3,867 operations, including repeated writes and empty keys.

The runner also checks the largest live key strictly below each probe and
the smallest live key strictly above it. An independent ordered map supplies
the expected keys after each edit and for each distinct key at the final
root. Three more probes cover the empty key, a single zero byte and the
largest 32-byte key. These checks passed all 7,777 probe pairs in the Ethrex
histories. A pair exercises both directions.

The previous raw-key run failed 43 cases where one key was a prefix of another. Such tries need a branch that can hold a value and children together. The [raw-key implementation](../src/trie.cpp) supports keys of up to 32 bytes. The separate path for hashed account and storage keys and RLP-encoded transaction and receipt indices keeps its prefix-free checks.

With `--ethereum` the adapter also reads [ethereum/tests TrieTests](https://github.com/ethereum/tests/tree/c67e485ff8b5be9abc8ad15345ec21aa22e290d9/TrieTests).
All five ordered cases in `trietest.json` passed, including the branch value
update. All seven maps in `trieanyorder.json` passed every insertion
permutation. This gives 48 root checks across 12 fixtures. A thirteenth
fixture, [`trietestnextprev.json`](https://github.com/ethereum/tests/blob/c67e485ff8b5be9abc8ad15345ec21aa22e290d9/TrieTests/trietestnextprev.json),
passed all 12 predecessor and successor pairs. It supplies three keys
without values, so the runner assigns them the same nonempty value.
An empty string in an expected result means no neighbor. An empty query
string probes the zero-length key. The existing 68 Ethereum RLP and secure
trie adapter cases still pass.

### Generated comparisons with Geth

With Go 1.25 or newer and the pinned Geth checkout, run the following commands.

```sh
python3 tools/geth_trie.py build/el-vectors --checkpoints
python3 tools/geth_trie.py build/el-vectors --case chain-000-step2
```

[The generator](../tools/geth_trie.py) uses seed `0xcea59d28312` for 2,048
histories with 61,789 edits. The [Go helper](../tools/geth/trie/main.go)
computes each root with Geth's trie and checks a sorted rebuild. Before
comparing histories, the runner verifies that C++ rejects an altered root
and distinguishes an empty neighbor key (`"0x"`) from absence (`null`) in
both positive and negative controls. With `--checkpoints` it compares
another 1,714 intermediate states across 64 histories. All 3,762 roots
matched over 87,870 replayed edits. The independent map checks passed all
151,365 neighbor pairs on those histories. These generated comparisons are
counted separately from the upstream fixtures. Use `--case` to rerun an
individual history or checkpoint and `--geth PATH` to select the checkout.

## Geth chain

Run the [Engine recovery test](../tests/geth_recovery.py) on a Linux
test host with a writable scratch directory.

```sh
python3 tests/geth_recovery.py build/eth-cpp --geth .cache/refs/go-ethereum --work-dir .
```

The test uses its own temporary database and stops its own server with
SIGKILL after a valid payload and again after fork choice at each of
12 heights. This includes both sides of every payload version transition.
After each restart the server must select the saved payload without
resubmission or retain the acknowledged fork choice, respectively.
It then checks all 600 canonical block hashes, state and receipt roots,
and the identity and order of all 612 receipts. These are process
interruptions. They do not simulate a power loss.

[The adapter](../tools/geth_chain.py) runs two independent in-memory `rpc-fixtures` processes using [Geth's devp2p test data](https://github.com/ethereum/go-ethereum/tree/3c308e7c515e72f6494fba4326a60fa1e440f7c5/cmd/devp2p/internal/ethtest/testdata). It imports `chain.rlp` in one process. The other starts from `genesis.json` and applies blocks 1 through 600 using the original `newpayload.json` requests. The genesis entry serves as a comparison against the constructed genesis. All 600 child payloads returned `VALID` with the expected latest valid hash, including 5 V2, 6 V3, 24 V4 and 565 V5 calls. The final `engine_forkchoiceUpdatedV4` returned `VALID`.

Both runs passed the following checks on the same 600 blocks.

| Comparison | Count per run |
| --- | ---: |
| Canonical blocks checked against payload fields and byte-for-byte RLP | 600 |
| Raw signed transactions | 612 |
| Amsterdam block access lists | 565 |
| Withdrawals | 45 |
| Accounts checked for balance, nonce, code, code hash and storage root | 48 |
| Storage values from `eth_getProof` | 1,814 |
| Indexed receipt records checked against `txinfo.json` | 407 |
| Deployment and request receipts | 3 each |
| EIP-7702 authorization target and delegation marker | 1 |

The adapter compares the receipts root of every block with Geth. The metadata for attempted emissions records intended topics even when execution fails. Eight successful emissions matched their first two topics and 172 failed emissions had no logs. Storage comparisons check returned values and keys. They do not independently verify trie proof paths.

The head was `0x9d78f73579811aa17b112188ce020cda4362b0d57a4a339a0c3911c4ace7220c` with state root `0x7714335f0d11ff7d9c447b48a5c8071bdead229c9b6a00f9a87ef663d1f5996c`. This is Geth's synthetic chain. Both runs use stdin and stdout with no peer connections or listeners.

### Comparing transaction roots with Geth

Both Linux builds matched Geth's `IntermediateRoots` for all 600 block
hashes after RLP import and again after Engine import. Each run compared
612 transaction roots and checked the exact response for empty blocks.
The Geth export had SHA-256
`4962a88402583ca40c58141ceae547d4540ef27f1fb44c14551456e3480ce526`.
This corpus does not exercise the Bogotá execution path.

Use a clean checkout at the pinned Geth revision. The Go overlay adds a
[test](../tools/geth/intermediate/roots_test.go) to Geth's tracers package
without editing the checkout. It imports the signed blocks into Geth's
in-memory archive and calls its tracer after each import.

```sh
set -eu
geth=$(cd .cache/refs/go-ethereum && pwd -P)
test "$(git -C "$geth" rev-parse HEAD)" = 3c308e7c515e72f6494fba4326a60fa1e440f7c5
work=$(mktemp -d)
export ETHCPP_ROOTS="$work/roots.json"
printf '{"Replace":{"%s/eth/tracers/cpp_intermediate_test.go":"%s/tools/geth/intermediate/roots_test.go"}}\n' \
  "$geth" "$PWD" > "$work/overlay.json"
(cd "$geth" && go test -mod=readonly -count=1 -overlay="$work/overlay.json" \
  -run '^(TestDevp2pIntermediateRoots|TestIntermediateRoots)$' -v ./eth/tracers)
python3 tools/geth_chain.py build/eth-cpp --geth "$geth" --intermediate-roots "$ETHCPP_ROOTS"
```

### Tracing rejected payloads

Add `--trace-rejected` to the Python command above to repeat each Engine
submission with one bit flipped in the state root and a recomputed block
hash. Both [Linux builds at 522ed22](geth-rejected-522ed22.json) rejected
all 600 siblings across newPayload V2–V5. Each returned the expected
`latestValidHash`, including the zero hash for the PoW genesis parent.
No rejected block appeared in ordinary block lookups.

For all 612 transactions, the rejected block's `callTracer` output matched
the valid sibling's trace in the same client. Geth supplied the chain
and intermediate roots. The trace comparison was internal to eth-cpp.

## Besu Engine acceptance

The [adapter](../tools/besu_engine.py) replays the [pinned Besu Engine requests](https://github.com/besu-eth/besu/tree/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/acceptance-tests/tests/src/acceptanceTest/resources/jsonrpc/engine)
in filename order against one isolated node per fork. Each
[signed division case](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/acceptance-tests/tests/src/acceptanceTest/java/org/hyperledger/besu/tests/acceptance/jsonrpc/ExecutionEngineSignedDivisionAcceptanceTest.java)
uses a fresh node with Besu's `dev_prague.json`. The adapter passes through
all supplied signed bytes. By default it runs `rpc-fixtures --builder` and honors
the four delays from [Besu's test harness](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/acceptance-tests/tests/src/acceptanceTest/java/org/hyperledger/besu/tests/acceptance/jsonrpc/AbstractJsonRpcTest.java).
The optional `--jwt` mode instead launches a fresh `serve` process and
temporary database for each group. It sends the complete JSON envelopes
over authenticated loopback HTTP, checks for status 200 and applies the
same response comparison and altered-hash controls. Both modes use the
same fixture delays.

```sh
python3 tools/besu_engine.py build/eth-cpp
python3 tools/besu_engine.py build/eth-cpp --bind-payload-ids
python3 tools/besu_engine.py build/eth-cpp --suite signed-division
python3 tools/besu_engine.py build/eth-cpp --jwt --bind-payload-ids --builder-gas-limit 60000000
```

The default compares complete responses using Besu's original request IDs
and payload IDs. The diagnostic run binds each opaque eight-byte payload ID
to the corresponding handle returned by the client and uses it for later
`getPayload` calls. It checks distinct and repeated handles and leaves
`newPayload` inputs unchanged. Both modes exit nonzero on a mismatch.

In temporary genesis files, the adapter normalizes `chainID`, omits a null
base fee, adds the hex prefix to bare 32-byte storage words and makes the
Shanghai prerequisite explicit for Cancun at genesis. All seven process
starts matched their supplied genesis anchors. Both execution builds on
macOS arm64 gave the same results.

A fresh run at `9ceeb4a` matched 41 literal responses, 54 with payload
IDs bound and 65 with both IDs bound and a 60 million builder gas target.
The same requests with the [Engine changes](../src/node.cpp) matched four
more responses in each mode. Both invalid Paris checkpoints, the null
Shanghai withdrawals list and the out-of-order Prague requests now
produce the expected errors. The [Engine tests](../tests/engine.py) also
check that a rejected checkpoint cannot cancel a deferred forkchoice.

At `2171f97` both the native and LEVM builds matched the table below
across all six suites on both transports. The two signed division
cases also passed as an isolated suite. HTTP authentication and separate
SQLite databases did not change any of the three comparison totals.

| Suite | Requests | Exact bodies | With payload IDs bound | IDs bound and 60M target |
| --- | ---: | ---: | ---: | ---: |
| Paris | 9 | 6 | 7 | 8 |
| Shanghai | 14 | 8 | 11 | 13 |
| Cancun block production | 12 | 9 | 10 | 11 |
| Prague | 18 | 8 | 12 | 16 |
| Osaka | 26 | 12 | 16 | 19 |
| Signed division | 2 | 2 | 2 | 2 |
| Total | 81 | 45 | 58 | 69 |

Both [Linux builds at b0a747a](linux-b0a747a.json) reproduced these
counts over JWT HTTP. The comparison now counts a response under
`error_data_only` only if removing `error.data` leaves the rest of
the JSON identical, including the message. This accounted for five
literal mismatches and eight in each run with bound IDs. Each still
counts as a failure.

All ten valid `newPayload` responses matched, including Shanghai withdrawals
and PUSH0, the Prague deposit and withdrawal requests, the Osaka transition
and the SDIV and SMOD workloads. The Prague, Osaka and signed division
chains use the request contracts configured in their genesis files.
The ten accepted payloads passed additional controls in each run. Changing
one bit of the block hash returned a rejection with null latest valid hash.
The earlier client used `INVALID` for all ten. The current
[controls](../tools/besu_engine.py) require `INVALID_BLOCK_HASH` on
the two Paris V1 requests and `INVALID` on the other eight.
The altered block was absent and the original parent, gas used, state
and receipt roots were still readable. These checks add no fixture rows.

With IDs bound, all eleven built payloads differed only in gas limit
and block hash. The client kept the parent's limit where Besu increased
it by `floor(parentGasLimit / 1024) - 1`. The Cancun transactions and
blob bundle matched, including three blobs, three commitments and three
proofs. Osaka case 20 included the blob transaction admitted after
the first forkchoice call for that proposal.

At [b21d854](besu-engine-b21d854.json), the portable Linux build returned
the optional [Engine error data](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/engine/common.md#L85-L104)
for invalid attributes, null requests and unsupported fork windows. All
eight diagnostic differences disappeared with payload IDs bound. The
unchanged JWT HTTP comparator still returned a failure in each mode.

| Comparison | [acef30d](linux-acef30d.json) | [b21d854](besu-engine-b21d854.json) |
| --- | ---: | ---: |
| Literal | 45 / 81 | 50 / 81 |
| Bound payload IDs | 58 / 81 | 66 / 81 |
| Bound IDs and 60M gas target | 69 / 81 | 77 / 81 |

The [native and LEVM builds at 172f9df](linux-172f9df.json) repeated the
three match counts from b21d854 and the same four target mismatches.
All ten altered-hash controls passed in each mode. Four differences
remained with bound IDs and the same gas target.
Two genesis lookups in Prague and Osaka supply `0x00` to
`eth_getBlockByNumber`. These fail because [quantities](rpc.md#engine-parameter-validation)
cannot have leading zeros. The [historical comparison](conformance.json)
at `aa37269` predates that input check.

Both clients rejected a version-one blob transaction before Osaka.
The C++ client returned `-32602` and Besu expected `-32603`. The
[blob regression](../tests/blobs.py) also submits a complete Geth
version-one wrapper to Cancun and the version-zero wrapper to Osaka
and Amsterdam. It checks the wrapper digests, empty pool and transaction
absence across restart before submitting the fork's valid wrapper.
Both Linux builds passed these checks. The
[pool statistics](rpc.md#transaction-pool-origins) in Cancun case 11
matched all seven local transactions and zero remote transactions.
The client reported its 4,096-entry limit and Besu's layered pool
reported `-1`. Together with the eleven gas limit differences, these
account for all 15 failures with payload IDs bound at `172f9df`.

### Matching Besu's builder gas limit

Besu's [acceptance node factory](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/acceptance-tests/dsl/src/main/java/org/hyperledger/besu/tests/acceptance/dsl/node/configuration/BesuNodeFactory.java#L603-L623)
explicitly sets a 60,000,000 gas target. The pinned
[mainnet configuration](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/config/src/main/java/org/hyperledger/besu/config/NetworkDefinition.java#L25-L33)
uses the same target. To repeat the diagnostic with that builder setting, run

```sh
python3 tools/besu_engine.py build/eth-cpp --builder-gas-limit 60000000 --bind-payload-ids
```

At `2171f97`, both builds matched 69 of the 81 responses. All eleven successful
`getPayload` results matched in full, including the block hashes, JSON
types, transaction bytes and any envelope, execution requests and blob
bundle. There were two V1 results, one V2, two V3, four V4 and two V5.
They contained two legacy and five type-3 transactions, five blobs, five
commitments and 132 proofs. The ten altered-hash controls still passed.
Eight error detail differences were resolved at `b21d854`. With the same
gas target, [both builds at 172f9df](linux-172f9df.json) matched **77 of 81**.
The command still exits nonzero for the two genesis lookups, the blob
rejection code and the pool size limit.

## Besu pending transactions

```sh
python3 tools/besu_pending.py build/eth-cpp --besu .cache/refs/besu
```

The [offline adapter](../tools/besu_pending.py) takes the seven signed Cancun blob submissions and three Prague submissions from the [pinned Engine suite](https://github.com/besu-eth/besu/tree/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/acceptance-tests/tests/src/acceptanceTest/resources/jsonrpc/engine). It runs them at each suite's genesis without the intervening block production so the pool retains all entries. Both macOS arm64 builds matched all ten original submission responses and returned every pooled byte, including the blob sidecars.

Besu's [Java tests](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/java/org/hyperledger/besu/ethereum/api/jsonrpc/internal/methods/TxPoolBesuPendingTransactionsTest.java) generate their pool at runtime. The adapter applies their limit, sender, fee cap and invalid predicate checks to the ten signed inputs. It cross-checks each public key against the sender and each pending object against `eth_getTransactionByHash`. These [filter checks](rpc.md#filtered-pending-transactions) have no upstream JSON snapshots. The ten submissions overlap the Engine suite.

## Besu block access lists

The [offline comparison](../tools/besu_bal.py) reads the two pinned JSON-RPC suites for `eth_getBlockAccessList` and `debug_getRawBlockAccessList`. Run it from the repository root.

```sh
python3 tools/besu_bal.py build/eth-cpp
```

Both macOS arm64 builds matched **19 of 22** complete responses, up from 15 in the [earlier run](conformance.json). The command exits nonzero for the three differences. Every successful lookup by block number, hash or latest tag matched Besu's expected decoded JSON or raw RLP.

| Pinned fixture chain | Exact responses | Additional checks |
| --- | ---: | --- |
| [Before Amsterdam](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/java/org/hyperledger/besu/ethereum/api/jsonrpc/bonsai/BlockAccessListPreAmsterdamJsonRpcHttpBySpecTest.java) | 5 / 5 | 35 RLP records including genesis |
| [Amsterdam](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/java/org/hyperledger/besu/ethereum/api/jsonrpc/bonsai/BlockAccessListJsonRpcHttpBySpecTest.java) | 14 / 17 | 10 RLP records and 11 access list hashes including genesis |

The pre-Amsterdam suite uses Besu's [Hive test chain](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/testutil/src/main/java/org/hyperledger/besu/testutil/BlockTestUtil.java#L182-L186). Its genesis omits a Merge height. The adapter sets it to the London block, number 33, where the fixture switches from proof of work to a zero-difficulty header with withdrawals. The Amsterdam suite reuses the earlier `testing_buildBlockV1` chain and its pre-EIP-7843 headers. The adapter changes only temporary genesis configuration. It compares each imported RLP stream byte for byte with Besu's original and checks every Amsterdam access list against its header commitment.

Both methods now match the complete [Besu error](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/main/java/org/hyperledger/besu/ethereum/api/jsonrpc/internal/response/RpcErrorType.java#L39) for a missing selector or invalid tag. A valid hash on a side branch still gives `-32000` when the caller requires canonicality.

Besu expects two pruned-history errors at genesis while the C++ node retains the empty list, `[]` or `0xc0`. For the remaining raw `pending` lookup, Besu expects `null`. The pinned [decoded result](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/eth/block.yaml#L343-L368) allows `null`. The [raw result](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/debug/getters.yaml#L96-L118) only allows bytes. The C++ node returns `-32001` for this unavailable raw list, consistent with [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/networking/rpc/eth/block_access_list.rs#L51-L92) and [Erigon's pinned test](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/rpc/jsonrpc/debug_api_test.go#L125-L130). The [local RPC tests](../tests/rpc_extra.py) separately check selector validation and EIP-1898 canonicality across a fork-choice change.

## Precompiles

[The vector adapter](../tools/upstream_vectors.py) passed 1,959 of 1,959 rows from 15 files. There were 1,410 distinct combinations of precompile address and input bytes. Of these, 338 were absent from [the previous adapter](../tools/client_vectors.py). The optional overlap comparison uses the other local reference checkouts and ignores differences in gas price and fork when counting duplicate inputs.

| Source | Selected fixtures | Passed |
| --- | --- | ---: |
| [Besu](https://github.com/besu-eth/besu/tree/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/evm/src/test/resources/org/hyperledger/besu/evm/precompile) | Ten BLS12-381 CSV files, Prague | 1,068 |
| Besu | KZG point evaluation, Cancun | 4 |
| Besu | P-256 verification, Osaka | 778 |
| [Nethermind](https://github.com/NethermindEth/nethermind/tree/c53abeaf17c18e16d3fcb19d8d1a3ebc3d5fa878/src/Nethermind/Nethermind.Evm.Test/PrecompileVectors) | MODEXP under EIP-198, EIP-2565 and EIP-7883 | 17, 47 and 45 |

The runner checks successful outputs and the supplied BLS and MODEXP gas charges. Exceptional BLS and KZG calls must return no bytes and consume all supplied gas. Java-specific diagnostic text is outside this check. Besu's [P-256 test](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/evm/src/test/java/org/hyperledger/besu/evm/precompile/P256VerifyPrecompiledContractTest.java) checks the JSON outputs and separately asserts 6,900 gas. The adapter follows that Osaka assertion because the JSON gas field still carries an earlier price.

The pinned [benchmarkoor-tests](https://github.com/ethpandaops/benchmarkoor-tests/tree/a50a05ecd0ec4aba8ee911afecb186b4d17c76b0) checkout supplies orchestration and configuration. The generated prestate and release payloads were unavailable offline. These checks give no comparative performance result.
