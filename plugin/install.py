r"""Finding the freerund binary: the `daemon_path` setting, a verified cache or a download.

Without `daemon_path`, the plugin uses `freerund.exe` from the cache folder of its own version,
`%LOCALAPPDATA%\freerun\bin\<version>`, when its SHA-256 matches the one recorded there when
it was installed. Otherwise it downloads `freerund-<version>-<target>.zip` for the machine's
architecture and `SHA256SUMS` from release `v<version>` of the repository, checks the zip's
SHA-256 against `SHA256SUMS`, checks GitHub's build provenance for it (`provenance.py`), takes
the one file `freerund.exe` out of it into a temporary file in the cache folder, and renames
that into place. Nothing touches the network while the cached binary is valid.
"""

import contextlib
import ctypes
import hashlib
import io
import json
import logging
import os
import platform
import re
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .install_error import InstallError
from .provenance import REPOSITORY, verify_provenance, verify_with_gh
from .release_http import RELEASE_ASSET_HOST, https_get
from .settings import Settings

logger = logging.getLogger(__name__)

BINARY_NAME = "freerund.exe"
RECORD_NAME = "freerund.json"
SUMS_NAME = "SHA256SUMS"
MANIFEST = Path(__file__).resolve().parent.parent / "plugin.yaml"
VERSION_PATTERN = re.compile(r"^version:\s*[\"']?([0-9]+\.[0-9]+\.[0-9]+[0-9A-Za-z.+-]*)", re.M)
SUMS_LINE = re.compile(r"([0-9a-fA-F]{64}) [ *](.+)")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
DRIVE_PATTERN = re.compile(r"^[A-Za-z]:")
MAX_ZIP_BYTES = 64 * 1024 * 1024
MAX_SUMS_BYTES = 64 * 1024
MAX_BINARY_BYTES = 128 * 1024 * 1024
HASH_BLOCK_BYTES = 1024 * 1024
# IMAGE_FILE_MACHINE values IsWow64Process2 reports for the native machine.
NATIVE_MACHINES = {0x8664: "AMD64", 0xAA64: "ARM64"}
TARGETS = {
    "amd64": "x86_64-pc-windows-msvc",
    "x86_64": "x86_64-pc-windows-msvc",
    "arm64": "aarch64-pc-windows-msvc",
    "aarch64": "aarch64-pc-windows-msvc",
}


@dataclass(frozen=True, slots=True)
class VerifiedAsset:
    """A release zip that passed every check: its SHA-256 and the `freerund.exe` it holds."""

    digest: str
    binary: bytes


@dataclass(frozen=True, slots=True)
class Release:
    """The release asset this machine needs: the plugin's `version` and the Rust `target`."""

    version: str
    target: str

    @property
    def asset(self) -> str:
        """The file name of the zip."""
        return f"freerund-{self.version}-{self.target}.zip"

    def url(self, name: str) -> str:
        """The download URL of the asset `name` of this release."""
        return f"https://github.com/{REPOSITORY}/releases/download/v{self.version}/{name}"


def plugin_version(manifest: Path = MANIFEST) -> str:
    """The plugin's version, from the `version` line of `plugin.yaml`."""
    try:
        match = VERSION_PATTERN.search(manifest.read_text(encoding="utf-8"))
    except OSError as error:
        raise InstallError("version", f"{manifest} could not be read: {error}") from None
    if match is None:
        raise InstallError("version", f"{manifest} has no version")
    return match.group(1)


def native_machine() -> str:
    """The machine's own architecture, also when Python runs under x64 emulation on ARM64."""
    if sys.platform == "win32":
        from ctypes import wintypes  # noqa: PLC0415 (Windows only)

        kernel32 = ctypes.WinDLL("kernel32")
        with contextlib.suppress(AttributeError, OSError):
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            is_wow64_process2 = kernel32.IsWow64Process2
            is_wow64_process2.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.USHORT),
                ctypes.POINTER(wintypes.USHORT),
            ]
            is_wow64_process2.restype = wintypes.BOOL
            process_machine = wintypes.USHORT()
            machine = wintypes.USHORT()
            if is_wow64_process2(
                kernel32.GetCurrentProcess(), ctypes.byref(process_machine), ctypes.byref(machine)
            ):
                return NATIVE_MACHINES.get(machine.value, platform.machine())
    return platform.machine()


