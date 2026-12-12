"""Synthetic stationary idle fixture and in-memory ELM-style byte stream."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from .diagnostics import SUPPORT_PAGES


class ECU(Protocol):
    def respond(self, request: bytes) -> bytes: ...


@dataclass(frozen=True)
class IdleProfile:
    advertise_rpm: bool = True
    corrupt_at_second: int | None = None


PROFILES = {
    "idle-v1": IdleProfile(),
    "missing-rpm-v1": IdleProfile(advertise_rpm=False),
    "corrupt-rpm-v1": IdleProfile(corrupt_at_second=1),
}


class SimulatedECU:
    """One virtual engine. Only the simulation driver advances its clock."""

    def __init__(self, profile: IdleProfile) -> None:
        self._profile = profile
        self.elapsed_seconds = 0

    def tick(self) -> None:
        self.elapsed_seconds += 1

    def respond(self, request: bytes) -> bytes:
        if request == b"0100\r":
            # PID 0C is the twelfth bit from the left. Speed (0D) is absent.
            return b"41 00 00 10 00 00" if self._profile.advertise_rpm else b"41 00 00 00 00 00"
        if request == b"010C\r" and self._profile.advertise_rpm:
            if self.elapsed_seconds == self._profile.corrupt_at_second:
                return b"41 0C 1A"  # One missing RPM byte, with intact adapter framing.
            idle_rpm = (1726, 1718, 1722, 1730)[self.elapsed_seconds % 4]
            encoded = (idle_rpm * 4).to_bytes(2, "big")
            return b"41 0C " + encoded.hex(" ").upper().encode("ascii")
        return b"NO DATA"


class SimulatedAdapter:
    """Echo each command and fragment its reply across reads, including the prompt."""

    def __init__(self, ecu: ECU) -> None:
        self._ecu = ecu
        self._pending = b""

    async def write(self, data: bytes) -> None:
        if self._pending:
            raise RuntimeError("previous response still pending")
        self._pending = data + self._ecu.respond(data) + b"\r>"

    async def read(self) -> bytes:
        chunk, self._pending = self._pending[:5], self._pending[5:]
        return chunk


class RideECU:
    """Deterministic start/idle/acceleration/cruise/deceleration cycle for acquisition."""

    def __init__(self, now: Callable[[], float], *, full: bool = False) -> None:
        self._now = now
        self._start = now()
        self.full = full

    def _data(self) -> dict[int, bytes]:
        seconds = int(self._now() - self._start)
        phase = seconds % 90
        speed = max(0, min(60, (phase - 10) * 2, (90 - phase) * 3))
        throttle = 9 if speed == 0 or phase >= 70 else 64 if phase < 40 else 30
        gear = min(4, 1 + speed // 16) if speed else 0
        rpm = max(1550, round(speed * (0, 199, 135, 100, 80)[gear]))
        values = {
            0x04: bytes([min(255, 32 + throttle * 2)]),
            0x05: bytes([min(133, 64 + seconds // 3)]),
            0x0B: bytes([32 + throttle // 2]),
            0x0D: bytes([speed]),
            0x0F: bytes([68 + min(8, seconds // 20)]),
            0x33: bytes([98]),
        }
        if self.full:
            values.update(
                {
                    0x0C: (rpm * 4).to_bytes(2, "big"),
                    0x0E: b"\x96",
                    0x10: (150 + throttle * 10).to_bytes(2, "big"),
                    0x11: bytes([throttle]),
                    0x13: b"\x03",
                    0x14: b"\x80\xff",
                    0x25: b"\x80\x00\x20\x00",
                    0x1F: min(seconds, 65535).to_bytes(2, "big"),
                    0x42: b"\x36\xb0",
                    0x44: b"\x80\x00",
                    0x46: b"\x40",
                    0x5E: bytes([0, 12 + throttle // 2]),
                    0xA4: bytes([1, gear << 4, 0, 0]),
                }
            )
        return values

    def respond(self, request: bytes) -> bytes:
        if request == b"03\r":
            return b"43 00"
        if len(request) != 5 or request[:2] != b"01" or request[-1:] != b"\r":
            return b"NO DATA"
        try:
            pid = int(request[2:4], 16)
        except ValueError:
            return b"NO DATA"
        values = self._data()
        if pid in SUPPORT_PAGES:
            mask = int(any(key > pid + 32 for key in values))
            for key in values:
                if pid < key < pid + 32:
                    mask |= 1 << (32 - (key - pid))
            data = mask.to_bytes(4, "big")
        elif pid in values:
            data = values[pid]
        else:
            return b"NO DATA"
        return (bytes([0x41, pid]) + data).hex(" ").upper().encode()
