"""Checking that a freerund release asset was built by this repository's release workflow.

GitHub's attestations API (`GET /repos/{owner}/{repo}/attestations/sha256:{digest}`) lists the
attestations stored for a digest. Each names a Sigstore bundle, Snappy-compressed at
`bundle_url` or, in older API versions, inline in `bundle`. The bundle's `dsseEnvelope` holds a
base64 in-toto Statement v1 whose predicate, for build provenance, is SLSA provenance v1 with
GitHub's workflow build type: `buildDefinition.externalParameters.workflow` gives the
repository, the workflow path and the ref that ran it, `internalParameters.github` the kind of
runner, and `resolvedDependencies` the commit the run was for, on the entry whose `uri` is
`git+<repository URL>@<ref>`.

The release workflow runs on a push to `main`, so an asset of release `v<version>` must carry
provenance from `.github/workflows/release-please.yml` on `refs/heads/main`, on a GitHub-hosted
runner, at the commit the `v<version>` tag names. These checks read what the API returns and do
not check the signature, so they trust TLS to GitHub. When the gh CLI is installed and signed
in, `gh attestation verify` also checks the signature, with each of the workflow, ref, commit
and runner constraints that version of gh offers.
"""

import base64
import binascii
import json
import logging
import re
import subprocess
import sys
from pathlib import Path

from .install_error import InstallError
from .programs import find_program
from .release_http import HttpStatusError, https_get
from .snappy_block import SnappyError, decompress

logger = logging.getLogger(__name__)

REPOSITORY = "georgejieh/freerun"
REPOSITORY_URL = f"https://github.com/{REPOSITORY}"
WORKFLOW_PATH = ".github/workflows/release-please.yml"
RELEASE_REF = "refs/heads/main"
# The `resolvedDependencies` entry GitHub's provenance builder writes for the source of the run.
SOURCE_URI = f"git+{REPOSITORY_URL}@{RELEASE_REF}"
STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PAYLOAD_TYPE = "application/vnd.in-toto+json"
PROVENANCE_TYPE = "https://slsa.dev/provenance/v1"
BUILD_TYPE = "https://actions.github.io/buildtypes/workflow/v1"
HOSTED_RUNNER = "github-hosted"
API_ACCEPT = "application/vnd.github+json"
COMMIT_ACCEPT = "application/vnd.github.sha"
MAX_COMMIT_BYTES = 256
MAX_LIST_BYTES = 8 * 1024 * 1024
MAX_BUNDLE_BYTES = 4 * 1024 * 1024
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
GH_TIMEOUT_S = 120.0
# gh's exit code when it has no sign-in (`gh help exit-codes`).
GH_AUTH_REQUIRED = 4


def attestations_url(digest: str) -> str:
    """The attestations API URL for the SHA-256 `digest`, as lowercase hex."""
    return f"https://api.github.com/repos/{REPOSITORY}/attestations/sha256:{digest}?per_page=100"


def tag_commit_url(version: str) -> str:
    """The API URL that answers with the commit the `v<version>` tag names."""
    return f"https://api.github.com/repos/{REPOSITORY}/commits/tags/v{version}"


def tag_commit(version: str) -> str:
    """The commit SHA the `v<version>` tag names, from the API."""
    try:
        body = https_get(tag_commit_url(version), accept=COMMIT_ACCEPT, max_bytes=MAX_COMMIT_BYTES)
    except HttpStatusError as error:
        if error.status not in {404, 422}:
            raise
        raise InstallError("attestation", f"{REPOSITORY} has no tag v{version}") from None
    commit = body.decode("ascii", errors="replace").strip()
    if not COMMIT_PATTERN.fullmatch(commit):
        raise InstallError("attestation", f"GitHub did not answer with the commit of v{version}")
    return commit


