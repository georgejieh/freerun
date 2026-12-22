"""Finding a program on PATH without searching the current folder.

On Windows `shutil.which` looks in the current folder before PATH: always in Python 3.11, and in
later versions unless `NoDefaultCurrentDirectoryInExePath` is set. Hermes runs in the folder the
user started it in, which can be a project nobody vetted, so a program found there could run
with the user's rights. `find_program` searches only absolute PATH folders and skips the current
folder even when PATH names it.
"""

import os
import sys
from pathlib import Path


def find_program(name: str, *, path: str | None = None) -> str | None:
    """The absolute path of program `name`, or None when no PATH folder holds it.

    `path` defaults to the PATH environment variable. Relative and empty entries, entries without
    a drive on Windows, and the current folder are skipped. On Windows only `<name>.exe` counts,
    so a batch file named like the program is never run.
    """
    search = os.environ.get("PATH", "") if path is None else path
    file_name = f"{name}.exe" if sys.platform == "win32" else name
    here = _current_folder()
    for entry in search.split(os.pathsep):
        folder = Path(entry.strip().strip('"'))
        if not entry.strip() or not folder.is_absolute():
            continue
        try:
            if here is not None and os.path.normcase(folder.resolve()) == here:
                continue
            candidate = folder / file_name
            if candidate.is_file() and (sys.platform == "win32" or os.access(candidate, os.X_OK)):
                return str(candidate)
        except OSError:
            continue
    return None


def _current_folder() -> str | None:
    """The current folder, resolved and case-normalised, or None when it cannot be read."""
    try:
        return os.path.normcase(Path.cwd().resolve())
    except OSError:
        return None
