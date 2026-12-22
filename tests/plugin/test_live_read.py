"""Tests for live reads: parsing freerund's read blob, and the client over an in-memory pipe."""

import base64
import json
import queue
from collections.abc import Callable
from pathlib import Path

import pytest
from freerun.plugin import daemon, wire
from freerun.plugin.daemon import (
    DaemonClient,
    DaemonError,
    DaemonGone,
    DaemonInfo,
    DaemonRequestError,
)
from freerun.plugin.live_read import CONTENT_TYPE, LiveReadError, parse_read_blob, to_live_read
from freerun.plugin.settings import Settings

Answer = Callable[[dict[str, object]], list[wire.Control | wire.Chunk]]
JPEG_A = base64.b64encode(b"\xff\xd8 first frame").decode()
JPEG_B = base64.b64encode(b"\xff\xd8 second").decode()
WAV = base64.b64encode(b"RIFF....WAVEfmt ").decode()


def read_blob_data(*, cancelled: bool = False, ended_by: str | None = None) -> bytes:
    """A read result as freerund writes it: two frames, one skipped span and a clip."""
    header = {
        "recording_id": "0123456789abcdef",
        "start_us": 1_000_000,
        "end_us": 3_000_000,
        "fps": 1.0,
        "size": {"width": 768, "height": 432},
        "frames": [
            {"t_us": 1_000_000, "change_score": 0.5, "keyframe": True, "offset": 0,
             "length": len(JPEG_A)},
            {"t_us": 2_500_000, "change_score": 0.25, "keyframe": False,
             "offset": len(JPEG_A), "length": len(JPEG_B)},
        ],
        "skipped": [{"start_us": 2_000_000, "end_us": 2_000_000, "frames": 1}],
        "audio": {"offset": len(JPEG_A) + len(JPEG_B), "length": len(WAV),
                  "start_us": 1_000_000, "end_us": 3_000_000},
        "audio_onsets_us": [1_200_000],
        "notes": ["a note"],
        "cancelled": cancelled,
    }  # fmt: skip
    if ended_by is not None:
        header["ended_by"] = ended_by
    line = json.dumps(header, separators=(",", ":")).encode()
    return line + b"\n" + (JPEG_A + JPEG_B + WAV).encode()


def blob(data: bytes, content_type: str = CONTENT_TYPE) -> wire.Blob:
    return wire.Blob(id=1, content_type=content_type, data=data, is_stopped=False)


def test_a_read_blob_parses_into_frames_skips_and_a_clip() -> None:
    result = parse_read_blob(blob(read_blob_data()))
    assert (result.recording_id, result.start_us, result.end_us) == (
        "0123456789abcdef",
        1_000_000,
        3_000_000,
    )
    assert (result.width, result.height, result.fps) == (768, 432, 1.0)
    assert [frame.jpeg_b64 for frame in result.frames] == [JPEG_A, JPEG_B]
    assert [frame.keyframe for frame in result.frames] == [True, False]
    assert result.frames[1].change_score == 0.25
    assert result.skipped[0].frames == 1
    assert result.audio is not None and result.audio.wav_b64 == WAV
    assert result.audio_onsets_us == (1_200_000,)
    assert result.notes == ("a note",)
    assert not result.cancelled
    assert result.ended_by is None


def test_a_watch_says_how_it_ended() -> None:
    result = parse_read_blob(blob(read_blob_data(cancelled=True, ended_by="cancelled")))
    assert result.cancelled
    assert result.ended_by == "cancelled"


@pytest.mark.parametrize(
    "broken",
    [
        blob(read_blob_data(), content_type="application/octet-stream"),
        blob(b'{"start_us": 0}'),
        blob(b"not json\n"),
        blob(read_blob_data()[:-10]),
        blob(read_blob_data().replace(b'"t_us":1000000', b'"t_us":"soon"')),
        wire.Blob(id=1, content_type=CONTENT_TYPE, data=read_blob_data(), is_stopped=True),
    ],
)
def test_a_broken_read_blob_is_refused(broken: wire.Blob) -> None:
    with pytest.raises(LiveReadError):
        parse_read_blob(broken)


class FakePipe:
    """freerund's end of a connection: each request gets what `answer` returns."""

    def __init__(self, answer: Answer) -> None:
        self.answer = answer
        self.requests: list[dict[str, object]] = []
        self.outbox: queue.Queue[bytes] = queue.Queue()
        self._held: bytes | None = None

    def poll(self, timeout: float = 0.0) -> bool:
        if self._held is None:
            try:
                self._held = self.outbox.get(timeout=max(timeout, 0.0))
            except queue.Empty:
                return False
        return True

    def recv_bytes(self, maxlength: int | None = None) -> bytes:
        if self._held is None and not self.poll(1.0):
            raise EOFError
        message, self._held = self._held, None
        assert message is not None
        return message

    def send_bytes(self, buf: bytes) -> None:
        request = json.loads(buf)
        self.requests.append(request)
        for message in self.answer(request):
            self.outbox.put(wire.encode(message))

    def send_bytes_by(self, buf: bytes, deadline: float) -> None:
        self.send_bytes(buf)

    def close(self) -> None:
        pass