def _bundle(entry: object) -> dict[str, object]:
    """The Sigstore bundle an attestation entry holds inline or names by URL.

    Raises `InstallError` when the entry has neither or the bundle cannot be fetched or read.
    """
    inline = entry.get("bundle") if isinstance(entry, dict) else None
    if isinstance(inline, dict):
        return inline
    url = entry.get("bundle_url") if isinstance(entry, dict) else None
    if not isinstance(url, str) or not url:
        raise InstallError("attestation", "an attestation has no bundle")
    compressed = https_get(url, accept="*/*", max_bytes=MAX_BUNDLE_BYTES)
    try:
        bundle = json.loads(decompress(compressed, max_bytes=MAX_BUNDLE_BYTES))
    except (SnappyError, ValueError) as error:
        raise InstallError("attestation", f"a bundle could not be read: {error}") from None
    if not isinstance(bundle, dict):
        raise InstallError("attestation", "a bundle is not a JSON object")
    return bundle


def entries(listing: bytes) -> list[object]:
    """The attestation entries of an attestations API answer."""
    try:
        parsed = json.loads(listing)
    except ValueError:
        raise InstallError("attestation", "the attestations answer is not JSON") from None
    found = parsed.get("attestations") if isinstance(parsed, dict) else None
    if not isinstance(found, list):
        raise InstallError("attestation", "the attestations answer has no list")
    return found


