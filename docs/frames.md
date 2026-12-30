# Hegotá devnet 1 frame transactions

The client has two execution paths for type 6. A build with `-DBOGOTA=ON` uses [Ethrex LEVM](https://github.com/lambdaclass/ethrex/tree/4ee3793b10c305a519d10958c0822286b0fba4cd) through the [Bogota interface](../bogota/src/lib.rs). A build with `-DBOGOTA=OFF` uses the [C++ transition](../src/frame.cpp) and evmone. Both target the [Bogota revision in execution-specs](https://github.com/ethereum/execution-specs/tree/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/bogota). Later drafts can change transaction encoding, gas prices and verifier rules.

The C++ path is experimental. The fixture driver selects its rules from each fixture. Set `ETHCPP_NATIVE_BOGOTA=1` to serve the [Orbit network](orbit.md) or a local post-Merge genesis with a configured `bogotaTime`. The server checks the Orbit genesis allocation and activates Bogota at genesis. On other chains activation follows the configured timestamp. Native frame transactions require the devnet 1 request queues.

## Execution and pool policy

* The transaction trie commits to the full wire bytes. The RPC transaction ID is the first 32 bytes of the SHAKE256 digest of the proof-elided signing message. Changing a proof while keeping its length can preserve the ID. Each backend authenticates the proof before admitting the transaction and again when independently validating a block.
* Native verification supports the protocol secp256k1 and [leanSPHINCS 160-v1](../src/frame_sphincs.cpp) verifiers and contract proofs in a restricted static context. Frame execution covers approval, sender nonce and payer escrow, per-frame execution and state gas, introspection, transient storage, rollback of atomic batches, default account keys, delegation and vouches. Receipts expose the payer and per-frame status, gas and logs.
* [Payment approval](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-8141.md#L895-L907) checks the sender's current nonce. A refused scope or insufficient balance reverts the call. Reaching the nonce limit or running out of state gas for sender creation halts the call exceptionally and consumes its remaining execution gas.
* The [public pool](../src/blobs.cpp) requires explicit protocol verifiers in the leading proof frames, an optional canonical expiry verifier and one sender verification approving both execution and payment. The prefix may declare at most 100,000 execution gas and 500,000 state gas. The sender must fund the fee budget. Sender contracts may read their own storage and issue static calls to state-independent precompiles. The [validation observer](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a519d10958c0822286b0fba4cd/crates/vm/levm/src/vm.rs#L5511) also restricts block context, gas introspection and external account reads. Block execution permits a separate payer and other consensus-valid arrangements.
* On a changed canonical head, the pool [revalidates frame transactions](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-8141.md#replacement-and-eviction). It checks the nonce, full fee budget and validation prefix against the new state, including after a reorg. A local read or VM failure leaves the entry for the next head, following [Ethrex](https://github.com/lambdaclass/ethrex/blob/bf2962772cfb218d11bd0379dc0b3415a99244d0/crates/blockchain/blockchain.rs#L11966-L12046). Reorg recovery uses fresh admission.
* Admission and head revalidation use the [two block reservations](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/src/ethereum/forks/bogota/frame_processing.py#L117-L135). The execution reservation includes intrinsic gas and the calldata floor. The state reservation is the sum of frame state grants. Each must fit the block limit independently. The signed fee budget must cover both.
* A [deployment frame](txpool.md#admission-and-block-selection) can appear immediately before sender verification. Both builds use native admission checks for this prefix, including the factory runtime, derived address and constructor restrictions. The LEVM build retains its own static transaction checks and block execution.
* The [duplicate check](https://github.com/ethereum/EIPs/blob/0c6b1c1a5e0bace5f6fdb9ce7c03a2fb6fea5df1/EIPS/eip-8141.md#networking) uses the transaction hash before running the verification prefix. While the validated transaction is pending, another proof with the same ID cannot replace it. A peer requesting the alternate payload hash receives no transaction. The client still checks a changed blob sidecar, and once the original leaves the pool, proof verification applies again.
* A frame remains eligible through its expiry timestamp. The builder skips it in a later candidate before reserving space or blobs. The pool drops it when the canonical timestamp passes the deadline. Every selected transaction still executes against the candidate block.

## Calls, estimates and access lists

Frame calls, estimates, access lists, debug traces and block simulations
check execution and state reservations against separate block allowances.
For example, a 12 million gas block can accept a 12 million state grant
alongside a 3 million execution grant when the execution costs fit.
An explicit transaction gas allowance and `ETHCPP_RPC_GAS_CAP` still
bound the combined reservation. The [two-branch test](../tests/frame.py)
checks both backends against the same transaction after reducing the
block limit by one.

The [RPC implementation](../src/query.cpp) supports `eth_call`, `eth_estimateGas` and `eth_createAccessList` for ordinary and type-6 transactions. Each trial executes against the selected state with an isolated delegation and vouch journal. Ordinary calls may use the entire RPC gas allowance for execution. Estimates and access list generation apply the execution and state gas limits used by block validation.

Frame calls follow [Ethrex's conversion rules](https://github.com/lambdaclass/ethrex/blob/4ee3793b10c305a519d10958c0822286b0fba4cd/crates/common/types/transaction.rs#L6281). An omitted nonce defaults to the sender's nonce. A zero fee budget disables the base fees. The client reproduces the envelope and verifies its proofs and approvals. Successful calls return empty data. An estimate returns the maximum gas declared by the transaction because changing the frame budgets would change the signed message. Type 6 has no access list field, so the RPC reports touched storage and actual gas from a single execution.

Both backends keep storage keys from reverted calls, rolled-back frame batches and instructions that ran out of gas before the first read. Skipped frames contribute no keys. The result reports the gas charged after refunds, including when a frame fails. Only [ordinary transactions](tracing.md#creating-access-lists) include account-only entries and run again with the generated list.

## Tracing and simulation

For ordinary calls on Hegotá devnet 0, both builds use the original
EIP-8483 registration queues during block simulation. An explicit
`hegotaDevnet` setting takes precedence over genesis detection.
The [eth-rattle schedule test](../tests/bogota_tracing.py) checks both
genesis files against Engine imports two blocks before and two blocks
after Bogotá activation. It compares the execution requests, state root,
block access list and block hash. The earlier devnet 0 frame format
remains unsupported. Both backends reject devnet 1 frame calls against
a devnet 0 chain.

Both builds support `debug_traceCall`, `debug_traceTransaction`, `debug_traceBlockByHash`, `debug_traceBlockByNumber` and `eth_simulateV1` for ordinary and frame transactions. See [tracing and simulation](tracing.md#bogota-execution) for options and limits.

The native tracer uses a private interpreter. It runs the same proof checks as block execution, including the opcode restrictions on contract proofs. Protocol verifiers and default account operations run directly in C++ and produce no EVM steps. A failed atomic batch rolls back the logs from its frames. Independent successful frames can still contribute logs to the transaction.

## Code written and replaced within a frame transaction

In the [stateless regression](../tests/frame.py), `SET_KEY` installs a
23-byte indicator and `SET_DELEGATE` replaces it before settlement. A
different account already has the first indicator. A later transaction
reads its code size. At `9f0407b` native replay could lose the first
indicator and report missing code when the witness omitted it.

At `19eb9a7` the native executor remembers the bytes at the point of
the write. Both Linux builds replayed the emitted witness and the version
without the generated indicator. Reversing the order of the read and
the write still requires that indicator in the input. Removing the
external reader's code fails in either order.

## Reproduction

Run the offline test on either build. It creates disposable chains, verifies signed transfers, rollback, key rotation and delegation, and rejects altered proofs, invalid approval, malformed encoding, stale nonces and wrong chain IDs. It also exercises contract senders and expiry. The optional final two commands read the original signed `KEY_REQUEST` and genesis from an authorized checkout of [eth-rattle](../references.lock) at `ee5e89af87af2d35f2e61c16bd077180de972c59`. They check the ID, exact EIP-8483 execution request, gas used, final block hash and reproduction of the block by simulation.

```sh
cmake -S . -B build-native -G Ninja -DBOGOTA=OFF -DCMAKE_BUILD_TYPE=Release
cmake --build build-native --target eth-cpp -j4
ctest --test-dir build-native -R '^(frames|bogota-tracing)$' --output-on-failure
python3 tests/frame.py build-native/eth-cpp --rattle .cache/refs/eth-rattle
ETHCPP_NATIVE_BOGOTA=1 python3 tests/bogota_tracing.py build-native/eth-cpp --rattle .cache/refs/eth-rattle
```

### Historical signature compatibility

The [signature tests](../tests/frame_sphincs.cpp) exercise the devnet 0
verifier separately. The older proof carries a 36-byte public key and a
5,646-byte signature. The claim commits to the key. Devnet 1 carries the
40-byte public key in the claim and a 6,772-byte signature in the proof.
The historical verifier has no transaction admission path. Full devnet 0
execution also needs its own signing message, transaction ID, gas rules
and frame instructions.

Use the [archived execution-specs checkout](https://github.com/ethereum/execution-specs/tree/f3ca78c8393dc172aa26a4bce905dd209c48f240)
as `$LEGACY`, and the two current checkouts from [references.lock](../references.lock).
Both builds passed three positive and three negative cases from each
revision, one signed example from eth-rattle per revision and checks
that reject proofs from the other schedule.

The [Linux rerun](linux-vectors-e85f089.json) at `27fb73f` also
exercised the two pinned eth-rattle queue activation schedules on both
backends. Each imported the signed `KEY_REQUEST` transaction, computed
the same block hash and charged 719,941 gas. The report includes the
transaction hash, block hash, input digests and per-build logs' digests.

```sh
vectors=tests/bogota/eip8141_frame_transactions/leansphincs_vectors.json
cmake --build build-native --target frame-signatures -j4
build-native/frame-signatures "$LEGACY/$vectors" \
    ".cache/refs/execution-specs/$vectors" .cache/refs/eth-rattle
```

### Orbit sync and payload tests

The native server supports full peer sync, block execution, payload building and validation. The following commands use the [Orbit genesis, peer list and Go transport](orbit.md#run-the-client). Use a separate node directory for the experimental server.

```sh
ETHCPP_NATIVE_BOGOTA=1 build-native/eth-cpp serve --orbit --data .cache/native-orbit \
    --genesis .cache/orbit-node/genesis.json --peers .cache/orbit-node/peers.txt \
    --transport build/eth-rlpx --sync full
```

[The sync test](../tests/sync.py) uses disposable databases. The first command connects to live peers. The second starts a loopback RLPx peer using an existing cache of hash-named RLP blocks. Both tests retrieve and execute the first 201 blocks on a fresh node, check the safe head and receipts, build and resubmit a payload, and exercise restart and corruption handling. The native option checks that serving requires opt-in. It also compares historical transaction and block traces, runs a call against the identity precompile and simulates a child block.

```sh
python3 tests/sync.py build-native/eth-cpp --native --genesis .cache/orbit-node/genesis.json \
    --transport build/eth-rlpx --peers .cache/orbit-node/peers.txt
python3 tests/sync.py build-native/eth-cpp --native --genesis .cache/orbit-node/genesis.json \
    --transport build/eth-rlpx --cache .cache/orbit-node/blocks
```

### Execution-spec fixtures

The targeted [Hegotá devnet 1 v1.0.0 fixtures](https://github.com/ethereum/execution-specs/releases/tag/tests-hegota-devnet%40v1.0.0) passed on each backend with zero skips. The counts include Amsterdam to Bogota transition fixtures for EIP-8141. The Engine column uses the local payload decoder and transition in the fixture driver. The Python tests above exercise the HTTP Engine API.

| EIPs | Transactions | State | Blockchain | Engine | Total |
| --- | ---: | ---: | ---: | ---: | ---: |
| 8141 | 116 | 2,740 | 2,800 | 2,800 | 8,456 |
| 7851, 8151, 8565 | 0 | 3,128 | 3,332 | 3,332 | 9,792 |
| 4758, 8483 | 0 | 59 | 245 | 245 | 549 |
| Total | 116 | 5,927 | 6,377 | 6,377 | 18,797 |

To repeat this selection, extract the archive as described in [fork coverage](orbit.md#fork-coverage-and-limits), then run the following commands from the repository root. See [conformance](conformance.md) for broader release testing.

```sh
fixtures=path/to/hegota/fixtures
for suite in transaction_tests state_tests blockchain_tests blockchain_tests_engine; do
    for path in "$fixtures/$suite"/for_*/bogota/eip*; do
        case "${path##*/}" in
            eip8141_*|eip7851_*|eip8151_*|eip8565_*|eip4758_*|eip8483_*)
                build-native/eth-cpp fixtures "$path" --jobs 4 || exit 1
                ;;
        esac
    done
done
```
