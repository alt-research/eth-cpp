"""Exercise the Geth Snap adapter's wire and storage comparisons offline."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from geth_snap import compare_download, encode, group

HASHES = [bytes([i]) * 32 for i in range(4)]
PAYLOADS = [{"blockHash": "0x" + h.hex()} for h in HASHES]
BALS = [b"", b"", group(), group(group())]
REF = [None, *[dict(Block=hex(i), BAL="0x" + BALS[i].hex()) for i in range(1, 4)]]


def frame(protocol, code, rows):
    # Same request ID on both protocols. Snap includes a byte budget.
    raw = group(b"\x01", group(*rows), b"\x40" if code == 8 else b"")
    return dict(Protocol=protocol, Code=code, Data="0x" + raw.hex())


def sample():
    return dict(blocks=[row.copy() for row in REF[1:]], pivot=3, catchUp=2,
                packets={"eth/0x13": 1, "snap/0x09": 1}, balFrames=[
                    frame("eth", 18, [encode(HASHES[2])]),
                    frame("snap", 8, [encode(HASHES[i]) for i in (3, 2)]),
                    frame("snap", 9, [BALS[3], BALS[2]]),
                    frame("eth", 19, [BALS[2]])])


class Observer(unittest.TestCase):
    def verify_failure(self, report):
        with self.assertRaisesRegex(ValueError, "Geth download mismatch") as error:
            compare_download(report, REF, PAYLOADS)
        return json.loads(str(error.exception).split("mismatch ")[1])["errors"]

    def test_interleaved(self):
        result = compare_download(sample(), REF, PAYLOADS, delay=2)
        self.assertEqual((result["ethEntries"], result["snapUnique"], result["storedBALs"]), (1, 2, 2))

    def test_storage(self):
        report = sample()
        report["blocks"][0]["Block"] = "0xff"
        for row in report["blocks"][1:]:
            row["BAL"] = "0x"
        self.assertEqual(self.verify_failure(report), dict(storedBlock=[1], missingAfterETH=[2],
                                                           missingWithoutETH=[3]))

    def test_wire(self):
        report = sample()
        report["balFrames"][2] = frame("snap", 9, [BALS[2], BALS[3]])
        report["balFrames"][3] = frame("eth", 19, [b"\x80"])
        self.assertEqual(self.verify_failure(report), dict(snapWire=[3, 2], ethWire=[2],
                                                           snapWindow=[2, 3]))

    def test_packet_and_database(self):
        report = sample()
        report["balFrames"][-1]["Data"] += "c0"
        report["packets"]["eth/0x13"] += 1
        report["blocks"][1]["BAL"] = "0xc1c0"
        self.assertEqual(self.verify_failure(report), dict(ethPacket=[[2]], ethReplyCount=[2],
                                                           storedBAL=[2]))

    def test_unmatched(self):
        report = sample()
        del report["balFrames"][0]
        with self.assertRaisesRegex(ValueError, "unmatched eth BAL reply"):
            compare_download(report, REF, PAYLOADS)


if __name__ == "__main__":
    unittest.main()