def statement(bundle: dict[str, object]) -> dict[str, object] | None:
    """The in-toto statement in `bundle`'s DSSE envelope, or None when there is none."""
    envelope = bundle.get("dsseEnvelope")
    if not isinstance(envelope, dict) or envelope.get("payloadType") != PAYLOAD_TYPE:
        return None
    payload = envelope.get("payload")
    if not isinstance(payload, str):
        return None
    try:
        # Protobuf JSON writes bytes as standard base64 and also accepts the URL-safe alphabet.
        decoded = base64.b64decode(payload.replace("-", "+").replace("_", "/"), validate=True)
        parsed = json.loads(decoded)
    except (binascii.Error, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _field(value: object, *path: str) -> object:
    """The value at `path` in nested dictionaries, or None where a step is missing."""
    for key in path:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _each(values: object, *path: str) -> list[object]:
    """The value at `path` in each item of the list `values`; empty when it is not a list."""
    return [_field(item, *path) for item in values] if isinstance(values, list) else []


def mismatch(found: dict[str, object], digest: str, commit: str) -> str | None:
    """Why the statement `found` is not release provenance of `digest`, or None when it is.

    Release provenance is an in-toto v1 SLSA provenance statement with a subject of SHA-256
    `digest`, built by `WORKFLOW_PATH` of `REPOSITORY` on `RELEASE_REF`, on a GitHub-hosted
    runner, at `commit`: the commit of the one dependency whose uri is `SOURCE_URI`.
    """
    if found.get("_type") != STATEMENT_TYPE or found.get("predicateType") != PROVENANCE_TYPE:
        return "it is not an in-toto SLSA provenance statement"
    if digest not in _each(found.get("subject"), "digest", "sha256"):
        return f"its subjects do not include sha256:{digest}"
    build = _field(found, "predicate", "buildDefinition")
    workflow = _field(build, "externalParameters", "workflow")
    runner = _field(build, "internalParameters", "github", "runner_environment")
    checks = (
        ("build type", _field(build, "buildType"), BUILD_TYPE),
        ("repository", _field(workflow, "repository"), REPOSITORY_URL),
        ("workflow", _field(workflow, "path"), WORKFLOW_PATH),
        ("ref", _field(workflow, "ref"), RELEASE_REF),
        ("runner", runner, HOSTED_RUNNER),
    )
    for name, value, expected in checks:
        if value != expected:
            return f"its {name} is {value!r}, not {expected!r}"
    dependencies = _field(build, "resolvedDependencies")
    listed = dependencies if isinstance(dependencies, list) else []
    sources = [
        _field(entry, "digest", "gitCommit")
        for entry in listed
        if _field(entry, "uri") == SOURCE_URI
    ]
    if len(sources) != 1:
        return f"it lists {len(sources)} dependencies with uri {SOURCE_URI!r}, not one"
    if sources[0] != commit:
        return f"it was built from commit {sources[0]!r}, not {commit!r}"
    return None


def check_provenance(listing: bytes, digest: str, commit: str) -> None:
    """Raises `InstallError` unless `listing` holds release provenance of `digest` at `commit`.

    `listing` is the attestations API answer for `digest`. Bundles it names by URL are fetched
    one at a time until one passes; one that cannot be fetched or read counts as a mismatch.
    """
    reasons: list[str] = []
    for entry in entries(listing):
        try:
            bundle = _bundle(entry)
        except InstallError as error:
            reasons.append(error.reason)
            continue
        found = statement(bundle)
        reason = "it holds no in-toto statement" if found is None else None
        reason = reason or mismatch(found or {}, digest, commit)
        if reason is None:
            return
        reasons.append(reason)
    if not reasons:
        raise InstallError("attestation", f"GitHub holds no attestation for sha256:{digest}")
    raise InstallError(
        "attestation",
        f"no attestation of sha256:{digest} is release provenance ({'; '.join(reasons)})",
    )


def verify_provenance(digest: str, version: str) -> str:
    """Checks through the API that `digest` has release provenance for `v<version>`.

    Returns the commit the tag names. Raises `InstallError` when it does not.
    """
    commit = tag_commit(version)
    listing = https_get(attestations_url(digest), accept=API_ACCEPT, max_bytes=MAX_LIST_BYTES)
    check_provenance(listing, digest, commit)
    return commit


def find_gh() -> str | None:
    """The absolute path of the gh CLI on PATH, or None when it is not installed.

    The current folder is never searched; see `find_program`.
    """
    return find_program("gh")


def run_gh(command: list[str]) -> subprocess.CompletedProcess[str]:
    """Runs the gh CLI at the absolute path `command[0]` from gh's own folder.

    Its output is captured, and it runs without a console window.
    """
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.run(
        command,
        cwd=Path(command[0]).parent,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=GH_TIMEOUT_S,
        check=False,
        creationflags=flags,
    )


def gh_command(gh: str, path: Path, commit: str, help_text: str) -> list[str]:
    """`gh attestation verify` for `path`, with each constraint this gh's `help_text` lists.

    gh runs from its own folder, so `path` is passed as an absolute path.
    """
    constraints = (
        ("--signer-workflow", f"{REPOSITORY}/{WORKFLOW_PATH}"),
        ("--source-ref", RELEASE_REF),
        ("--source-digest", commit),
        ("--deny-self-hosted-runners", None),
    )
    command = [gh, "attestation", "verify", str(path.resolve()), "--repo", REPOSITORY]
    for flag, value in constraints:
        if flag in help_text:
            command += [flag] if value is None else [flag, value]
    return command


def verify_with_gh(path: Path, commit: str) -> None:
    """Runs `gh attestation verify` on `path` when gh is installed and signed in.

    Raises `InstallError` when gh refuses the file. gh missing, without the attestation command,
    or without a sign-in is logged and skipped, leaving the API check.
    """
    gh = find_gh()
    if gh is None:
        logger.info("freerun: gh is not installed; the attestation was checked through the API")
        return
    try:
        usage = run_gh([gh, "attestation", "verify", "--help"])
        if usage.returncode != 0:
            logger.warning("freerun: this gh has no `attestation verify`; skipping it")
            return
        result = run_gh(gh_command(gh, path, commit, usage.stdout))
    except (OSError, subprocess.TimeoutExpired) as error:
        raise InstallError("gh", f"gh attestation verify could not run: {error}") from None
    if result.returncode == GH_AUTH_REQUIRED:
        logger.warning("freerun: gh is not signed in, so it did not verify the download")
        return
    if result.returncode != 0:
        detail = " ".join((result.stderr or result.stdout).strip().splitlines()[-3:])
        raise InstallError("gh", f"gh attestation verify refused the file: {detail}")