def target_for(machine: str) -> str:
    """The Rust target of freerund for `machine`, as `platform.machine()` names it."""
    target = TARGETS.get(machine.lower())
    if target is None:
        raise InstallError("platform", f"no freerund is built for {machine} machines")
    return target


def default_cache_dir() -> Path:
    r"""The per-user folder downloaded builds are kept in: `freerun\bin` in `%LOCALAPPDATA%`."""
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "freerun" / "bin"


def sha256_file(path: Path) -> str:
    """The SHA-256 of the file at `path`, as lowercase hex."""
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while block := file.read(HASH_BLOCK_BYTES):
            digest.update(block)
    return digest.hexdigest()


def expected_digest(sums: bytes, name: str) -> str:
    """The SHA-256 `sums`, a `SHA256SUMS` file, gives for `name`."""
    found = set()
    for line in sums.decode("utf-8", errors="replace").splitlines():
        match = SUMS_LINE.fullmatch(line.strip())
        if match is not None and match.group(2) == name:
            found.add(match.group(1).lower())
    if len(found) != 1:
        problem = "no line" if not found else "conflicting lines"
        raise InstallError("checksum", f"{SUMS_NAME} has {problem} for {name}")
    return found.pop()


def check_checksum(data: bytes, sums: bytes, name: str) -> str:
    """The SHA-256 of `data`; raises `InstallError` unless `sums` gives it for `name`."""
    digest = hashlib.sha256(data).hexdigest()
    expected = expected_digest(sums, name)
    if digest != expected:
        raise InstallError("checksum", f"{name} has SHA-256 {digest}; {SUMS_NAME} gives {expected}")
    return digest


def verify_asset(path: Path, sums: bytes, version: str) -> VerifiedAsset:
    """Checks the zip at `path` against `sums`, its contents and its provenance for `v<version>`.

    The file name must be the asset name. Runs `gh attestation verify` when gh is installed.
    Raises `InstallError` naming the check that failed.
    """
    data = path.read_bytes()
    digest = check_checksum(data, sums, path.name)
    binary = binary_bytes(data)
    commit = verify_provenance(digest, version)
    verify_with_gh(path, commit)
    return VerifiedAsset(digest, binary)


