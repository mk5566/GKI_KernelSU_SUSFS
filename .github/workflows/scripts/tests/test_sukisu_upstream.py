"""Upstream glue patches stay consistent and fail closed on drift."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sukisu
from config import CHECKOUT_DIRS, REPO_ROOT, BuildConfig
from defconfig import requested_settings
from kernel_builder import KernelBuilder


QUIET_PATCH = REPO_ROOT / "patches/susfs/0001-sukisu-quiet-production.patch"
QUIET_FLAG = ("ccflags-y += -include "
              "$(srctree)/drivers/kernelsu/include/quiet.h\n")
PRIORITY_UID_GUARD = "#ifdef CONFIG_KSU_SUSFS_PRIORITY_UID_FILTER"

# Byte-identical to the upstream `builtin` Kbuild around the quiet-patch
# anchor. kbuild reads Kbuild and ignores kernel/Makefile when both exist.
# Any edit to these lines must fail the patch closed.
BUILTIN_KBUILD = """\
kernelsu-y := core/init.o

CFLAGS_core/init.o += -I$(srctree)/security/selinux -I$(srctree)/security/selinux/include
CFLAGS_core/init.o += -I$(objtree)/security/selinux

MDIR := $(realpath $(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
KSU_KBUILD_DIR := $(MDIR)/kbuild-config
"""

# Call sites from builtin supercall.c and pkg_observer.c. The live checkout
# test reads those files; these excerpts keep the guard check honest offline.
BUILTIN_REBOOT_GUARD = (
    "#ifdef CONFIG_KSU_SUSFS_PRIORITY_UID_FILTER\n"
    "\t\tcase CMD_SUSFS_SET_PRIORITY_UID_FILTER:\n"
    "\t\t\tsusfs_set_priority_uid_filter(arg);\n"
    "\t\t\treturn 0;\n"
    "#endif // CONFIG_KSU_SUSFS_PRIORITY_UID_FILTER\n"
)
BUILTIN_OBSERVER_GUARD = (
    "#ifdef CONFIG_KSU_SUSFS_PRIORITY_UID_FILTER\n"
    "\t// Renew the priority uid bitmap filter after packages.list changed\n"
    "\tsusfs_parse_priority_app_strings();\n"
    "#endif\n"
)


class BuiltinIntegrationTests(unittest.TestCase):
    def test_no_custom_kernelsu_shim_may_reappear(self):
        # The hand-rolled KernelSU-side SUSFS shim rotted on every upstream
        # move. The `builtin` branch owns that integration now; only small
        # fail-closed glue patches remain.
        for missing in ("0001-sukisu-main-mount-support.patch",
                        "0002-common-susfs-reboot-dispatch.patch",
                        "0003-sukisu-quiet-production.patch",
                        "0002-sukisu-no-priority-uid-filter.patch"):
            self.assertFalse(
                (REPO_ROOT / "patches/susfs" / missing).exists(), missing)
        for present in ("0001-sukisu-quiet-production.patch",
                        "0002-susfs-ratelimit-log-fallback.patch",
                        "0003-susfs-no-priority-uid-filter.patch"):
            self.assertTrue(
                (REPO_ROOT / "patches/susfs" / present).is_file(), present)
        self.assertFalse(
            (REPO_ROOT / ".github/workflows/scripts/susfs_integration.py").exists())

    def _apply_to_tree(self, root: Path, files: dict, patch: Path) -> None:
        for relative, text in files.items():
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        KernelBuilder(BuildConfig(), str(root))._apply_patch(patch, ".")

    def _assert_priority_uid_call_guarded(self, text, call):
        # Mount-only leaves the option unset. Every call must sit inside the
        # guard, or the builtin compile emits an implicit declaration.
        self.assertIn(call, text)
        for part in text.split(call)[:-1]:
            window = part[-500:]
            self.assertGreater(
                window.rfind(PRIORITY_UID_GUARD), window.rfind("#endif"), call)

    def test_quiet_patch_includes_srctree_quiet_header_once(self):
        # $(KSU_KERNEL_DIR) expanded empty in these flag evaluations and broke
        # every KernelSU object. The include must use the always-defined
        # $(srctree) path through the drivers/kernelsu symlink, and it must
        # land in Kbuild: that is the file kbuild compiles.
        for extra in ("", "\nkernelsu-y += future.o\n"):
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                self._apply_to_tree(
                    root, {"kernel/Kbuild": BUILTIN_KBUILD + extra},
                    QUIET_PATCH)
                text = (root / "kernel/Kbuild").read_text(encoding="utf-8")
                self.assertEqual(text.count(QUIET_FLAG), 1)
                self.assertNotIn("KSU_KERNEL_DIR)/include/quiet.h", text)
                self.assertEqual(text.replace(QUIET_FLAG, ""), BUILTIN_KBUILD + extra)
                self.assertTrue((root / "kernel/include/quiet.h").is_file())

    def test_upstream_builtin_natively_guards_priority_uid_filter(self):
        # builtin issue #1045 adds CONFIG_KSU_SUSFS_PRIORITY_UID_FILTER and
        # guards both call sites, so mount-only compiles without a KernelSU
        # glue patch. An unguarded call must fail this check.
        self._assert_priority_uid_call_guarded(
            BUILTIN_REBOOT_GUARD, "susfs_set_priority_uid_filter")
        self._assert_priority_uid_call_guarded(
            BUILTIN_OBSERVER_GUARD, "susfs_parse_priority_app_strings")
        with self.assertRaises(AssertionError):
            self._assert_priority_uid_call_guarded(
                "susfs_set_priority_uid_filter(arg);\n",
                "susfs_set_priority_uid_filter")

    def test_reapplying_glue_patches_is_fatal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self._apply_to_tree(root, {"kernel/Kbuild": BUILTIN_KBUILD}, QUIET_PATCH)
            with self.assertRaisesRegex(RuntimeError, "Selected patch failed"):
                KernelBuilder(BuildConfig(), temp)._apply_patch(QUIET_PATCH, ".")

    @unittest.skipUnless(os.environ.get("SUKISU_TEST_SOURCE"),
                         "set SUKISU_TEST_SOURCE to check the complete upstream source")
    def test_glue_patches_apply_to_upstream_builtin_checkout(self):
        with tempfile.TemporaryDirectory() as temp:
            builder = KernelBuilder(BuildConfig(), temp)
            checkout = builder.checkout_dir("sukisu")
            # Clone HEAD so an existing source's working changes cannot mask
            # incompatibilities. No network access to mutate that source.
            subprocess.run(["git", "clone", "--shared", "--quiet",
                            os.environ["SUKISU_TEST_SOURCE"], str(checkout)], check=True)
            self.assertTrue((checkout / "kernel/Kbuild").is_file())
            self.assertTrue((checkout / "kernel/supercall/supercall.c").is_file())
            reboot = (checkout / "kernel/supercall/supercall.c").read_text(encoding="utf-8")
            observer = (checkout / "kernel/manager/pkg_observer.c").read_text(encoding="utf-8")
            self._assert_priority_uid_call_guarded(reboot, "susfs_set_priority_uid_filter")
            self._assert_priority_uid_call_guarded(
                observer, "susfs_parse_priority_app_strings")
            kconfig = (checkout / "kernel/Kconfig").read_text(encoding="utf-8")
            self.assertIn("config KSU_SUSFS_PRIORITY_UID_FILTER", kconfig)
            requested_settings("", kconfig)
            # Identity inputs the builder records and verifies must still be
            # readable; fail here rather than after a full-LTO compile.
            self.assertIsNotNone(sukisu.read_uapi_version(checkout))
            self.assertGreater(sukisu.read_version_base(checkout), 0)

            builder._apply_patch(QUIET_PATCH, CHECKOUT_DIRS["sukisu"])
            kbuild = (checkout / "kernel/Kbuild").read_text(encoding="utf-8")
            self.assertEqual(kbuild.count(QUIET_FLAG), 1)
            self.assertNotIn("quiet.h", (checkout / "kernel/Makefile").read_text(encoding="utf-8"))
            with self.assertRaisesRegex(RuntimeError, "Selected patch failed"):
                builder._apply_patch(QUIET_PATCH, CHECKOUT_DIRS["sukisu"])


if __name__ == "__main__":
    unittest.main()
