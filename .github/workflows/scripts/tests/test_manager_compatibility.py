import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import BuildConfig, KSU_REPO_CONFIG
from kernel_builder import KernelBuilder


class ManagerCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.builder = KernelBuilder(BuildConfig(), self.temp.name)

    def test_builtin_and_main_header_layouts(self):
        for relative, declaration, expected in (
            ("kernel/include/uapi/supercall.h",
             "DECLARE(__u32, KERNEL_SU_UAPI_VERSION, 2);", 2),
            ("uapi/supercall.h",
             "static const __u32 KERNEL_SU_UAPI_VERSION = 4;", 4),
            ("uapi/supercall.h",
             "static const __u32 KERNEL_SU_UAPI_VERSION = 5;", 5),
            # Current builtin: a define, after comments naming the constant.
            ("uapi/supercall.h",
             "// 7: UID policy snapshots and change notifications\n"
             "#define KERNEL_SU_UAPI_VERSION 7\n"
             "\t__u32 uapi_version; /* Output: KERNEL_SU_UAPI_VERSION */\n", 7),
        ):
            with self.subTest(relative=relative):
                header = self.builder.work_dir / "KernelSU" / relative
                header.parent.mkdir(parents=True, exist_ok=True)
                header.write_text(declaration, encoding="utf-8")
                self.assertEqual(self.builder._read_ksu_uapi_version(), expected)
                header.unlink()

    def test_missing_uapi_is_unknown(self):
        self.assertIsNone(self.builder._read_ksu_uapi_version())

    def test_setup_success_cannot_hide_wrong_checkout(self):
        requested = "b" * 40
        self.builder.config.sukisu_commit = requested
        with patch.object(self.builder, "_chdir"), \
             patch("kernel_builder.subprocess.run", side_effect=[
                 subprocess.CompletedProcess([], 0),
                 subprocess.CompletedProcess([], 0),
                 subprocess.CompletedProcess([], 0),
                 subprocess.CompletedProcess([], 0),
                 subprocess.CompletedProcess([], 0, stdout="a" * 40 + "\n"),
             ]):
            with self.assertRaisesRegex(RuntimeError, "SukiSU checkout mismatch"):
                self.builder.add_kernelsu()

    def test_wire_kernelsu_driver_links_makefile_and_kconfig(self):
        ksu_dir = self.builder.work_dir / "KernelSU"
        (ksu_dir / "kernel").mkdir(parents=True)
        drivers_dir = self.builder.work_dir / "common/drivers"
        drivers_dir.mkdir(parents=True)
        (drivers_dir / "Makefile").write_text("obj-y += base/\n", encoding="utf-8")
        (drivers_dir / "Kconfig").write_text('menu "Device Drivers"\nendmenu\n', encoding="utf-8")

        recorded_links = []

        def fake_symlink(src, dst, target_is_directory=False):
            recorded_links.append((src, Path(dst)))

        ctx = patch("kernel_builder.os.symlink", side_effect=fake_symlink) if os.name == "nt" else patch.object(self.builder, "_chdir")
        with ctx:
            self.builder._wire_kernelsu_driver(ksu_dir)

        if os.name == "nt":
            self.assertEqual(recorded_links, [("../../KernelSU/kernel", drivers_dir / "kernelsu")])
        else:
            self.assertEqual(os.readlink(drivers_dir / "kernelsu"), "../../KernelSU/kernel")
        self.assertIn("obj-$(CONFIG_KSU) += kernelsu/\n",
                      (drivers_dir / "Makefile").read_text(encoding="utf-8"))
        kconfig_lines = (drivers_dir / "Kconfig").read_text(encoding="utf-8").splitlines()
        self.assertEqual(kconfig_lines, [
            'menu "Device Drivers"',
            'source "drivers/kernelsu/Kconfig"',
            "endmenu",
        ])

    def test_any_uapi_reaches_the_quiet_patch(self):
        requested = "a" * 40
        self.builder.config.sukisu_commit = requested
        for uapi in (None, 1, 2, 4, 5, 6, 7):
            with self.subTest(uapi=uapi), \
                 patch.object(self.builder, "_chdir"), \
                 patch.object(self.builder, "_read_ksu_version_base", return_value=30000), \
                 patch.object(self.builder, "_clone_source") as clone_source, \
                 patch.object(self.builder, "_wire_kernelsu_driver") as wire_driver, \
                 patch.object(self.builder, "_require_path"), \
                 patch.object(self.builder, "_read_ksu_uapi_version", return_value=uapi), \
                 patch.object(self.builder, "_apply_patch_file") as apply_patch:
                self.builder.add_kernelsu()
                clone_source.assert_called_once_with(
                    "SukiSU", self.builder.work_dir / "KernelSU",
                    KSU_REPO_CONFIG["repo_url"], requested)
                wire_driver.assert_called_once_with(self.builder.work_dir / "KernelSU")
                applied = [call.args[0].name for call in apply_patch.call_args_list]
                self.assertEqual(applied, ["0001-sukisu-quiet-production.patch"])

    def test_compiled_config_requires_builtin_and_hooks(self):
        symbols = ("CONFIG_KSU", "CONFIG_KPROBES", "CONFIG_KRETPROBES",
                   "CONFIG_HAVE_SYSCALL_TRACEPOINTS", "CONFIG_KSU_SUSFS",
                   "CONFIG_KSU_SUSFS_SUS_MOUNT")
        config_file = self.builder.work_dir / ".config"
        valid = "".join(f"{symbol}=y\n" for symbol in symbols)
        config_file.write_text(valid, encoding="utf-8")
        self.builder._verify_susfs_config(config_file)
        for symbol in symbols:
            with self.subTest(symbol=symbol):
                config_file.write_text(valid.replace(f"{symbol}=y", f"{symbol}=m"),
                                       encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    self.builder._verify_susfs_config(config_file)
        config_file.write_text(valid + "CONFIG_KSU_SUSFS_SUS_PATH=y\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "SUSFS profile mismatch"):
            self.builder._verify_susfs_config(config_file)

    def test_verify_susfs_config_accepts_parsed_dict(self):
        valid_dict = {
            "CONFIG_KSU": "y", "CONFIG_KPROBES": "y", "CONFIG_KRETPROBES": "y",
            "CONFIG_HAVE_SYSCALL_TRACEPOINTS": "y", "CONFIG_KSU_SUSFS": "y",
            "CONFIG_KSU_SUSFS_SUS_MOUNT": "y",
        }
        self.builder._verify_susfs_config(valid_dict)
        with self.assertRaisesRegex(RuntimeError, "Built-in SukiSU requires"):
            self.builder._verify_susfs_config({**valid_dict, "CONFIG_KSU": "n"})
        with self.assertRaisesRegex(RuntimeError, "SUSFS profile mismatch"):
            self.builder._verify_susfs_config({**valid_dict, "CONFIG_KSU_SUSFS_SUS_PATH": "y"})

    def _write_version_mk(self, text="VERSION_BASE   := 30000\nVERSION_OFFSET := 996\n"):
        path = self.builder.work_dir / "KernelSU/kernel/kbuild-config/version.mk"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _write_build_log(self, *lines):
        self.builder._build_log_path().write_text("".join(line + "\n" for line in lines), encoding="utf-8")

    def test_version_base_drift_fails_before_compilation(self):
        with self.assertRaisesRegex(RuntimeError, "Cannot read SukiSU VERSION_BASE"):
            self.builder._read_ksu_version_base()
        self._write_version_mk("VERSION_OFFSET := 996\n")
        with self.assertRaisesRegex(RuntimeError, "Cannot read SukiSU VERSION_BASE"):
            self.builder._read_ksu_version_base()
        self._write_version_mk()
        self.assertEqual(self.builder._read_ksu_version_base(), 30000)

    def test_compiled_ksu_version_is_recorded(self):
        self._write_version_mk()
        self._write_build_log("  CC      drivers/kernelsu/core/init.o",
                              "-- SukiSU version: 35201 [v3.0.0-r1-c776d8ab@main]",
                              "-- KERNEL_VERSION: 5.15")
        self.assertEqual(self.builder._verify_ksu_build_version(), "35201 (v3.0.0-r1-c776d8ab@main)")

    def test_fallback_ksu_version_rejected_by_managers_is_fatal(self):
        # Upstream silently uses VERSION_BASE when its forge lookup fails.
        self._write_version_mk()
        for version in ("30000", "29999"):
            with self.subTest(version=version):
                self._write_build_log("-- SukiSU version: 35201 [v3.0.0-r1-c776d8ab@main]",
                                      f"-- SukiSU version: {version} [v3.0.0-SukiSU-unknown@unknown]")
                with self.assertRaisesRegex(RuntimeError, "fallback KSU_VERSION"):
                    self.builder._verify_ksu_build_version()

    def test_missing_ksu_version_line_cannot_pass_silently(self):
        self._write_version_mk()
        self._write_build_log("[build.sh] -- SukiSU version: 35201 [prefixed, not a kbuild line]",
                              "-- SukiSU version: unknown [x]")
        with self.assertRaisesRegex(RuntimeError, "no SukiSU version line"):
            self.builder._verify_ksu_build_version()


if __name__ == "__main__":
    unittest.main()
