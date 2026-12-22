# Upstream status and policy

Current selections come first; the policy that governs them follows. Branch heads
move, so every fresh resolution queries them again and records exact revisions in
`sources.json`. The revisions below are review notes, not a lock.

## Latest observation — 2026-12-22

A strict `--resolve-only` passed every freshness check (LZ4 v1.11.1, BBR v3
`90210de`, all three action pins) and selected:

| Component | Exact revision |
| --- | --- |
| Certified GKI | `android13-5.15-2026-12_r2`, kernel 5.15.223, build `17258038`, commit `35c56abf5f1397a69238ee3441d9d28f3f9f54c6`; certified CRC reference downloadable (8704 exports); `CLANG_VERSION=r450784e` |
| SukiSU `builtin` | `c776d8abddc2e67a4cfed5f2b6acff0f6869ada1` (UAPI 7) |
| SUSFS `gki-android13-5.15` | `50603784323cff57fac4bd751429c6b7b88b83dd` (2026-12-18) |
| SukiSU_patch `main` (LZ4KD slice) | `4ee085a39e3c95e44c9cac7af040e83bf926e6fa` |
| AnyKernel3 `gki-2.0` | `e1e9dce98430c5c6f231f7094a8c7f4ecaf50948` |
| repo `stable` | `16f1a021f00cb62b8cc8b46e60b4a62060a37dac` |

The complete ordered patch stack (14 patches) was replayed through the builder's
integrate mode against these exact trees. Every patch applied, and the BBR
and ZRAM source invariants passed. This is not a compile, a full binary-KMI
analysis or a device test.

### Recent upstream changes that needed work

- **SukiSU moved forge (2026-12-17).** `git.zako.shirkneko.top:20004` became
  `git.nya.shirkneko.top:20003` (SukiSU-Nova main `8910f02`). The old host answers
  404 for every path. The GitHub mirror's `builtin` is still at `4bec532`
  (2026-11-16), so it is not used as a fallback.
- **GKI 2026-12 (5.15.223)** adds `static int tcp_min_rcvbuf` inside the context of
  the BBRv3 `net/ipv4/sysctl_net_ipv4.c` hunk. That hunk's context was rebased in
  `0001-bbrv3-android-kabi.patch`; its added lines are identical.

## How each source is selected

| Component | Selection used by the builder |
| --- | --- |
| Certified GKI | Newest published certified monthly tag/respin for Android 13 5.15; never an uncertified branch or point tag |
| SukiSU | `https://git.nya.shirkneko.top:20003/shirkneko/SukiSU.git`, `builtin` HEAD |
| SUSFS | `simonpunk/susfs4ksu`, `gki-android13-5.15` HEAD and its matching primary patch |
| LZ4 | Private reviewed port; the latest release label, peeled commit and both original source hashes must match |
| BBRv3 | Reviewed 5.15 adaptation; the live `google/bbr` v3 HEAD must match |
| LZ4KD | `SukiSU-Nova/SukiSU_patch` main HEAD; only the LZ4KD implementation files are copied |
| AnyKernel3 | `WildKernels/AnyKernel3`, `gki-2.0` HEAD |
| repo | Google `stable` HEAD; launcher and `repo init` use the same revision |
| Build scripts, Clang, GCC, build-tools, mkbootimg | The selected certified build's exact manifest; never upgraded independently |
| Workflow actions | Full SHA pins; each must be the latest stable release and match its peeled tag |
| s2idle/alarmtimer/clear-page/CPU-scan/ZRAM glue | Project-maintained; if a new certified baseline absorbs one, remove or rebase it explicitly |

### Source references

