# Offline Geth chain and cross-client precompile checks

Use the local reference checkouts at the revisions in [references.lock](../references.lock). The adapters read the pinned Git objects with automatic fetching disabled. They leave the fixtures unchanged. Run from the project root with a configured build.

```sh
cmake --build build --target eth-cpp el-vectors
python3 tools/geth_chain.py build/eth-cpp
python3 tools/upstream_vectors.py build/el-vectors --overlap
```

The default input directory is `.cache/refs`. Pass `--geth PATH_TO_GETH` to the first adapter or `--refs PATH_TO_REFS` to the second. Omit `--overlap` if only Besu and Nethermind are available. Both commands exit nonzero on a mismatch.

## Geth chain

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
