import base64
import json
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build import main
from config import (ANYKERNEL_CONFIG, BRANCH_SOURCES, REPO_SYNC_PROJECTS, SUKISU_PATCH_REPO_CONFIG,
                    SUSFS_REPO_CONFIG, BuildConfig)
from kernel_builder import KernelBuilder
from source_lock import expected_checkouts
from target import GKITarget, check_reviewed_upstreams, resolve_branch
from test_hardening import valid_build_config


class DependencyTests(unittest.TestCase):
    def test_saved_source_record_never_reresolves_dependencies(self):
        config = BuildConfig(sukisu_commit="a" * 40)
        with patch("build.load_sources", return_value=config) as load, \
             patch("build.resolve_gki", side_effect=AssertionError("must not resolve GKI")), \
             patch("build.check_reviewed_upstreams", side_effect=AssertionError("must not recheck ports")), \
             patch("build.resolve_branch", side_effect=AssertionError("must not resolve branches")), \
             patch("build.logging.basicConfig"), patch("build.KernelBuilder") as builder:
            builder.return_value.build.return_value.success = True
            self.assertEqual(main(["--sources", "sources.json"]), 0)
            load.assert_called_once_with("sources.json")
            self.assertIs(builder.call_args.args[0], config)
            with self.assertRaisesRegex(RuntimeError, "Do not override"):
                main(["--sources", "sources.json", "--susfs-commit", "b" * 40])

    def test_every_source_tree_is_queried_and_any_moved_tree_is_fatal(self):
        config = valid_build_config()
        expected = expected_checkouts(config)
        self.assertEqual(len(expected), len(REPO_SYNC_PROJECTS) + len(BRANCH_SOURCES))
        with tempfile.TemporaryDirectory() as temp:
            builder = KernelBuilder(config, temp)

            def heads(moved=None):
                def head(command, **kwargs):
                    tree = Path(command[2]).relative_to(builder.workspace).as_posix()
                    return subprocess.CompletedProcess(
                        command, 0, stdout="0" * 40 if tree == moved else expected[tree])
                return head

            for moved in expected:
                with self.subTest(moved=moved), \
                     patch("kernel_builder.subprocess.run", side_effect=heads(moved)):
                    with self.assertRaisesRegex(RuntimeError, "Source checkout mismatch"):
                        builder.verify_checkouts()
                self.assertFalse((builder.workspace / "checkouts.json").exists())
            with patch("kernel_builder.subprocess.run", side_effect=heads()) as run:
                builder.verify_checkouts()
            self.assertEqual(run.call_count, len(expected))
            self.assertEqual(json.loads((builder.workspace / "checkouts.json").read_text()), expected)

    def test_kernel_sync_uses_the_recorded_launcher_manifest_and_revisions(self):
        config = valid_build_config()
        with tempfile.TemporaryDirectory() as temp:
            builder = KernelBuilder(config, temp)
            with patch("kernel_builder.fetch_bytes", return_value=base64.b64encode(b"launcher")) as download, \
                 patch("kernel_builder.subprocess.run") as run:
                builder.sync_kernel()
            self.assertIn(config.repo_commit, download.call_args.args[0])
            launcher = builder.workspace / "git-repo/repo"
            self.assertEqual(launcher.read_bytes(), b"launcher")
            init, sync = (call.args[0] for call in run.call_args_list)
            self.assertEqual(init[:2], [str(launcher), "init"])
            self.assertEqual(init[init.index("-b") + 1], config.manifest_commit)
            self.assertIn(f"--repo-rev={config.repo_commit}", init)
            self.assertEqual(sync[-len(REPO_SYNC_PROJECTS):], list(REPO_SYNC_PROJECTS))
            pins = ET.parse(builder.work_dir / ".repo/local_manifests/kernel-revision.xml")
            self.assertEqual({(e.get("name"), e.get("path"), e.get("revision")) for e in pins.getroot()},
                             set(config.source_projects))

    def test_helpers_resolve_only_the_supported_branches_and_fail_closed(self):
        for source, branch in ((SUSFS_REPO_CONFIG, "gki-android13-5.15"),
                               (SUKISU_PATCH_REPO_CONFIG, "main"),
                               (ANYKERNEL_CONFIG, "gki-2.0")):
            ref = f"refs/heads/{branch}"
            with self.subTest(branch=branch), patch("target._git", return_value="a" * 40 + f"\t{ref}\n") as git:
                self.assertEqual(resolve_branch(source), "a" * 40)
                self.assertEqual(git.call_args.args[-1], ref)
            for output in ("", "bad\t" + ref, "a" * 40 + "\trefs/heads/wrong\n"):
                with self.subTest(branch=branch, output=output), patch("target._git", return_value=output):
                    with self.assertRaisesRegex(RuntimeError, "Cannot resolve branch"):
                        resolve_branch(source)

    def test_each_build_records_the_once_resolved_commits(self):
        gki = GKITarget("certified", "a" * 40, "5.15.230", "manifest", "b" * 40)
        latest = {repo["repo_url"]: f"{number:x}" * 40
                  for number, repo in enumerate(BRANCH_SOURCES.values(), 1)}
        with patch("build.resolve_gki", return_value=gki), \
             patch("build.resolve_branch", side_effect=lambda repo: latest[repo["repo_url"]]) as resolve, \
             patch("build.logging.basicConfig"), patch("build.make_upstream_status", return_value={}), \
             patch("build.check_reviewed_upstreams"), patch("build.KernelBuilder") as builder:
            builder.return_value.build.return_value.success = True
            self.assertEqual(main([]), 0)
            config = builder.call_args.args[0]
            for name, repo in BRANCH_SOURCES.items():
                self.assertEqual(getattr(config, f"{name}_commit"), latest[repo["repo_url"]])
            self.assertEqual(resolve.call_count, len(BRANCH_SOURCES))
            resolve.reset_mock()
            self.assertEqual(main(["--susfs-commit", "a" * 40, "--sukisu-patch-commit", "b" * 40,
                                   "--anykernel-commit", "c" * 40, "--sukisu-commit", "d" * 40]), 0)
            # Only the repo tool has no override.
            resolve.assert_called_once_with(BRANCH_SOURCES["repo"])
            config = builder.call_args.args[0]
            self.assertEqual((config.susfs_commit, config.sukisu_patch_commit, config.anykernel_commit,
                              config.sukisu_commit), ("a" * 40, "b" * 40, "c" * 40, "d" * 40))

    def test_upstream_check_failure_is_fatal(self):
        with patch("target.resolve_branch", side_effect=RuntimeError("network error")):
            with self.assertRaisesRegex(RuntimeError, "network error"):
                check_reviewed_upstreams()

    def test_resolution_always_requires_the_freshness_checks(self):
        with patch("build.check_reviewed_upstreams") as check, \
             patch("build.resolve_gki", return_value=GKITarget("tag", "a" * 40, "5.15.1", "branch")), \
             patch("build.make_upstream_status", return_value={}), \
             patch("build.resolve_branch", return_value="e" * 40), \
             patch("build.logging.basicConfig"), \
             patch("build.KernelBuilder") as builder:
            builder.return_value.build.return_value.success = True
            main([])
            check.assert_called_once_with()

    def test_unavailable_latest_source_never_falls_back_or_starts_build(self):
        with patch("build.check_reviewed_upstreams", side_effect=RuntimeError("upstream unavailable")), \
             patch("build.logging.basicConfig"), \
             patch("build.KernelBuilder") as builder:
            with self.assertRaisesRegex(RuntimeError, "upstream unavailable"):
                main([])
            builder.assert_not_called()

    def test_helper_checkout_requires_the_recorded_exact_commit(self):
        config = valid_build_config()
        with tempfile.TemporaryDirectory() as root:
            builder = KernelBuilder(config, root)
            with patch.object(builder, "_checkout") as checkout:
                builder.clone_helpers()
            self.assertEqual([call.args for call in checkout.call_args_list], [
                (builder.checkout_dir(name), BRANCH_SOURCES[name]["repo_url"], getattr(config, f"{name}_commit"))
                for name in ("susfs", "sukisu_patch", "anykernel")])
            with patch("kernel_builder.run_git"), patch("kernel_builder.subprocess.run", return_value=
                       subprocess.CompletedProcess([], 0, stdout="0" * 40)):
                with self.assertRaisesRegex(RuntimeError, "susfs4ksu checkout mismatch"):
                    builder._checkout_source("susfs")

    PHASES = ("_preflight", "download_abi_reference", "clone_helpers", "clone_kernel", "sync_kernel",
              "check_toolchain", "add_kernelsu", "copy_sources", "apply_patches", "verify_sources",
              "configure_kernel", "set_release_name", "configure_build_fragment", "verify_checkouts",
              "generate_and_verify_config", "build_kernel", "verify_kernel", "package_anykernel",
              "package_boot", "write_build_info")

    def _build(self, root, mode, **failures):
        """Run the orchestration with every phase stubbed; return result and call order."""
        builder, order = KernelBuilder(BuildConfig(), root), []
        for name in self.PHASES:
            setattr(builder, name, Mock(side_effect=failures.get(
                name, lambda *args, _name=name: order.append(_name))))
        with patch("kernel_builder.write_sources"), patch("kernel_builder.logger"), \
             patch("kernel_builder.collect_evidence") as evidence:
            result = builder.build(mode)
        return result, order, evidence

    def test_modes_share_one_order_and_stop_at_their_own_stage(self):
        integrate = ["_preflight", "download_abi_reference", "clone_helpers", "clone_kernel",
                     "add_kernelsu", "copy_sources", "apply_patches", "verify_sources",
                     "configure_kernel", "set_release_name", "configure_build_fragment"]
        synced = integrate[:3] + ["sync_kernel", "check_toolchain"] + integrate[4:]
        preflight = synced + ["verify_checkouts", "generate_and_verify_config"]
        full = preflight + ["build_kernel", "verify_kernel", "package_anykernel", "package_boot"]
        for mode, expected in (("integrate", integrate), ("preflight", preflight), ("full", full)):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as root:
                result, order, evidence = self._build(root, mode)
                self.assertTrue(result.success, result.message)
                self.assertEqual(order, expected + ["write_build_info"])
                self.assertEqual(evidence.called, mode == "full")

    def test_config_failure_stops_before_kernel_compilation(self):
        with tempfile.TemporaryDirectory() as root:
            result, order, evidence = self._build(
                root, "full", generate_and_verify_config=RuntimeError("bad final config"))
        self.assertFalse(result.success)
        self.assertIn("bad final config", result.message)
        self.assertNotIn("build_kernel", order)
        self.assertEqual(order[-1], "write_build_info")
        evidence.assert_not_called()

    def test_unavailable_crc_reference_stops_before_sources_are_synced(self):
        with tempfile.TemporaryDirectory() as root:
            result, order, _ = self._build(
                root, "full", download_abi_reference=RuntimeError("reference unavailable"))
        self.assertFalse(result.success)
        self.assertIn("reference unavailable", result.message)
        self.assertEqual(order, ["_preflight", "write_build_info"])


if __name__ == "__main__":
    unittest.main()
