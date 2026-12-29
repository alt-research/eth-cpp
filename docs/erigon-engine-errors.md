# Erigon Engine error compatibility

Run the [error comparison](../tools/erigon_engine_errors.py) with the same pinned checkouts as the [consensus checks](consensus-vectors.md).

```sh
python3 tools/erigon_engine_errors.py build/eth-cpp
```

Each case starts a new in-memory client, requires two original Amsterdam payloads to return `VALID` and then appends one changed request from [Erigon's harness](https://github.com/erigontech/erigon/blob/017fe428379f516820e72f8b92bd13dee4929737/execution/tests/engine_test_runner_test.go#L188-L231). The adapter returns nonzero for any difference from Erigon, including differences in which error takes precedence.

Both macOS arm64 builds matched one of three error codes before the Engine parameter validation change. Both builds with the change matched two of three.

| Changed request | Erigon expects | Before | After |
| --- | ---: | --- | ---: |
| V5 with `blockHash` set to `0xzz` | -32602 | Payload status `INVALID` | -32602 |
| V5 with a fifth parameter | -32602 | -32602 | -32602 |
| Amsterdam V5 payload submitted to V4 | -38005 | -32602 | -32602 |

The last request has both an incompatible fork timestamp and fields that V4 does not support. [Pinned Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/catalyst/api.go#L953-L974) checks for `slotNumber` and `blockAccessList` before testing the fork. Erigon expects the fork error to take precedence.
