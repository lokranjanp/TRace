"""Host receipt timestamps and deterministic simulated time."""

import asyncio
import time


class Clock:
    def now(self) -> float:
        return time.monotonic()

    def utc_us(self) -> int:
        return time.time_ns() // 1000

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0, seconds))


class VirtualClock(Clock):
    def __init__(self) -> None:
        self._now = 0.0
        self._anchor = super().utc_us()

    def now(self) -> float:
        return self._now

    def utc_us(self) -> int:
        return self._anchor + round(self._now * 1_000_000)

    async def sleep(self, seconds: float) -> None:
        self._now += max(0, seconds)
        await asyncio.sleep(0)
