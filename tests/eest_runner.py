"""Check EEST suite selection and coverage gates without a build or fixture tree."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from subprocess import CompletedProcess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import eest

SUITES = ("transaction_tests", "blockchain_tests_sync", "blockchain_tests_engine_reorg",
          "state_tests", "blockchain_tests_engine", "blockchain_tests_engine_x", "blockchain_tests")
RELEASES = (
    ([], [750, 18, 416, 83559, 83694, 83694, 104901], 357032),
    (["--hegota"], [960, 27, 512, 135241, 132679, 132679, 166861], 568959),
)


def result(count, code=0, skipped=0, files=3):
    return CompletedProcess([], code, f"{count} passed, 0 failed, {skipped} skipped in {files} files\n")


class Runner(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(eest.subprocess, "run")
        self.run_client = patcher.start()
        self.addCleanup(patcher.stop)

    def invoke(self, args):
        self.output = StringIO()
        with redirect_stdout(self.output):
            eest.main(args)
        return self.output.getvalue()

    def check_commands(self, suites, jobs=4, options=()):
        expected = [[str(Path("client").resolve()), "fixtures", "--jobs", str(jobs), *options,
                     str(Path("fixtures") / suite)] for suite in suites]
        self.assertEqual([call.args[0] for call in self.run_client.call_args_list], expected)

    def test_full_release_counts_and_output(self):
        for flags, counts, total in RELEASES:
            with self.subTest(flags=flags):
                self.run_client.reset_mock()
                self.run_client.side_effect = [result(count) for count in counts]
                text = self.invoke(["client", "fixtures", *flags])
                self.check_commands(SUITES)
                self.assertEqual(text.splitlines()[-1], f"All {total} cases passed.")
                self.assertNotIn("selected", text)

    def test_list_needs_no_paths_or_client(self):
        for flags, counts, _ in RELEASES:
            with self.subTest(flags=flags):
                text = self.invoke(["--list-suites", *flags])
                self.assertEqual(text.splitlines(), [f"{k}\t{v}" for k, v in zip(SUITES, counts)])
        self.run_client.assert_not_called()

    def test_selected_paths_once_in_requested_order(self):
        self.run_client.side_effect = [result(18), result(750)]
        text = self.invoke(["client", "--jobs", "2", "fixtures",
                            "--suite", "blockchain_tests_sync", "--suite", "transaction_tests",
                            "--suite", "blockchain_tests_sync"])
        self.check_commands(["blockchain_tests_sync", "transaction_tests"], jobs=2)
        self.assertIn("Running 2 of 7 suites (768 of 357032 cases).", text)
        self.assertTrue(text.endswith("All 768 selected cases passed (2 of 7 suites).\n"))

    def test_selected_hegota_engine_x(self):
        self.run_client.return_value = result(132679)
        text = self.invoke(["client", "fixtures", "--hegota", "--suite", "blockchain_tests_engine_x"])
        self.check_commands(["blockchain_tests_engine_x"])
        self.assertIn("132679 of 568959 cases", text)

    def test_engine_rpc_checks_both_formats_and_full_counts(self):
        for flags, counts, _ in RELEASES:
            with self.subTest(flags=flags):
                self.run_client.reset_mock()
                self.run_client.side_effect = [result(n) for n in counts[4:6]]
                text = self.invoke(["client", "fixtures", "--engine-rpc", *flags])
                self.check_commands(SUITES[4:6], options=["--engine-rpc"])
                self.assertIn(f"All {sum(counts[4:6])} selected cases passed", text)
                self.run_client.side_effect = [result(counts[4]), result(counts[5], skipped=1)]
                with self.assertRaisesRegex(SystemExit, "blockchain_tests_engine_x"):
                    self.invoke(["client", "fixtures", "--engine-rpc", *flags])

    def test_engine_sync_coverage(self):
        for flags, counts, _ in RELEASES:
            with self.subTest(flags=flags):
                self.run_client.reset_mock()
                summary = ("114691 valid, 11505 invalid, 91 unavailable, 6434" if flags
                           else "72550 valid, 7584 invalid, 60 unavailable, 3532")
                ok = result(counts[5])
                prefix = "Sync targets: " + summary + " RPC-only graphs\n"
                self.run_client.return_value = CompletedProcess([], 0, prefix + ok.stdout)
                self.invoke(["client", "fixtures", "--engine-sync", *flags])
                self.check_commands([SUITES[5]], options=["--engine-sync"])
                for wrong in ("", prefix.replace("valid", "missing"), prefix.replace("4", "3")):
                    self.run_client.return_value = CompletedProcess([], 0, wrong + ok.stdout)
                    with self.assertRaisesRegex(SystemExit, "blockchain_tests_engine_x"):
                        self.invoke(["client", "fixtures", "--engine-sync", *flags])

    def test_partial_run_still_requires_exact_coverage(self):
        for bad in (result(18), result(26), result(28), result(27, skipped=1),
                    result(27, files=0), result(27, code=1)):
            with self.subTest(result=bad), self.assertRaisesRegex(SystemExit, "blockchain_tests_sync"):
                self.run_client.return_value = bad
                self.invoke(["client", "fixtures", "--hegota", "--suite", "blockchain_tests_sync"])
        self.assertNotIn("selected cases passed", self.output.getvalue())

    def test_bad_cli_never_starts_a_run(self):
        for args in ([], ["client"], ["client", "fixtures", "--suite", "unknown"],
                     ["client", "fixtures", "--engine-rpc", "--suite", "state_tests"],
                     ["client", "fixtures", "--engine-sync", "--engine-rpc"],
                     ["--suite", "state_tests", "--list-suites"]):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as e:
                self.invoke(args)
            self.assertEqual(e.exception.code, 2)
        self.run_client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
