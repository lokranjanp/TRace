"""Exclusive session transports. Physical adapters use fixed, engine-only ELM setup."""

import asyncio
import hashlib
import os
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager, contextmanager
from pathlib import Path

from .diagnostics import ByteStream
from .elm import LinkLost
from .simulation import ECU, SimulatedAdapter

Connector = Callable[[], AbstractAsyncContextManager[ByteStream]]


@contextmanager
def exclusive(path: Path) -> Iterator[None]:
    # The recorder host targets macOS and Linux. A persistent lock file avoids unlink races.
    import fcntl

    with path.open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"recorder already owns {path}") from exc
        yield


def adapter_lock(endpoint: str) -> Path:
    key = hashlib.sha256(endpoint.encode()).hexdigest()
    return Path(tempfile.gettempdir()) / f"mototelemetry-{os.getuid()}-{key}.lock"


@asynccontextmanager
async def simulation_connection(ecu: ECU) -> AsyncIterator[ByteStream]:
    yield SimulatedAdapter(ecu)


class StreamAdapter:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    async def write(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def read(self) -> bytes:
        return await self.reader.read(1024)


@asynccontextmanager
async def tcp_connection(host: str, port: int) -> AsyncIterator[ByteStream]:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 8)
    try:
        yield StreamAdapter(reader, writer)
    finally:
        writer.close()
        await asyncio.wait_for(writer.wait_closed(), 3)


@asynccontextmanager
async def serial_connection(port: str, baudrate: int) -> AsyncIterator[ByteStream]:
    from serial import Serial

    # Short bounded reads also bound cancellation latency during shutdown.
    device = Serial(port, baudrate=baudrate, timeout=0.1, write_timeout=1, exclusive=True)

    class SerialAdapter:
        async def read(self) -> bytes:
            while True:
                chunk = await asyncio.to_thread(device.read, max(1, min(device.in_waiting, 1024)))
                if chunk:
                    return bytes(chunk)

        async def write(self, data: bytes) -> None:
            if await asyncio.to_thread(device.write, data) != len(data):
                raise LinkLost("short serial write")

    try:
        yield SerialAdapter()
    finally:
        device.close()


@asynccontextmanager
async def cx_connection(address: str) -> AsyncIterator[ByteStream]:
    from bleak import BleakClient
    from bleak.backends.characteristic import BleakGATTCharacteristic
    from bleak.exc import BleakError

    rx = "0000fff1-0000-1000-8000-00805f9b34fb"
    tx = "0000fff2-0000-1000-8000-00805f9b34fb"
    chunks: asyncio.Queue[bytes] = asyncio.Queue(maxsize=128)
    failed = False

    def deliver(data: bytes) -> None:
        nonlocal failed
        if failed:
            return
        if not data or chunks.full():
            failed = True
            while not chunks.empty():
                chunks.get_nowait()
            chunks.put_nowait(b"")
        else:
            chunks.put_nowait(data)

    def received(_: BleakGATTCharacteristic, data: bytearray) -> None:
        deliver(bytes(data))

    client = BleakClient(address, disconnected_callback=lambda _: deliver(b""), timeout=10)

    class CXAdapter:
        async def read(self) -> bytes:
            return await chunks.get()

        async def write(self, data: bytes) -> None:
            try:
                await client.write_gatt_char(tx, data, response=True)
            except BleakError as exc:
                raise LinkLost(str(exc)) from exc

    try:
        async with client:
            await client.start_notify(rx, received)
            yield CXAdapter()
    except BleakError as exc:
        raise LinkLost(str(exc)) from exc


@asynccontextmanager
async def replay_connection(path: Path, session_id: str, epoch: int) -> AsyncIterator[ByteStream]:
    """Replay one recorded epoch's raw replies, requiring the original request order."""
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = iter(
            db.execute(
                "SELECT tx,rx FROM exchange WHERE session_id=? AND epoch=? ORDER BY id",
                (session_id, epoch),
            )
        )

        class ReplayAdapter:
            pending = b""

            async def write(self, data: bytes) -> None:
                row = next(rows, None)
                if self.pending or row is None or row[0] != data:
                    raise LinkLost("request differs from recorded transcript")
                self.pending = bytes(row[1])

            async def read(self) -> bytes:
                chunk, self.pending = self.pending[:64], self.pending[64:]
                return chunk

        yield ReplayAdapter()
