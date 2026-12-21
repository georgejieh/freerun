"""The error raised when the plugin cannot download or verify freerund."""

from .daemon_pipe import DaemonError


class InstallError(DaemonError):
    """freerund could not be downloaded, verified or cached.

    `stage` names the check that failed: `version`, `platform`, `download`, `host`,
    `checksum`, `attestation`, `gh`, `zip` or `cache`. The message names the stage and ends with
    how to avoid the download.
    """

    def __init__(self, stage: str, reason: str) -> None:
        super().__init__(
            f"freerund could not be installed ({stage} check failed): {reason}. To use a "
            "freerund you built or downloaded yourself, set the daemon_path setting"
        )
        self.stage = stage
        self.reason = reason
