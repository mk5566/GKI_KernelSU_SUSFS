"""Wire the SukiSU checkout into the kernel tree and read its identity."""
import os
import re
from pathlib import Path


def wire_driver(common: Path, checkout: Path) -> None:
    """Link KernelSU/kernel into common/drivers and register it with kbuild.

    Done here rather than by upstream's setup.sh, which pulls a mutable branch.
    """
    drivers = common / "drivers"
    makefile, kconfig = drivers / "Makefile", drivers / "Kconfig"
    for path in (checkout / "kernel/Kbuild", makefile, kconfig):
        if not path.is_file():
            raise RuntimeError(f"Cannot integrate SukiSU, missing: {path}")
    target = os.path.relpath(checkout / "kernel", drivers).replace("\\", "/")
    os.symlink(target, drivers / "kernelsu", target_is_directory=True)
    with makefile.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write("\nobj-$(CONFIG_KSU) += kernelsu/\n")
    head, end, tail = kconfig.read_text(encoding="utf-8").rpartition("endmenu")
    if not end:
        raise RuntimeError(f"Cannot register SukiSU, no endmenu in {kconfig}")
    kconfig.write_text(f'{head}source "drivers/kernelsu/Kconfig"\n{end}{tail}',
                       encoding="utf-8", newline="\n")


def read_uapi_version(checkout: Path) -> int | None:
    """The kernel UAPI a manager must match; None if undeclared, never assumed."""
    # Current builtin uses a define in uapi/; older layouts used DECLARE() in
    # kernel/include or a C constant.
    for relative in ("kernel/include/uapi/supercall.h", "uapi/supercall.h"):
        header = checkout / relative
        match = header.is_file() and re.search(
            r"^\s*#\s*define\s+KERNEL_SU_UAPI_VERSION\s+(\d+)\b"
            r"|\bKERNEL_SU_UAPI_VERSION\s*(?:,|=)\s*(\d+)\b",
            header.read_text(encoding="utf-8"), re.M)
        if match:
            return int(match[1] or match[2])
    return None


def read_version_base(checkout: Path) -> int:
    """Upstream's fallback KSU_VERSION when its build-time lookup fails."""
    path = checkout / "kernel/kbuild-config/version.mk"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    match = re.search(r"^VERSION_BASE\s*:=\s*(\d+)\s*$", text, re.M)
    if not match:
        raise RuntimeError(f"Cannot read SukiSU VERSION_BASE from {path}; "
                           "review upstream version stamping before building")
    return int(match[1])


# version.mk prints this while kbuild reads the KernelSU Kbuild.
_VERSION_LINE = re.compile(r"-- SukiSU version: (\d+) \[(.+)\]")


def verify_build_version(build_log: Path, base: int) -> str:
    """Reject a kernel whose KernelSU version fell back to VERSION_BASE.

    Upstream computes KSU_VERSION during compilation from a live forge commit
    count, and silently uses VERSION_BASE when that and its local fallback both
    fail. Managers refuse such a kernel as too old.
    """
    observed = set()
    with build_log.open(encoding="utf-8", errors="replace") as stream:
        # Bounded reads: one corrupt diagnostic line must not exhaust RAM.
        while line := stream.readline(8192):
            if match := _VERSION_LINE.fullmatch(line.rstrip("\r\n")):
                observed.add((int(match[1]), match[2]))
    if not observed:
        raise RuntimeError("Compile log has no SukiSU version line; cannot verify KSU_VERSION")
    lowest = min(observed)[0]
    if lowest <= base:
        raise RuntimeError(
            f"SukiSU compiled with fallback KSU_VERSION {lowest} (VERSION_BASE {base}); "
            "its build-time version lookup failed, so managers would reject this kernel")
    return "; ".join(f"{version} ({full})" for version, full in sorted(observed))
