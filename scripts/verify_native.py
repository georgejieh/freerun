"""Verify a downloaded freerund zip the way the plugin does before it installs one.

Usage: python scripts/verify_native.py ZIP SHA256SUMS [--version VERSION]

Checks the zip's SHA-256 against SHA256SUMS, that it holds only `freerund.exe`, and that GitHub
holds build provenance for it from this repository's release workflow at the commit of tag
`v<VERSION>`. When the gh CLI is installed and signed in, `gh attestation verify` checks the
signature too. VERSION defaults to the one in the zip's name, `freerund-<version>-<target>.zip`.
The checks ask api.github.com and its attestation storage; nothing is installed. Exits 0 when
every check passes and 1 with the failed check otherwise.
"""

import argparse
import logging
import re
import sys
import types
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSET_PATTERN = re.compile(
    r"freerund-(\d+\.\d+\.\d+[0-9A-Za-z.+-]*)-[a-z0-9_]+-pc-windows-msvc\.zip"
)

package = types.ModuleType("freerun")
package.__path__ = [str(ROOT)]
sys.modules.setdefault("freerun", package)

from freerun.plugin.install import verify_asset  # noqa: E402
from freerun.plugin.install_error import InstallError  # noqa: E402


def version_of(zip_path: Path) -> str | None:
    """The version in the zip's file name, or None when the name is not an asset name."""
    match = ASSET_PATTERN.fullmatch(zip_path.name)
    return match.group(1) if match else None


def main(argv: Sequence[str] | None = None) -> int:
    """Run the checks and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("zip", type=Path, help="the downloaded freerund-<version>-<target>.zip")
    parser.add_argument("sums", type=Path, help="the release's SHA256SUMS file")
    parser.add_argument("--version", help="the release version, without the leading v")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    version = args.version or version_of(args.zip)
    if version is None:
        parser.error("the zip's name has no version; pass --version")
    try:
        verified = verify_asset(args.zip, args.sums.read_bytes(), version)
    except InstallError as error:
        print(f"{args.zip.name}: {error.stage} check failed: {error.reason}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"{error}", file=sys.stderr)
        return 1
    print(f"{args.zip.name}: verified, sha256 {verified.digest}, release v{version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
