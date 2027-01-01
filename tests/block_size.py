"""Engine proposals at the EIP-7934 byte and BPO2 blob limits on disposable chains."""
import json
from pathlib import Path
import sys
import tempfile

from blobs import data, encode, group
from engine import LOG_CALLS, SENDER, TO, ZERO, fc, start
from inclusion import genesis
from peers import integer, take
from wallet import DEV_FILE, DYNAMIC, LEGACY

LIMIT = 8 << 20


def tx_bytes(raw):
    tx = data(raw)
    return tx if tx[0] >= 192 else encode(tx)


def check(root, bogota, reject_last=False):
    chain = genesis()
    if not bogota:
        for fork in ("bpo1Time", "bpo2Time", "amsterdamTime", "bogotaTime"):
            del chain["config"][fork]
        chain["config"]["osakaTime"] = 12
    chain["gasLimit"] = hex(700_000_000)
    chain["alloc"][SENDER]["balance"] = hex(10**20)
    wallet = root / "dev.wallet"
    wallet.touch(mode=0o600)
    wallet.write_text(DEV_FILE)
    with start(root, genesis=chain, extra=("--wallet-key", wallet), keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        choose = "engine_forkchoiceUpdatedV5" if bogota else "engine_forkchoiceUpdatedV3"
        submit = "engine_newPayloadV6" if bogota else "engine_newPayloadV4"
        withdrawal = dict(index="0x80", validatorIndex="0xffff", address=TO, amount="0x64")
        withdrawals = group(group(integer(128), integer(65535), encode(data(TO)), integer(100)))
        tail = ([], ZERO, [], []) if bogota else ([], ZERO, [])

        def build(timestamp, randao=ZERO, head=parent):
            attrs = dict(timestamp=hex(timestamp), prevRandao=randao, suggestedFeeRecipient=TO,
                         parentBeaconBlockRoot=ZERO, withdrawals=[withdrawal])
            if bogota:
                attrs.update(slotNumber=hex(timestamp // 12), targetGasLimit=chain["gasLimit"],
                             inclusionListTransactions=[])
            job = rpc(choose, fc(head), attrs)
            version = 6 if bogota else (5 if timestamp >= 12 else 4)
            result = rpc(f"engine_getPayloadV{version}", job["payloadId"])
            assert result["executionRequests"] == []
            block = result["executionPayload"]
            accepted = rpc(submit, block, *tail)
            assert accepted["status"] == "VALID" and accepted["latestValidHash"] == block["blockHash"], accepted
            return block, data(rpc("debug_getRawHeader", block["blockHash"]))

        probe, header = build(12, "0x" + "01" * 32)
        assert not probe["transactions"] and probe["gasUsed"] == "0x0"

        def signed(template, nonce, size):
            length = size - 118
            for _ in range(8):
                tx = dict(template, nonce=hex(nonce), data="0x" + "00" * length)
                raw = rpc("eth_signTransaction", tx)["raw"]
                delta = size - len(tx_bytes(raw))
                if not delta:
                    return raw
                length += delta
            raise AssertionError("cannot size transaction")

        # Ethrex's boundary test uses 250 kB entries. Keep these under this
        # pool's 128 KiB limit. Each type 2 entry has its own RLP string wrapper.
        large = dict(DYNAMIC, gas=hex(10_000_000))
        prefix = [signed(large, i, 129500) for i in range(64)]
        other = LOG_CALLS[1][1]
        # The empty header grows four bytes for gasUsed. Both lists take a
        # four-byte RLP prefix here. Compare against actual serialization below.
        room = LIMIT - len(header) - 4 - 8 - 1 - len(withdrawals) - 64 * 129500
        if reject_last:
            # Affordable against the parent alone. Earlier fees make nonce 64
            # ineligible after it has reserved the rest of the RLP budget.
            funds = int(chain["alloc"][SENDER]["balance"], 16)
            amount = funds - int(large["gas"], 16) * int(large["maxFeePerGas"], 16)
            last = signed(dict(large, value=hex(amount)), 64, room)
            for raw in prefix + [last, other]:
                rpc("eth_sendRawTransaction", raw)
            recovered, _ = build(12)
            assert recovered["transactions"] == prefix + [other]
            assert int(rpc("txpool_status")["pending"], 16) == 66
            return
        prefix.append(signed(large, 64, room - len(tx_bytes(other))))
        overflow = rpc("eth_signTransaction", dict(LEGACY, nonce=hex(65), value="0x0",
                                                   gas="0xea60", data="0x80"))["raw"]
        dependent = rpc("eth_signTransaction", dict(LEGACY, nonce=hex(66), value="0x0",
                                                    gas=hex(500_000), to=None, data="0x00"))["raw"]
        assert len(tx_bytes(dependent)) < len(tx_bytes(other)) == len(tx_bytes(overflow)) - 1
        offered = prefix + [overflow, dependent, other]
        for raw in offered:
            rpc("eth_sendRawTransaction", raw)
        assert int(rpc("txpool_status")["pending"], 16) == len(offered)
        if not bogota:
            previous, _ = build(11)
            assert previous["transactions"] == offered
            assert len(data(rpc("debug_getRawBlock", previous["blockHash"]))) > LIMIT
        block, header = build(12)
        assert block["transactions"] == prefix + [other], len(block["transactions"])
        wire = group(header, group(*map(tx_bytes, block["transactions"])), group(), withdrawals)
        assert len(wire) == LIMIT, len(wire)
        assert data(rpc("debug_getRawBlock", block["blockHash"])) == wire
        # Even one distinct body can exceed the expanded response budget
        # when repeated. A bad last hash still fails parameter validation.
        hashes = [block["blockHash"]] * 65
        for version in (1, 2):
            method = f"engine_getPayloadBodiesByHashV{version}"
            rpc(method, hashes, error=-38004)
            rpc(method, hashes + ["0x00"], error=-32602)
            assert rpc(method, [hashes[0]])[0]["transactions"] == block["transactions"]
        # Add one RLP byte without touching the transaction commitments.
        fields = []
        _, rest, _ = take(header)
        while rest:
            value, _, rest = take(rest)
            fields.append(value)
        assert fields[12] == encode(b"")
        fields[12] = encode(b"\x80")
        longer = group(*fields)
        assert len(longer) == len(header) + 1
        bad_hash = rpc("web3_sha3", "0x" + longer.hex())
        result = rpc(submit, dict(block, extraData="0x80", blockHash=bad_hash), *tail)
        assert result["status"] == "INVALID" and "too large" in result["validationError"], result
        assert rpc("eth_getBlockByHash", bad_hash, False) is None
        assert rpc(choose, fc(block["blockHash"]), None)["payloadStatus"]["status"] == "VALID"
        assert rpc("txpool_status") == dict(pending="0x2", queued="0x0")
        child, _ = build(24, head=block["blockHash"])
        assert child["transactions"] == [overflow, dependent]
        print("Bogota" if bogota else "Osaka", len(wire), block["blockHash"],
              "oversize block rejected and skipped transactions included in child")


def check_blob_reservations(root):
    from inclusion import attrs, build

    fixture = json.loads(Path(__file__).with_name("blob.json").read_bytes())
    spec = dict(genesis(), gasLimit=hex(1_000_000))
    spec["alloc"][fixture["sender"]] = {"balance": hex(10**18)}
    key = root / "dev.wallet"
    key.touch(mode=0o600)
    key.write_text(DEV_FILE)
    blob = bytearray(131072)
    for i in range(31, len(blob), 32):
        blob[i] = i * 19 % 256
    marker = fixture["blobHash"]
    proofs = b"".join(encode(data(x)) for x in fixture["proofs"])

    def wrap(raw, n):
        body = group(data(raw)[1:], b"\x01", group(encode(blob) * n),
                     group(encode(data(fixture["commitment"])) * n), group(proofs * n))
        return "0x03" + body.hex()

    with start(root, genesis=spec, extra=("--wallet-key", key, "--testing"), keep_alive=True) as rpc:
        parent = rpc("eth_getBlockByNumber", "latest", False)["hash"]
        bids = []
        for nonce, count in enumerate((6, 6, 6, 3)):
            # The first three use 45000 gas. The last sender nonce fits
            # exactly at the original limit, but fails at the lower target.
            tx = dict(DYNAMIC, nonce=hex(nonce), value="0x0", gas=hex(955_000 if nonce == 3 else 50_000),
                      maxFeePerBlobGas="0x3e8", blobVersionedHashes=[marker] * count)
            raw = rpc("eth_signTransaction", tx)["raw"]
            rpc("eth_sendRawTransaction", wrap(raw, count))
            bids.append(raw)
        other, last = fixture["payload"], LOG_CALLS[1][1]
        assert rpc("eth_sendRawTransaction", wrap(other, 1)) == fixture["txHash"]
        rpc("eth_sendRawTransaction", last)
        # One Geth-signed blob competes for slots with the final three.
        # Recover it in arrival order, ahead of the unrelated ordinary call.
        for slot, limit, count, expected in ((1, 1_000_000, 21, bids + [last]),
                                             (1, 5000, 19, bids[:3] + [other, last]),
                                             (2, 1_000_000, 21, bids + [last])):
            if slot == 2:
                # Force a retry with all 21 blob slots still occupied. The
                # independent blob must stay out even during recovery.
                bad = dict(DYNAMIC, nonce="0x4", value="0x0", gas=spec["gasLimit"])
                rpc("eth_sendRawTransaction", rpc("eth_signTransaction", bad)["raw"])
            a = dict(attrs(slot, []), targetGasLimit=hex(limit))
            result = build(rpc, parent, a)
            block = result["executionPayload"]
            assert block["transactions"] == expected
            assert block["blobGasUsed"] == hex(count * 131072)
            assert len(result["blobsBundle"]["blobs"]) == count
            del a["inclusionListTransactions"]
            assert rpc("testing_buildBlockV1", parent, a, expected) == result
            accepted = rpc("engine_newPayloadV6", block, [marker] * count, ZERO,
                           result["executionRequests"], [])
            assert accepted["status"] == "VALID" and accepted["inclusionListSatisfied"]
            assert rpc("txpool_status")["pending"] == hex(5 + slot)


if __name__ == "__main__":
    if not __debug__:
        sys.exit("the block size test requires Python assertions")
    for bogota in (False, True):
        with tempfile.TemporaryDirectory() as directory:
            check(Path(directory), bogota)
    with tempfile.TemporaryDirectory() as directory:
        check(Path(directory), True, reject_last=True)
    with tempfile.TemporaryDirectory() as directory:
        check_blob_reservations(Path(directory))
