"""Build one kernel from one exact source set, in a fresh external workspace."""
import base64
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import sukisu
from abi import download_gki_reference, verify_gki_abi
from build_runtime import GitCommandError, log_excerpt, run_git, validate_build_environment
from config import (ANDROID_FAMILY, BRANCH_SOURCES, CHECKOUT_DIRS, GKI_URL, MANIFEST_URL, REPO_ROOT,
                    REPO_SYNC_PROJECTS, REPO_TOOL_CONFIG, BuildConfig)
from config_checks import ConfigPolicy, config_delta
from defconfig import drop_builtin_modules, requested_settings, upsert
from evidence import collect_evidence
from integrity import atomic_json, sha256
from kernel_profile import KernelProfile
from patch_plan import integration_sequence, patch_record
from repack_boot import repack_boot
from source_lock import expected_checkouts, write_sources
from upstream_policy import fetch_bytes, validate_upstream_status

logger = logging.getLogger(__name__)

# curl and git are also used by SukiSU's own version stamping.
REQUIRED_TOOLS = ("git", "curl", "python3", "make", "bash", "zip")
BUILD_CONFIG = "common/build.config.gki.aarch64"
_DIRTY_RELEASE = "printf '%s' -dirty"


def release_date_suffix(moment):
    """UTC month and day with no leading zero, as in oct6."""
    if moment.tzinfo is None:
        raise ValueError("release date requires a timezone")
    moment = moment.astimezone(timezone.utc)
    months = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
    return f"{months[moment.month - 1]}{moment.day}"


def apply_release_date_suffix(script, suffix):
    """Make setlocalversion print the build date where it would print -dirty."""
    if script.count(_DIRTY_RELEASE) != 1:
        raise RuntimeError("setlocalversion must have exactly one -dirty release suffix to replace")
    return script.replace(_DIRTY_RELEASE, f"printf '%s' -{suffix}")


@dataclass
class BuildResult:
    success: bool
    config: BuildConfig
    message: str = ""
    artifacts: list[str] = field(default_factory=list)
    build_time: float | None = None


