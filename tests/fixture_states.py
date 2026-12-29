"""Check independent state rows, per-fixture allocations and parallel failure counts."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from engine import RAW, SENDER, TO, ZERO, start


def transfer_case(folder, funds):
    # The local legacy TX sends 123456 wei at 2 gwei/gas. Put its recipient
    # in the coinbase field so this fixture needs just two funded accounts.
    final = {
        SENDER: {"balance": hex(funds - 21000 * 2_000_000_000 - 123456), "nonce": "0x1"},
        TO: {"balance": hex(123456 + 21000 * 1_000_000_000)},
    }
    genesis = json.loads(Path(__file__).with_name("genesis.json").read_text())
    genesis["alloc"] = final
    with start(folder, genesis=genesis) as rpc:
        root = rpc("eth_getBlockByNumber", "latest", False)["stateRoot"]
    entry = dict(txbytes=RAW, hash=root,
                 logs="0x1dcc4de8dec75d7aab85b567b6ccd41ad312451b948a7413f0a142fd40d49347")
    return dict(config=dict(chainid=31337), pre={SENDER: {"balance": hex(funds)}},
                env=dict(currentNumber=1, currentTimestamp=1, currentCoinbase=TO,
                         currentGasLimit=30_000_000, currentBaseFee=1_000_000_000),
                post={"London": [entry, entry.copy()], "Shanghai": [entry.copy()]})


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        cases = {}
        for n in range(2):
            d = root / str(n)
            d.mkdir()
            cases[str(n)] = transfer_case(d, 10**18 + n)
        fixtures = root / "states"
        fixtures.mkdir()

        def check(failures):
            for i in range(5):
                (fixtures / f"{i}.json").write_text(json.dumps(cases))
            for jobs in ("1", "3"):
                result = subprocess.run([sys.argv[1], "fixtures", "--jobs", jobs, str(fixtures)],
                                        capture_output=True, text=True)
                assert result.returncode == int(bool(failures)), result
                assert result.stdout.strip() == f"{30-failures} passed, {failures} failed, 0 skipped in 5 files", result

        check(0)
        cases["0"]["post"]["London"][0]["hash"] = ZERO
        check(5)  # One failed transition must not contaminate later rows.
    print("Independent state fixtures, fork overlays and parallel counts passed")


if __name__ == "__main__":
    main()