def blob_messages(request_id: int, data: bytes) -> list[wire.Control | wire.Chunk]:
    """A blob response in chunks of at most 256 KiB, then its trailer."""
    size = wire.MAX_CHUNK_DATA_BYTES
    pieces = [data[start : start + size] for start in range(0, len(data), size)]
    header = {"v": 1, "id": request_id, "ok": True, "total_bytes": len(data),
              "chunks": len(pieces), "content_type": CONTENT_TYPE}  # fmt: skip
    trailer = {"v": 1, "id": request_id, "end": True, "bytes_sent": len(data), "stopped": False}
    chunks = [wire.Chunk(request_id, sequence, piece) for sequence, piece in enumerate(pieces)]
    return [wire.Control(header), *chunks, wire.Control(trailer)]


def client_on(pipe: FakePipe, tmp_path: Path) -> DaemonClient:
    client = DaemonClient(Settings(), tmp_path)
    client._channel = daemon.Channel(pipe, DaemonInfo(pid=1, endpoint="fake", key=bytes(32)))
    return client


def test_a_closed_connection_ends_its_pending_requests_and_takes_no_more(tmp_path: Path) -> None:
    pipe = FakePipe(lambda request: [])
    client = client_on(pipe, tmp_path)
    connection = client.connect(may_start=False)
    pending = client.submit("watch", {"seconds": 5}, timeout_s=5.0, may_start=False)
    client.close(connection)
    assert connection.is_gone
    with pytest.raises(DaemonGone):
        pending.wait()
    with pytest.raises(DaemonGone):
        client.request("stop", {}, timeout_s=1.0, may_start=False, connection=connection)
    assert [request["op"] for request in pipe.requests] == ["watch"]


def test_a_read_answer_through_the_pipe_becomes_a_live_read(tmp_path: Path) -> None:
    # A payload over one chunk, so the client joins chunks.
    big_jpeg = base64.b64encode(bytes(300_000)).decode()
    header_line, _ = read_blob_data().split(b"\n", 1)
    header = json.loads(header_line)
    header["frames"] = [{"t_us": 1_000_000, "change_score": 1.0, "keyframe": True,
                         "offset": 0, "length": len(big_jpeg)}]  # fmt: skip
    header["audio"] = None
    data = json.dumps(header).encode() + b"\n" + big_jpeg.encode()
    pipe = FakePipe(lambda request: blob_messages(int(request["id"]), data))
    client = client_on(pipe, tmp_path)
    answer = client.request("read", {"since": "last_mark", "fps": 2}, timeout_s=5.0)
    result = to_live_read(answer, "read")
    assert result.frames[0].jpeg_b64 == big_jpeg
    assert result.audio is None
    assert pipe.requests[0]["op"] == "read"
    assert pipe.requests[0]["since"] == "last_mark"
    assert "request_key" not in pipe.requests[0]


def test_a_read_error_answer_raises_the_daemon_error(tmp_path: Path) -> None:
    def refuse(request: dict[str, object]) -> list[wire.Control | wire.Chunk]:
        error = {"code": "not_recording", "message": "no recording is running"}
        return [wire.Control({"v": 1, "id": request["id"], "ok": False, "error": error})]

    client = client_on(FakePipe(refuse), tmp_path)
    with pytest.raises(DaemonRequestError) as raised:
        client.request("watch", {"seconds": 1, "fps": 2}, timeout_s=5.0)
    assert raised.value.code == "not_recording"


def test_a_control_answer_to_a_read_is_refused(tmp_path: Path) -> None:
    def control(request: dict[str, object]) -> list[wire.Control | wire.Chunk]:
        return [wire.Control({"v": 1, "id": request["id"], "ok": True})]

    client = client_on(FakePipe(control), tmp_path)
    with pytest.raises(DaemonError, match="without a read result"):
        to_live_read(client.request("read", {"start_us": 0, "fps": 1}, timeout_s=5.0), "read")


def test_marks_and_action_events_carry_a_request_key(tmp_path: Path) -> None:
    def accept(request: dict[str, object]) -> list[wire.Control | wire.Chunk]:
        return [wire.Control({"v": 1, "id": request["id"], "ok": True, "t_us": 5})]

    pipe = FakePipe(accept)
    client = client_on(pipe, tmp_path)
    client.request("mark", {"label": "here"}, timeout_s=5.0)
    client.request("event", {"kind": "action_start"}, timeout_s=5.0)
    client.request("events", {}, timeout_s=5.0)
    keys = [request.get("request_key") for request in pipe.requests]
    assert keys[0] and keys[1] and keys[0] != keys[1]
    assert keys[2] is None
