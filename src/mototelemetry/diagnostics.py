"""Serialized, allowlisted emissions diagnostics for a single engine responder."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Protocol

from .elm import (
    AdapterError,
    DiagnosticError,
    InvalidReply,
    LinkLost,
    NegativeResponse,
    NoData,
    can_payload,
    dtc_codes,
    from_hex,
)
from .signals import REGISTRY

__all__ = [
    "RPM",
    "SUPPORT_PAGES",
    "ByteStream",
    "DiagnosticClient",
    "DiagnosticError",
    "InvalidReply",
    "UnsupportedPid",
    "decode_rpm",
]


class UnsupportedPid(DiagnosticError):
    quality = "unsupported"


class ByteStream(Protocol):
    async def write(self, data: bytes) -> None: ...
    async def read(self) -> bytes: ...


RPM = 0x0C
SUPPORT_PAGES = range(0, 256, 32)
# Configure the adapter locally, force 11/500 and physical engine addressing.
# Require an OK for every command before sending any vehicle request.
SETUP = (
    b"ATD\r",
    b"ATE0\r",
    b"ATL0\r",
    b"ATS1\r",
    b"ATH1\r",
    b"ATD0\r",
    b"ATSP6\r",
    b"ATCAF1\r",
    b"ATCFC1\r",
    b"ATSH7E0\r",
)
READS = frozenset(f"01{pid:02X}\r".encode() for pid in (*REGISTRY, *SUPPORT_PAGES)) | {b"03\r"}


def decode_rpm(payload: bytes) -> float:
    if len(payload) != 2:
        raise InvalidReply("RPM requires exactly two data bytes")
    return int.from_bytes(payload, "big") / 4


class DiagnosticClient:
    """Own one stream per connection. Headerless mode is for simulation fixtures."""

    def __init__(
        self,
        stream: ByteStream,
        *,
        headers: bool = False,
        before_write: Callable[[], Awaitable[None]] | None = None,
        on_exchange: Callable[[bytes, bytes, str], None] | None = None,
    ) -> None:
        self._stream = stream
        self._headers = headers
        self._before_write = before_write
        self._on_exchange = on_exchange
        self._lock = asyncio.Lock()
        self._supported: frozenset[int] | None = None
        self._usable = True
        self._configured = not headers

    async def initialize(self) -> None:
        if self._headers:
            async with self._lock:
                self._supported = None
                self._configured = False
                for command in SETUP:
                    if await self._command(command) != [b"OK"]:
                        raise LinkLost("adapter rejected fixed CAN initialization")
                self._configured = True

    async def _command(self, request: bytes) -> list[bytes]:
        if request in SETUP and (self._configured or not self._headers):
            raise ValueError("setup command outside adapter initialization")
        if request not in SETUP and (request not in READS or not self._configured):
            raise ValueError("command outside the active read allowlist")
        if request in READS:
            pid = int(request[2:4], 16) if request.startswith(b"01") else None
            if pid not in SUPPORT_PAGES and (
                self._supported is None or (pid is not None and pid not in self._supported)
            ):
                raise UnsupportedPid("read requires successful capability discovery")
        if not self._usable:
            raise LinkLost("stream lost framing; open a new connection")
        if self._before_write:
            await self._before_write()
        self._usable = False
        reply = bytearray()
        status = "incomplete"
        try:
            async with asyncio.timeout(3):
                await self._stream.write(request)
                while b">" not in reply:
                    chunk = await self._stream.read()
                    if not chunk:
                        raise LinkLost("stream ended before prompt")
                    reply.extend(chunk[: 8193 - len(reply)])
                    if len(reply) > 8192:
                        status = "truncated"
                        raise LinkLost("reply exceeds size limit")
            if reply.index(b">") != len(reply) - 1:
                raise LinkLost("unexpected bytes following prompt")
            self._usable = True
            lines = [line.strip() for line in bytes(reply[:-1]).splitlines() if line.strip()]
            if lines and lines[0] == request.rstrip():
                lines.pop(0)
            status = "framed"
            return lines
        finally:
            if self._on_exchange:
                self._on_exchange(request, bytes(reply), status)

    async def _response(self, request: bytes, prefix: bytes) -> bytes:
        lines = await self._command(request)
        if lines == [b"NO DATA"]:
            raise NoData("adapter returned NO DATA")
        if any(
            line
            in {
                b"CAN ERROR",
                b"BUS ERROR",
                b"STOPPED",
                b"?",
                b"UNABLE TO CONNECT",
                b"BUFFER FULL",
                b"BUS BUSY",
            }
            for line in lines
        ):
            raise AdapterError("adapter reported " + repr(lines))
        if self._headers:
            data = can_payload(lines)
        elif len(lines) == 1:
            data = from_hex(lines[0])
        else:
            raise InvalidReply("expected one engine response")
        if len(data) == 3 and data[:2] == bytes((0x7F, prefix[0] - 0x40)):
            raise NegativeResponse(f"negative diagnostic reply {data.hex()}")
        if not data.startswith(prefix):
            raise InvalidReply("unexpected service or PID in response")
        return data[len(prefix) :]

    async def _exchange(self, pid: int) -> bytes:
        if type(pid) is not int or (pid not in REGISTRY and pid not in SUPPORT_PAGES):
            raise ValueError("PID outside the read allowlist")
        return await self._response(f"01{pid:02X}\r".encode(), bytes((0x41, pid)))

    async def discover(self) -> frozenset[int]:
        async with self._lock:
            self._supported = None
            supported: set[int] = set()
            for page in SUPPORT_PAGES:
                payload = await self._exchange(page)
                if len(payload) != 4:
                    raise InvalidReply("capability mask requires exactly four bytes")
                mask = int.from_bytes(payload, "big")
                supported.update(page + i for i in range(1, 32) if mask & (1 << (32 - i)))
                if not mask & 1:
                    break
                if page == 0xE0:
                    raise InvalidReply("continuation beyond the PID address space")
            self._supported = frozenset(supported)
            return self._supported

    async def read(self, pid: int) -> tuple[float | None, ...]:
        async with self._lock:
            if self._supported is None:
                raise DiagnosticError("discover supported PIDs before reading")
            if type(pid) is not int or pid not in REGISTRY or pid not in self._supported:
                raise UnsupportedPid("PID unknown or not advertised")
            data = await self._exchange(pid)
            spec = REGISTRY[pid]
            if len(data) != spec.size:
                raise InvalidReply(f"PID {pid:02X} requires {spec.size} data bytes")
            return tuple(field.decode(data) for field in spec.fields)

    async def read_rpm(self) -> float:
        (rpm,) = await self.read(RPM)
        assert rpm is not None
        return rpm

    async def stored_codes(self) -> tuple[str, ...]:
        async with self._lock:
            if self._supported is None:
                raise DiagnosticError("discover the engine before reading stored codes")
            return dtc_codes(await self._response(b"03\r", b"\x43"))