class KernelBuilder:
    def __init__(self, config: BuildConfig, workspace: str):
        self.config = config
        self.workspace = Path(workspace).resolve()
        self.work_dir = self.workspace / ANDROID_FAMILY
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.common = self.work_dir / "common"
        self.out = self.work_dir / "out" / ANDROID_FAMILY
        self.image = self.out / "dist/Image"
        self.build_log = self.workspace / "build.log"
        self.abi_reference = self.workspace / "GKI-reference.symvers"
        self.fragment = self.work_dir / "build.config.custom"
        self.env = {"GIT_TERMINAL_PROMPT": "0", **os.environ}
        # Facts established along the way, reported by BUILD_INFO.md.
        self.patch_records = []
        self.phase_timings = {}
        self.config_checks = {}
        self.release_suffix = ""
        self.compiler_version = ""
        self.ksu_build_version = ""
        self.abi_symbol_count = 0

    def checkout_dir(self, name: str) -> Path:
        return self.workspace / CHECKOUT_DIRS[name]

    # --- admission ---------------------------------------------------------

    def _preflight(self):
        self.config.validate()
        validate_upstream_status(self.config)
        validate_build_environment(self.env)
        if self.workspace.is_relative_to(REPO_ROOT):
            raise RuntimeError("Build workspace must be outside the source checkout")
        # Anything else is a previous build's source, output or evidence.
        allowed = {"sources.json", ".build.lock", self.work_dir.name}
        stale = sorted({path.name for path in self.workspace.iterdir()} - allowed
                       | {f"{self.work_dir.name}/{path.name}" for path in self.work_dir.iterdir()})
        if stale:
            raise RuntimeError("Use a fresh workspace; preserving existing files: " + ", ".join(stale))
        missing = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
        if missing:
            raise RuntimeError(f"Missing required tools: {', '.join(missing)}")

    # --- acquisition -------------------------------------------------------

    def _head(self, repo: Path) -> str:
        return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True, env=self.env).stdout.strip()

    def _checkout(self, dest: Path, url: str, commit: str):
        """Shallow checkout of exactly one commit into a new directory."""
        if dest.exists():
            raise RuntimeError(f"Use a fresh workspace; preserving existing {dest}")
        subprocess.run(["git", "init", "-q", str(dest)], check=True, env=self.env)
        subprocess.run(["git", "-C", str(dest), "remote", "add", "origin", url], check=True, env=self.env)
        try:
            run_git(["fetch", "--depth", "1", "origin", commit], cwd=dest, env=self.env, timeout=900)
        except GitCommandError as exc:
            raise RuntimeError(f"Failed to fetch {dest.name} ref {commit}: {exc}") from exc
        subprocess.run(["git", "-C", str(dest), "checkout", "-q", "FETCH_HEAD"], check=True, env=self.env)
        actual = self._head(dest)
        if actual != commit:
            raise RuntimeError(f"{dest.name} checkout mismatch: {actual} != {commit}")
        logger.info("%s checked out %s", dest.name, actual)

    def _checkout_source(self, name: str):
        self._checkout(self.checkout_dir(name), BRANCH_SOURCES[name]["repo_url"],
                       getattr(self.config, f"{name}_commit"))

    def download_abi_reference(self):
        """Fetch the certified CRC table before the long build, not after it."""
        count = download_gki_reference(self.config.official_build_id, self.abi_reference)
        logger.info("Certified GKI reference ready: %d frozen exports", count)

    def clone_helpers(self):
        for name in ("susfs", "sukisu_patch", "anykernel"):
            self._checkout_source(name)

    def clone_kernel(self):
        """Kernel source alone, for checking the patch stack without a toolchain."""
        self._checkout(self.common, GKI_URL, self.config.gki_commit)

    def sync_kernel(self):
        """Sync the kernel and its toolchain, all pinned by the certified manifest."""
        # The launcher comes from the same revision that repo init will use.
        launcher = self.workspace / "git-repo/repo"
        launcher.parent.mkdir()
        encoded = fetch_bytes(f"{REPO_TOOL_CONFIG['repo_url']}/+/{self.config.repo_commit}/repo?format=TEXT")
        launcher.write_bytes(base64.b64decode(encoded))
        launcher.chmod(0o755)
        # repo init needs an identity, not a permanent change to the user's
        # Git configuration. These entries exist only in this environment.
        count = int(self.env.get("GIT_CONFIG_COUNT", "0"))
        for key, value in (("user.name", "GKI Builder"), ("user.email", "gki-builder@localhost")):
            self.env |= {f"GIT_CONFIG_KEY_{count}": key, f"GIT_CONFIG_VALUE_{count}": value}
            count += 1
        self.env["GIT_CONFIG_COUNT"] = str(count)

        def repo(*args):
            subprocess.run([str(launcher), *args], cwd=self.work_dir, env=self.env, check=True)

        repo("init", "--depth=1", "-u", MANIFEST_URL, "-b", self.config.manifest_commit,
             f"--repo-rev={self.config.repo_commit}", "--no-clone-bundle")
        projects = {path: (name, revision) for name, path, revision in self.config.source_projects}
        manifest = ET.Element("manifest")
        for path in REPO_SYNC_PROJECTS:
            name, revision = projects[path]
            ET.SubElement(manifest, "extend-project", name=name, path=path, revision=revision)
        pins = self.work_dir / ".repo/local_manifests/kernel-revision.xml"
        pins.parent.mkdir(parents=True, exist_ok=True)
        pins.write_text(ET.tostring(manifest, encoding="unicode") + "\n", encoding="utf-8")
        # repo retries only transient fetch errors; revisions stay pinned above.
        repo("sync", "-c", "-j4", "--no-tags", "--fail-fast", "--retry-fetches=2",
             "--no-clone-bundle", *REPO_SYNC_PROJECTS)

    def check_toolchain(self):
        """Find the certified tools now, not after a long compile."""
        constants = (self.common / "build.config.constants").read_text(encoding="utf-8")
        match = re.search(r"^CLANG_VERSION=(r[0-9a-z]+)$", constants, re.M)
        if not match:
            raise RuntimeError("Cannot determine AOSP CLANG_VERSION")
        binaries = self.work_dir / f"prebuilts/clang/host/linux-x86/clang-{match[1]}/bin"
        tools = self.work_dir / "tools/mkbootimg"
        for path in (binaries / "clang", binaries / "ld.lld", self.work_dir / "build/kernel/build-tools/sysroot",
                     tools / "mkbootimg.py", tools / "unpack_bootimg.py"):
            if not path.exists():
                raise RuntimeError(f"Certified toolchain is incomplete, missing: {path}")
        self.env["PATH"] = str(binaries) + os.pathsep + self.env.get("PATH", "")
        output = subprocess.run([str(binaries / "clang"), "--version"], capture_output=True,
                                text=True, check=True, env=self.env).stdout
        self.compiler_version = output.splitlines()[0]
        logger.info("Compiler: %s", self.compiler_version)

    # --- integration -------------------------------------------------------

    def add_kernelsu(self):
        self._checkout_source("sukisu")
        checkout = self.checkout_dir("sukisu")
        sukisu.wire_driver(self.common, checkout)
        logger.info("SukiSU kernel UAPI: %s; the manager must use the same UAPI",
                    sukisu.read_uapi_version(checkout))
        # The post-compile check needs this value; fail now if it has moved.
        logger.info("SukiSU fallback VERSION_BASE: %d", sukisu.read_version_base(checkout))

    def copy_sources(self):
        """New files the patches build on. Nothing in the GKI tree is replaced."""
        susfs = self.checkout_dir("susfs") / "kernel_patches"
        # Only the LZ4KD slice: no LZ4K and no module version-check bypass.
        lz4kd = self.checkout_dir("sukisu_patch") / "other/zram/lz4k"
        for source, target in (
            (susfs / "fs", "fs"),
            (susfs / "include/linux", "include/linux"),
            (REPO_ROOT / "patches/lz4/source", "crypto/lz4_111"),
            (lz4kd / "include/linux/lz4kd.h", "include/linux/lz4kd.h"),
            (lz4kd / "lib/lz4kd", "lib/lz4kd"),
            (lz4kd / "crypto/lz4kd.c", "crypto/lz4kd.c"),
        ):
            if not source.exists():
                raise RuntimeError(f"Required source not found: {source}")
            files = [path for path in source.rglob("*") if path.is_file()] if source.is_dir() else [source]
            for path in files:
                dest = self.common / target / path.relative_to(source)
                if dest.exists():
                    raise RuntimeError(f"GKI now provides {dest.relative_to(self.common)}; review the integration")
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)

    def apply_patches(self):
        for path, target in integration_sequence(self.workspace):
            self._apply_patch(path, target)

    def _apply_patch(self, path: Path, target: str):
        """git apply checks every hunk before it writes, so failure changes nothing."""
        if not path.is_file():
            raise RuntimeError(f"Selected patch missing: {path}")
        result = subprocess.run(["git", "apply", "--whitespace=nowarn", str(path)],
                                cwd=self.workspace / target, env=self.env, capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(f"Selected patch failed: {path.name}\n{(result.stderr or result.stdout).strip()}")
        self.patch_records.append(patch_record(len(self.patch_records) + 1, path, target, self.workspace))
        atomic_json(self.workspace / "PATCH_REPORT.json", {"applied": self.patch_records})
        logger.info("Applied %s", path.name)

    def verify_sources(self):
        """Properties that a cleanly applied patch does not guarantee by itself."""
        zcomp = (self.common / "drivers/block/zram/zcomp.c").read_text(encoding="utf-8")
        backends = re.findall(r'^\t"([a-z0-9-]+)",$', zcomp, re.M)
        if backends != ["lz4", "lz4kd"]:
            raise RuntimeError(f"ZRAM backends must be lz4 then lz4kd, got {backends}")
        for source, name in (("tcp_bbr3.c", "bbr3"), ("tcp_bbr.c", "bbr")):
            text = (self.common / "net/ipv4" / source).read_text(encoding="utf-8")
            if not re.search(rf'^\s*\.name\s*=\s*"{name}"\s*,', text, re.M):
                raise RuntimeError("BBRv3 must be added beside stock BBRv1")
        header = (self.common / "include/net/inet_connection_sock.h").read_text(encoding="utf-8")
        if "icsk_ca_priv[160" in header or "icsk_ca_priv[104" not in header:
            raise RuntimeError("BBRv3 changed the frozen 104-byte icsk_ca_priv layout")

    # --- configuration -----------------------------------------------------

    def configure_kernel(self):
        defconfig = self.common / "arch/arm64/configs/gki_defconfig"
        text = defconfig.read_text(encoding="utf-8")
        kconfig = (self.checkout_dir("sukisu") / "kernel/Kconfig").read_text(encoding="utf-8")
        defconfig.write_text(upsert(text, requested_settings(text, kconfig)), encoding="utf-8", newline="\n")
        for path in (self.common / "android").glob("*modules*"):
            if path.is_file():
                path.write_text(drop_builtin_modules(path.read_text(encoding="utf-8")),
                                encoding="utf-8", newline="\n")

    def set_release_name(self):
        # Patches leave the tree dirty, so setlocalversion appends -dirty
        # after -g<commit>. Keep that commit and use the UTC build date.
        self.env |= {"KBUILD_BUILD_USER": "gki-builder", "KBUILD_BUILD_HOST": "github-actions"}
        self.release_suffix = release_date_suffix(datetime.now(timezone.utc))
        script = self.common / "scripts/setlocalversion"
        script.write_text(apply_release_date_suffix(script.read_text(encoding="utf-8"), self.release_suffix),
                          encoding="utf-8", newline="\n")

    def configure_build_fragment(self):
        build_config = (self.work_dir / BUILD_CONFIG).read_text(encoding="utf-8")
        if "source ${GKI_BUILD_CONFIG_FRAGMENT}" not in build_config:
            raise RuntimeError(f"{BUILD_CONFIG} no longer sources GKI_BUILD_CONFIG_FRAGMENT; "
                               "the preflight hook and build options would be ignored")
        # Root symbols add exports, so AOSP's exact export-set check cannot
        # pass. Frozen exports are checked against the certified CRCs instead.
        self.fragment.write_text("\n".join((
            "POST_DEFCONFIG_CMDS=", "KMI_SYMBOL_LIST_STRICT_MODE=",
            "BUILD_SYSTEM_DLKM=", "BUILD_GKI_ARTIFACTS=",
            "BUILD_GKI_CERTIFICATION_TOOLS=", "TRIM_NONLISTED_KMI=1",
        )) + "\n", encoding="utf-8", newline="\n")

    def verify_checkouts(self):
        """Read every tree's HEAD again, after integration and before compiling."""
        actual = {}
        for relative, revision in expected_checkouts(self.config).items():
            actual[relative] = self._head(self.workspace / relative)
            if actual[relative] != revision:
                raise RuntimeError(f"Source checkout mismatch: {relative}: {actual[relative]} != {revision}")
        atomic_json(self.workspace / "checkouts.json", actual)

    # --- compilation -------------------------------------------------------

    def _run_build_sh(self, fragment: Path, log: Path):
        """AOSP selects all tools, flags and output paths. Output is streamed."""
        env = self.env | {"BUILD_CONFIG": BUILD_CONFIG, "INSTALL_MOD_STRIP": "1",
                          "GKI_BUILD_CONFIG_FRAGMENT": str(fragment)}
        with log.open("w", encoding="utf-8", buffering=1) as stream, \
                subprocess.Popen(["bash", "build/build.sh"], cwd=self.work_dir, env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, encoding="utf-8", errors="replace", bufsize=1) as process:
            for line in process.stdout:
                line = line.rstrip("\r\n")
                stream.write(line + "\n")
                logger.info("[build.sh] %s", line)
        if process.returncode:
            raise RuntimeError(f"build.sh exit {process.returncode}, see {log.name}\n{log_excerpt(log)}")

    def generate_and_verify_config(self):
        """Resolve Kconfig in the same certified environment as compilation.

        build.sh sets up its hermetic tools, generates DEFCONFIG, then evaluates
        this supported hook, which exits before anything is compiled. It exports
        TOOL_ARGS as one space-separated string, so the expansion must stay
        unquoted; [@] also covers revisions that keep it as an array.
        """
        preflight = self.work_dir / "build.config.preflight"
        preflight.write_text(self.fragment.read_text(encoding="utf-8") +
                             "\nPOST_DEFCONFIG_CMDS='make -C \"${KERNEL_DIR}\" "
                             "O=\"${OUT_DIR}\" ${TOOL_ARGS[@]} olddefconfig "
                             "|| exit $?; exit 0'\n",
                             encoding="utf-8", newline="\n")
        self._run_build_sh(preflight, self.workspace / "preflight.log")
        self._verify_config("precompile")

    def _verify_config(self, stage: str):
        config, snapshot = self.out / "common/.config", self.workspace / "precompile.config"
        self.config_checks[stage] = ConfigPolicy.verify(config)
        atomic_json(self.workspace / "CONFIG_REPORT.json", self.config_checks)
        if stage == "precompile":
            shutil.copy2(config, snapshot)
        else:
            atomic_json(self.workspace / "CONFIG_DIFF.json", config_delta(snapshot, config))
        logger.info("Generated .config verified: %s", stage)

    def build_kernel(self):
        self._run_build_sh(self.fragment, self.build_log)
        if not self.image.is_file():
            raise RuntimeError(f"Compile reported success but Image is missing: {self.image}")

    def verify_kernel(self):
        self._verify_config("final")
        self._verify_kernel_release()
        base = sukisu.read_version_base(self.checkout_dir("sukisu"))
        self.ksu_build_version = sukisu.verify_build_version(self.build_log, base)
        logger.info("SukiSU KSU_VERSION: %s", self.ksu_build_version)
        self.abi_symbol_count = verify_gki_abi(self.out / "dist/vmlinux.symvers", self.abi_reference)
        logger.info("Certified GKI ABI verified: %d frozen symbol CRCs", self.abi_symbol_count)

    def _verify_kernel_release(self):
        release = (self.out / "common/include/config/kernel.release").read_text(encoding="utf-8").strip()
        commit = self.config.gki_commit[:12]
        if (not release.startswith(f"{self.config.kernel_version}-") or f"-g{commit}" not in release
                or "-dirty" in release or not release.endswith(f"-{self.release_suffix}")):
            raise RuntimeError(f"Kernel release must be {self.config.kernel_version}-...-g{commit}"
                               f"-{self.release_suffix}, got {release}")
        logger.info("Kernel release: %s", release)

    # --- packaging ---------------------------------------------------------

    def package_anykernel(self):
        archive, root = self.workspace / "AnyKernel3.zip", self.checkout_dir("anykernel")
        staged = root / "Image"
        if archive.exists() or archive.is_symlink() or staged.exists() or staged.is_symlink():
            raise RuntimeError("Refusing to merge a stale AnyKernel3 archive or overwrite its Image")
        shutil.copy2(self.image, staged)
        try:
            subprocess.run(["zip", "-qr", str(archive), ".", "-x", ".git", "-x", ".git/*",
                            "-x", "*/.git/*"], cwd=root, env=self.env, check=True)
        finally:
            staged.unlink(missing_ok=True)

    def package_boot(self):
        tools, boot = self.work_dir / "tools/mkbootimg", self.workspace / "boot.img"
        if self.config.base_boot:
            repack_boot(self.config.base_boot, self.image, boot, tools)
        else:
            # Generic GKI v4 container. No invented partition size, AVB key,
            # OS patch level, cmdline, or device ramdisk.
            subprocess.run([sys.executable, str(tools / "mkbootimg.py"), "--header_version", "4",
                            "--kernel", str(self.image), "--output", str(boot)], check=True, env=self.env)
        shutil.copy2(self.image, self.workspace / "Image")

    # --- reporting ---------------------------------------------------------

    def write_build_info(self, success: bool, message: str, build_time: float):
        config, status = self.config, self.config.upstream_status
        verified = self.config_checks.get("final") or self.config_checks.get("precompile")
        lines = [
            f"## GKI-derived kernel {config.kernel_version}", "",
            f"- Status: {'success' if success else 'failed'}",
            f"- Message: {message}",
            f"- Finished (UTC): {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
            f"- Build time: {build_time:.0f}s", "",
            "### Sources", "",
            f"- Certified GKI: `{config.gki_tag}`, build `{config.official_build_id}`, commit `{config.gki_commit}`",
            f"- Manifest: `{config.manifest_branch}` at `{config.manifest_commit}`",
            *(f"- {name}: `{getattr(config, f'{name}_commit')}` ({repo['branch']} of {repo['repo_url']})"
              for name, repo in BRANCH_SOURCES.items()),
            f"- Resolved (UTC): {status.get('checked_at_utc')}; explicit commit overrides: "
            f"{', '.join(status.get('explicit_commit_overrides', [])) or 'none'}", "",
            "### Kernel", "",
            f"- Compiler: {self.compiler_version or 'not selected'}",
            f"- Release suffix: {self.release_suffix or 'not set'}",
            f"- SukiSU kernel UAPI: {sukisu.read_uapi_version(self.checkout_dir('sukisu'))}",
            f"- SukiSU compiled KSU_VERSION: {self.ksu_build_version or 'not verified'}",
            f"- Certified symbol CRCs matched: {self.abi_symbol_count} (export presence, CRC, type and "
            "namespace; not complete binary KMI or device validation)",
            "- Boot packaging: " + ("device base image repacked" if config.base_boot else
                                    "generic ramdisk-less GKI header v4; device ramdisk must be in init_boot"),
            f"- Image SHA256: {f'`{sha256(self.image)}`' if self.image.is_file() else 'unavailable'}", "",
            "### Applied patches", "",
            *(f"{record['sequence']}. `{record['path']}`" for record in self.patch_records), "",
            f"### Configuration ({', '.join(self.config_checks) or 'not'} verified)", "",
        ]
        if verified:
            lines += [f"- {label}: {verified['actual'][key]}"
                      for key, label in KernelProfile.CONFIG_SUMMARY_LABELS.items()]
        (self.workspace / "BUILD_INFO.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # --- orchestration -----------------------------------------------------

    def _phase(self, name, operation):
        logger.info("=== %s ===", name)
        start, status = time.monotonic(), "failed"
        try:
            operation()
            status = "passed"
        finally:
            self.phase_timings[name] = {
                "status": status, "elapsed_seconds": round(time.monotonic() - start, 6)}
            atomic_json(self.workspace / "BUILD_TIMINGS.json", self.phase_timings)

    def _run_phases(self, *names):
        for name in names:
            self._phase(name, getattr(self, name))

    def build(self, mode: str = "full") -> BuildResult:
        """Run up to and including one stage: integrate, preflight or full."""
        started = time.monotonic()
        admitted = locked = False
        artifacts = []
        lock = self.workspace / ".build.lock"
        try:
            # Exclusive creation protects two local processes using one workspace.
            with lock.open("x", encoding="utf-8") as stream:
                locked = True
                stream.write(f"pid={os.getpid()}\n")
            self._preflight()
            admitted = True
            write_sources(self.config, self.workspace)
            self._run_phases("download_abi_reference", "clone_helpers")
            self._run_phases(*(("clone_kernel",) if mode == "integrate" else ("sync_kernel", "check_toolchain")))
            self._run_phases("add_kernelsu", "copy_sources", "apply_patches", "verify_sources",
                             "configure_kernel", "set_release_name", "configure_build_fragment")
            message = "Patch stack applied; no configuration generated and nothing compiled"
            if mode != "integrate":
                self._run_phases("verify_checkouts", "generate_and_verify_config")
                message = "Source and generated config preflight passed; nothing compiled"
            if mode == "full":
                self._run_phases("build_kernel", "verify_kernel", "package_anykernel", "package_boot")
                message = "Build succeeded"
            self.write_build_info(True, message, time.monotonic() - started)
            artifacts = [str(self.workspace / "BUILD_INFO.md")]
            if mode == "full":
                evidence = collect_evidence(self.workspace, self.abi_symbol_count)
                artifacts = [str(self.workspace / "AnyKernel3.zip"), str(self.workspace / "boot.img"), str(evidence)]
            success = True
        except Exception as exc:
            logger.exception("Build failed")
            success, message = False, str(exc)
            if admitted:
                self.write_build_info(False, message, time.monotonic() - started)
        finally:
            if locked:
                lock.unlink(missing_ok=True)
        return BuildResult(success, self.config, message, artifacts, time.monotonic() - started)
