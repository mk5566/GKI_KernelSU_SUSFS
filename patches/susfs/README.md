# SukiSU and SUSFS glue

The builder applies `0001` to SukiSU, then the complete upstream SUSFS filesystem
patch from the locked `susfs4ksu` checkout, then `0002` and `0003`
(`patch_plan.py`). The upstream patch is never sliced: that would break its
consistency with the KernelSU side. Kconfig narrows what is enabled instead, and
the builder verifies the exact set of enabled options in the generated `.config`:
SUSFS core, inline hooks and mount hiding.

- **`0001-sukisu-quiet-production.patch`** force-includes a local header that maps
  informational logging to `no_printk` unless debugging is on. Format checking,
  errors and failures are kept. The header is reached through the
  `drivers/kernelsu` symlink and must be added to `Kbuild`, the file kbuild reads.
- **`0002-susfs-ratelimit-log-fallback.patch`** defines the rate-limited log macros
  that upstream leaves undefined when SUSFS logging is off.
- **`0003-susfs-no-priority-uid-filter.patch`** marks two helpers `__maybe_unused`,
  because mount-only builds do not call them. `-Werror` stays on.

If upstream fixes one of these, the patch stops applying and the build fails;
remove it then. Mount hiding does not defeat application attestation or every root
detector.
