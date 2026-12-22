"""The one patch set this kernel always builds."""
from dataclasses import dataclass
from pathlib import Path
from config import ANDROID_FAMILY, CHECKOUT_DIRS, REPO_ROOT, SUSFS_PATCH
from integrity import sha256


GROUPS = ("lz4", "zram", "bbr", "tweaks")


@dataclass(frozen=True)
class PatchPlan:
    lz4: tuple
    zram: tuple
    bbr: tuple
    tweaks: tuple

    @property
    def all(self):
        return self.lz4 + self.bbr + self.tweaks + self.zram


def _read_group(group):
    directory = REPO_ROOT / "patches" / group
    order = directory / "APPLY_ORDER.txt"
    names = [line.strip() for line in order.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.lstrip().startswith("#")]
    if not names or len(set(names)) != len(names):
        raise RuntimeError(f"Empty or duplicate selected patch list: {order}")
    if any("/" in name or "\\" in name or not name.endswith(".patch") for name in names):
        raise RuntimeError(f"Invalid patch name in {order}")
    missing = [name for name in names if not (directory / name).is_file()]
    if missing:
        raise RuntimeError(f"Patch list names missing files: {missing}")
    selected = tuple(directory / name for name in names)
    if any(path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()) for path in selected):
        raise RuntimeError(f"Selected patches must be regular files inside {directory}")
    return selected


def make_patch_plan():
    groups = {name: _read_group(name) for name in GROUPS}
    return PatchPlan(**groups)


def integration_sequence(workspace):
    """Every patch and its target tree, in order. The builder applies exactly this."""
    workspace = Path(workspace)
    common = f"{ANDROID_FAMILY}/common"
    susfs = REPO_ROOT / "patches/susfs"
    return (
        (susfs / "0001-sukisu-quiet-production.patch", CHECKOUT_DIRS["sukisu"]),
        # The complete upstream filesystem patch. Slicing it breaks consistency
        # with the KernelSU side; mount-only is a Kconfig selection instead.
        (workspace / CHECKOUT_DIRS["susfs"] / "kernel_patches" / SUSFS_PATCH, common),
        (susfs / "0002-susfs-ratelimit-log-fallback.patch", common),
        (susfs / "0003-susfs-no-priority-uid-filter.patch", common),
        *((path, common) for path in make_patch_plan().all),
    )


def patch_record(sequence, path, target, workspace):
    anchor = REPO_ROOT if path.is_relative_to(REPO_ROOT) else Path(workspace)
    return {"sequence": sequence, "path": path.relative_to(anchor).as_posix(),
            "origin": "builder" if anchor == REPO_ROOT else "workspace",
            "sha256": sha256(path), "target": target}


def expected_patch_records(workspace):
    return [patch_record(number, path, target, workspace)
            for number, (path, target) in enumerate(integration_sequence(workspace), 1)]
