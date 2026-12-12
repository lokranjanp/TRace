"""Hardware-free transport checks for the optional pilot adapters."""

import asyncio
import os
import pty
from collections.abc import Callable
from typing import Self

import pytest

from mototelemetry.transports import cx_connection, serial_connection


def test_usb_or_spp_serial_byte_stream() -> None:
    pytest.importorskip("serial")
    master, slave = pty.openpty()
    try:

        async def run() -> None:
            async with serial_connection(os.ttyname(slave), 38400) as stream:
                await stream.write(b"0100\r")
                assert (
                    await asyncio.wait_for(asyncio.to_thread(os.read, master, 16), 2) == b"0100\r"
                )
                os.write(master, b"41 00 00 10 00 00\r>")
                assert await asyncio.wait_for(stream.read(), 2) == b"41 00 00 10 00 00\r>"

        asyncio.run(run())
    finally:
        os.close(master)
        os.close(slave)


def test_cx_notification_write_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    bleak = pytest.importorskip("bleak")
    messages: list[bytes] = []
    disconnected: list[bool] = []

    class Client:
        def __init__(
            self, address: str, *, disconnected_callback: Callable[[object], None], timeout: float
        ) -> None:
            assert address == "fixture"

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *args: object) -> None:
            disconnected.append(True)

        async def start_notify(
            self, uuid: str, callback: Callable[[object, bytearray], None]
        ) -> None:
            assert uuid.startswith("0000fff1-")
            self.notify = callback

        async def write_gatt_char(self, uuid: str, data: bytes, *, response: bool) -> None:
            assert uuid.startswith("0000fff2-") and response
            messages.append(data)
            self.notify(None, bytearray(b"41 0C"))
            self.notify(None, bytearray(b" 1A F8\r>"))

    monkeypatch.setattr(bleak, "BleakClient", Client)

    async def run() -> None:
        async with cx_connection("fixture") as stream:
            await stream.write(b"010C\r")
            assert await stream.read() + await stream.read() == b"41 0C 1A F8\r>"

    asyncio.run(run())
    assert messages == [b"010C\r"] and disconnected == [True]
