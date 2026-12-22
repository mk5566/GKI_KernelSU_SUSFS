"""Latest-compatible source policy and replayable, non-certifying observations.

Freshness is checked when resolving, not again between preflight and compilation.
A validated record is provenance, not a signature, ABI approval, or proof that
remote refs have not advanced since resolution. No credentials are serialized.
"""
from __future__ import annotations

import http.client
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

from config import (ACTION_PINS, ANDROID_FAMILY, BBR_REPO_CONFIG, BBR_REVISION, BRANCH_SOURCES,
                    GKI_URL, LZ4_RELEASE, LZ4_REPO_URL, LZ4_REVISION, LZ4_UPSTREAM_SHA256,
                    MANIFEST_URL, REPO_ROOT, BuildConfig)

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
SOURCE_POLICY = "latest-compatible-at-resolution"
KMI_STATUS = "not-established-by-source-resolution"
USER_AGENT = "gki-certified-source-resolver"
# The repo tool always follows its stable branch; the others accept an
# explicit commit for investigation, which the lock then labels as such.
OVERRIDABLE_SOURCES = tuple(name for name in BRANCH_SOURCES if name != "repo")
T = TypeVar("T")


def _with_retries(url: str, operation: Callable[[], T]) -> T:
    """Three bounded attempts for transient failures; never a stale result."""
    for attempt in range(3):
        try:
            return operation()
        except urllib.error.HTTPError as exc:
            cause, detail = exc, f"HTTP {exc.code}"
            transient = exc.code in (429, 500, 502, 503, 504)
            exc.close()
        except (urllib.error.URLError, TimeoutError, ConnectionError,
                http.client.HTTPException) as exc:
            # read() raises the last two when a transfer is cut short.
            cause, detail, transient = exc, str(exc), True
        if not transient or attempt == 2:
            raise RuntimeError(f"Cannot verify upstream {url}: {detail}; no stale fallback") from cause
        time.sleep(2 ** attempt)
    raise AssertionError("unreachable")


def fetch_bytes(url: str) -> bytes:
    """Bounded HTTPS download.

    Public source endpoints need no credentials. Deliberately do not forward
    GITHUB_TOKEN, cookies, git credentials, or arbitrary environment headers.
    """
    if not url.startswith("https://"):
        raise ValueError("Expected HTTPS")
    request = urllib.request.Request(url, headers={
        "Accept": "application/octet-stream", "User-Agent": USER_AGENT})

    def download() -> bytes:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.read(MAX_RESPONSE_BYTES + 1)

    result = _with_retries(url, download)
    if len(result) > MAX_RESPONSE_BYTES:
        raise RuntimeError(f"Upstream response exceeds size limit: {url}")
    return result


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def latest_release(repository: str) -> str:
    """Tag GitHub marks as the latest stable release.

    /releases/latest redirects to that tag and excludes drafts and prereleases.
    Unlike the API it is not subject to the anonymous rate limit that shared
    Actions runners exhaust. A renamed repository redirects elsewhere and fails.
    """
    url = f"https://github.com/{repository}/releases/latest"
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})

    def location() -> str:
        try:
            with opener.open(request, timeout=60) as response:
                raise RuntimeError(f"Expected a release redirect from {url}, got HTTP {response.status}")
        except urllib.error.HTTPError as exc:
            if exc.code not in (301, 302, 303, 307, 308):
                raise
            target = exc.headers.get("Location", "")
            exc.close()
            return target

    target = _with_retries(url, location)
    match = re.fullmatch(rf"https://github\.com/{re.escape(repository)}/releases/tag/(v\d+\.\d+\.\d+)", target)
    if not match:
        raise RuntimeError(f"Unexpected latest release of {repository}: {target}")
    return match[1]


def expected_reviewed_ports() -> dict[str, Any]:
    return {
        "bbr": {"repo_url": BBR_REPO_CONFIG["repo_url"],
                "ref": "refs/heads/" + BBR_REPO_CONFIG["branch"], "commit": BBR_REVISION},
        "lz4": {"repo_url": LZ4_REPO_URL, "tag": LZ4_RELEASE, "commit": LZ4_REVISION,
                "upstream_sha256": dict(LZ4_UPSTREAM_SHA256)},
    }


