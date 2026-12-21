"""Link this checkout into a Hermes home as the plugin `freerun`, or remove the link.

Usage: python scripts/dev_link.py [--home DIR] [--remove]

Hermes loads plugins from `<home>/plugins/<name>`. The link points there at this checkout, so an
edit takes effect at the next Hermes start. The home is `--home`, else `HERMES_HOME`. With neither
the script stops, so a development checkout does not land in the Hermes home used every day. On
Windows the link is a directory junction, which needs no administrator rights. Enable the plugin
afterwards with `hermes plugins enable freerun`.
"""

import argparse
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLUGIN_NAME = "freerun"


def development_home(option: Path | None, environ: Mapping[str, str]) -> Path | None:
    """The Hermes home to link into: `option`, else `HERMES_HOME` from `environ`, else None."""
    if option is not None:
        return option
    if environ.get("HERMES_HOME"):
        return Path(os.path.expandvars(environ["HERMES_HOME"])).expanduser()
    return None


def is_link_to(link: Path, target: Path) -> bool:
    """True when `link` is a symlink or junction that resolves to `target`."""
    return (link.is_symlink() or _is_junction(link)) and link.resolve() == target.resolve()


def _is_junction(path: Path) -> bool:
    """True when `path` is a Windows junction; Python 3.11 has no `Path.is_junction`."""
    if sys.platform != "win32":
        return False
    try:
        attributes = os.lstat(path).st_file_attributes
    except OSError:
        return False
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT) and not path.is_symlink()


def make_link(link: Path, target: Path) -> None:
    """Create `link` pointing at the directory `target`."""
    if sys.platform == "win32":
        import _winapi  # noqa: PLC0415

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def link_plugin(home: Path, target: Path = ROOT) -> Path:
    """Link `target` into `home` as the plugin; return the link path."""
    link = home / "plugins" / PLUGIN_NAME
    if is_link_to(link, target):
        return link
    if link.exists() or link.is_symlink():
        raise FileExistsError(f"{link} exists and does not point at {target}")
    link.parent.mkdir(parents=True, exist_ok=True)
    make_link(link, target)
    return link


def unlink_plugin(home: Path, target: Path = ROOT) -> Path:
    """Remove the plugin link from `home`; leave anything else in its place untouched."""
    link = home / "plugins" / PLUGIN_NAME
    if not (link.exists() or link.is_symlink()):
        return link
    if not is_link_to(link, target):
        raise FileExistsError(f"{link} is not a link to {target}; remove it by hand")
    if link.is_symlink():
        link.unlink()
    else:
        link.rmdir()
    return link


def main(argv: Sequence[str] | None = None) -> int:
    """Link or unlink the plugin and return the process exit code."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--home", type=Path, help="development Hermes home folder")
    parser.add_argument("--remove", action="store_true", help="remove the link")
    args = parser.parse_args(argv)
    home = development_home(args.home, os.environ)
    if home is None:
        print(
            "no Hermes home given: pass --home with a separate development folder, or set "
            "HERMES_HOME to one",
            file=sys.stderr,
        )
        return 1
    try:
        if args.remove:
            print(f"removed {unlink_plugin(home)}")
        else:
            print(f"linked {link_plugin(home)} -> {ROOT}")
            print(f"enable it with: hermes plugins enable {PLUGIN_NAME}")
    except FileExistsError as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
