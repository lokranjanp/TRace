import asyncio
from collections.abc import Iterable

import pytest

from mototelemetry.diagnostics import (
    RPM,
    DiagnosticClient,
    DiagnosticError,
    InvalidReply,
    UnsupportedPid,
    decode_rpm,
)


class TranscriptStream:
    """Independent wire fixtures, with one reply per write and a separate prompt chunk."""

    def __init__(self, replies: Iterable[bytes]) -> None:
        self.replies = iter(replies)
        self.writes: list[bytes] = []
        self.chunks: list[bytes] = []

    async def write(self, data: bytes) -> None:
        assert not self.chunks
        self.writes.append(data)
        self.chunks.extend([next(self.replies), b">"])

    async def read(self) -> bytes:
        return self.chunks.pop(0)


@pytest.mark.parametrize(
    ("raw", "rpm"),
    [
        (b"\x00\x00", 0.0),
        (b"\x1a\xf8", 1726.0),
        (b"\xff\xff", 16383.75),
    ],
)
def test_rpm_units(raw: bytes, rpm: float) -> None:
    assert decode_rpm(raw) == rpm


def test_discovery_follows_continuation_and_keeps_data_bits_in_order() -> None:
    stream = TranscriptStream([b"0100\r41 00 80 10 00 01\r", b"412080000002\r", b"410c1af8\r"])
    client = DiagnosticClient(stream)
    assert asyncio.run(client.discover()) == {1, RPM, 0x21, 0x3F}
    assert asyncio.run(client.read_rpm()) == 1726.0
    assert stream.writes == [b"0100\r", b"0120\r", b"010C\r"]


def test_discovery_required_and_missing_pid_never_polled() -> None:
    stream = TranscriptStream([b"41 00 00 08 00 00\r"])
    client = DiagnosticClient(stream)
    with pytest.raises(DiagnosticError, match="discover"):
        asyncio.run(client.read_rpm())
    assert asyncio.run(client.discover()) == {0x0D}
    with pytest.raises(UnsupportedPid):
        asyncio.run(client.read_rpm())
    assert stream.writes == [b"0100\r"]


@pytest.mark.parametrize(
    "reply",
    [
        b"41 0C FF\r",
        b"41 0C 00 01 02\r",
        b"41 0C ZZ FF\r",
        b"41 0D 01 02\r",
        b"42 0C 01 02\r",
        b"41 0C 01 02\r41 0C 12 34\r",
    ],
)
def test_corrupt_or_ambiguous_rpm_reply_is_rejected(reply: bytes) -> None:
    stream = TranscriptStream([b"410000100000\r", reply, b"410c0001\r"])
    client = DiagnosticClient(stream)
    asyncio.run(client.discover())
    with pytest.raises(InvalidReply):
        asyncio.run(client.read_rpm())
    assert asyncio.run(client.read_rpm()) == 0.25


@pytest.mark.parametrize("page_reply", [b"NO DATA\r", b"41 20 80 00\r"])
def test_failed_rediscovery_invalidates_previous_capabilities(page_reply: bytes) -> None:
    stream = TranscriptStream([b"410000100000\r", b"410000100001\r", page_reply])
    client = DiagnosticClient(stream)
    asyncio.run(client.discover())
    with pytest.raises(DiagnosticError):
        asyncio.run(client.discover())
    with pytest.raises(DiagnosticError, match="discover"):
        asyncio.run(client.read_rpm())
    assert stream.writes == [b"0100\r", b"0100\r", b"0120\r"]


@pytest.mark.parametrize("pid", [0x02, 0xFE, 0x100, -1, False])
def test_final_boundary_rejects_non_allowlisted_arguments_without_writing(pid: int) -> None:
    stream = TranscriptStream([])
    with pytest.raises(ValueError, match="allowlist"):
        asyncio.run(DiagnosticClient(stream)._exchange(pid))
    assert stream.writes == []


def test_loss_of_framing_disables_subsequent_writes() -> None:
    stream = TranscriptStream([b"410000100000\r>extra"])
    client = DiagnosticClient(stream)
    with pytest.raises(DiagnosticError, match="following prompt"):
        asyncio.run(client.discover())
    with pytest.raises(DiagnosticError, match="lost framing"):
        asyncio.run(client.discover())
    assert stream.writes == [b"0100\r"]


@pytest.mark.parametrize("command", [b"04\r", b"010C\r04\r", b"ATSH7DF\r", b"\r", b"22FFFF\r"])
def test_unreviewed_wire_commands_cannot_reach_transport(command: bytes) -> None:
    stream = TranscriptStream([])
    with pytest.raises(ValueError, match="allowlist"):
        asyncio.run(DiagnosticClient(stream)._command(command))
    assert stream.writes == []