def expected_actions() -> dict[str, dict[str, str]]:
    return {repo: {"tag": tag, "commit": commit} for repo, (tag, commit) in ACTION_PINS.items()}


def verify_workflow_pins(root: Path = REPO_ROOT) -> None:
    """Every remote `uses` entry must have an approved full-SHA action pin.

    Reject forms this deliberately small checker cannot understand. A future
    workflow syntax change needs a reviewed parser/test change, not a bypass.
    """
    observed: set[str] = set()
    for path in sorted((root / ".github/workflows").glob("*")):
        if path.suffix not in (".yml", ".yaml"):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(r"\s*(?:-\s*)?uses\s*:\s*(.*?)\s*(?:#.*)?$", line)
            if not match:
                continue
            value = match[1].strip().strip("\"'")
            if value.startswith("./"):
                raise RuntimeError("Local workflow actions need an explicitly reviewed provenance policy")
            try:
                repo, commit = value.split("@")
                expected = ACTION_PINS[repo][1]
            except (ValueError, KeyError) as exc:
                raise RuntimeError(f"Unreviewed workflow action: {value}") from exc
            if commit != expected:
                raise RuntimeError(f"Workflow action pin disagrees with policy: {repo}@{commit}")
            observed.add(repo)
    if observed != set(ACTION_PINS):
        raise RuntimeError("Workflow action inventory does not match ACTION_PINS")


def selected_sources(config: BuildConfig, explicit: list[str]) -> dict[str, Any]:
    components: dict[str, Any] = {
        "gki": {"selection": "latest-published-certified", "repo_url": GKI_URL, "tag": config.gki_tag,
                "commit": config.gki_commit, "build_id": config.official_build_id},
        "manifest": {"selection": "matching-month", "repo_url": MANIFEST_URL,
                     "ref": "refs/heads/" + config.manifest_branch, "commit": config.manifest_commit},
        "certified_projects": {"selection": "certified-build-manifest",
                               "projects": [list(project) for project in config.source_projects]},
    }
    for name, repo in BRANCH_SOURCES.items():
        components[name] = {
            "selection": "explicit-commit" if name in explicit else "latest-branch-at-resolution",
            "repo_url": repo["repo_url"], "ref": "refs/heads/" + repo["branch"],
            "commit": getattr(config, name + "_commit"),
        }
    return components


def make_upstream_status(config: BuildConfig, checked: dict, explicit: list[str]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "checked_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "policy": SOURCE_POLICY,
        "family": ANDROID_FAMILY,
        "explicit_commit_overrides": sorted(explicit),
        "components": selected_sources(config, explicit),
        "reviewed_ports": checked["reviewed_ports"],
        "actions": checked["actions"],
        "kmi_status": KMI_STATUS,
    }


def validate_upstream_status(config: BuildConfig) -> None:
    record = config.upstream_status
    keys = {"schema_version", "checked_at_utc", "policy", "family", "explicit_commit_overrides",
            "components", "reviewed_ports", "actions", "kmi_status"}
    if not isinstance(record, dict) or set(record) != keys:
        raise RuntimeError("Missing/invalid upstream freshness evidence; resolve a new source lock")
    explicit = record["explicit_commit_overrides"]
    if (not isinstance(explicit, list) or any(not isinstance(x, str) for x in explicit)
            or any(x not in OVERRIDABLE_SOURCES for x in explicit)
            or explicit != sorted(set(explicit))):
        raise RuntimeError("Invalid explicit-commit source selection record")
    if (type(record["schema_version"]) is not int or record["schema_version"] != 1
            or record["policy"] != SOURCE_POLICY or record["family"] != ANDROID_FAMILY
            or record["kmi_status"] != KMI_STATUS
            or record["components"] != selected_sources(config, explicit)
            or record["reviewed_ports"] != expected_reviewed_ports()
            or record["actions"] != expected_actions()):
        raise RuntimeError("Upstream evidence differs from the selected sources or reviewed policy")
    stamp = record["checked_at_utc"]
    if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", stamp):
        raise RuntimeError("Invalid upstream resolution timestamp")
    try:
        datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuntimeError("Invalid upstream resolution timestamp") from exc