def binary_bytes(data: bytes) -> bytes:
    """`freerund.exe` from the zip `data`, which must hold that one file and nothing else."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            for entry in entries:
                name = entry.filename
                parts = re.split(r"[\\/]", name)
                if name.startswith(("/", "\\")) or DRIVE_PATTERN.match(name) or ".." in parts:
                    raise InstallError("zip", f"the zip holds an unsafe path: {name!r}")
            if [entry.filename for entry in entries] != [BINARY_NAME]:
                names = [entry.filename for entry in entries]
                raise InstallError("zip", f"the zip holds {names}, not only {BINARY_NAME}")
            if entries[0].file_size > MAX_BINARY_BYTES:
                raise InstallError("zip", f"{BINARY_NAME} is larger than {MAX_BINARY_BYTES} bytes")
            with archive.open(entries[0]) as member:
                binary = member.read(MAX_BINARY_BYTES + 1)
    # zipfile raises RuntimeError for an encrypted entry, NotImplementedError for an unknown
    # compression method.
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, NotImplementedError) as error:
        raise InstallError("zip", f"the zip could not be read: {error}") from None
    if len(binary) > MAX_BINARY_BYTES:
        raise InstallError("zip", f"{BINARY_NAME} is larger than {MAX_BINARY_BYTES} bytes")
    return binary


def _write_atomic(folder: Path, name: str, data: bytes) -> None:
    """Writes `data` to a temporary file in `folder` and renames it to `name`."""
    descriptor, temporary = tempfile.mkstemp(dir=folder, prefix=f".{name}.", suffix=".part")
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        Path(temporary).replace(folder / name)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def cached_binary(folder: Path, release: Release) -> Path | None:
    """The cached `freerund.exe` in `folder` when its SHA-256 matches its record, else None.

    A match needs a SHA-256 computed now and a valid one in the record. A binary that does not
    match its record, or is missing, is deleted, with the record. A binary without a record is
    left alone: another process may have installed it and be about to write the record, and the
    download that follows replaces it. A binary that cannot be read now is not used and is left
    alone too.
    """
    binary = folder / BINARY_NAME
    record = folder / RECORD_NAME
    try:
        fields = json.loads(record.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        fields = None
    try:
        digest = sha256_file(binary)
    except FileNotFoundError:
        digest = None
    except OSError as error:
        logger.warning("freerun: the cached freerund in %s cannot be read: %s", folder, error)
        return None
    recorded = fields.get("sha256") if isinstance(fields, dict) else None
    if (
        isinstance(fields, dict)
        and fields.get("version") == release.version
        and fields.get("target") == release.target
        and digest is not None
        and isinstance(recorded, str)
        and SHA256_HEX.fullmatch(recorded) is not None
        and recorded == digest
    ):
        return binary
    if binary.exists() or record.exists():
        logger.warning("freerun: the cached freerund in %s does not match its record", folder)
        for path in (record, binary):
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
    return None


def download(folder: Path, release: Release) -> Path:
    """Downloads, verifies and caches freerund for `release` in `folder`; returns its path."""
    sums = https_get(
        release.url(SUMS_NAME),
        accept="application/octet-stream",
        max_bytes=MAX_SUMS_BYTES,
        redirect_hosts=frozenset({RELEASE_ASSET_HOST}),
    )
    data = https_get(
        release.url(release.asset),
        accept="application/octet-stream",
        max_bytes=MAX_ZIP_BYTES,
        redirect_hosts=frozenset({RELEASE_ASSET_HOST}),
    )
    work = Path(tempfile.mkdtemp(dir=folder, prefix=".download-"))
    try:
        zip_path = work / release.asset
        zip_path.write_bytes(data)
        verified = verify_asset(zip_path, sums, release.version)
    finally:
        for path in work.iterdir():
            path.unlink()
        work.rmdir()
    binary = verified.binary
    record = {
        "version": release.version,
        "target": release.target,
        "asset": release.asset,
        "asset_sha256": verified.digest,
        "sha256": hashlib.sha256(binary).hexdigest(),
    }
    try:
        _write_atomic(folder, BINARY_NAME, binary)
    except PermissionError:
        # Another process may have installed and started the same build first.
        if sha256_file(folder / BINARY_NAME) != record["sha256"]:
            raise InstallError("cache", f"{folder / BINARY_NAME} is in use and differs") from None
    _write_atomic(folder, RECORD_NAME, json.dumps(record, indent=2).encode("utf-8"))
    logger.info("freerun installed freerund %s for %s", release.version, release.target)
    return folder / BINARY_NAME


def ensure_daemon(settings: Settings, *, cache_dir: Path | None = None) -> Path:
    """The freerund binary to start.

    The `daemon_path` setting when set; else the cached build of the plugin's version when it
    still matches its recorded SHA-256; else a build downloaded and verified now. `cache_dir`
    defaults to `default_cache_dir()`. Raises `InstallError` naming the check that failed.
    """
    if settings.daemon_path:
        return Path(settings.daemon_path)
    if sys.platform != "win32":
        raise InstallError("platform", "freerund is built for Windows only")
    release = Release(plugin_version(), target_for(native_machine()))
    folder = (cache_dir or default_cache_dir()) / release.version
    try:
        folder.mkdir(parents=True, exist_ok=True)
        cached = cached_binary(folder, release)
        return cached if cached is not None else download(folder, release)
    except OSError as error:
        raise InstallError("cache", f"{folder} could not be used: {error}") from None
