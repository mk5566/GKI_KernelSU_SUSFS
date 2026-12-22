#!/usr/bin/env python3
"""Resolve one exact source set, then integrate, check or compile one kernel."""
import argparse
import logging
import os
import re
from pathlib import Path

from config import BRANCH_SOURCES, BuildConfig
from integrity import atomic_json
from kernel_builder import KernelBuilder
from source_lock import load_sources, write_sources
from target import check_reviewed_upstreams, resolve_branch, resolve_gki
from upstream_policy import OVERRIDABLE_SOURCES, make_upstream_status


def exact_commit(value):
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise argparse.ArgumentTypeError("Commit must be a full lowercase 40-digit SHA")
    return value


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", default=os.environ.get("GKI_WORKSPACE", "/tmp/gki-build"))
    parser.add_argument("--sources", help="Replay a recorded sources.json instead of resolving again")
    for name in OVERRIDABLE_SOURCES:
        parser.add_argument(f"--{name.replace('_', '-')}-commit", type=exact_commit,
                            help="Investigate this exact commit instead of the branch HEAD")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--resolve-only", action="store_true",
                       help="Save workspace/sources.json, then stop")
    modes.add_argument("--integrate-only", action="store_const", dest="mode", const="integrate",
                       help="Apply the patch stack to the kernel source without the toolchain, then stop")
    modes.add_argument("--preflight-only", action="store_const", dest="mode", const="preflight",
                       help="Also generate and verify .config in the certified environment, then stop")
    parser.set_defaults(mode="full")
    parser.add_argument("--output-json")
    parser.add_argument("--base-boot", help="Repack a known booting device boot image, preserving its ramdisk and header")
    return parser.parse_args(argv)


def resolve(overrides):
    """Resolve every input once; the build uses only these immutable revisions."""
    reviewed = check_reviewed_upstreams()
    gki = resolve_gki()
    config = BuildConfig(
        gki_tag=gki.tag, gki_commit=gki.commit, kernel_version=gki.kernel_version,
        manifest_branch=gki.manifest_branch, manifest_commit=gki.manifest_commit,
        official_build_id=gki.official_build_id, source_projects=gki.source_projects,
        **{f"{name}_commit": overrides.get(name) or resolve_branch(repo)
           for name, repo in BRANCH_SOURCES.items()})
    config.upstream_status = make_upstream_status(config, reviewed, list(overrides))
    return config


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    args = parse_args(argv)
    overrides = {name: commit for name in OVERRIDABLE_SOURCES
                 if (commit := getattr(args, f"{name}_commit"))}
    if args.sources and overrides:
        raise RuntimeError("Do not override an already resolved source record")
    config = load_sources(args.sources) if args.sources else resolve(overrides)
    if args.resolve_only:
        workspace = Path(args.workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        logging.info("Resolved sources: %s", write_sources(config, workspace))
        return 0
    config.base_boot = str(Path(args.base_boot).resolve()) if args.base_boot else ""
    result = KernelBuilder(config, args.workspace).build(args.mode)
    if args.output_json:
        atomic_json(Path(args.output_json), {
            "config": config.to_dict(), "success": result.success,
            "message": result.message, "artifacts": result.artifacts,
            "build_time_seconds": result.build_time})
    return 0 if result.success else 1


if __name__ == "__main__":
    raise SystemExit(main())
