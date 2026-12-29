"""Require complete bidirectional interop reports even if Hive skips a client."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools/hive"))
from check_sync import check


def test(suite, role):
    names = [f"a as {role} server", "sync a from a", "sync b from a",
             f"b as {role} server", "sync a from b", "sync b from b"]

    def report(rows, fail=-1):
        return dict(name=suite, testCases={str(i): dict(name=name, summaryResult={"pass": i != fail})
                                           for i, name in enumerate(rows)})

    assert check(report(names), suite, ["a", "b"]) == len(names)
    for invalid in (report(names[:2]), report(names + [names[0]]), report(names, 4),
                    report(names[:-1] + [names[2]]), report(names + ["extra"])):
        try:
            check(invalid, suite, ["a", "b"])
        except ValueError:
            continue
        raise AssertionError(f"accepted incomplete or failed {suite} report")


if __name__ == "__main__":
    test("sync", "sync")
    test("snapsync", "snap-sync")
    print("Missing, duplicate, unexpected and failed Hive pairing checks passed")
