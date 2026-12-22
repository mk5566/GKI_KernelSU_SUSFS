import contextlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sukisu
from config import BuildConfig
from config_checks import ConfigPolicy
from kernel_builder import KernelBuilder


class ManagerCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.builder = KernelBuilder(BuildConfig(sukisu_commit="b" * 40), self.temp.name)
        self.checkout = self.builder.checkout_dir("sukisu")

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
                header = self.checkout / relative
                header.parent.mkdir(parents=True, exist_ok=True)
                header.write_text(declaration, encoding="utf-8")
                self.assertEqual(sukisu.read_uapi_version(self.checkout), expected)
                header.unlink()

    def test_missing_uapi_is_unknown(self):
        self.assertIsNone(sukisu.read_uapi_version(self.checkout))

    def test_fetch_success_cannot_hide_wrong_checkout(self):
        with patch("kernel_builder.run_git"), patch("kernel_builder.subprocess.run", return_value=
                   subprocess.CompletedProcess([], 0, stdout="a" * 40 + "\n")):
            with self.assertRaisesRegex(RuntimeError, "KernelSU checkout mismatch"):
                self.builder.add_kernelsu()

    def _driver_tree(self):
        (self.checkout / "kernel").mkdir(parents=True)
        (self.checkout / "kernel/Kbuild").touch()
        drivers_dir = self.builder.common / "drivers"
        drivers_dir.mkdir(parents=True)
        (drivers_dir / "Makefile").write_text("obj-y += base/\n", encoding="utf-8")
        (drivers_dir / "Kconfig").write_text('menu "Device Drivers"\nendmenu\n', encoding="utf-8")
        return drivers_dir

    def test_missing_driver_inputs_are_fatal_before_any_change(self):
        drivers_dir = self._driver_tree()
        (self.checkout / "kernel/Kbuild").unlink()
        before = (drivers_dir / "Makefile").read_bytes()
        with self.assertRaisesRegex(RuntimeError, "missing: .*Kbuild"):
            sukisu.wire_driver(self.builder.common, self.checkout)
        self.assertEqual((drivers_dir / "Makefile").read_bytes(), before)

    def test_wire_driver_links_makefile_and_kconfig(self):
        drivers_dir = self._driver_tree()
        with (patch("sukisu.os.symlink") if os.name == "nt" else contextlib.nullcontext()) as link:
            sukisu.wire_driver(self.builder.common, self.checkout)
        if link:
            link.assert_called_once_with("../../KernelSU/kernel", drivers_dir / "kernelsu", target_is_directory=True)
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

    def test_any_uapi_is_accepted_but_a_moved_version_base_is_not(self):
        self._driver_tree()
        header = self.checkout / "uapi/supercall.h"
        header.parent.mkdir()
        self._write_version_mk()
        with patch.object(self.builder, "_checkout") as checkout, patch("sukisu.wire_driver"), \
             patch("kernel_builder.logger"):
            for text in ("", *(f"#define KERNEL_SU_UAPI_VERSION {uapi}\n" for uapi in (1, 6, 7, 99))):
                with self.subTest(text=text):
                    header.write_text(text, encoding="utf-8")
                    self.builder.add_kernelsu()
            self._write_version_mk("VERSION_BASE = $(shell unknown)\n")
            with self.assertRaisesRegex(RuntimeError, "VERSION_BASE"):
                self.builder.add_kernelsu()
        self.assertEqual(checkout.call_args.args[2], "b" * 40)

    def test_exactly_the_reviewed_susfs_options_may_be_enabled(self):
        valid = {"CONFIG_KSU_SUSFS": "y", "CONFIG_KSU_SUSFS_INLINE_HOOK": "y",
                 "CONFIG_KSU_SUSFS_SUS_MOUNT": "y", "CONFIG_KSU_SUSFS_SUS_PATH": "n"}
        ConfigPolicy._verify_susfs_config(valid)
        for change in ({"CONFIG_KSU_SUSFS_SUS_PATH": "y"}, {"CONFIG_KSU_SUSFS_FUTURE": "m"},
                       {"CONFIG_KSU_SUSFS_SUS_MOUNT": "n"}, {"CONFIG_KSU_SUSFS_INLINE_HOOK": "n"}):
            with self.subTest(change=change), self.assertRaisesRegex(RuntimeError, "SUSFS profile mismatch"):
                ConfigPolicy._verify_susfs_config(valid | change)

    def _write_version_mk(self, text="VERSION_BASE   := 30000\nVERSION_OFFSET := 996\n"):
        path = self.checkout / "kernel/kbuild-config/version.mk"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def _write_build_log(self, *lines):
        self.builder.build_log.write_text("".join(line + "\n" for line in lines), encoding="utf-8")

    def test_version_base_drift_fails_before_compilation(self):
        with self.assertRaisesRegex(RuntimeError, "Cannot read SukiSU VERSION_BASE"):
            sukisu.read_version_base(self.checkout)
        self._write_version_mk("VERSION_OFFSET := 996\n")
        with self.assertRaisesRegex(RuntimeError, "Cannot read SukiSU VERSION_BASE"):
            sukisu.read_version_base(self.checkout)
        self._write_version_mk()
        self.assertEqual(sukisu.read_version_base(self.checkout), 30000)

    def test_compiled_ksu_version_is_recorded(self):
        self._write_build_log("  CC      drivers/kernelsu/core/init.o",
                              "-- SukiSU version: 35201 [v3.0.0-r1-c776d8ab@main]",
                              "-- KERNEL_VERSION: 5.15")
        self.assertEqual(sukisu.verify_build_version(self.builder.build_log, 30000), "35201 (v3.0.0-r1-c776d8ab@main)")

    def test_fallback_ksu_version_rejected_by_managers_is_fatal(self):
        # Upstream silently uses VERSION_BASE when its forge lookup fails.
        for version in ("30000", "29999"):
            with self.subTest(version=version):
                self._write_build_log("-- SukiSU version: 35201 [v3.0.0-r1-c776d8ab@main]",
                                      f"-- SukiSU version: {version} [v3.0.0-SukiSU-unknown@unknown]")
                with self.assertRaisesRegex(RuntimeError, "fallback KSU_VERSION"):
                    sukisu.verify_build_version(self.builder.build_log, 30000)

    def test_missing_ksu_version_line_cannot_pass_silently(self):
        self._write_build_log("[build.sh] -- SukiSU version: 35201 [prefixed, not a kbuild line]",
                              "-- SukiSU version: unknown [x]")
        with self.assertRaisesRegex(RuntimeError, "no SukiSU version line"):
            sukisu.verify_build_version(self.builder.build_log, 30000)


if __name__ == "__main__":
    unittest.main()
