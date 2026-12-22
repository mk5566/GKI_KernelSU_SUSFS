"""Turn the reviewed profile into gki_defconfig text. Pure functions, no I/O.

config_checks.py independently verifies what Kconfig made of these requests.
"""
import re

from config_checks import unquote_kconfig_string
from kernel_profile import KernelProfile

_ASSIGNMENT = re.compile(r"\s*(?:(CONFIG_\w+)=(.*)|# (CONFIG_\w+) is not set\s*)$")


def upsert(text: str, updates: dict[str, str]) -> str:
    """Set each key exactly once: in place if present, otherwise at the end."""
    pending = dict(updates)
    lines = []
    for line in text.splitlines():
        match = _ASSIGNMENT.match(line)
        key = match and (match[1] or match[3])
        if key not in updates:
            lines.append(line)
        elif key in pending:
            lines.append(f"{key}={pending.pop(key)}")
    lines += [f"{key}={value}" for key, value in pending.items()]
    return "\n".join(lines) + "\n"


def merge_cmdline(current: str, tokens: tuple[str, ...]) -> str:
    """Keep existing parameters, but let each token own its parameter."""
    owned = {token.split("=", 1)[0] for token in tokens}
    kept = dict.fromkeys(part for part in current.split() if part.split("=", 1)[0] not in owned)
    return " ".join([*kept, *tokens])


def requested_settings(defconfig: str, ksu_kconfig: str) -> dict[str, str]:
    profile = KernelProfile
    declared = set(re.findall(r"^config\s+(\w+)", ksu_kconfig, re.M))
    for key, value in profile.KERNEL_CONFIG_UPDATES.items():
        if key.startswith("CONFIG_KSU_SUSFS") and value == "y" and key.removeprefix("CONFIG_") not in declared:
            raise RuntimeError(f"Selected SukiSU source does not support {key}")
    # Options upstream adds later default to y there; keep them off until reviewed.
    susfs = {f"CONFIG_{name}": "n" for name in sorted(declared) if name.startswith("KSU_SUSFS_")}
    cmdline = re.search(r"^CONFIG_CMDLINE=(.*)$", defconfig, re.M)
    cmdline = merge_cmdline(unquote_kconfig_string(cmdline[1]) if cmdline else "", profile.CMDLINE_TOKENS)
    # Certified cpufreq governors and I/O schedulers are deliberately absent:
    # the conservative governor selects code with frozen cpufreq_dbs_* exports.
    return (susfs | profile.KERNEL_CONFIG_UPDATES | profile.NETWORK_CONFIG
            | {f"CONFIG_TCP_CONG_{name}": "n" for name in profile.DISABLED_TCP_CONG}
            | profile.RUNTIME_CONFIG | {"CONFIG_CMDLINE": f'"{cmdline}"'}
            | profile.ZRAM_CONFIG
            | {f"CONFIG_CRYPTO_{name}": "n" for name in profile.UNUSED_COMPRESSORS})


def drop_builtin_modules(module_list: str) -> str:
    """zram and zsmalloc are built in, so no module list may expect them."""
    return "".join(line for line in module_list.splitlines(keepends=True)
                   if line.lstrip().startswith("#")
                   or line.strip().rsplit("/", 1)[-1] not in ("zram.ko", "zsmalloc.ko"))
