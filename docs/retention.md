# State retention and recovery

A node keeps all locally executed states by default. Enabling automatic pruning permanently removes older state objects, including code and storage that no retained state needs. Make a backup of a stopped node before reducing a retention window. Restarting without pruning flags stops further deletion. Recovering deleted states requires restoring a backup or replaying from an earlier state.

## Choose a mode

| Server arguments | Policy |
| --- | --- |
| No retention flags | Keep all available state. `admin_prune` returns `"Disabled"`. |
| `--retain-states N` | Permit synchronous `admin_prune` requests only. |
| `--retain-states N --prune-interval I` | Also start a background worker. It checks for eligible work at startup and after node activity. |

Both values are positive integers in block heights. The interval requires the retention window. A block with several competing payloads counts as one height. The example below retains at least 256 recent heights and waits until the eligible boundary has advanced at least 64 heights since the last committed prune.

```sh
build/eth-cpp serve --genesis tests/genesis.json --data data/retained \
    --retain-states 256 --prune-interval 64 --port 8551 --rpc-port 8545
```

Use the same flags on each restart to continue automatic maintenance. The database persists the oldest retained height. It never enables a deletion policy by itself. The independent [Snap history window](peers.md#initial-state-download) controls which block bodies are initially downloaded. State pruning leaves headers, bodies, receipts, transaction indexes and logs untouched.

## Find an available state

`debug_getAccessibleState` takes two block numbers and returns the first
canonical height with a retained state root as a JSON integer. It searches
in either direction, including the first height and excluding the second.
For example, use `["0x0","latest"]` to find the oldest state before the
head. As in [Geth](https://github.com/ethereum/go-ethereum/blob/3c308e7c515e72f6494fba4326a60fa1e440f7c5/eth/api_debug.go#L422-L484),
this method resolves all named tags to the head, including `earliest`.
Use `"0x0"` for genesis.

The search skips heights below the persisted retention floor. Equal
endpoints, missing headers and an empty result return error `-32000`.
The client limits each request to 1,024 root probes (`-32005`) and treats
a corrupt root as a database error. Finding a root does not check every
account, storage node or code blob beneath it.

## Which states survive?

For a head at height `H`, a finalized checkpoint at height `F` and a requested window `N`, the candidate oldest height is `min(F, max(0, H + 1 - N))`. The stored boundary never moves backwards. For example, with a head at 1,000, finality at 950 and a 128-height window, the candidate is 873. A stored boundary of 820 and an interval of 64 leave the worker idle until the candidate reaches 884. A manual call can advance the boundary earlier.

Pruning keeps every stored state at or above the candidate across all branches, including noncanonical branches. Reorganizations above the retained boundary can use their existing states. A request that would cross the retained boundary is rejected. Reads below the boundary can still retrieve block history. State reads below it are unavailable.

## Observe and control maintenance

Use the JWT-authenticated Engine endpoint with empty parameter arrays. The application endpoint does not expose these administrative methods.

```json
{"jsonrpc":"2.0","id":1,"method":"admin_pruneStatus","params":[]}
```

| Result | Meaning |
| --- | --- |
| `mode`, `retainStates`, `interval` | Current process configuration. A zero interval disables automatic work. |
| `oldestBlock`, `targetBlock` | Committed floor and the currently eligible floor. The worker may be marking an earlier target if the head advanced during a run. |
| `running`, `syncing` | Whether an automatic pass is active and whether a forkchoice target awaits sync. |
| `runs`, `failures`, `removed` | Completed automatic passes, errors and removed state objects since startup. A shared object is counted once. |
| `lastError` | The last automatic failure, cleared on success. |

Numbers use hexadecimal JSON-RPC quantities. The public `eth_capabilities` response also reports the state and state-proof boundary. The metrics endpoint exposes `state_floor`, `pruning`, `prune_runs_total` and `prune_failures_total` with the configured prefix.

```json
{"jsonrpc":"2.0","id":2,"method":"admin_prune","params":[]}
```

With retention enabled, the manual call returns `oldestBlock` and `removed`. It refuses to overlap synchronization or an active automatic pass. It holds the node lock throughout the operation.

## Crash and reorg behavior

The [worker](../src/prune.cpp) records reachable accounts, storage and code in temporary SQLite tables. It periodically releases the node lock while marking and while identifying deletion candidates. Newly imported blocks can reuse previously unreferenced trie nodes. The [save path](../src/database.cpp) records these block hashes so the worker can mark their roots before deletion. On each lock handoff it rechecks the current boundary. A pending sync or a retreat in finality that makes the candidate unsafe interrupts the pass.

One SQLite transaction deletes obsolete objects and persists the new boundary. A crash before that commit leaves the earlier state available. An interrupted mark restarts from the last committed floor. A database error aborts the pass, records the error and delays the next automatic attempt by five seconds.

Each pass still traverses retained state and scans historical headers. Leave room for temporary tables and the write-ahead log. The final deletion and commit hold the node lock, so large passes can still pause requests. Freed SQLite pages can be reused without reducing the file size. Mainnet-scale pause times and disk use remain unmeasured.

The design takes the interval and checkpoint concepts from [Reth's pruner](https://github.com/paradigmxyz/reth/blob/61f7b26731cd32b1722ae73df94015195921e0b3/crates/prune/prune/src/pruner.rs) and the ability to accept blocks during maintenance from [eth-rattle's storage design](https://github.com/alt-research/eth-rattle/blob/ee5e89af87af2d35f2e61c16bd077180de972c59/docs/OPERATING.md#when-the-disk-is-full). The C++ client uses its own SQLite transaction and reachability rules.

Run `python3 tests/prune.py build/eth-cpp` for archive and manual mode, finality limits, side branches, reorganization, interruption, restart, concurrent imports and a failed boundary write in a disposable database.
