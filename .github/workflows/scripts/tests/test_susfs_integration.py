"""The full upstream SUSFS filesystem patch plus mount-only glue applies atomically."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from config import BuildConfig
from kernel_builder import KernelBuilder
from patch_plan import integration_sequence


PATCH_NAME = "50_add_susfs_in_gki-android13-5.15.patch"
LOG_PATCH = "0002-susfs-ratelimit-log-fallback.patch"
FS_GUARD = "0003-susfs-no-priority-uid-filter.patch"

# Byte-identical excerpt of upstream susfs4ksu fs/susfs.c around log macros
# and helper definitions. Any upstream change here must fail the glue patches closed.
SUSFS_C_EXCERPT = (
    "#ifdef CONFIG_KSU_SUSFS_ENABLE_LOG\n"
    "DEFINE_STATIC_KEY_TRUE(susfs_is_log_enabled);\n"
    "#define SUSFS_LOGI(fmt, ...) if (static_branch_likely(&susfs_is_log_enabled)) pr_info(\"susfs:[%u][%d][%s] \" fmt, current_uid().val, current->pid, __func__, ##__VA_ARGS__)\n"
    "#define SUSFS_LOGE(fmt, ...) if (static_branch_likely(&susfs_is_log_enabled)) pr_err(\"susfs:[%u][%d][%s]\" fmt, current_uid().val, current->pid, __func__, ##__VA_ARGS__)\n"
    "#define SUSFS_LOGI_RL(fmt, ...) if (static_branch_likely(&susfs_is_log_enabled)) pr_info_ratelimited(\"susfs:[%u][%d][%s] \" fmt, current_uid().val, current->pid, __func__, ##__VA_ARGS__)\n"
    "#define SUSFS_LOGE_RL(fmt, ...) if (static_branch_likely(&susfs_is_log_enabled)) pr_err_ratelimited(\"susfs:[%u][%d][%s]\" fmt, current_uid().val, current->pid, __func__, ##__VA_ARGS__)\n"
    "#else\n"
    "#define SUSFS_LOGI(fmt, ...) \n"
    "#define SUSFS_LOGE(fmt, ...) \n"
    "#endif\n"
    "\n"
    "/*\n"
    " * Switches the selinux domain of the current process to the KernelSU one, so\n"
    " * that the data paths of the apps can be accessed despite of the selinux\n"
    " * restrictions.\n"
    " * The original credentials are returned, they have to be restored with\n"
    " * susfs_restore_creds() afterwards.\n"
    " * Returns the original credentials on success, NULL on failure.\n"
    " */\n"
    "static struct cred *susfs_switch_to_ksu_domain(void) {\n"
    "\tstruct cred *orig_cred = NULL;\n"
    "\tstruct cred *cred = NULL;\n"
    "\n"
    "\t/* a copy of the current credentials, which is restored later on */\n"
    "\torig_cred = prepare_creds();\n"
    "\tif (!orig_cred) {\n"
    "\t\tSUSFS_LOGE(\"failed to prepare creds!\\n\");\n"
    "\t\treturn NULL;\n"
    "\t}\n"
    "\n"
    "\tcred = prepare_creds();\n"
    "\tif (!cred) {\n"
    "\t\tSUSFS_LOGE(\"failed to prepare creds!\\n\");\n"
    "\t\tabort_creds(orig_cred);\n"
    "\t\treturn NULL;\n"
    "\t}\n"
    "\n"
    "\tsetup_selinux(\"u:r:ksu:s0\", cred);\n"
    "\tcommit_creds(cred);\n"
    "\n"
    "\tif (!susfs_is_current_ksu_domain()) {\n"
    "\t\tSUSFS_LOGE(\"domain is not ksu, restoring the original creds\\n\");\n"
    "\t\tcommit_creds(orig_cred);\n"
    "\t\treturn NULL;\n"
    "\t}\n"
    "\n"
    "\treturn orig_cred;\n"
    "}\n"
    "\n"
    "/*\n"
    " * Restores the original credentials that were saved by\n"
    " * susfs_switch_to_ksu_domain().\n"
    " */\n"
    "static void susfs_restore_creds(struct cred *orig_cred) {\n"
    "\tif (!orig_cred)\n"
    "\t\treturn;\n"
    "\n"
    "\tcommit_creds(orig_cred);\n"
)


def make_susfs_source(root: Path) -> None:
    fs = root / "susfs4ksu/kernel_patches/fs"
    include = root / "susfs4ksu/kernel_patches/include/linux"
    fs.mkdir(parents=True)
    include.mkdir(parents=True)
    (fs / "susfs.c").write_text(SUSFS_C_EXCERPT, encoding="utf-8", newline="\n")
    (include / "susfs.h").write_text("/* susfs.h */\n", encoding="utf-8",
                                     newline="\n")
    (root / "susfs4ksu/kernel_patches" / PATCH_NAME).write_text(
        "diff --git a/fs/Makefile b/fs/Makefile\n"
        "--- a/fs/Makefile\n"
        "+++ b/fs/Makefile\n"
        "@@ -1 +1,2 @@\n"
        " obj-y += main.o\n"
        "+obj-y += susfs.o\n",
        encoding="utf-8", newline="\n")
    for name in ("include/linux/lz4kd.h", "lib/lz4kd/lz4kd.c", "crypto/lz4kd.c"):
        path = root / "SukiSU_patch/other/zram/lz4k" / name
        path.parent.mkdir(parents=True)
        path.write_text("/* fixture */\n", encoding="utf-8")


def apply_susfs(builder) -> None:
    """The SUSFS part of the production sequence, in production order."""
    for path, target in integration_sequence(builder.workspace)[1:4]:
        builder._apply_patch(path, target)


def make_common(root: Path) -> Path:
    common = root / "android13-5.15/common"
    (common / "fs").mkdir(parents=True)
    (common / "include/linux").mkdir(parents=True)
    (common / "fs/Makefile").write_text("obj-y += main.o\n", encoding="utf-8",
                                        newline="\n")
    subprocess.run(["git", "init", "-q", str(common)], check=True)
    return common


class SusfsPatchTests(unittest.TestCase):
    def test_full_patch_applies_and_sources_are_copied(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_susfs_source(root)
            common = make_common(root)
            builder = KernelBuilder(BuildConfig(), str(root))
            builder.copy_sources()
            apply_susfs(builder)
            self.assertEqual([Path(record["path"]).name for record in builder.patch_records],
                             [PATCH_NAME, LOG_PATCH, FS_GUARD])
            self.assertTrue((common / "fs/susfs.c").is_file())
            self.assertTrue((common / "include/linux/susfs.h").is_file())
            self.assertIn("obj-y += susfs.o",
                          (common / "fs/Makefile").read_text(encoding="utf-8"))
            susfs_c = (common / "fs/susfs.c").read_text(encoding="utf-8")
            self.assertIn("#define SUSFS_LOGI_RL(fmt, ...)", susfs_c)
            self.assertIn("#define SUSFS_LOGE_RL(fmt, ...)", susfs_c)
            self.assertEqual(susfs_c.count("__maybe_unused susfs_"), 2)

    def test_missing_patch_or_source_is_fatal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            builder = KernelBuilder(BuildConfig(), str(root))
            make_common(root)
            with self.assertRaisesRegex(RuntimeError, "Required source not found"):
                builder.copy_sources()
            with self.assertRaisesRegex(RuntimeError, "Selected patch missing"):
                apply_susfs(builder)
            self.assertEqual(builder.patch_records, [])

    def test_copied_sources_never_replace_a_file_gki_already_has(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_susfs_source(root)
            existing = make_common(root) / "include/linux/lz4kd.h"
            existing.write_text("/* now in GKI */\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "GKI now provides"):
                KernelBuilder(BuildConfig(), str(root)).copy_sources()
            self.assertEqual(existing.read_text(encoding="utf-8"), "/* now in GKI */\n")

    def test_changed_helper_signature_fails_the_glue_patch_closed(self):
        # Upstream renames a helper: the glue context no longer matches, so
        # the run stops here instead of compiling with a hidden mismatch.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_susfs_source(root)
            renamed = ((root / "susfs4ksu/kernel_patches/fs/susfs.c")
                       .read_text(encoding="utf-8")
                       .replace("susfs_switch_to_ksu_domain",
                                "susfs_switch_to_ksu_domain_v2"))
            (root / "susfs4ksu/kernel_patches/fs/susfs.c").write_text(
                renamed, encoding="utf-8", newline="\n")
            common = make_common(root)
            builder = KernelBuilder(BuildConfig(), str(root))
            builder.copy_sources()
            with self.assertRaisesRegex(RuntimeError, "Selected patch failed"):
                apply_susfs(builder)
            # The glue file itself is untouched; the failed hunk changed nothing.
            copied = (common / "fs/susfs.c").read_text(encoding="utf-8")
            self.assertNotIn("__maybe_unused", copied)
            self.assertIn("susfs_switch_to_ksu_domain_v2", copied)

    def test_conflicting_patch_fails_closed_without_partial_state(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_susfs_source(root)
            common = make_common(root)
            builder = KernelBuilder(BuildConfig(), str(root))
            builder.copy_sources()
            apply_susfs(builder)
            before = (common / "fs/Makefile").read_text(encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "Selected patch failed"):
                apply_susfs(builder)
            self.assertEqual((common / "fs/Makefile").read_text(encoding="utf-8"), before)
            self.assertEqual(len(builder.patch_records), 3)


if __name__ == "__main__":
    unittest.main()
