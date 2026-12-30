# Authenticated getPayload V6 on frozen proposals

The retained response path reduced median retrieval latency by about 3 microseconds in both cases on one Apple Silicon Mac running macOS 27.2.1. The larger reply showed less than a one percent difference in the paired ratios. This experiment compares two builds of eth-c++ on a warm loopback connection. It does not measure proposal construction, first fetches, trace APIs, execution, state transitions, throughput under load, or relative speed against another client.

| Eight withdrawals | Canonical RPC bytes | Prior µs | Retained µs | Median paired prior / retained | Retained lower |
| --- | ---: | ---: | ---: | ---: | ---: |
| Empty pool | 3,170 | 123.110 | 119.909 | 1.02685 | 16 / 16 |
| One signed blob | 278,795 | 723.501 | 720.258 | 1.00784 | 15 / 16 |

Each latency is the median across 16 process pairs of each process's arithmetic mean over 128 calls. Each pair uses two fresh data directories with identical Amsterdam genesis and two jobs per client, no peers and a separate JWT secret per process. The harness alternates start order between rounds, switches fixture order every two rounds and alternates request order within each pair. The paired ratio above is the median of ratios within each pair. Both startup orders favored retention on that statistic. [Recorded samples](get-payload-f98c2bb.json) include all round means, startup order, executable digests, full envelope digests and the statistics by startup order.

For each process the harness calls engine_forkchoiceUpdatedV4 and fetches the proposal once to freeze it. It validates all eight withdrawals, the parent, the transaction list and every blob, commitment and proof against the fixture. Every further fetch must return the same complete decoded envelope across both clients and all rounds. Each server must also return VALID and the expected block hash from engine_newPayloadV5 after measurement.

The timer includes the local authenticated HTTP exchange up through reading the complete response. The client precomputes the RPC request and generates the JWT outside the timer. JSON decoding and equality checks follow the timer. The client requests identity encoding and rejects any timed call that changes connections. Connection priming, eight warmup calls, process lifecycle, setup and replay are outside the measurements. Reported sizes use canonical compact JSON.

## Reproduction

Use two portable Release builds with BOGOTA and NATIVE disabled. The sample's prior executable (be1ab62b) reports f98c2bba and includes the then uncommitted peer shutdown edits in ab8113f. In its saved execution library all 40 object files other than client_revision.cpp.o matched the later build of 5533284 byte for byte. That revision has the same source under src and include as ab8113f. The retained executable (6970f96e) used f98c2bba with the [getPayload response change](https://github.com/alt-research/eth-cpp/commit/4a299c2840b5404a1aa53e6e38990bdd4d0dd1f7) alone. Neither process opened peers. This source difference outside the measured path and possible binary layout effects limit attribution of small differences.

To rerun against any matched pair with the same Engine version, install the project's Python test dependencies and substitute the two executable paths.

```sh
python3 tools/get_payload_bench.py --prior /path/to/prior/eth-cpp \
    --retained /path/to/retained/eth-cpp --rounds 16 --repeat 128 --warmup 8 > paired.json
```
