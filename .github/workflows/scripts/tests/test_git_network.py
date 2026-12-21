"""Networked git calls report git's own diagnostics and retry only transport errors."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import target
from build_runtime import GitCommandError, run_git
from config import BuildConfig, KSU_REPO_CONFIG
from kernel_builder import KernelBuilder

MOVED = ("fatal: repository 'https://git.zako.shirkneko.top:20004/shirkneko/SukiSU.git/' "
         "not found\n")
TRANSIENT = "fatal: unable to access 'https://example.invalid/': Could not resolve host: example.invalid\n"


def completed(code, stdout="", stderr=""):
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


class RunGitTests(unittest.TestCase):
    def test_relocated_repository_reports_git_stderr_without_retrying(self):
        # Regression: CI showed only "returned non-zero exit status 128"
        # when upstream moved its forge; the cause was in discarded stderr.
        with patch("build_runtime.subprocess.run", return_value=completed(128, stderr=MOVED)) as run, \
             patch("build_runtime.time.sleep") as sleep:
            with self.assertRaisesRegex(GitCommandError, "exit 128: .*SukiSU.git/' not found"):
                run_git(["ls-remote", "--heads", "https://example.invalid/x.git"])
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()

    def test_transport_failure_is_retried_then_succeeds(self):
        with patch("build_runtime.subprocess.run",
                   side_effect=[completed(128, stderr=TRANSIENT), completed(0, stdout="ok\n")]) as run, \
             patch("build_runtime.time.sleep") as sleep, patch("build_runtime.logger"):
            self.assertEqual(run_git(["ls-remote", "x"]).stdout, "ok\n")
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_persistent_transport_failure_stops_after_three_attempts(self):
        with patch("build_runtime.subprocess.run", return_value=completed(128, stderr=TRANSIENT)) as run, \
             patch("build_runtime.time.sleep"), patch("build_runtime.logger"):
            with self.assertRaisesRegex(GitCommandError, "after 3 attempt\\(s\\).*Could not resolve host"):
                run_git(["fetch", "origin", "a" * 40])
        self.assertEqual(run.call_count, 3)

    def test_timeout_is_transient_and_bounded(self):
        with patch("build_runtime.subprocess.run",
                   side_effect=subprocess.TimeoutExpired(["git"], 5)) as run, \
             patch("build_runtime.time.sleep"), patch("build_runtime.logger"):
            with self.assertRaisesRegex(GitCommandError, "timed out after 5s"):
                run_git(["ls-remote", "x"], timeout=5)
        self.assertEqual(run.call_count, 3)

    def test_attempt_count_is_bounded(self):
        for attempts in (0, 4):
            with self.subTest(attempts=attempts), self.assertRaises(ValueError):
                run_git(["status"], attempts=attempts)

    def test_resolution_failure_names_the_cause(self):
        with patch("build_runtime.subprocess.run", return_value=completed(128, stderr=MOVED)):
            with self.assertRaisesRegex(RuntimeError, "not found"):
                target.resolve_sukisu("stable")

    def test_git_resolution_disables_interactive_prompts(self):
        with patch("build_runtime.subprocess.run",
                   return_value=completed(0, stdout="a" * 40 + "\trefs/heads/builtin\n")) as run:
            self.assertEqual(target.resolve_sukisu("stable"), ("", "a" * 40))
        self.assertEqual(run.call_args.args[0],
                         ["git", "ls-remote", "--heads", KSU_REPO_CONFIG["repo_url"], "refs/heads/builtin"])
        self.assertEqual(run.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_helper_checkout_fetch_failure_keeps_git_diagnostics(self):
        with tempfile.TemporaryDirectory() as root:
            builder = KernelBuilder(BuildConfig(), root)
            with patch.object(builder, "_chdir"), \
                 patch("build_runtime.subprocess.run", return_value=completed(128, stderr=MOVED)):
                with self.assertRaisesRegex(RuntimeError, "Failed to fetch SukiSU ref .*not found"):
                    builder._checkout_commit(Path(root), "a" * 40, "SukiSU")

    def test_supported_source_is_not_the_retired_forge(self):
        self.assertNotIn("git.zako.shirkneko.top", KSU_REPO_CONFIG["repo_url"])


if __name__ == "__main__":
    unittest.main()
