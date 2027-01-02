# Execution conformance and cross-client tests

On January 2, the native and Ethrex LEVM builds matched all seven
[execution-apis blob fee error cases](https://github.com/ethereum/execution-apis/tree/074c220c6a19b89f5c75642c23a44e036c35a60c/tests)
on the upstream chain, including the exact JSON error messages.
Previously both builds returned the expected code but matched none
of the seven messages. The focused check covered `eth_call`,
`eth_estimateGas` and `eth_createAccessList` before and after Cancun.
The [regression test](../tests/rpc_extra.py) also checks zero fee caps,
empty hash lists and malformed hashes. The broader fixture runner
compares error codes and ignores differences in message text.

At [a9a942a](linux-eest-a9a942a.json), the native and Ethrex LEVM
builds each passed all 25 CTest targets and 925,991 execution-spec
cases without failures or skips. Strict Engine RPC repeated 432,746
cases per build. The CTest runs cover Amsterdam call gas and delegated
CALLCODE transfer logs. The native build was fresh and the LEVM build
was incremental.

At [a20a9f6](linux-eest-a20a9f6.json), both native and Ethrex LEVM
passed all 25 CTest targets, including mixed-case state override
regressions. Each backend passed 925,991 execution-spec cases. Strict
Engine RPC repeated 432,746 of those cases on each backend. There were
no failures or skips. Both summaries matched the previous run byte for
byte. The native build was fresh and the LEVM build was incremental.

At [29de3bc](linux-eest-29de3bc.json), a fresh native build and an
incremental Ethrex LEVM build each passed all 25 CTest targets and
925,991 execution-spec cases. Strict Engine RPC repeated 432,746 of
those cases per build. Neither build failed or skipped a case. The
fixture summaries matched [50ff7ad](linux-eest-50ff7ad.json) byte for
byte. The CTest runs include block override aliases and replay of
plain, compressed and malformed witnesses.

At [50ff7ad](linux-eest-50ff7ad.json), a fresh native build and an
incremental Ethrex LEVM build each passed all 25 CTest targets and
925,991 execution-spec cases. The strict Engine RPC run repeated 432,746
of those cases per build. Both runs had zero failures and zero skips.
The fixture summaries matched [54b0910](linux-eest-54b0910.json) byte
for byte. The later [rejected payload test](upstream-vectors.md#tracing-rejected-payloads)
at `522ed22` ran separately.

At [54b0910](linux-eest-54b0910.json), the native and Ethrex LEVM builds
each passed 24 CTest targets and all 925,991 execution-spec cases.
Both repeated 432,746 of those cases with strict Engine RPC comparisons.
Neither run skipped a case. The fixture summaries matched the previous
[4dca630 run](linux-eest-4dca630.json) byte for byte. Both builds also
passed the 13,766-row [mainnet history checks](../tests/history.py).

At [4dca630](linux-eest-4dca630.json), the native and LEVM Linux builds
each passed 24 CTest targets and 925,991 execution-spec cases, including
568,959 Hegotá cases. The 432,746 strict Engine RPC checks repeated a
subset of those cases. Neither run skipped a case. Both summaries matched
[c0a7e65](linux-eest-c0a7e65.json) byte for byte.

Both previous builds returned method not found (`-32601`) on the new
`erigon_forks` test. Both updated builds passed the [fork schedule and
block selector tests](../tests/rpc_extra.py) and the [historical RPC
checks](../tests/history.py) on the first 130 mainnet blocks.

At [c0a7e65](linux-eest-c0a7e65.json), each Linux backend passed
24 CTest targets, 925,991 execution-spec cases and 432,746 overlapping
strict Engine RPC checks. Neither fixture run skipped a case. Both
outputs matched [faedd39](linux-eest-faedd39.json) byte for byte.

Both prior builds returned `-32601` for the new Erigon receipt query.
The updated builds passed the [fork choice and retention checks](../tests/rpc_extra.py),
the [legacy log timestamp check](../tests/tracing.py) and a read-only
[mainnet archive query](../tests/history.py). The [trie regression](../tests/core.cpp)
checks compact leaf reads and proofs for every key length from zero
through 64 nibbles.

At [faedd39](linux-eest-faedd39.json), native and LEVM each passed
all 24 CTest targets, 925,991 execution-spec cases and 432,746
overlapping strict Engine RPC checks. The fixture runs skipped no
cases and matched [07dea48](linux-eest-07dea48.json) byte for byte.

Both prior builds returned method not found (`-32601`) for the new
[account replay test](../tests/tracing.py). Both updated builds passed
the intermediate storage, nonce, code and withdrawal checks and the
[Bogota replay tests](../tests/bogota_tracing.py). These test expected
RPC results against local block execution. They do not measure Reth.

At [07dea48](linux-eest-07dea48.json), each Linux backend passed 24 CTest
targets, 925,991 execution-spec cases and 432,746 overlapping strict
Engine RPC checks. Neither fixture run skipped a case. Both outputs
matched [0efe173](linux-eest-0efe173.json) byte for byte.

On both earlier builds, the first ambiguous request in the
[proposal test](../tests/engine.py) returned a payload. The updated
builds rejected duplicate parameters across seven methods while
serving a valid request in the same batch. The other proposal still
accepted a transaction sent after the batch.

At [0efe173](linux-eest-0efe173.json), native and LEVM each passed all
24 CTest targets, 925,991 execution-spec cases and 432,746 overlapping
strict Engine RPC checks. The fixture runs skipped no cases. Free-space
checks paused the jobs between suites. After resuming, both builds
produced byte-identical fixture output to [73080cc](linux-eest-73080cc.json).

On both earlier builds, retrying an executed Bogota payload with an
identical inclusion list after pruning returned `SYNCING` and lost a
negative verdict. Both updated builds passed the [retry test](../tests/inclusion.py)
with `VALID` and `inclusionListSatisfied: false`. A changed list still
requires the parent state.

At [73080cc](linux-eest-73080cc.json), native and LEVM each passed
24 CTest targets, 925,991 execution-spec cases and 432,746 overlapping
strict Engine RPC checks. Neither fixture run skipped a case. Both
outputs matched [98f3c80](linux-eest-98f3c80.json) byte for byte.
The [pruning regression](../tests/engine.py) failed on the prior build.
After restart both updated builds recognized an executed canonical
payload, rejected mismatched blob hashes and execution requests, and
returned `SYNCING` for a sibling whose parent state was unavailable.

At [98f3c80](linux-eest-98f3c80.json), both Linux builds passed all
24 CTest targets, 925,991 execution-spec cases and 432,746 overlapping
strict Engine RPC checks. Neither fixture run skipped a case. Both
outputs matched [85ca5c5](linux-eest-85ca5c5.json) byte for byte.
The [new regression test](../tests/engine.py) reproduced a V1 request
returning an unsupported fork error on the previous build. Both updated
builds returned invalid parameters for that malformed request. They
also checked [compact leaf encodings](../tests/core.cpp) at every
path length from zero through 64 nibbles.

At [85ca5c5](linux-eest-85ca5c5.json), both Linux builds passed 925,991
execution-spec cases and the overlapping 432,746 strict Engine RPC
checks. The output hashes matched [7e74355](linux-eest-7e74355.json).
Native passed all 24 CTest targets on the first attempt. On LEVM,
`peers` hit the 45-second timeout while the other 23 passed. It passed
alone and again with the other 20 targets in its group.

[7480a8f](../tests/peers.py) then ran the two silent peers in parallel
with the protocol checks. Each peer still waits for its own deadline.
With the same binaries and the 45-second limit, two consecutive runs on
each backend passed in 30.13–31.59 seconds during the fixture run.

At [7e74355](linux-eest-7e74355.json), the native and LEVM Linux builds
each passed 24 CTest targets, 925,991 execution-spec cases and 432,746
overlapping strict Engine RPC checks. Both suite output hashes matched
[156fa01](linux-eest-156fa01.json). New tests cover zero fork choice
heads and recovery after killing the server under both WAL policies.
Process termination does not simulate power loss.

At [156fa01](linux-eest-156fa01.json), both Linux builds passed
24 CTest targets and 925,991 execution-spec cases each. The overlapping
432,746 strict Engine RPC checks also passed on each build. The output
hashes for both suites match [6f49a81](linux-eest-6f49a81.json).
After a free-space guard paused the strict run between fixture releases,
both builds resumed with the remaining Hegotá cases. Additional tracing
tests on both binaries checked pre-transaction storage pagination,
storage rollback and receipt encoding at RLP length boundaries.

At [6f49a81](linux-eest-6f49a81.json), the native and Ethrex LEVM builds
each passed all 24 CTest targets and all 925,991 execution-spec cases
across the two releases below. Both repeated the overlapping 432,746 Engine and
Engine X cases through strict JSON-RPC with zero failures or skips.
The two builds produced identical test summaries and agreed on the
pinned Ethrex guest vectors and cached Hoodi block 1,265,656. The release
and strict suite output hashes match [6b46bc4](linux-eest-6b46bc4.json).
The Engine integration tests also cover the new 1,024-body limit,
duplicate hashes and rejection of oversized batches.

At [c8bd979](ethrex-vectors-c8bd979.json), both Linux builds passed
24 CTest targets and returned identical results on the pinned Ethrex
guest vectors. Each passed 5,320 arithmetic cases, 71 trie cases and
40 state cases. The 1,030 precompile vectors ran with ample and exact
gas, with 963 additional short-gas checks. Each build also replayed
11 transactions from the cached Hoodi block 1,265,656 and matched
4,402,947 gas. These are offline checks.

At [1dd729d](linux-eest-1dd729d.json), native and Ethrex LEVM each
passed 24 CTest targets, 925,991 execution-spec cases and 432,746
overlapping strict Engine RPC checks. Neither backend skipped a case.
The storage reserve interrupted the runner between the two strict
suites. Both resumed with the Hegotá suite on the same verified binaries.

The native C++ build and the Ethrex LEVM build each passed **925,991 execution-spec case runs** across two pinned releases on a Linux x86-64 dev VM at [2660671](linux-2660671.json). That count includes overlapping releases and two encodings of Engine tests. The external client checks below have outstanding failures. The results establish coverage of specific fixtures. Complete feature parity remains open.

[Machine-readable results](conformance.json) include method counts, every eth-rattle test outcome, the Reth and legacy failures, Erigon gas comparisons and a Linux peer import. [Source pins](../references.lock) identify the 28 reference checkouts. The [Orbit report](orbit.md) covers live sync. [Performance](performance.md) reports separate benchmarks.

## Execution specifications

The native Linux build at [e10c516](https://github.com/alt-research/eth-cpp/commit/e10c5167fd19ee7b00592e05e108dc29908d73b6)
passed all 24 CTest targets under AddressSanitizer and UndefinedBehaviorSanitizer
in 221.89 seconds. This run covered the ETH/72 announcement changes and
factory deployment. It predates the frame duplicate check.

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

On December 31, 2026 UTC, [both builds at 2660671](linux-2660671.json)
passed all 24 CTest targets, 432,746 strict Engine reruns, 470 execution-apis
cases, 26 Nimbus traces and 24 peer archive orderings. Each exchanged 600
witnesses in each direction with Geth and matched all
[620 retained mainnet witnesses](mainnet-retained-2660671.json).
A missing storage node still prevents verification of the separate witness
at block 21,304,397. Of 81 Besu responses, 31 differed in literal comparisons,
15 after binding payload IDs and four after also matching the gas target.

The [prior Linux builds](linux-172f9df.json) produced the same counts, including
the [mainnet witness results](mainnet-retained-172f9df.json).

The [785aeb4 checks](linux-785aeb4.json) finished on December 31, 2026 UTC.
Both reports carry the December 30 date from the start of the run. Each build
passed 24 CTest targets, 432,746 strict Engine reruns, 470 execution-apis
cases, 26 Nimbus traces and 24 peer archive orderings. Each exchanged
600 witnesses in each direction with Geth and matched all
[620 retained mainnet witnesses](mainnet-retained-785aeb4.json).
The separate witness at 21,304,397 still lacks a storage node. Besu
comparisons failed on 31 of 81 literal responses, 15 with payload IDs
bound and four with IDs bound and the gas target matched. The
[previous builds](linux-acef30d.json) missed 36, 23 and 12 respectively.

The [b15002c builds](linux-b15002c.json) repeated the checks below after
the raw transaction input fix and the [secondary archive tip probe](mainnet-sync.md).
Both passed 24 CTest targets, 432,746 overlapping strict Engine runs and
the same RPC, Nimbus, Geth and peer checks. The three Besu comparisons
still differed on 36, 23 and 12 responses. Both matched all
[620 retained mainnet witnesses](mainnet-retained-b15002c.json).
The extra input at 21,304,397 still lacked the required storage node.

After the [V5 and V6 access list input check](rpc.md#engine-parameter-validation),
both [5da5217 builds](linux-5da5217.json) matched the
[81065d5 results](linux-81065d5.json). Each passed 24 CTest targets,
432,746 overlapping strict Engine reruns, 470 execution-apis cases, 26 Nimbus
traces and 24 peer archive orderings. Both exchanged 600 witnesses in each
direction with Geth. The three Besu comparisons still differed on 36, 23
and 12 of 81 requests respectively. Both builds also matched block hashes
and gas for [620 retained mainnet witnesses](mainnet-retained-5da5217.json).
The separate witness for block 21,304,397 remained unchecked because it
lacks a [required storage node](mainnet-storage-21304397.json).

The [additional tests at 7136040](linux-extended-81065d5.json) used the
same two binaries. Both returned eth-rattle's Bogota key request by block
hash before fork choice and by `latest` afterward. Both surfaced a missing
node in a secondary state audit worker. A separate portable build passed
24 CTest targets and replayed mainnet blocks 2,422,528–2,422,655 in two
64-block windows. The archive audit checked 139 seals including 11 ommers.
The reopened state matched the earlier traversal.

The [Bogota indicator repair](frames.md#code-written-and-replaced-within-a-frame-transaction)
at [19eb9a7](linux-19eb9a7.json) and the
[Snap bytecode change](client-comparison.md#snap-bytecode-collisions)
at [ebede0b](linux-ebede0b.json) passed the same checks.
Each build passed all 24 CTest targets,
432,746 overlapping strict Engine reruns, 470 execution-apis cases,
26 Nimbus traces and 24 peer archive orderings. Geth witness exchange
passed all 600 blocks in each direction. The three Besu response
comparisons still failed on 36, 23 and 12 of 81 requests. The
[separate vector comparison](#checking-erigon-pricing-and-besu-genesis-responses)
also retained its historical pricing differences.

After the [code deposit change](stateless.md#code-produced-during-a-transaction),
both builds at [9f0407b](linux-9f0407b.json) passed all 24 CTest targets
and the same execution, strict Engine and interoperability checks as
`0dac111` below. Besu's three response comparisons still had 36, 23 and
12 differences. Both builds matched [620 retained mainnet blocks](mainnet-retained-9f0407b.json).
An [additional historical proof](mainnet-storage-21304397.json) identified
the missing storage child in the extra block at 21,304,397. Both builds
correctly reported that input as unchecked.

Both [Linux builds at 0dac111](linux-0dac111.json) passed 24/24 CTest
targets, including sparse ETH body recovery across three live sessions
and invalidation of cached replies on database changes. The archive
tests passed all 24 peer orderings per build. Each build passed the
925,991 execution cases above, 432,746 overlapping strict Engine reruns,
470 execution-apis cases, 26 Nimbus traces, Geth witness exchange and
the ten retained mainnet witnesses through block 26,744,347. The three
Besu comparisons still had 36, 23 and 12 failures out of 81.

At [743d0e7](linux-743d0e7.json), each build passed all 24 CTest targets
including fork activations at the maximum unsigned timestamp,
EIP-7702 opcode refunds and bytecode availability after pruning.
The LEVM worker stopped before CTest at a storage guard and resumed with
the same binary. Both passed the strict Engine, execution-apis, Nimbus,
archive, Geth and retained ten-block checks below. The Besu totals
were unchanged.

After the EIP-7702 witness fix, [both builds at 247f66b](linux-247f66b.json)
passed 24/24 CTest targets, 432,746 overlapping strict Engine RPC reruns,
470 execution-apis requests, 26 Nimbus traces, 24 peer archive orderings
and the Geth witness checks. The report ties the binaries to the
[ten eth-rattle witnesses](mainnet-rattle-26744347.json) through block
26,744,347. Besu still matched 45, 58 and 69 of 81 responses.

Both [release builds at 27fb73f](linux-27fb73f.json) passed all 24 CTest
targets and 432,746 overlapping strict Engine RPC reruns after the body
serving, live peer range and nested refund changes. They passed the same
470 execution-apis requests, 26 Nimbus traces, Geth witness checks and
24 peer archive orderings as the earlier builds. The Besu comparisons
still matched 45/81, 58/81 and 69/81 respectively. The native
[ASan and UBSan build](linux-client-vectors-e85f089.json) also passed all
24 targets.

After changes to header serving, payload field checks and opcode
tracing, both [Linux builds at de0d6b2](linux-de0d6b2.json) passed
all 24 CTest targets, the 925,991 cases above and 432,746 overlapping
strict Engine RPC reruns. They reproduced the execution-apis, Nimbus,
Geth and archive results below. All three Besu modes still exited with
failures. The report retains each of the 12 differences at the 60M
builder gas target.

The [earlier Linux test record](linux-b0a747a.json) identifies the four binaries,
the revised sibling-frame gas test at `402eb9e` and the log digests.
Each release build also passed 432,746 overlapping strict Engine RPC
reruns, 470 execution-apis requests, 26 Nimbus traces, 600 Geth witnesses
in each direction and 600 proposal witnesses. Both passed all 24 peer
archive orderings, including restart and range recovery checks. The
[Besu comparisons](upstream-vectors.md#matching-besus-builder-gas-limit)
still failed on both builds. They matched 45/81 literal responses,
58/81 with payload IDs bound and 69/81 with the 60M target also set.

All four builds passed 24/24 CTest targets. The portable build also
passed history and checkpoint sync tests. The native sanitizer build
used ASan and UBSan. At `d25d972` the sanitizer run hit the five-second
deadline before detecting a Bogota trace exceeding 100,000 steps.
After [deferring JSON construction](performance.md#shared-peer-downloads-and-parity-traces)
the same test returned the expected step-limit error. Both limits remain
in effect. The release and strict case totals above cover the two
CPU-tuned release binaries only.

Both Linux builds at [94dccdf](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5) subsequently passed the same 14 suite runs with no failures or skips. Each also passed all 24 CTest targets with two tests in parallel. The [results file](conformance.json) records the executable digests under `linuxBackendRetest`.

The native Linux [RPC benchmark revision](performance.md#rpc-retest-at-53f8f62) passed all 24 CTest targets and all 925,991 cases on December 30. No cases failed or were skipped. See `linuxNative53f8f62` in the results file for the executable digest.

On December 30, both Linux builds at [7d7d41c](https://github.com/alt-research/eth-cpp/commit/7d7d41cbc8e80bc50fa11edd9828474eb7066abe) passed all 24 CTest targets and all 925,991 execution cases. Each also repeated 432,746 of those cases through the strict Engine RPC path. Neither build recorded a failure or a skip. The entry `linuxBackendChecks7d7d41c` records the executable and log digests. The strict reruns overlap the release totals.

Both Linux builds at [fa2f34a](https://github.com/alt-research/eth-cpp/commit/fa2f34ac922a5243f7472542ab456462d8d80574) passed the same 24 CTest targets, 925,991 execution cases and 432,746 overlapping strict Engine RPC reruns with zero failures or skips. The native binary digest under `linuxBackendChecksfa2f34a` matches the executable used in all six [equal-CPU replay comparisons](performance.md#replay-with-equal-cpu-counts-at-fa2f34a).

We repeated the Linux run after the block body cache change at [dc2ac00](https://github.com/alt-research/eth-cpp/commit/dc2ac00c148de1120b3f950881db06d97eb03255). Native and LEVM each passed all 24 CTest targets and 925,991 execution cases with zero failures or skips. The 432,746 strict Engine RPC checks per build repeat cases in that total. See `linuxBackendChecksdc2ac00` in the [run record](conformance.json) for binary hashes and counts.

Linux native and LEVM at [8f4b644](https://github.com/alt-research/eth-cpp/commit/8f4b6441cabbbd93a701c6f7d871d1fddde064f4) each passed 24 CTest targets, 925,991 execution cases and 432,746 overlapping strict Engine RPC reruns. No cases failed or were skipped. The two backends produced identical release and strict summaries. The build identifiers and log digests are in `linuxBackendChecks8f4b644`.

The first macOS shutdown run at `f98c2bb` failed the five-peer cell test on both release builds and the sanitized build. A peer waiting on Status could outlive the ten-second server shutdown deadline. A focused regression test reproduced this with an open socket. After [interrupting pending peer I/O](../src/peer.hpp) at `ab8113f`, all 24 tests passed with both release backends and with the native AddressSanitizer and UndefinedBehaviorSanitizer build. The test deadlines were unchanged. Both release backends also passed 470 upstream RPC checks and 26 Nimbus trace checks.

The subsequent [Linux sweep](https://github.com/alt-research/eth-cpp/commit/ab8113f0c1dcb878c2756706c769ff27f1d722d0) passed all 24 CTest targets, 925,991 execution cases and 432,746 overlapping strict Engine RPC reruns per backend with zero failures or skips. See `linuxBackendChecksab8113f` for the native and LEVM binary and log digests.

After the later proposal lifetime, live peer timeout and ordered trie changes at [637f5f2](https://github.com/alt-research/eth-cpp/commit/637f5f2544256dbaf7b97fb233f315c67a496178), both macOS release builds passed 24 CTest targets, 470 upstream RPC checks and 26 Nimbus trace checks. Each checked 600 Geth witnesses in both directions, both eth-rattle Hegotá schedules, the signature vectors and an inbound RLPx reorg with restart. The native AddressSanitizer and UndefinedBehaviorSanitizer build passed all 24 targets, 416 reorg cases and four mainnet witnesses containing 993 transactions. The Linux native build at `a30b54d` passed all 24 targets with the same C++ sources and tests.

The [50acb7d Linux build](https://github.com/alt-research/eth-cpp/commit/50acb7db127840c069af9bb38fcf31b9353cece9) passed all 24 targets, 925,991 execution cases and 432,746 overlapping strict Engine RPC reruns on each backend. Neither skipped or failed a case. Both backends produced identical suite summaries. The native binary in `linuxBackendChecks50acb7d` also ran the [equal-CPU replay comparison](replay-50acb7d.json).

After the notification, peer transport, Engine response and RPC argument changes at [27cac28](https://github.com/alt-research/eth-cpp/commit/27cac28eeb56405c8c46ef2296229069530f54e5), both macOS builds passed all 24 targets, 470 upstream RPC requests, 26 Nimbus trace cases and the 600-block Geth witness checks in both directions. Both also passed inbound RLPx reorg and restart, the two eth-rattle schedules and frame signature tests. The native sanitizer run passed all 24 targets, 416 reorg checks and four mainnet witnesses. The Linux native run at `3893c45` passed all 24 targets with identical C++ and test sources.

After the state address and block access list changes at [d25d972](https://github.com/alt-research/eth-cpp/commit/d25d97288e90fddfaca31be2c32673a69f312c05), both Linux builds passed all 24 CTest targets, all 470 execution-apis files and all 26 Nimbus trace cases. Each also checked 600 witnesses in each direction with Geth and 600 proposal witnesses, including the empty Prague control at height 12. The [Linux report](linux-rpc-d25d972.json) records the binary and log hashes. Its case digest covers sorted test names, each followed by a newline. The Go 1.26.0 checker used a fresh OpenRPC schema from the pinned sources and an existing Linux RLPx helper. These fixture results cover the upstream API. The three additional [Reth methods](rpc.md#reth-block-access-list-methods) have separate regression tests based on Reth's source.

The same two Linux binaries at `d25d972` each passed 925,991 execution cases and 432,746 overlapping strict Engine RPC reruns. Neither suite reported any failures or skips. The [suite record](conformance.json) under `linuxBackendChecksd25d972` identifies the binaries and log digests. Both backends produced identical summaries.

The [earlier benchmark build](performance.md#replay-at-8f61ab0) passed the same execution suites. Its first LEVM run reached the 45-second timeout in `body-range-sync` with five tests in parallel. All 24 targets passed on the same binary with two tests in parallel. See `linuxReplayBuild8f61ab0` for that run.

[The runner](../tools/eest.py) requires each count and fails on skipped cases. [The fixture driver](../src/fixtures.cpp) checks transaction acceptance, sender, hash and intrinsic gas, state roots and logs, block commitments, rejection and the selected final hash as applicable. Basic Engine and Engine X use the payload decoder and transition directly. They check acceptance versus rejection without requiring exact error strings. Engine X validates each allocation's root, isolates writes per graph and checks the supplied post-state changes. There were 2,575 shared groups in v21 and 4,003 in Hegotá. The optional Engine X sync announcements are checked in a [separate pass](#recovering-engine-x-sync-targets). See the [upstream format](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/fixtures/blockchain.py#L1193).

Reorg tests use RPC dispatch and check permitted results. The dedicated sync fixtures provide ancestry locally. Peer retrieval was tested separately. The first build uses embedded Ethrex LEVM for Bogota. The second uses the [opt-in C++ frame and verifier implementation](frames.md) with ETHCPP_NATIVE_BOGOTA=1. Both ran the same seven suites from each release.

### Recovering Engine X sync targets

Use a separate pass for the optional announcements. Each graph first
passes the same Engine RPC checks described below. This pass overlaps
the ordinary fixture counts.

```sh
python3 tools/eest.py build/eth-cpp "$V21_FIXTURES" --engine-sync
python3 tools/eest.py build/eth-cpp "$HEGOTA_FIXTURES" --engine-sync --hegota
```

The [fixture driver](../src/fixtures.cpp) starts from the allocation
group's verified genesis for each target. It selects ancestors by
parent hash using the [WireX path rules](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/cli/pytest_commands/plugins/consume/simulators/wirex/sync_targets.py).
A valid sibling can follow an invalid payload in the same graph.
Only the tip reaches the Engine initially. Both `newPayload` and
`forkchoiceUpdated` must report `SYNCING` with a null latest valid hash.
A finite in-process peer then supplies the missing ancestors as RLP.
The checks cover branch execution, the canonical head, both final
verdicts and the exact `latestValidHash`.

| Per build | v21.0.3 | Hegotá devnet 1 |
| --- | ---: | ---: |
| Graphs checked via Engine RPC | 83,694 | 132,679 |
| Graphs without announcements | 3,532 | 6,434 |
| Targets accepted | 72,550 | 114,691 |
| Targets rejected | 7,584 | 11,505 |
| Targets still waiting for a peer block | 60 | 91 |

The last three rows count announcements. Some graphs have more than
one. Of the 206,481 announcements, **206,330 reached a final verdict**.
On the remaining 151, the strict RPC pass had already rejected an
ancestor. In 144 cases the payload cannot reproduce its committed
block hash. Seven exceed the protocol's RLP size limit. The driver
requires the corresponding declared exception, an unchanged canonical
head and another pair of `SYNCING` responses. These cases supply no
evidence of a final sync verdict. The runner checks each count.

Linux sync retest at [94dccdf](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5)
confirmed every count on both builds. The [results file](conformance.json)
records the binary hashes and counts in `linuxEngineSyncRetest`.

The [separate ETH loopback check](wirex.md) exercises real RLPx
connections on 160 selected paths per build. It includes every
multi-target graph in both releases. The two Engine verdicts and
latest valid hashes matched on all 160 paths. The upstream body
coverage requirement failed on six paths across the two releases. A
[broader Bogota run](wirex.md#bogota-eip-suites) agreed on all
6,404 target verdicts per build using the original V5 requests and
again using adapted V6 requests. Two paths missed body coverage in
both modes. The selections overlap.

### Checking Engine responses

Use `--engine-rpc` for a separate pass over the same
[Engine and Engine X inputs](https://github.com/ethereum/execution-specs/blob/2f3393a821974b33256dd86a33f144fcff74c25c/packages/testing/src/execution_testing/fixtures/blockchain.py#L1130-L1194).
Every graph has its own in-memory database for headers, indexes and state
changes. Engine X graphs with a shared pre-allocation read the same
immutable trie after checking its root. An unchanged account remains
visible even if another graph spends from it. The runner sends
`engine_newPayload` requests through the authenticated JSON-RPC dispatcher
in process, without opening a socket. The Hegotá fixtures use their
historical V5 dialect on Bogota.

```sh
python3 tools/eest.py build/eth-cpp "$V21_FIXTURES" --engine-rpc
python3 tools/eest.py build/eth-cpp "$HEGOTA_FIXTURES" --engine-rpc --hegota
```

For a case with `errorCode`, an `INVALID` status fails the test. The
JSON-RPC error code must match exactly. With just `validationError`,
the client must return `INVALID`. Accepted payloads must return `VALID`,
the submitted hash and a null validation error. The runner also checks
the last accepted block, any supplied post-state hash and Engine X state
differences. It does not compare diagnostic wording or infer the
`latestValidHash` of rejected blocks.

For one input, run `build/eth-cpp fixtures --engine-rpc FILE`. For Engine X,
pass the suite directory so the runner can find its `pre_alloc` groups.
The standard seven-suite run continues to exercise the direct execution
path. Counts from the extra pass overlap those tests. See the
[Engine X timing comparison](performance.md#engine-x-fixtures).

Both Linux backends at [94dccdf](https://github.com/alt-research/eth-cpp/commit/94dccdfa040b42261c4926841fccf5de67fad9e5)
passed **432,746 Engine RPC cases each** with no failures or skips.
Each backend ran 83,694 Engine and 83,694 Engine X cases from v21,
then 132,679 of each from Hegotá. The ordinary Engine inputs included
75 and 103 payloads respectively with an explicit error code. See
`linuxEngineRpcRetest` in the [results file](conformance.json).

## Docker Hive

The [Linux Docker runner](hive.md) exercises HTTP, authenticated Engine calls
and peer traffic on a private bridge. At [681ff9f](https://github.com/alt-research/eth-cpp/commit/681ff9f3a9378a90e74dd421c542913b2482d94e),
Hive passed **973 of 978 entries** across all nine suites. All 20 peer
pairings involving eth-cpp reached the target head at block 3,000. Of its
nine Snap-mode pairings, seven transferred snapshots and two used full
execution. Geth and Nethermind timed out receiving from Besu in Snap mode.
The [receiver logs](hive.md#receiver-paths-at-681ff9f) document each path.
The [nine-suite retests](hive.md#nine-suite-retest) at `aa37269` and
`3172ff7` reproduced all counts and the same five failures. At `389ed71` the
[retest](hive.md#nine-suite-retest) passed **970/978**. Three additional
peer transfers between other implementations timed out. The C++ pairings
again passed 20/20.

The table for `681ff9f` includes simulator setup. Removing 18 setup entries leaves 955 of
960 passing cases. The [results file](conformance.json) records the client and
transport digests in `dockerHivePeerMatrix`. Earlier entries preserve the
self-sync runs and the [Cancun relay regression and retest](hive.md#engine-reruns).

| Suite | Passed / attempted |
| --- | ---: |
| Engine API | 119 / 119 |
| Engine authentication | 8 / 8 |
| Capability exchange | 5 / 5 |
| Withdrawals | 35 / 35 |
| Cancun | 216 / 216 |
| RPC compatibility | 471 / 471 |
| Full sync | 42 / 42 |
| Snap sync | 28 / 30 |
| [GraphQL](graphql.md) | 49 / 52 |

The five Engine loaders bring the total to 383 entries for 378 test cases.
The RPC and GraphQL suites each have one loader. They rerun the 470 RPC
and 51 GraphQL inputs, so those application cases are counted once when
comparing interfaces. The three GraphQL differences concern gas price,
creation gas and the minimum replacement fee.

## Checking Erigon pricing and Besu genesis responses

The [19eb9a7 retest](linux-upstream-19eb9a7.json) used both Linux
production binaries after the [Bogota indicator fix](frames.md#code-written-and-replaced-within-a-frame-transaction).
Each build passed 12,653 client vectors and reproduced all 68 historical
gas differences, including the exact case diagnostics. Each also passed
1,959 additional vectors, the 3,202 active Erigon checks and six Besu
controls. The original vector comparison exited with failure on both
builds. The controls use separate inputs and counts.

The [repeat at ebede0b](linux-upstream-ebede0b.json) after the Snap
bytecode change reproduced each count and all 68 diagnostics on both
production builds.

The [Linux controls](linux-upstream-controls-743d0e7.json) keep the original
fixture failures separate from the following checks.

| Additional controls | Passed per build | Inputs |
| --- | ---: | --- |
| Erigon Prague | 1,596 / 1,596 | 798 BLS calls at the supplied gas limit and one unit below |
| Erigon Osaka | 1,606 / 1,606 | The same 798 calls plus five P-256 calls at both limits |
| Besu genesis | 6 / 6 | Prague and Osaka over authenticated HTTP, queried by canonical zero, earliest and hash |

The [Erigon driver](../tools/erigon_precompile_controls.py) used the exact
`el-vectors` binaries from the [strict comparison](linux-client-vectors-e85f089.json).
It authenticates the [active test files](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/vm/contracts_test.go#L350-L396)
by Git blob ID. Exact-gas calls must match output and gas. The additional
calls must run out of gas with no remaining gas or output.
The original 68 differences came from 63 older BLS prices and five
3,450-gas P-256 cases. The reported client charges agreed with the current
[Ethereum schedules in Erigon](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/protocol/params/protocol.go)
on all 68. Only 26 also had identical inputs in the active tests.

The [Besu driver](../tools/besu_genesis_controls.py) at client revision
`743d0e7` compared the complete JSON responses, including IDs and types.
Both original requests use `0x00`, which violates the
[quantity encoding rule](https://eips.ethereum.org/EIPS/eip-1474#quantity).
The six successful requests isolate the selector difference. They leave
the two strict failures and all other Besu results unchanged.

## RPC, tracing and node behavior

| Suite | Passed / attempted | What ran |
| --- | ---: | --- |
| [ethereum/execution-apis](https://github.com/ethereum/execution-apis/tree/074c220c6a19b89f5c75642c23a44e036c35a60c/tests) | 470 / 470 | All pinned IO files, including 148 tracing and 107 simulation cases |
| [Besu](../tools/besu_tests.py) | 377 / 377 | Every debug-geth response on its supplied 41-block chain. 40 selector, 90 call, 47 flat call and 200 prestate traces |
| Besu eth/simulateV1 | 8 / 17 | 17 / 17 with the call gas cap set to 150 million |
| Besu testing_buildBlockV1 | 11 / 11 | Historical headers and seeded pool as described below |
| [Besu Engine acceptance](upstream-vectors.md#besu-engine-acceptance) | 50 / 81 | [Both Linux builds](linux-2660671.json) matched 66 / 81 binding opaque payload IDs and 77 / 81 with the same 60 million gas target. All ten altered-hash controls passed in each mode. |
| [Besu block access lists](upstream-vectors.md#besu-block-access-lists) | 19 / 22 | All 45 raw blocks and 11 list commitments matched. Two genesis lookups and one raw pending query differed. |
| [Reth call batches](parity.md#reth-call-batches) | 4 / 4 | Default block, overrides, deployment and aggregate recording limit adapted from the Rust tests |
| [Nimbus Parity RPC](parity.md) | 26 / 26 | Nine trace methods using the signed 60-block chain, with one opcode-level reference case |
| [Erigon Parity instruction traces](parity.md#erigon-instruction-tests) | 27 / 27 | Native execution on 21 Osaka and six Amsterdam inputs, repeated on Bogota |
| [Geth native tracers](../tools/trace_vectors.py) | 65 / 81 | 81 / 81 through the original Go types |
| [Erigon native tracers](../tools/trace_vectors.py) | 63 / 77 | 77 / 77 through the original Go types, with some overlap with Geth |
| Reth rpc-compat | 20 / 24 | 24 / 24 with legacy log output |
| Ethrex EF runner fixtures | 11 / 11 | Five JSON files including block access lists and rejected blocks |
| [eth-rattle](../tools/rattle_tests.sh) | 38 / 42 | Complete pinned client Engine integration target, with four failures |

Both macOS builds of the code committed as `6f9a605` again passed all 470 execution-apis files under the upstream rules. Comparing the entire parsed JSON for 492 replies, including schema-only examples and diagnostics, gave 403 exact matches. The 89 differences comprised 55 error messages and 34 schema-only results. Both builds reproduced the same 19/22 Besu block access list results, 20/24 default and 24/24 legacy Reth results, and all three Besu Engine counts above.

The [RPC checker](../tools/rpc-spec/main.go) generates OpenRPC from the pinned execution-apis sources and uses the upstream script runner. It checks response schemas, fixture values and error codes, ignoring error message wording. Successful `speconly` cases use schema and script checks. Inputs can deliberately violate request schemas. The isolated in-memory driver executes each fixture chain and applies the supplied fork choice. The fixture driver and an isolated node with explicit `--testing` support `testing_buildBlockV1` and `testing_commitBlockV1`.

Besu's simulation genesis uses the spelling `chainID`. The [adapter](../tools/besu_tests.py) maps it to `chainId` in a temporary copy. The nine simulation differences at the default 50 million gas cap disappear at 150 million. The block-building suite uses an older Amsterdam chain without slot numbers. The fixture loader verifies its 22-field headers with `testPreSlotHeaders` and retains the slot field for new payloads. The adapter seeds the pool with the suite's signed transfer to reproduce the [upstream Java mock](https://github.com/besu-eth/besu/blob/7c0b30589ebefb88d68cac2e5cb55a3bb1d20ca4/ethereum/api/src/test/java/org/hyperledger/besu/ethereum/api/jsonrpc/bonsai/TestingBuildBlockJsonRpcHttpBySpecTest.java#L54).

The [trace driver](../tests/trace_vectors.cpp) executes signed transactions on their supplied pre-states. It evaluates fork activation for each block and omits flat trace metadata excluded from the upstream structs. The raw comparison reports 28 flat traces with different representations of zero values and two Geth log fixtures that omit the first index. The [typed comparison](../tools/typed_trace_vectors.py) uses each repository's original Go test declarations. All 158 match under those comparison rules. Both runs exclude legacy JavaScript tracers and the ERC-7562 tracer. [Tracing and simulation](tracing.md) documents these checks and the settings used.

The [direct runtime comparison](../tools/native_trace_vectors.py) also reproduced all 81 Geth and 77 Erigon JSON results as emitted by the pinned Go tracers. Running those cases again through `muxTracer` gave the same matches. These runs retain the raw fixture comparisons above.

All four Reth failures report an extra `blockTimestamp` in `eth_getLogs`. The [pinned execution API schema](https://github.com/ethereum/execution-apis/blob/074c220c6a19b89f5c75642c23a44e036c35a60c/src/schemas/receipt.yaml#L29) includes that field. A [separate diagnostic](../tools/reth_logs.py) checked the block hash and timestamp of every returned log against the corresponding canonical block. After removing only that key in the diagnostic, all four responses matched the archived expectations, covering 25 log entries. The strict results above retain the failures.

The eth-rattle Engine target drives real HTTP clients with a [CLI translator](../tools/rattle_client.py). It selects the earlier Engine dialect and metrics prefix, and leaves RPC responses unchanged. Passing cases include peer catch-up, Snap range proofs, invalid ancestry, reorgs, subscriptions, inclusion lists, [synchronous transaction receipts](https://eips.ethereum.org/EIPS/eip-7966) and blob exchange.

macOS reruns at `aa37269` and [835cecf](https://github.com/alt-research/eth-cpp/commit/835cecfb5965fcc5be0f2ba2354de3e56dea6679) repeated all 42 outcomes from `99888f3`. The native and LEVM builds
at [0443ced](https://github.com/alt-research/eth-cpp/commit/0443cedb73c365daf9837f3d861f6679dc4ca30f)
again matched all 42 outcomes on macOS arm64, including the same
four failures. See `ethRattleEngine.macosDualRetest` in the
[results file](conformance.json) for the executable hashes.

* `finds_other_nodes` expects every connected client name to start with `eth-rattle/`. The C++ peer advertises its own name.
* `snap::gets_rid_of_old_states` expects unauthenticated pruning and checks eth-rattle's files. The C++ node requires explicit retention settings and an authenticated call. [Pruning tests](../tests/prune.py) inspect SQLite retention independently.
* `snap::starts_again_after_a_crash` expects at least 14 interrupted downloads. With `--sync snap --snap-version 1`, the C++ client cached blocks through 64, 192 and 199 and installed pivot 135 on the eighth start. The next peer session also negotiated Snap/1. The upstream test still timed out waiting for additional requests. A [separate regression](peers.md) uses short replies to exercise 18 forced interruptions, proof reuse and damaged body recovery in both Snap and full modes.
* `trouble::starts_after_a_power_cut` tries to truncate eth-rattle's flat files. The C++ client uses SQLite. Its [live sync test](../tests/sync.py) covers interrupted imports, restarts and corrupted cached blocks.

Both macOS builds of [eb58ba7](https://github.com/alt-research/eth-cpp/commit/eb58ba7c0d0b7c75237795e1bf92dd3e821cfb2e) reproduced all 42 outcomes with the updated outbound Snap negotiation. The independent interruption test passed on each build. The four upstream failures remain in the totals. See `ethRattleEngine.outboundSnapRetest` in the [results file](conformance.json).

## Client and legacy vectors

On Linux, [both vector runners](linux-client-vectors-e85f089.json) at
`e85f089` linked the execution libraries from `27fb73f`. Both use the
same C++ EVMC host for these vectors. Each matched **12,653 of 12,721**
rows. The adapter returned failure on both runs. The 68 differences
were identical across builds and confined to Erigon gas expectations,
63 in the BLS `-eip` files and five in `p256Verify.json`. The report
preserves every difference. The totals include 49 ETH2030 files that
link to the same Geth inputs. Both runners also passed all 1,959
Besu and Nethermind rows, including 338 distinct inputs outside this
14-source comparison.

Both macOS builds of the source later committed as `0443ced`
reproduced the client vector table below. They matched
12,653 of 12,721 expected results across 14 sources. All 68 differences
were in the Erigon vectors. Both builds also reproduced the raw and
typed tracer counts, 377 Besu debug results, 11 Besu builder results
and all 11 Ethrex runner fixtures. Besu simulation remained at 8 of
17 with default settings and 17 of 17 with a 150 million gas allowance.

[Additional consensus checks](consensus-vectors.md) cover 16 Nethermind storage cases, one Engine reorg, two Erigon block access list fixtures and six EthereumJS mainnet envelopes with 1,589 signed transactions. The Amsterdam execution tests now agree on all storage resets and their resulting block access lists.

[Additional offline checks](upstream-vectors.md) passed two imports of Geth’s 600-block test chain and 1,959 Besu and Nethermind precompile rows. The two imports use the same chain. Of 1,410 distinct precompile inputs, 338 were absent from the table below.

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

The evmone CLI inputs exercise its own test loader. Some omit chain configuration or signed transaction bytes, use placeholder roots or incomplete headers, or intentionally supply invalid and empty files. The raw attempts above failed to run as full execution fixtures. No missing state or signatures were fabricated. Further Hive suites, complete GraphQL coverage, benchmarkoor workloads, an independent consensus client and full mainnet sync remain unverified.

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

Run the following checks individually. The strict Reth, raw trace, cross-client vector, default Besu simulation, Besu Engine, Besu block access lists, full eth-rattle, evmone and legacy blockchain commands exit nonzero on the differences described above.

```sh
refs=.cache/refs
.cache/rpc-spec/check build/eth-cpp .cache/rpc-spec/refs-openrpc.json \
    "$refs/reth/crates/rpc/rpc-e2e-tests/testdata/rpc-compat"
python3 tools/reth_logs.py build/eth-cpp
python3 tools/client_vectors.py build/el-vectors
python3 tools/reth_trace.py build/eth-cpp --reth .cache/refs/reth
python3 tools/nimbus_trace.py build/eth-cpp --nimbus .cache/refs/nimbus-eth1
python3 tools/trace_vectors.py build/trace-vectors
python3 tools/typed_trace_vectors.py build/trace-vectors
python3 tools/besu_tests.py build/eth-cpp --suite eth/simulateV1
ETHCPP_RPC_GAS_CAP=150000000 python3 tools/besu_tests.py build/eth-cpp --suite eth/simulateV1
python3 tools/besu_tests.py build/eth-cpp --suite testing_buildBlockV1
python3 tools/besu_bal.py build/eth-cpp
python3 tools/besu_engine.py build/eth-cpp
python3 tools/besu_engine.py build/eth-cpp --bind-payload-ids --builder-gas-limit 60000000
build/eth-cpp fixtures --jobs 4 "$refs/tests/TransactionTests"
mkdir -p .cache/legacy
tar xzf "$refs/tests/fixtures_general_state_tests.tgz" -C .cache/legacy
tar xzf "$refs/tests/fixtures_blockchain_tests.tgz" -C .cache/legacy
build/eth-cpp fixtures --jobs 4 .cache/legacy/GeneralStateTests
build/eth-cpp fixtures --jobs 4 .cache/legacy/BlockchainTests
build/eth-cpp fixtures "$refs/evmone/test/integration/evmone-cli/test/blockchaintest"
build/eth-cpp fixtures "$refs/evmone/test/integration/evmone-cli/test/statetest"
```

All 18 release CTests passed with both execution backends on arm64 macOS and x86-64 Linux at `99888f3`. A separate macOS evmone build with AddressSanitizer and UndefinedBehaviorSanitizer passed CTest, four mainnet witnesses, 416 reorg cases, the 470 execution API cases and 377 Besu comparisons. The sanitizer runs exclude the Rust backend. The local suite also tested Geth proof verification, two independent RLPx connections and interrupting and resuming a live 201-block sync.
