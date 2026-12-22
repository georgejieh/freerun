"""Tests for finding, downloading and verifying freerund, against a fake GitHub over HTTPS."""

import base64
import hashlib
import http.client
import io
import json
import subprocess
import sys
import urllib.request
import urllib.response
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from freerun.plugin import install, provenance, release_http
from freerun.plugin.install import ensure_daemon
from freerun.plugin.install_error import InstallError
from freerun.plugin.settings import Settings

COMMIT = "0123456789abcdef0123456789abcdef01234567"
VERSION = install.plugin_version()
TARGET = "x86_64-pc-windows-msvc"
ASSET = f"freerund-{VERSION}-{TARGET}.zip"
BINARY = b"MZ freerund for the tests"
RELEASE_URL = f"https://github.com/georgejieh/freerun/releases/download/v{VERSION}"
ASSET_HOST_URL = "https://release-assets.githubusercontent.com/github-production-release-asset/1"
BUNDLE_URL = "https://tmaproduction.blob.core.windows.net/attestations/1/bundle.json.sn"
COMMIT_URL = f"https://api.github.com/repos/georgejieh/freerun/commits/tags/v{VERSION}"
GH = "C:/Program Files/GitHub CLI/gh.exe"


def zip_of(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def snappy_literals(data: bytes) -> bytes:
    """`data` as Snappy block data made only of literals of at most 65536 bytes."""
    length, out = len(data), bytearray()
    while True:
        out.append((length & 0x7F) | (0x80 if length > 0x7F else 0))
        length >>= 7
        if not length:
            break
    for start in range(0, len(data), 65536):
        piece = data[start : start + 65536]
        out += bytes([61 << 2]) + (len(piece) - 1).to_bytes(2, "little") + piece
    return bytes(out)


def provenance_statement(digest: str, **changes: object) -> dict[str, object]:
    """A release provenance statement for `digest`; `changes` replace a field by its name."""
    fields: dict[str, object] = {
        "subject": digest,
        "repository": "https://github.com/georgejieh/freerun",
        "path": ".github/workflows/release-please.yml",
        "ref": "refs/heads/main",
        "commit": COMMIT,
        "runner": "github-hosted",
        "predicate_type": "https://slsa.dev/provenance/v1",
    }
    fields.update(changes)
    return {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [{"name": ASSET, "digest": {"sha256": fields["subject"]}}],
        "predicateType": fields["predicate_type"],
        "predicate": {
            "buildDefinition": {
                "buildType": "https://actions.github.io/buildtypes/workflow/v1",
                "externalParameters": {
                    "workflow": {
                        "ref": fields["ref"],
                        "repository": fields["repository"],
                        "path": fields["path"],
                    }
                },
                "internalParameters": {"github": {"runner_environment": fields["runner"]}},
                "resolvedDependencies": [
                    {
                        "uri": f"git+{fields['repository']}@{fields['ref']}",
                        "digest": {"gitCommit": fields["commit"]},
                    }
                ],
            },
            "runDetails": {"builder": {"id": "https://github.com/georgejieh/freerun"}},
        },
    }


def bundle_of(statement: dict[str, object]) -> dict[str, object]:
    payload = base64.b64encode(json.dumps(statement).encode()).decode()
    return {
        "mediaType": "application/vnd.dev.sigstore.bundle.v0.3+json",
        "dsseEnvelope": {
            "payload": payload,
            "payloadType": "application/vnd.in-toto+json",
            "signatures": [],
        },
    }


class FakeGitHub(urllib.request.HTTPSHandler):
    """Answers HTTPS requests from `routes`, by URL without its query, and records each URL."""

    def __init__(self) -> None:
        super().__init__()
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.requested: list[str] = []

    def answer(self, url: str, body: bytes, status: int = 200, **headers: str) -> None:
        self.routes[url] = (status, headers, body)

    def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
        url = req.full_url
        self.requested.append(url)
        parts = urlsplit(url)
        status, headers, body = self.routes.get(
            f"{parts.scheme}://{parts.netloc}{parts.path}", (404, {}, b"Not Found")
        )
        message = http.client.HTTPMessage()
        for name, value in headers.items():
            message[name] = value
        response = urllib.response.addinfourl(io.BytesIO(body), message, url, status)
        response.msg = http.client.responses.get(status, "")
        return response


class Release:
    """A release of freerund the fake GitHub serves: the zip, SHA256SUMS and the attestation."""

    def __init__(self, github: FakeGitHub, zip_data: bytes) -> None:
        self.github = github
        self.zip_data = zip_data
        self.digest = hashlib.sha256(zip_data).hexdigest()
        self.sums = f"{self.digest} *{ASSET}\n".encode()
        self.statements = [provenance_statement(self.digest)]

    def serve(self, asset_host_url: str = ASSET_HOST_URL) -> None:
        github = self.github
        for name, body in ((ASSET, self.zip_data), ("SHA256SUMS", self.sums)):
            github.answer(
                f"{RELEASE_URL}/{name}", b"", 302, Location=f"{asset_host_url}/{name}?x=1"
            )
            github.answer(f"{ASSET_HOST_URL}/{name}", body)
        github.answer(COMMIT_URL, COMMIT.encode())
        entries = []
        for index, statement in enumerate(self.statements):
            url = f"{BUNDLE_URL}/{index}"
            github.answer(url, snappy_literals(json.dumps(bundle_of(statement)).encode()))
            entries.append(
                {"repository_id": 1, "bundle_url": f"{url}?sig=abc", "initiator": "user"}
            )
        github.answer(
            f"https://api.github.com/repos/georgejieh/freerun/attestations/sha256:{self.digest}",
            json.dumps({"attestations": entries}).encode(),
        )


@pytest.fixture
def github(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    """A fake GitHub on a Windows x64 machine, in place of the network."""
    fake = FakeGitHub()
    monkeypatch.setattr(release_http, "https_handler", lambda: fake)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(install, "native_machine", lambda: "AMD64")
    return fake


@pytest.fixture
def release(github: FakeGitHub) -> Release:
    """A valid release, served."""
    served = Release(github, zip_of({"freerund.exe": BINARY}))
    served.serve()
    return served


def install_folder(cache: Path) -> Path:
    return cache / VERSION


def refused(cache: Path, stage: str) -> InstallError:
    """The error `ensure_daemon` raises, checked to be at `stage` and to leave no files."""
    with pytest.raises(InstallError) as caught:
        ensure_daemon(Settings(), cache_dir=cache)
    assert caught.value.stage == stage, caught.value
    assert "daemon_path" in str(caught.value)
    assert list(install_folder(cache).iterdir()) == []
    return caught.value


def test_daemon_path_wins_without_any_request(github: FakeGitHub, tmp_path: Path) -> None:
    path = tmp_path / "own" / "freerund.exe"
    assert ensure_daemon(Settings(daemon_path=str(path)), cache_dir=tmp_path) == path
    assert github.requested == []


def test_download_installs_the_verified_binary_and_its_record(
    release: Release, tmp_path: Path
) -> None:
    binary = ensure_daemon(Settings(), cache_dir=tmp_path)
    assert binary == install_folder(tmp_path) / "freerund.exe"
    assert binary.read_bytes() == BINARY
    record = json.loads((binary.parent / "freerund.json").read_text())
    assert record["sha256"] == hashlib.sha256(BINARY).hexdigest()
    assert record["asset_sha256"] == release.digest
    assert sorted(p.name for p in binary.parent.iterdir()) == ["freerund.exe", "freerund.json"]
    assert f"{ASSET_HOST_URL}/{ASSET}?x=1" in release.github.requested


def test_a_valid_cache_is_used_without_any_request(release: Release, tmp_path: Path) -> None:
    first = ensure_daemon(Settings(), cache_dir=tmp_path)
    release.github.routes.clear()
    release.github.requested.clear()
    assert ensure_daemon(Settings(), cache_dir=tmp_path) == first
    assert release.github.requested == []


def test_a_tampered_cache_is_replaced(release: Release, tmp_path: Path) -> None:
    binary = ensure_daemon(Settings(), cache_dir=tmp_path)
    binary.write_bytes(b"MZ something else")
    release.github.requested.clear()
    assert ensure_daemon(Settings(), cache_dir=tmp_path).read_bytes() == BINARY
    assert f"{RELEASE_URL}/{ASSET}" in release.github.requested


def test_a_cache_without_its_record_is_replaced(release: Release, tmp_path: Path) -> None:
    binary = ensure_daemon(Settings(), cache_dir=tmp_path)
    (binary.parent / "freerund.json").unlink()
    release.github.requested.clear()
    assert ensure_daemon(Settings(), cache_dir=tmp_path).read_bytes() == BINARY
    assert release.github.requested


def test_a_binary_another_install_has_not_recorded_yet_is_left_in_place(
    release: Release, tmp_path: Path
) -> None:
    binary = ensure_daemon(Settings(), cache_dir=tmp_path)
    (binary.parent / "freerund.json").unlink()
    found = install.cached_binary(binary.parent, install.Release(VERSION, TARGET))
    assert found is None
    assert binary.read_bytes() == BINARY


@pytest.mark.parametrize("recorded", [None, "", "ABC", "0" * 63, "A" * 64])
def test_a_record_without_a_valid_digest_matches_no_binary(
    release: Release, tmp_path: Path, recorded: str | None
) -> None:
    binary = ensure_daemon(Settings(), cache_dir=tmp_path)
    record = binary.parent / "freerund.json"
    fields = json.loads(record.read_text())
    fields["sha256"] = recorded
    record.write_text(json.dumps(fields))
    assert install.cached_binary(binary.parent, install.Release(VERSION, TARGET)) is None
    assert not record.exists()


def test_a_record_without_a_digest_never_vouches_for_a_missing_binary(
    release: Release, tmp_path: Path
) -> None:
    binary = ensure_daemon(Settings(), cache_dir=tmp_path)
    record = binary.parent / "freerund.json"
    fields = json.loads(record.read_text())
    del fields["sha256"]
    record.write_text(json.dumps(fields))
    binary.unlink()
    assert install.cached_binary(binary.parent, install.Release(VERSION, TARGET)) is None
    assert not record.exists()


def test_a_binary_that_cannot_be_read_now_is_not_used_and_kept(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = ensure_daemon(Settings(), cache_dir=tmp_path)

    def locked(_: Path) -> str:
        raise PermissionError("the file is in use")

    monkeypatch.setattr(install, "sha256_file", locked)
    assert install.cached_binary(binary.parent, install.Release(VERSION, TARGET)) is None
    assert binary.read_bytes() == BINARY
    assert (binary.parent / "freerund.json").exists()


def test_an_arm64_machine_asks_for_the_arm64_build(
    release: Release, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(install, "native_machine", lambda: "ARM64")
    refused(tmp_path, "download")
    assert (
        f"{RELEASE_URL}/freerund-{VERSION}-aarch64-pc-windows-msvc.zip" in release.github.requested
    )


def test_the_asset_name_follows_the_machine() -> None:
    assert install.Release("1.2.3", install.target_for("ARM64")).asset == (
        "freerund-1.2.3-aarch64-pc-windows-msvc.zip"
    )
    assert install.target_for("AMD64") == TARGET
    with pytest.raises(InstallError, match="platform"):
        install.target_for("x86")


def test_off_windows_nothing_is_downloaded(
    github: FakeGitHub, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    with pytest.raises(InstallError, match="Windows only"):
        ensure_daemon(Settings(), cache_dir=tmp_path)
    assert github.requested == []


def test_a_checksum_mismatch_refuses_and_deletes(release: Release, tmp_path: Path) -> None:
    release.sums = f"{'0' * 64}  {ASSET}\n".encode()
    release.serve()
    refused(tmp_path, "checksum")


def test_sums_without_the_asset_refuse(release: Release, tmp_path: Path) -> None:
    release.sums = f"{release.digest}  freerund-other.zip\n".encode()
    release.serve()
    refused(tmp_path, "checksum")


def test_a_missing_attestation_refuses(release: Release, tmp_path: Path) -> None:
    release.statements = []
    release.serve()
    assert "no attestation" in str(refused(tmp_path, "attestation"))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("subject", "f" * 64),
        ("repository", "https://github.com/someone/freerun"),
        ("path", ".github/workflows/ci.yml"),
        ("ref", "refs/heads/other"),
        ("commit", "f" * 40),
        ("runner", "self-hosted"),
        ("predicate_type", "https://in-toto.io/attestation/release/v0.2"),
    ],
)
def test_a_mismatched_attestation_refuses(
    release: Release, tmp_path: Path, field: str, value: str
) -> None:
    release.statements = [provenance_statement(release.digest, **{field: value})]
    release.serve()
    refused(tmp_path, "attestation")


SOURCE_URI = "git+https://github.com/georgejieh/freerun@refs/heads/main"


@pytest.mark.parametrize(
    "dependencies",
    [
        [{"uri": SOURCE_URI, "digest": {"gitCommit": "f" * 40}},
         {"uri": "git+https://github.com/someone/tool@refs/heads/main",
          "digest": {"gitCommit": COMMIT}}],
        [{"uri": "git+https://github.com/someone/tool@refs/heads/main",
          "digest": {"gitCommit": COMMIT}}],
        [{"uri": SOURCE_URI, "digest": {"gitCommit": COMMIT}},
         {"uri": SOURCE_URI, "digest": {"gitCommit": "f" * 40}}],
        [],
    ],
)  # fmt: skip
def test_the_commit_must_be_on_the_one_dependency_that_is_this_repository(
    release: Release, tmp_path: Path, dependencies: list[dict[str, object]]
) -> None:
    statement = provenance_statement(release.digest)
    statement["predicate"]["buildDefinition"]["resolvedDependencies"] = dependencies
    release.statements = [statement]
    release.serve()
    refused(tmp_path, "attestation")


def test_one_matching_attestation_among_others_is_enough(release: Release, tmp_path: Path) -> None:
    other = provenance_statement(release.digest, predicate_type="https://example.com/other")
    release.statements = [other, provenance_statement(release.digest)]
    release.serve()
    assert ensure_daemon(Settings(), cache_dir=tmp_path).read_bytes() == BINARY


def test_a_bundle_that_cannot_be_fetched_does_not_hide_a_valid_one(
    release: Release, tmp_path: Path
) -> None:
    release.serve()
    entries = [
        {"repository_id": 1, "bundle_url": f"{BUNDLE_URL}/missing"},
        {"repository_id": 1, "bundle_url": f"{BUNDLE_URL}/0"},
    ]
    release.github.answer(
        f"https://api.github.com/repos/georgejieh/freerun/attestations/sha256:{release.digest}",
        json.dumps({"attestations": entries}).encode(),
    )
    assert ensure_daemon(Settings(), cache_dir=tmp_path).read_bytes() == BINARY


def test_an_inline_bundle_is_read(release: Release, tmp_path: Path) -> None:
    release.serve()
    entries = [{"repository_id": 1, "bundle": bundle_of(provenance_statement(release.digest))}]
    release.github.answer(
        f"https://api.github.com/repos/georgejieh/freerun/attestations/sha256:{release.digest}",
        json.dumps({"attestations": entries}).encode(),
    )
    assert ensure_daemon(Settings(), cache_dir=tmp_path).read_bytes() == BINARY


def test_a_release_without_its_tag_refuses(release: Release, tmp_path: Path) -> None:
    release.github.routes.pop(COMMIT_URL)
    assert f"no tag v{VERSION}" in str(refused(tmp_path, "attestation"))


@pytest.mark.parametrize(
    "entries",
    [
        {"../freerund.exe": BINARY},
        {"/freerund.exe": BINARY},
        {"C:/freerund.exe": BINARY},
        {"bin\\..\\freerund.exe": BINARY},
        {"freerund.exe": BINARY, "readme.txt": b"extra"},
        {"bin/freerund.exe": BINARY},
    ],
)
def test_an_unsafe_or_unexpected_zip_refuses(
    github: FakeGitHub, tmp_path: Path, entries: dict[str, bytes]
) -> None:
    Release(github, zip_of(entries)).serve()
    refused(tmp_path, "zip")


def test_a_zip_that_is_not_a_zip_refuses(github: FakeGitHub, tmp_path: Path) -> None:
    Release(github, b"not a zip").serve()
    refused(tmp_path, "zip")


@pytest.mark.parametrize(
    "target",
    [
        "https://objects.example.com/github-production-release-asset/1",
        "http://release-assets.githubusercontent.com/github-production-release-asset/1",
    ],
)
def test_a_redirect_to_another_host_refuses(
    github: FakeGitHub, tmp_path: Path, target: str
) -> None:
    Release(github, zip_of({"freerund.exe": BINARY})).serve(asset_host_url=target)
    error = refused(tmp_path, "host")
    assert urlsplit(target).hostname in str(error)
    assert not any(url.startswith(target) for url in github.requested)


def test_an_asset_missing_from_the_release_refuses(release: Release, tmp_path: Path) -> None:
    release.github.routes.pop(f"{RELEASE_URL}/{ASSET}")
    assert "HTTP 404" in str(refused(tmp_path, "download"))


class FakeGh:
    """Stands in for the gh CLI: its help lists `flags`, and verify exits with `verify_code`."""

    def __init__(self, verify_code: int, flags: str = "--signer-workflow --source-ref") -> None:
        self.verify_code = verify_code
        self.flags = flags
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        self.commands.append(command)
        if "--help" in command:
            return subprocess.CompletedProcess(command, 0, stdout=self.flags, stderr="")
        stderr = "" if self.verify_code == 0 else "verification failed\nno attestation matched"
        return subprocess.CompletedProcess(command, self.verify_code, stdout="", stderr=stderr)


def use_gh(monkeypatch: pytest.MonkeyPatch, gh: FakeGh) -> None:
    monkeypatch.setattr(provenance, "find_gh", lambda: GH)
    monkeypatch.setattr(provenance, "run_gh", gh)


def test_a_gh_verify_failure_refuses(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGh(verify_code=1)
    use_gh(monkeypatch, gh)
    assert "no attestation matched" in str(refused(tmp_path, "gh"))


def test_gh_verifies_with_the_workflow_and_ref_it_supports(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGh(verify_code=0)
    use_gh(monkeypatch, gh)
    assert ensure_daemon(Settings(), cache_dir=tmp_path).read_bytes() == BINARY
    command = gh.commands[-1]
    assert command[:3] == [GH, "attestation", "verify"]
    assert Path(command[3]).name == ASSET
    assert command[4:] == [
        "--repo",
        "georgejieh/freerun",
        "--signer-workflow",
        "georgejieh/freerun/.github/workflows/release-please.yml",
        "--source-ref",
        "refs/heads/main",
    ]


def test_gh_without_a_sign_in_leaves_the_api_check(
    release: Release, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_gh(monkeypatch, FakeGh(verify_code=provenance.GH_AUTH_REQUIRED))
    assert ensure_daemon(Settings(), cache_dir=tmp_path).read_bytes() == BINARY


def test_the_plugin_version_comes_from_plugin_yaml(tmp_path: Path) -> None:
    manifest = tmp_path / "plugin.yaml"
    manifest.write_text("name: freerun\nversion: 1.4.0 # x-release-please-version\n")
    assert install.plugin_version(manifest) == "1.4.0"
    manifest.write_text("name: freerun\n")
    with pytest.raises(InstallError, match="version"):
        install.plugin_version(manifest)


def test_gh_is_given_the_archive_by_its_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    command = provenance.gh_command(r"C:\gh\gh.exe", Path("asset.zip"), "abc", "")
    assert command[3] == str(tmp_path.resolve() / "asset.zip")
