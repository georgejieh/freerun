"""HTTPS requests to GitHub for a freerund release, following redirects only to known hosts.

A release asset is requested from `github.com`, which answers with a redirect to
`release-assets.githubusercontent.com`, the host GitHub serves release downloads from. The REST
API is `api.github.com`, and an attestation bundle comes from the storage URL the API names.
Every request is HTTPS with certificate checks and sends none of the user's credentials. Each
network operation waits at most `TIMEOUT_S`, and an answer longer than the byte limit its
caller gives is refused. A redirect anywhere other than an allowed host, or to plain HTTP, is
refused.
"""

import http.client
import logging
import ssl
import urllib.error
import urllib.request
from email.message import Message
from typing import IO
from urllib.parse import urlsplit

from .install_error import InstallError

logger = logging.getLogger(__name__)

GITHUB_HOST = "github.com"
API_HOST = "api.github.com"
RELEASE_ASSET_HOST = "release-assets.githubusercontent.com"
# The storage host the attestations API names in `bundle_url`.
BUNDLE_HOST = "tmaproduction.blob.core.windows.net"
REQUEST_HOSTS = frozenset({GITHUB_HOST, API_HOST, BUNDLE_HOST})
# The REST API version requested; GitHub lists the supported ones in its API versions page.
API_VERSION = "2026-03-10"
TIMEOUT_S = 60.0
USER_AGENT = "freerun-plugin"


class HttpStatusError(InstallError):
    """A request was answered with an HTTP status other than 200, given in `status`."""

    def __init__(self, url: str, status: int) -> None:
        super().__init__("download", f"{url} answered HTTP {status}")
        self.status = status


class RedirectGuard(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to an HTTPS URL on one of `hosts`."""

    def __init__(self, hosts: frozenset[str]) -> None:
        super().__init__()
        self._hosts = hosts

    def redirect_request(  # noqa: PLR0913, PLR0917 (urllib's signature)
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: Message,
        newurl: str,
    ) -> urllib.request.Request | None:
        """The request for `newurl`; raises `InstallError` when its host is not allowed."""
        target = urlsplit(newurl)
        if target.scheme != "https" or target.hostname not in self._hosts:
            fp.close()
            allowed = ", ".join(sorted(self._hosts)) or "no host"
            raise InstallError(
                "host",
                f"{urlsplit(req.full_url).hostname} redirected to "
                f"{target.scheme}://{target.hostname}, and only HTTPS to {allowed} is allowed",
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def https_handler() -> urllib.request.HTTPSHandler:
    """The handler that opens HTTPS connections, with the system's certificate checks."""
    return urllib.request.HTTPSHandler(context=ssl.create_default_context())


def https_get(
    url: str, *, accept: str, max_bytes: int, redirect_hosts: frozenset[str] = frozenset()
) -> bytes:
    """The body of an HTTPS GET of `url`, at most `max_bytes` long.

    `url` must be HTTPS on one of `REQUEST_HOSTS`; a request to the API asks for `API_VERSION`.
    Redirects are followed only to
    `redirect_hosts`. Raises `InstallError`: stage `host` for a URL or redirect to another
    host, `download` for a failed request, an answer other than 200 or a body over the limit.
    """
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in REQUEST_HOSTS:
        raise InstallError("host", f"{parts.scheme}://{parts.hostname} is not a GitHub host")
    opener = urllib.request.build_opener(https_handler(), RedirectGuard(redirect_hosts))
    headers = {"Accept": accept, "User-Agent": USER_AGENT}
    if parts.hostname == API_HOST:
        headers["X-GitHub-Api-Version"] = API_VERSION
    request = urllib.request.Request(url, headers=headers)  # noqa: S310 (scheme checked above)
    final_hosts = redirect_hosts | {parts.hostname}
    shown = f"https://{parts.hostname}{parts.path}"
    logger.info("freerun downloading %s", shown)
    try:
        with opener.open(request, timeout=TIMEOUT_S) as response:
            final = urlsplit(response.geturl())
            if final.scheme != "https" or final.hostname not in final_hosts:
                raise InstallError("host", f"the answer came from {final.hostname}")
            if response.status != 200:
                raise HttpStatusError(shown, response.status)
            body = response.read(max_bytes + 1)
    except urllib.error.HTTPError as error:
        error.close()
        raise HttpStatusError(shown, error.code) from None
    except (urllib.error.URLError, http.client.HTTPException, OSError) as error:
        reason = getattr(error, "reason", error)
        raise InstallError("download", f"{shown} could not be fetched: {reason}") from None
    if len(body) > max_bytes:
        raise InstallError("download", f"{shown} is larger than {max_bytes} bytes")
    return body
