"""Reviewed kernel selections. Changes here require kernel/KMI review."""


class KernelProfile:
    KERNEL_CONFIG_UPDATES = {
        "CONFIG_KSU": "y",
        "CONFIG_KPROBES": "y",
        "CONFIG_KRETPROBES": "y",
        "CONFIG_HAVE_SYSCALL_TRACEPOINTS": "y",
        "CONFIG_KSU_DEBUG": "n",
        # Mount-only SUSFS on the upstream `builtin` branch, which carries the
        # KernelSU-side integration natively. Upstream documents the inline
        # hooks as the only supported hook backend with SUSFS, so that option
        # stays on. Every other declared SUSFS option is forced off by
        # defconfig.requested_settings.
        "CONFIG_KSU_SUSFS": "y",
        "CONFIG_KSU_SUSFS_INLINE_HOOK": "y",
        "CONFIG_KSU_SUSFS_SUS_MOUNT": "y",
        "CONFIG_KPM": "n",
        "CONFIG_TMPFS_XATTR": "y",
        "CONFIG_TMPFS_POSIX_ACL": "y",
        "CONFIG_IP_NF_TARGET_TTL": "y",
        "CONFIG_IP6_NF_TARGET_HL": "y",
        "CONFIG_IP6_NF_MATCH_HL": "y",
        "CONFIG_CC_OPTIMIZE_FOR_PERFORMANCE": "y",
        "CONFIG_CC_OPTIMIZE_FOR_SIZE": "n",
        # Preserve certified DWARF/BTF defaults: BTF module metadata changes
        # struct module and its transitive vendor symbol CRCs. It is not logging.
    }

    # BBRv3 is the default. Stock BBRv1 stays built in as the fallback.
    # Keep the original 104-byte private area. This is necessary, not proof of
    # complete binary KMI compatibility; hidden type changes need ABI review.
    NETWORK_CONFIG = {
        "CONFIG_TCP_CONG_ADVANCED": "y",
        "CONFIG_TCP_CONG_BBR": "y",
        "CONFIG_TCP_CONG_BBR3": "y",
        "CONFIG_DEFAULT_BBR3": "y",
        "CONFIG_DEFAULT_BBR": "n",
        "CONFIG_DEFAULT_CUBIC": "n",
        "CONFIG_DEFAULT_TCP_CONG": '"bbr3"',
        "CONFIG_NET_SCH_FQ": "y",
    }
    # Reno stays in the core stack; this phone uses none of the others.
    DISABLED_TCP_CONG = ("BIC", "HTCP", "WESTWOOD", "VEGAS", "VENO", "HYBLA",
                         "ILLINOIS", "DCTCP", "CDG", "NV", "CUBIC")

    ZRAM_CONFIG = {
        "CONFIG_ZRAM": "y",
        "CONFIG_ZSMALLOC": "y",
        "CONFIG_CRYPTO_LZ4": "y",
        "CONFIG_MODVERSIONS": "y",
        "CONFIG_CFI_CLANG": "y",
        "CONFIG_LTO_CLANG_FULL": "y",
        "CONFIG_CRYPTO_LZ4KD": "y",
        "CONFIG_LZ4_COMPRESS": "y",
        "CONFIG_LZ4_DECOMPRESS": "y",
        "CONFIG_LZ4KD_COMPRESS": "y",
        "CONFIG_LZ4KD_DECOMPRESS": "y",
        "CONFIG_ZRAM_WRITEBACK": "y",
        "CONFIG_ZRAM_DEF_COMP_LZ4": "y",
        "CONFIG_ZRAM_DEF_COMP_LZ4KD": "n",
        "CONFIG_MODULE_SIG_FORCE": "n",
    }
    # Not offered to ZRAM. Requested off but not asserted in the final config:
    # another option, such as a filesystem, may legitimately select one.
    UNUSED_COMPRESSORS = ("LZO", "LZ4HC", "LZ4K", "ZSTD", "DEFLATE", "842")

    # android13-5.15 already builds MGLRU, lazy RCU, menu, and TEO. It has
    # no cpuidle default-governor choice, and menu is rated above TEO, so
    # the built-in command line selects TEO. Bootloader arguments stay
    # appended through CONFIG_CMDLINE_EXTEND.
    #
    # Lazy RCU stays at the certified default. Turning it on requires
    # rcu_nocbs=all, which offloads every CPU, including the boot CPU, while
    # the offload threads are not created until early_initcall. That pair
    # stalled fastboot boot and the bootloader returned to the flashed kernel.
    RUNTIME_CONFIG = {
        "CONFIG_LRU_GEN": "y",
        "CONFIG_LRU_GEN_ENABLED": "y",
        "CONFIG_RCU_EXPERT": "y",
        "CONFIG_RCU_NOCB_CPU": "y",
        "CONFIG_RCU_LAZY": "y",
        "CONFIG_RCU_LAZY_DEFAULT_OFF": "y",
        "CONFIG_CPU_IDLE": "y",
        "CONFIG_CPU_IDLE_GOV_MENU": "y",
        "CONFIG_CPU_IDLE_GOV_TEO": "y",
        "CONFIG_CMDLINE_EXTEND": "y",
        "CONFIG_CMDLINE_FROM_BOOTLOADER": "n",
        "CONFIG_CMDLINE_FORCE": "n",
    }
    CMDLINE_TOKENS = (
        "cpuidle.governor=teo",
    )
    # Human-readable names for BUILD_INFO.md, whose values come from the
    # verified .config.
    CONFIG_SUMMARY_LABELS = {
        "CONFIG_KSU": "KernelSU",
        "CONFIG_KSU_SUSFS": "SUSFS",
        "CONFIG_KSU_SUSFS_INLINE_HOOK": "SUSFS inline hooks",
        "CONFIG_KSU_SUSFS_SUS_MOUNT": "SUSFS mount hiding",
        "CONFIG_KPM": "KPM",
        "CONFIG_TCP_CONG_BBR3": "BBRv3",
        "CONFIG_TCP_CONG_BBR": "BBRv1",
        "CONFIG_DEFAULT_TCP_CONG": "Default TCP cong",
        "CONFIG_NET_SCH_FQ": "FQ qdisc",
        "CONFIG_ZRAM": "ZRAM",
        "CONFIG_ZRAM_DEF_COMP": "ZRAM default compressor",
        "CONFIG_CRYPTO_LZ4KD": "LZ4KD",
        "CONFIG_CC_OPTIMIZE_FOR_PERFORMANCE": "Optimize for performance",
        "CONFIG_DEBUG_INFO_BTF": "GKI BTF metadata",
        "CONFIG_LRU_GEN_ENABLED": "Multi-gen LRU",
        "CONFIG_RCU_LAZY": "Lazy RCU",
        "CONFIG_RCU_LAZY_DEFAULT_OFF": "Lazy RCU default off",
        "CONFIG_CPU_IDLE_GOV_TEO": "TEO cpuidle governor",
        "CONFIG_CPU_IDLE_GOV_MENU": "Menu cpuidle governor",
    }
