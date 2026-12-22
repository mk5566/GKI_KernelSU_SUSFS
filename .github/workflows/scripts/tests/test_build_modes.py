import io
import json
import contextlib
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from build import main as build_main, parse_args
from config import (ANDROID_FAMILY, BRANCH_SOURCES, BuildConfig, KSU_REPO_CONFIG, REPO_ROOT,
                    SUKISU_PATCH_REPO_CONFIG, SUSFS_REPO_CONFIG)
from config_checks import ConfigPolicy, unquote_kconfig_string
from defconfig import drop_builtin_modules, merge_cmdline, requested_settings, upsert
from kernel_builder import KernelBuilder, apply_release_date_suffix, release_date_suffix
from kernel_profile import KernelProfile
from patch_plan import make_patch_plan
from target import (GKITarget, choose_gki_tag, peeled_commit, resolve_branch,
                    certified_releases)
from abi import compare_exports, read_exports
from upstream_policy import expected_reviewed_ports, expected_actions


KSU_KCONFIG = "config KSU_SUSFS\nconfig KSU_SUSFS_INLINE_HOOK\nconfig KSU_SUSFS_SUS_MOUNT\n"


class ResolverTests(unittest.TestCase):
    def setUp(self):
        reviewed = {"reviewed_ports": expected_reviewed_ports(), "actions": expected_actions()}
        for name, value in (("resolve_branch", "4" * 40), ("check_reviewed_upstreams", reviewed)):
            mock = patch(f"build.{name}", return_value=value)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def test_build_uses_the_tested_commit_even_if_upstream_moves(self):
        tested = "a" * 40
        target = GKITarget("certified-tag", "c" * 40, "5.15.211", "manifest-branch")
        with patch("build.resolve_gki", return_value=target), \
             patch("build.KernelBuilder") as builder, \
             patch("build.logging.basicConfig"):
            builder.return_value.build.return_value.success = True
            self.assertEqual(build_main(["--sukisu-commit", tested]), 0)
            self.assertNotIn(KSU_REPO_CONFIG, [call.args[0] for call in self.resolve_branch.call_args_list])
            self.assertEqual(builder.call_args.args[0].sukisu_commit, tested)
            builder.return_value.build.assert_called_once_with("full")

    def test_unpinned_local_build_resolves_every_source_once(self):
        target = GKITarget("certified-tag", "c" * 40, "5.15.211", "manifest-branch")
        with patch("build.resolve_gki", return_value=target), \
             patch("build.KernelBuilder") as builder, \
             patch("build.logging.basicConfig"):
            builder.return_value.build.return_value.success = True
            self.assertEqual(build_main([]), 0)
            self.assertEqual([call.args[0] for call in self.resolve_branch.call_args_list],
                             list(BRANCH_SOURCES.values()))
            self.assertEqual(builder.call_args.args[0].sukisu_commit, "4" * 40)

    def test_tested_commit_must_be_an_immutable_sha(self):
        for option in ("--sukisu-commit", "--susfs-commit", "--sukisu-patch-commit", "--anykernel-commit"):
            for value in ("main", "HEAD", "a" * 7, "a" * 39, "a" * 41, "G" * 40, "a" * 40 + "\n"):
                with self.subTest(option=option, value=value), self.assertRaises(SystemExit), \
                     contextlib.redirect_stderr(io.StringIO()):
                    parse_args([option, value])

    def test_monthly_release_excludes_uncertified_point_tags(self):
        self.assertEqual(ANDROID_FAMILY, "android13-5.15")
        refs = {
            "android13-5.15-2026-09_r1": "a" * 40,
            "android13-5.15-2026-09_r1^{}": "b" * 40,
            "android13-5.15.216_r00": "c" * 40,
            "android13-5.15.216_r00^{}": "d" * 40,
            "android13-5.15-2026-09_r2": "e" * 40,
            "android14-5.15.300_r00": "f" * 40,
        }
        self.assertEqual(choose_gki_tag(refs), "android13-5.15-2026-09_r2")
        self.assertEqual(peeled_commit(refs, "android13-5.15-2026-09_r1"), "b" * 40)
        config = BuildConfig(kernel_version="5.15.216",
                             gki_tag="android13-5.15.216_r00",
                             gki_commit="d" * 40,
                             manifest_branch="common-android13-5.15-2026-09")
        self.assertEqual(config.artifact_stem, "android13-5.15.216-sukisu")
        self.assertEqual(config.gki_commit, "d" * 40)

    def test_only_published_certified_download_rows_are_eligible(self):
        row = ('<tr><a href="https://ci.android.com/builds/submitted/123/kernel_aarch64/latest">kernel</a>'
               '<a href="https://dl.google.com/android/gki/gki-certified-boot-'
               'android13-5.15-2026-09_r2.zip">boot</a></tr>')
        debug = row.replace('gki-certified-boot-', 'debug-boot-').replace('_r2', '_r99')
        self.assertEqual(certified_releases(row + debug), {"android13-5.15-2026-09_r2": "123"})
        with self.assertRaises(RuntimeError):
            certified_releases(debug)

    def test_frozen_symbol_crc_and_export_presence_are_required(self):
        row = '0x1234\talloc_pages\tvmlinux\tEXPORT_SYMBOL\n'
        extra = '0xffff\troot\tvmlinux\tEXPORT_SYMBOL\n'
        reference = read_exports(row)
        self.assertEqual(compare_exports(reference, read_exports(row + extra)), 1)
        for built in (extra, row.replace("0x1234", "0x4321")):
            with self.subTest(built=built), self.assertRaisesRegex(RuntimeError, "GKI ABI mismatch"):
                compare_exports(reference, read_exports(built))
        with self.assertRaises(RuntimeError):
            read_exports('<html>artifact unavailable</html>')

    def test_sukisu_resolves_builtin_to_an_exact_commit(self):
        with patch("target._git", return_value="c" * 40 + "\trefs/heads/builtin\n") as git:
            self.assertEqual(resolve_branch(KSU_REPO_CONFIG), "c" * 40)
            git.assert_called_once_with(
                "ls-remote", "--heads", KSU_REPO_CONFIG["repo_url"], "refs/heads/builtin")

    def test_sukisu_resolution_fails_instead_of_falling_back_to_an_old_pin(self):
        for output in ("", "bad\trefs/heads/builtin\n", "c" * 40 + "\trefs/heads/main\n"):
            with self.subTest(output=output), patch("target._git", return_value=output):
                with self.assertRaisesRegex(RuntimeError, "Cannot resolve branch"):
                    resolve_branch(KSU_REPO_CONFIG)

    def test_susfs_and_patch_resolvers(self):
        with patch("target._git", return_value="a" * 40 + "\trefs/heads/gki-android13-5.15\n"):
            self.assertEqual(resolve_branch(SUSFS_REPO_CONFIG), "a" * 40)
        with patch("target._git", return_value="b" * 40 + "\trefs/heads/main\n"):
            self.assertEqual(resolve_branch(SUKISU_PATCH_REPO_CONFIG), "b" * 40)

    def test_a_later_certified_month_wins(self):
        published = {
            "android13-5.15-2026-06_r5": "16466989",
            "android13-5.15-2026-09_r2": "16464335",
            "android13-5.15-2026-10_r1": "17000000",
        }
        self.assertEqual(choose_gki_tag(published), "android13-5.15-2026-10_r1")
        self.assertEqual(choose_gki_tag({
            "android13-5.15-2026-10_r1": "1",
            "android13-5.15-2027-01_r1": "2",
        }), "android13-5.15-2027-01_r1")

    def test_production_sources_do_not_pin_a_monthly_release(self):
        needles = ("android13-5.15-2026-09", "5.15.211")
        offenders = []
        for path in (REPO_ROOT / ".github" / "workflows" / "scripts").rglob("*.py"):
            if "tests" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            offenders.extend(f"{path.name}:{needle}" for needle in needles if needle in text)
        workflow = (REPO_ROOT / ".github" / "workflows" / "kernel-build.yml").read_text(encoding="utf-8")
        offenders.extend(f"kernel-build.yml:{needle}" for needle in needles if needle in workflow)
        self.assertEqual(offenders, [])

    def test_artifact_name_states_only_the_family_version_and_root_solution(self):
        for version in ("5.15.230", "5.15.190"):
            self.assertEqual(BuildConfig(kernel_version=version).artifact_stem,
                             f"android13-{version}-sukisu")