- [AOSP published certified releases](https://source.android.com/docs/core/architecture/kernel/gki-android13-5_15-release-builds)
- [SukiSU builtin repository](https://git.nya.shirkneko.top:20003/shirkneko/SukiSU.git) (`builtin` branch)
- [Upstream relocation commit](https://github.com/SukiSU-Nova/SukiSU-Nova/commit/8910f02e1f8b9ad85c123ac3193e6d83d1fa5a45)
- [SUSFS branch API](https://gitlab.com/api/v4/projects/simonpunk%2Fsusfs4ksu/repository/branches/gki-android13-5.15)
- [Official LZ4 release](https://github.com/lz4/lz4/releases/tag/v1.11.1)
- [Official Google BBR v3 head](https://github.com/google/bbr/commit/v3.patch)
- [LZ4KD source-provider head](https://github.com/SukiSU-Nova/SukiSU_patch/commit/main.patch)
- [Canonical AnyKernel3 repository](https://github.com/WildKernels/AnyKernel3)
- [Google repo stable branch](https://gerrit.googlesource.com/git-repo/+/refs/heads/stable)
- [checkout release](https://github.com/actions/checkout/releases/latest), [setup-python release](https://github.com/actions/setup-python/releases/latest), [upload-artifact release](https://github.com/actions/upload-artifact/releases/latest)

## Freshness and reproducibility contract

1. Every manual build and every weekly upstream check performs fresh resolution. Unsupported newer ports,
   changed tags/hashes, conflicting remote references or certified build rows,
   and unavailable required upstream checks are fatal. Transient release, file,
   manifest, CRC-table and repo-launcher downloads get at most three bounded
   attempts; no stale cached result or
   alternate source silently substitutes for a failed check.
2. BBR and LZ4 are reviewed backports, not live source overlays. When upstream
   advances, a maintainer must review/rebase the port and rerun the kernel gates.
   The resolver intentionally cannot certify arbitrary new code by changing a
   version number. Likewise, a newer Action must be reviewed and its full SHA
   updated in both workflow and ACTION_PINS.
3. GKI, SukiSU, SUSFS, helper trees, repo and the certified manifest are resolved
   once. Test checkout, preflight, compilation and evidence use those exact
   revisions. `--sources` is a deliberate replay of a previous observation and
   does not claim that upstream still has the same HEAD today.
4. Source-lock schema 2 records origins, selectors, commits, timestamp, reviewed
   ports, original LZ4 file digests and action pins. The lock is checked when
   saved, loaded, used for builder preflight and reloaded for final evidence.
   Old schema-1 locks must be regenerated. The record is inspectable provenance,
   not a cryptographic attestation from the upstream maintainers.
5. Explicit commit CLI overrides remain available for investigation. They are
   labeled `explicit-commit`, not latest, and are not exposed by the workflows.
   A commit override never disables freshness checks on vendored ports/actions,
   required patches, generated config, or certified export comparisons.
6. The certified manifest is the compatibility authority for Clang, host GCC
   prebuilts, build scripts/tools and boot tools. Ubuntu 24.04/Python 3.12 remain
   reviewed host choices; setup-python checks for the latest patch release within
   3.12 rather than silently preferring an older cached patch. Host package installation uses that Ubuntu release's
   repositories; no claim is made that every package is its globally newest
   upstream major version.

## Compatibility boundaries and migration notes

**SukiSU upstream:** the configured `https://git.nya.shirkneko.top:20003/shirkneko/SukiSU.git`
`builtin` source declares kernel UAPI 7 (`#define` in `uapi/supercall.h`). The builder reads the actual checked
out header, not a hardcoded version. Do not assume an older manager's
package/signature/UAPI is accepted.

**Upstream Makefile metadata:** SukiSU's `kernel/kbuild-config/version.mk`
performs network queries during compilation and may unshallow its Git history.
`KSU_VERSION` is `VERSION_BASE + <forge commit count of main> + 996`; when both
the forge API and the local Git count fail it silently becomes `VERSION_BASE`
(30000), below the manager's `MINIMAL_SUPPORTED_KERNEL` (32513 on 2026-12-21).
The builder reads `VERSION_BASE` before compiling, then fails the build if the
compile log shows a `KSU_VERSION` at or below it, and records the compiled value
in `BUILD_INFO.md`. It does not execute the mutable setup.sh installer, and it
verifies final source HEADs. It does not rewrite SukiSU's
version-number semantics or claim fully hermetic/offline, bit-reproducible
compilation. This is distinct from the exact kernel/source/tool revision policy.

**KMI:** staying on the same supported GKI family and preserving all certified
export CRCs is necessary, not sufficient for complete binary compatibility.
The inherited BBR port still has `__GENKSYMS__`-hidden type changes. Its actual
compiled layouts/semantics and vendor consumers require separate ABI review.
No check is bypassed or weakened, and no full-KMI certification is claimed.
The source resolver cannot turn an uncompiled branch HEAD into a proven device-
compatible kernel. Required patch/config/CRC failures stop rather than downgrade.

Use [VALIDATION.md](VALIDATION.md) for all acceptance commands. Commit builder
changes before generating a new source lock; do not commit generated locks,
temporary source trees, logs, artifacts or credentials.