class ModeTests(unittest.TestCase):
    def test_one_patch_plan_always_includes_lz4_zram_bbr_and_tweaks(self):
        plan = make_patch_plan()
        self.assertTrue(plan.lz4 and plan.zram and plan.bbr and plan.tweaks)
        self.assertEqual(len(plan.all), len(plan.lz4) + len(plan.zram) + len(plan.bbr) + len(plan.tweaks))
        names = [path.name for path in plan.all]
        self.assertIn("0002-crypto-lz4-1.11.1.patch", names)
        self.assertIn("lz4kd-integration.patch", names)
        self.assertIn("0001-bbrv3-android-kabi.patch", names)
        self.assertNotIn("silence_irq_cpu_logspam.patch", names)
        self.assertNotIn("optimise_memcmp.patch", names)
        self.assertNotIn("reduce_freeze_timeout.patch", names)
        self.assertFalse((REPO_ROOT / "patches/bbrv3").exists())
        self.assertFalse((REPO_ROOT / "patches/tweaks/silence_irq_cpu_logspam.patch").exists())

    def test_kabi_bbr_patch_keeps_the_104_byte_private_area(self):
        text = (REPO_ROOT / "patches/bbr/0001-bbrv3-android-kabi.patch").read_text(encoding="utf-8")
        self.assertIn("__GENKSYMS__", text)
        self.assertIn("__kabi_placeholder_", text)
        self.assertNotIn("icsk_ca_priv[160", text)
        self.assertIn("104-byte", text)

    def test_bbr3_state_is_cast_only_for_the_exact_algorithm_name(self):
        text = (REPO_ROOT / "patches/bbr/0001-bbrv3-android-kabi.patch").read_text(encoding="utf-8")
        self.assertIn('strcmp(ca_ops->name, "bbr3") == 0', text)
        self.assertNotIn("strncmp(ca_ops->name", text)

    def test_there_is_no_kernel_variant_to_choose(self):
        for obsolete in ("--sukisu-channel", "--bbr-version", "--no-tweaks", "--sub-level",
                         "--no-zram", "--ksu-commit", "--custom-version"):
            with self.subTest(obsolete=obsolete), self.assertRaises(SystemExit), \
                 contextlib.redirect_stderr(io.StringIO()):
                parse_args([obsolete, "x"])

    def test_each_mode_option_selects_one_builder_mode(self):
        for option, mode in (([], "full"), (["--integrate-only"], "integrate"),
                             (["--preflight-only"], "preflight")):
            self.assertEqual(parse_args(option).mode, mode)

    def test_manual_build_workflow_publishes_images_and_evidence(self):
        text = (REPO_ROOT / ".github/workflows/kernel-build.yml").read_text(encoding="utf-8")
        self.assertIn("${{ env.GKI_WORKSPACE }}/boot.img", text)
        self.assertIn("${{ env.GKI_WORKSPACE }}/AnyKernel3.zip", text)
        self.assertIn("Upload successful build evidence", text)
        self.assertIn("path: ${{ env.GKI_WORKSPACE }}/evidence/", text)
        self.assertIn("include-hidden-files: true", text)
        for absent in ("    inputs:", "  push:", "  schedule:", "  pull_request:"):
            self.assertNotIn(absent, text)

    def test_only_the_non_compiling_upstream_check_may_run_unattended(self):
        for path in (REPO_ROOT / ".github/workflows").glob("*.yml"):
            text = path.read_text(encoding="utf-8")
            if "  schedule:" in text:
                self.assertEqual(path.name, "upstream-check.yml")
                self.assertIn("build.py --integrate-only", text)
                self.assertNotIn("ci_runner.sh", text)
                self.assertNotIn("upload-artifact", text)
                self.assertIn("contents: read", text)

    def test_workflow_passes_the_tested_checkout_to_compilation(self):
        text = (REPO_ROOT / ".github/workflows/kernel-build.yml").read_text(encoding="utf-8")
        tests, compile_step = text.split("- name: Integrate the resolved source stack and compile", 1)
        self.assertIn('--resolve-only', tests)
        self.assertIn('repo_url: ${{ steps.sources.outputs.sukisu_url }}', tests)
        self.assertIn('commit: ${{ steps.sources.outputs.sukisu_commit }}', tests)
        self.assertIn('fetch --depth=1 "$repo_url" "$commit"', tests)
        self.assertIn('rev-parse HEAD)" = "$commit"', tests)
        self.assertIn('GKI_TEST_SOURCES="$GKI_WORKSPACE/sources.json"', tests)
        self.assertIn('SUKISU_TEST_SOURCE="$RUNNER_TEMP/sukisu-upstream"', tests)
        self.assertIn('GKI_TEST_NETWORK=1', tests)
        self.assertIn('--sources "$GKI_WORKSPACE/sources.json"', compile_step)

    def test_workflow_protects_hosted_runner_resources_during_lto(self):
        workflow = (REPO_ROOT / ".github/workflows/kernel-build.yml").read_text(encoding="utf-8")
        helper = (REPO_ROOT / ".github/workflows/scripts/ci_runner.sh").read_text(encoding="utf-8")
        self.assertIn("ci_runner.sh build", workflow)
        self.assertIn('MALLOC_ARENA_MAX: "2"', workflow)
        self.assertIn('>> "$RUNNER_TEMP/gki-runner-resources.txt"', workflow)
        self.assertIn("mountpoint -q /mnt", helper)
        self.assertLess(helper.index("sudo swapon -p 10"), helper.index("GKI_CI_SWAP_LIMIT="))
        self.assertIn("systemd-run --scope", helper)
        self.assertIn("--property=MemoryHigh=75% --property=MemoryMax=85%", helper)
        self.assertIn('--property="MemorySwapMax=$GKI_CI_SWAP_LIMIT" --property=OOMPolicy=kill', helper)
        self.assertIn('/usr/bin/setpriv --reuid="$(id -u)" --regid="$(id -g)" --init-groups', helper)
        self.assertIn('wait "$build_pid" || result=$?', helper)
        self.assertIn('exit "$result"', helper)
        self.assertIn("memory.events memory.pressure io.pressure", helper)
        self.assertNotIn("systemctl stop systemd-oomd", helper)
        self.assertNotIn("oom_score_adj", helper)

    def test_defconfig_is_bbrv3_lz4_and_no_kpm(self):
        original = ("CONFIG_TCP_CONG_CUBIC=y\nCONFIG_IOSCHED_BFQ=y\n"
                    "CONFIG_CPU_FREQ_GOV_CONSERVATIVE=y\nCONFIG_KPM=y\n"
                    "CONFIG_DEBUG_INFO=y\nCONFIG_DEBUG_INFO_DWARF4=y\n"
                    "CONFIG_DEBUG_INFO_BTF=y\nCONFIG_MODULE_ALLOW_BTF_MISMATCH=y\n")
        lines = upsert(original, requested_settings(original, KSU_KCONFIG)).splitlines()
        for expected in ('CONFIG_DEFAULT_TCP_CONG="bbr3"', "CONFIG_TCP_CONG_BBR=y",
                         "CONFIG_TCP_CONG_BBR3=y", "CONFIG_TCP_CONG_CUBIC=n",
                         "CONFIG_ZRAM_DEF_COMP_LZ4=y", "CONFIG_ZRAM_DEF_COMP_LZ4KD=n",
                         "CONFIG_IOSCHED_BFQ=y", "CONFIG_CPU_FREQ_GOV_CONSERVATIVE=y", "CONFIG_KPM=n",
                         "CONFIG_KSU_SUSFS_INLINE_HOOK=y",
                         "CONFIG_DEBUG_INFO=y", "CONFIG_DEBUG_INFO_DWARF4=y",
                         "CONFIG_DEBUG_INFO_BTF=y", "CONFIG_MODULE_ALLOW_BTF_MISMATCH=y"):
            self.assertEqual(lines.count(expected), 1, expected)

    def test_upsert_replaces_either_spelling_once_and_keeps_everything_else(self):
        text = "# keep\nCONFIG_A=m\n# CONFIG_B is not set\nCONFIG_A=y\nCONFIG_AB=y\n"
        self.assertEqual(upsert(text, {"CONFIG_A": "n", "CONFIG_B": "y", "CONFIG_C": "3"}),
                         "# keep\nCONFIG_A=n\nCONFIG_B=y\nCONFIG_AB=y\nCONFIG_C=3\n")

    def test_selected_patch_missing_and_conflict_are_fatal(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            subprocess.run(["git", "init", "-q", d], check=True)
            (root / "a.txt").write_text("old\n", encoding="utf-8")
            patch_file = root / "change.patch"
            patch_file.write_text("diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"
                                  "@@ -1 +1 @@\n-old\n+new\n", encoding="utf-8")
            builder = KernelBuilder(BuildConfig(), d)
            with self.assertRaisesRegex(RuntimeError, "missing"):
                builder._apply_patch(root / "missing.patch", ".")
            builder._apply_patch(patch_file, ".")
            with self.assertRaisesRegex(RuntimeError, "change.patch"):
                builder._apply_patch(patch_file, ".")

    def test_builtin_zram_leaves_an_exact_empty_module_list(self):
        builtin = "drivers/block/zram/zram.ko\n"
        self.assertEqual(drop_builtin_modules(builtin + "mm/zsmalloc.ko\n"), "")
        self.assertEqual(drop_builtin_modules(builtin + "drivers/block/loop.ko\n"), "drivers/block/loop.ko\n")

    def test_final_config_rejects_a_layout_that_is_not_this_kernel(self):
        with tempfile.TemporaryDirectory() as d:
            file = Path(d) / ".config"
            file.write_text("CONFIG_TCP_CONG_BBR3=n\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Final .config mismatch"):
                ConfigPolicy.verify(file)

    def test_rejected_patch_cannot_leave_a_partial_integration(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            subprocess.run(["git", "init", "-q", d], check=True)
            (root / "a.txt").write_text("old\n", encoding="utf-8")
            (root / "b.txt").write_text("unexpected\n", encoding="utf-8")
            patch_file = root / "two-files.patch"
            patch_file.write_text(
                "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n"
                "@@ -1 +1 @@\n-old\n+new\n"
                "diff --git a/b.txt b/b.txt\n--- a/b.txt\n+++ b/b.txt\n"
                "@@ -1 +1 @@\n-old\n+new\n", encoding="utf-8")
            builder = KernelBuilder(BuildConfig(), d)
            with self.assertRaisesRegex(RuntimeError, "two-files.patch"):
                builder._apply_patch(patch_file, ".")
            self.assertEqual((root / "a.txt").read_text(), "old\n")
            self.assertEqual((root / "b.txt").read_text(), "unexpected\n")
            self.assertEqual(builder.patch_records, [])

    def test_preflight_uses_manifest_selected_clang(self):
        with tempfile.TemporaryDirectory() as d:
            builder = KernelBuilder(BuildConfig(), d)
            constants = builder.work_dir / "common/build.config.constants"
            constants.parent.mkdir(parents=True, exist_ok=True)
            constants.write_text("CLANG_VERSION=r450784e\n", encoding="utf-8")
            clang_bin = (builder.work_dir / "prebuilts/clang/host/linux-x86" /
                         "clang-r450784e/bin")
            clang_bin.mkdir(parents=True)
            (clang_bin / "clang").touch()
            (clang_bin / "ld.lld").touch()
            with self.assertRaisesRegex(RuntimeError, "incomplete, missing: .*sysroot"):
                builder.check_toolchain()
            (builder.work_dir / "build/kernel/build-tools/sysroot").mkdir(parents=True)
            with self.assertRaisesRegex(RuntimeError, "incomplete, missing: .*mkbootimg.py"):
                builder.check_toolchain()
            boot_tools = builder.work_dir / "tools/mkbootimg"
            boot_tools.mkdir(parents=True)
            for name in ("mkbootimg.py", "unpack_bootimg.py"):
                (boot_tools / name).touch()
            with patch("kernel_builder.subprocess.run", return_value=
                       subprocess.CompletedProcess([], 0, stdout="Android Clang\n")) as run:
                builder.check_toolchain()
            self.assertEqual(run.call_args.args[0], [str(clang_bin / "clang"), "--version"])
            self.assertEqual(builder.env["PATH"].split(os.pathsep)[0], str(clang_bin))

    @unittest.skipIf(os.name == "nt", "packaging uses the Linux zip tool")
    def test_anykernel_archive_contains_the_compiled_image(self):
        with tempfile.TemporaryDirectory(prefix="gki space '") as root:
            builder = KernelBuilder(BuildConfig(), root)
            builder.image.parent.mkdir(parents=True)
            builder.image.write_bytes(b"dummy kernel image")
            anykernel = builder.checkout_dir("anykernel")
            anykernel.mkdir()
            (anykernel / "anykernel.sh").write_text("fixture")
            builder.package_anykernel()
            path = builder.workspace / "AnyKernel3.zip"
            with zipfile.ZipFile(path) as archive:
                self.assertEqual(archive.read("Image"), b"dummy kernel image")
                self.assertIn("anykernel.sh", archive.namelist())
            self.assertFalse((anykernel / "Image").exists())
            before = path.read_bytes()
            with self.assertRaisesRegex(RuntimeError, "stale"):
                builder.package_anykernel()
            self.assertEqual(path.read_bytes(), before)

    def test_build_info_reports_only_established_facts(self):
        with tempfile.TemporaryDirectory() as root:
            builder = KernelBuilder(BuildConfig(), root)
            path = builder.workspace / "BUILD_INFO.md"
            # A failure before toolchain selection must not name the host's
            # clang, or list requested settings as if they had been verified.
            with patch("kernel_builder.subprocess.run") as run:
                builder.write_build_info(False, "early failure", 1)
                run.assert_not_called()
            content = path.read_text(encoding="utf-8")
            self.assertIn("- Compiler: not selected", content)
            self.assertIn("### Configuration (not verified)", content)
            self.assertNotIn("Default TCP cong", content)
            builder.compiler_version = "Android Clang test version"
            builder.config_checks["final"] = {"actual": dict.fromkeys(KernelProfile.CONFIG_SUMMARY_LABELS, "seen")}
            builder.write_build_info(True, "done", 1)
            content = path.read_text(encoding="utf-8")
            self.assertIn("- Compiler: Android Clang test version", content)
            self.assertIn("- Default TCP cong: seen", content)

    def test_every_summary_setting_is_verified_by_policy(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".config"
            path.write_text(RuntimeConfigTests()._valid_config(), encoding="utf-8")
            self.assertLessEqual(set(KernelProfile.CONFIG_SUMMARY_LABELS), set(ConfigPolicy.verify(path)["actual"]))

    def test_new_upstream_susfs_options_default_off_in_a_stable_order(self):
        new = [f"KSU_SUSFS_NEW_{letter}" for letter in "HGFEDCBA"]
        kconfig = KSU_KCONFIG + "".join(f"config {name}\n" for name in new)
        lines = [line for line in upsert("", requested_settings("", kconfig)).splitlines() if "SUSFS_NEW" in line]
        self.assertEqual(lines, [f"CONFIG_{name}=n" for name in sorted(new)])

    def test_renamed_upstream_susfs_option_is_fatal_not_silently_dropped(self):
        for name in KSU_KCONFIG.splitlines():
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "does not support"):
                requested_settings("", KSU_KCONFIG.replace(name + "\n", "config RENAMED\n"))


class ReleaseNameTests(unittest.TestCase):
    FIXTURE = (
        "\t\t# You cannot use 'git describe --dirty' because it tries to\n"
        "\t\tif {\n"
        "\t\t\tgit diff-index --name-only HEAD\n"
        "\t\t} | read dummy; then\n"
        "\t\t\tprintf '%s' -dirty\n"
        "\t\tfi\n"
    )

    def test_release_suffix_uses_utc_month_and_day(self):
        utc = timezone.utc
        self.assertEqual(release_date_suffix(datetime(2026, 10, 6, 23, tzinfo=utc)), "oct6")
        self.assertEqual(release_date_suffix(datetime(2026, 10, 10, tzinfo=utc)), "oct10")
        self.assertEqual(release_date_suffix(datetime(2026, 1, 1, tzinfo=utc)), "jan1")
        ahead = timezone(timedelta(hours=8))
        self.assertEqual(release_date_suffix(datetime(2026, 10, 6, 0, 30, tzinfo=ahead)), "oct5")
        with self.assertRaises(ValueError):
            release_date_suffix(datetime(2026, 10, 6))

    def test_setlocalversion_prints_the_date_instead_of_dirty(self):
        result = apply_release_date_suffix(self.FIXTURE, "oct6")
        self.assertIn("printf '%s' -oct6", result)
        self.assertNotIn("printf '%s' -dirty", result)
        self.assertIn("git describe --dirty", result)
        for script in ("no suffix here\n", self.FIXTURE * 2):
            with self.assertRaisesRegex(RuntimeError, "exactly one"):
                apply_release_date_suffix(script, "oct6")

    def test_kernel_name_writes_the_build_date_into_setlocalversion(self):
        with tempfile.TemporaryDirectory() as root:
            builder = KernelBuilder(BuildConfig(), root)
            path = builder.work_dir / "common/scripts/setlocalversion"
            path.parent.mkdir(parents=True)
            path.write_text(self.FIXTURE, encoding="utf-8")
            builder.set_release_name()
            suffix = release_date_suffix(datetime.now(timezone.utc))
            text = path.read_text(encoding="utf-8")
            self.assertEqual(text.count(f"printf '%s' -{suffix}"), 1)
            self.assertNotIn("printf '%s' -dirty", text)
            self.assertEqual(builder.release_suffix, suffix)
            release = path.parents[2] / "out/android13-5.15/common/include/config/kernel.release"
            release.parent.mkdir(parents=True)
            release.write_text(f"5.15.211-android13-8-g703571a1a161-{suffix}\n", encoding="utf-8")
            builder.config.gki_commit = "703571a1a1618be8e370bc29c8fda1af383713de"
            builder.config.kernel_version = "5.15.211"
            builder._verify_kernel_release()
            for wrong in ("5.15.211-android13-8-g703571a1a161-dirty",
                          f"5.15.210-android13-8-g703571a1a161-{suffix}",
                          f"5.15.211-android13-8-g000000000000-{suffix}"):
                release.write_text(wrong + "\n", encoding="utf-8")
                with self.subTest(release=wrong), self.assertRaisesRegex(RuntimeError, "Kernel release"):
                    builder._verify_kernel_release()


class RuntimeConfigTests(unittest.TestCase):
    TOKENS = KernelProfile.CMDLINE_TOKENS
    PRESERVED = ("stack_depot_disable=on kasan.stacktrace=off "
                 "kvm-arm.mode=protected cgroup_disable=pressure")

    def test_cmdline_tokens_are_appended_once(self):
        once = merge_cmdline(self.PRESERVED, self.TOKENS)
        twice = merge_cmdline(once, self.TOKENS)
        self.assertEqual(once, twice)
        self.assertTrue(once.startswith(self.PRESERVED + " "))
        self.assertEqual(once.split()[:4], self.PRESERVED.split())
        for token in self.TOKENS:
            self.assertEqual(once.count(token), 1)
        self.assertEqual(merge_cmdline("  ", self.TOKENS), " ".join(self.TOKENS))
        self.assertEqual(unquote_kconfig_string('"' + once + '"'), once)

    def test_cmdline_replaces_a_conflicting_value_without_duplicating(self):
        raw = self.PRESERVED + " cpuidle.governor=menu cpuidle.governor=teo"
        result = merge_cmdline(raw, self.TOKENS)
        self.assertEqual(result.count("cpuidle.governor=teo"), 1)
        self.assertNotIn("cpuidle.governor=menu", result)
        self.assertNotIn("rcu_nocbs", result)
        self.assertEqual(merge_cmdline(result + " " + " ".join(self.TOKENS), self.TOKENS), result)
        self.assertNotIn("rcutree.enable_rcu_lazy=", result)

    def test_defconfig_enables_mglru_and_teo_without_rcu_offload(self):
        original = (
            'CONFIG_CMDLINE="' + self.PRESERVED + '"\n'
            "CONFIG_CMDLINE_EXTEND=y\n"
            "CONFIG_RCU_EXPERT=y\n"
            "CONFIG_RCU_NOCB_CPU=y\n"
            "CONFIG_RCU_LAZY=y\n"
            "CONFIG_RCU_LAZY_DEFAULT_OFF=y\n"
            "CONFIG_LRU_GEN=y\n"
            "CONFIG_CPU_IDLE=y\n"
            "CONFIG_CPU_IDLE_GOV_MENU=y\n"
            "CONFIG_CPU_IDLE_GOV_TEO=y\n"
            "CONFIG_CPU_FREQ_GOV_CONSERVATIVE=y\n"
        )
        once = upsert(original, requested_settings(original, KSU_KCONFIG))
        result = upsert(once, requested_settings(once, KSU_KCONFIG))
        self.assertEqual(once, result)
        cmdline = unquote_kconfig_string(re.search(r"^CONFIG_CMDLINE=(.*)$", result, re.M)[1])
        self.assertEqual(cmdline, merge_cmdline(self.PRESERVED, self.TOKENS))
        self.assertEqual(result.count("cpuidle.governor=teo"), 1)
        self.assertNotIn("rcu_nocbs", result)
        self.assertIn("CONFIG_LRU_GEN=y", result)
        self.assertIn("CONFIG_LRU_GEN_ENABLED=y", result)
        self.assertNotIn("CONFIG_LRU_GEN_STATS", result)
        self.assertIn("CONFIG_RCU_LAZY=y", result)
        self.assertIn("CONFIG_RCU_LAZY_DEFAULT_OFF=y", result)
        self.assertNotIn("CONFIG_RCU_LAZY_DEFAULT_OFF=n", result)
        self.assertIn("CONFIG_RCU_NOCB_CPU=y", result)
        self.assertIn("CONFIG_CPU_IDLE_GOV_MENU=y", result)
        self.assertIn("CONFIG_CPU_IDLE_GOV_TEO=y", result)
        self.assertIn("CONFIG_CMDLINE_EXTEND=y", result)
        self.assertIn("CONFIG_CMDLINE_FORCE=n", result)
        self.assertIn("CONFIG_CPU_FREQ_GOV_CONSERVATIVE=y", result)
        self.assertNotIn("rcutree.enable_rcu_lazy=", result)

    def _valid_config(self, **overrides):
        values = {
            "CONFIG_KSU": "y", "CONFIG_KSU_SUSFS": "y",
            "CONFIG_KSU_SUSFS_INLINE_HOOK": "y", "CONFIG_KSU_SUSFS_SUS_MOUNT": "y", "CONFIG_KPROBES": "y",
            "CONFIG_KRETPROBES": "y", "CONFIG_HAVE_SYSCALL_TRACEPOINTS": "y",
            "CONFIG_NET_SCH_FQ": "y", "CONFIG_ZRAM": "y", "CONFIG_ZSMALLOC": "y",
            "CONFIG_CRYPTO_LZ4KD": "y", "CONFIG_LZ4KD_COMPRESS": "y",
            "CONFIG_LZ4KD_DECOMPRESS": "y", "CONFIG_ZRAM_DEF_COMP_LZ4": "y",
            "CONFIG_ZRAM_DEF_COMP": '"lz4"', "CONFIG_ZRAM_WRITEBACK": "y",
            "CONFIG_TCP_CONG_BBR": "y", "CONFIG_TCP_CONG_BBR3": "y",
            "CONFIG_DEFAULT_TCP_CONG": '"bbr3"', "CONFIG_CRYPTO_LZ4": "y",
            "CONFIG_MODVERSIONS": "y", "CONFIG_CFI_CLANG": "y",
            "CONFIG_LTO_CLANG_FULL": "y", "CONFIG_DEBUG_INFO": "y",
            "CONFIG_DEBUG_INFO_BTF": "y", "CONFIG_DEBUG_INFO_BTF_MODULES": "y",
            "CONFIG_DEBUG_INFO_DWARF4": "y", "CONFIG_SECURITY_SELINUX": "y",
            "CONFIG_LZ4_COMPRESS": "y", "CONFIG_LZ4_DECOMPRESS": "y",
            "CONFIG_TMPFS_XATTR": "y", "CONFIG_TMPFS_POSIX_ACL": "y",
            "CONFIG_IP_NF_TARGET_TTL": "y", "CONFIG_IP6_NF_TARGET_HL": "y",
            "CONFIG_IP6_NF_MATCH_HL": "y", "CONFIG_CC_OPTIMIZE_FOR_PERFORMANCE": "y",
            "CONFIG_TCP_CONG_ADVANCED": "y", "CONFIG_DEFAULT_BBR3": "y",
            "CONFIG_CMDLINE": '"' + merge_cmdline(self.PRESERVED, self.TOKENS) + '"',
        }
        values.update(KernelProfile.RUNTIME_CONFIG)
        values.update(overrides)
        lines = []
        for key, value in values.items():
            lines.append(f"# {key} is not set" if value == "n" else f"{key}={value}")
        return "\n".join(lines) + "\n"

    def test_final_config_accepts_the_runtime_profile(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".config"
            path.write_text(self._valid_config(), encoding="utf-8")
            ConfigPolicy.verify(path)

    def test_configuration_reports_link_both_checks_to_their_config_hashes(self):
        with tempfile.TemporaryDirectory() as root:
            builder = KernelBuilder(BuildConfig(), root)
            path = builder.out / "common/.config"
            path.parent.mkdir(parents=True)
            path.write_text(self._valid_config(), encoding="utf-8")
            builder._verify_config("precompile")
            path.write_text(self._valid_config() + "CONFIG_ADDED=y\n", encoding="utf-8")
            builder._verify_config("final")
            report = json.loads((Path(root) / "CONFIG_REPORT.json").read_text(encoding="utf-8"))
            self.assertEqual(set(report), {"precompile", "final"})
            self.assertEqual(report["final"]["expected"], report["final"]["actual"])
            self.assertNotEqual(report["final"]["sha256"], report["precompile"]["sha256"])
            delta = json.loads((Path(root) / "CONFIG_DIFF.json").read_text(encoding="utf-8"))
            self.assertEqual(list(delta), ["CONFIG_ADDED"])
            for duplicate in ("CONFIG_KSU=n\n", "# CONFIG_KSU is not set\n"):
                path.write_text(self._valid_config() + duplicate, encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "duplicate assignment"):
                    ConfigPolicy.verify(path)

    def test_final_config_rejects_a_missing_runtime_selection(self):
        cases = {
            "mglru": {"CONFIG_LRU_GEN_ENABLED": "n"},
            "manual root hooks": {"CONFIG_KSU_SUSFS_INLINE_HOOK": "n"},
            "mglru stats": {"CONFIG_LRU_GEN_STATS": "y"},
            "lazy default": {"CONFIG_RCU_LAZY_DEFAULT_OFF": "n"},
            "nocb": {"CONFIG_RCU_NOCB_CPU": "n"},
            "menu": {"CONFIG_CPU_IDLE_GOV_MENU": "n"},
            "teo": {"CONFIG_CPU_IDLE_GOV_TEO": "n"},
            "forced cmdline": {"CONFIG_CMDLINE_FORCE": "y"},
            "performance disabled": {"CONFIG_CC_OPTIMIZE_FOR_PERFORMANCE": "n"},
            "size optimization": {"CONFIG_CC_OPTIMIZE_FOR_SIZE": "y"},
            "root debug logging": {"CONFIG_KSU_DEBUG": "y"},
            "wrong default selection": {"CONFIG_DEFAULT_BBR3": "n"},
            "missing tmpfs attributes": {"CONFIG_TMPFS_XATTR": "n"},
            "SELinux disabled": {"CONFIG_SECURITY_SELINUX": "n"},
            "CFI permissive": {"CONFIG_CFI_PERMISSIVE": "y"},
            "forced signed modules": {"CONFIG_MODULE_SIG_FORCE": "y"},
            "thin LTO": {"CONFIG_LTO_CLANG_THIN": "y"},
            "duplicate teo": {"CONFIG_CMDLINE": '"cpuidle.governor=teo cpuidle.governor=teo"'},
            "conflicting teo": {"CONFIG_CMDLINE": '"cpuidle.governor=teo cpuidle.governor=menu"'},
            "rcu_nocbs": {"CONFIG_CMDLINE": '"cpuidle.governor=teo rcu_nocbs=all"'},
            "second lazy switch": {"CONFIG_CMDLINE": '"' + merge_cmdline(
                self.PRESERVED, self.TOKENS) + ' rcutree.enable_rcu_lazy=1"'},
        }
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / ".config"
            for name, overrides in cases.items():
                with self.subTest(name=name):
                    path.write_text(self._valid_config(**overrides), encoding="utf-8")
                    with self.assertRaisesRegex(RuntimeError, "Final .config"):
                        ConfigPolicy.verify(path)
            # A stray SUSFS sub-option is a profile violation, caught by the
            # dedicated SUSFS check rather than the generic config comparison.
            path.write_text(self._valid_config(CONFIG_KSU_SUSFS_ENABLE_LOG="y"),
                            encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "SUSFS profile mismatch"):
                ConfigPolicy.verify(path)


if __name__ == "__main__":
    unittest.main()
