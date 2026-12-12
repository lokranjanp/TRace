"""Bounded, single-owner polling with rediscovery and explicit data quality."""

import asyncio
import math
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .clock import Clock, VirtualClock
from .diagnostics import DiagnosticClient, DiagnosticError
from .elm import AdapterError, LinkLost, UnexpectedResponder
from .signals import REGISTRY, Field
from .storage import Journal, recording
from .transports import Connector, adapter_lock, exclusive


@dataclass(frozen=True)
class PollPlan:
    # Frequencies are upper bounds per diagnostic request, including multi-field PIDs.
    rates: Mapping[int, float] = field(default_factory=lambda: {pid: 0.1 for pid in REGISTRY})
    stored_dtcs: bool = True
    stoichiometric_afr: float | None = None

    def __post_init__(self) -> None:
        rates = dict(self.rates)
        for pid, hz in rates.items():
            if type(pid) is not int or pid not in REGISTRY:
                raise ValueError("unregistered PID")
            if type(hz) not in (float, int) or not math.isfinite(hz) or not 0.000001 <= hz <= 1:
                raise ValueError("poll frequencies must be between 0.000001 and 1 Hz")
        if type(self.stored_dtcs) is not bool:
            raise ValueError("stored_dtcs must be true or false")
        if self.stoichiometric_afr is not None and not (
            type(self.stoichiometric_afr) in (int, float)
            and math.isfinite(self.stoichiometric_afr)
            and 0 < self.stoichiometric_afr < 100
        ):
            raise ValueError("invalid stoichiometric AFR")
        object.__setattr__(self, "rates", MappingProxyType(rates))

    def snapshot(self) -> dict[str, object]:
        return {
            "rates_hz": {f"{k:02X}": v for k, v in self.rates.items()},
            "stored_dtcs": self.stored_dtcs,
            "stoichiometric_afr": self.stoichiometric_afr,
            "aggregate_limit_hz": 1,
            "schema_version": 1,
        }


class Unavailable(DiagnosticError):
    """Connection retries exhausted."""


class Recorder:
    def __init__(
        self,
        connect: Connector,
        clock: Clock,
        plan: PollPlan,
        *,
        source: str,
        profile: str,
        headers: bool,
    ) -> None:
        if source not in ("simulation", "physical") or (source == "physical" and not headers):
            raise ValueError("physical acquisition requires engine CAN headers")
        if source == "physical" and isinstance(clock, VirtualClock):
            raise ValueError("physical acquisition requires a real monotonic clock")
        self.connect, self.clock, self.plan = connect, clock, plan
        self.source, self.profile, self.headers = source, profile, headers
        self._next_write = float("-inf")

    async def run(self, path: Path, *, polls: int | None = None) -> str:
        """Run until cancelled, no channels are available, or the poll budget is used."""
        if polls is not None and polls < 1:
            raise ValueError("polls must be positive")
        config = self.plan.snapshot()
        config.update(
            responder="7E8" if self.headers else "simulated_engine",
            protocol="ISO 15765-4 11/500" if self.headers else "simulated ELM",
            headers=self.headers,
        )
        owner = (
            exclusive(adapter_lock(self.profile)) if self.source == "physical" else nullcontext()
        )
        with owner, recording(path, self.clock, self.source, self.profile, config) as journal:
            await self._run(journal, polls)
            return journal.session_id

    async def _run(self, journal: Journal, polls: int | None) -> None:
        async def pace() -> None:
            await self.clock.sleep(self._next_write - self.clock.now())
            self._next_write = self.clock.now() + 1
            journal.sent_us = journal.elapsed_us()

        count = 0
        retries = 0
        while polls is None or count < polls:
            journal.epoch += 1
            journal.event("connecting")
            try:
                async with self.connect() as stream:
                    client = DiagnosticClient(
                        stream,
                        headers=self.headers,
                        before_write=pace,
                        on_exchange=journal.exchange,
                    )
                    await client.initialize()
                    supported = await client.discover()
                    journal.capabilities(supported, set(self.plan.rates))
                    journal.event("discovered", sorted(supported))
                    if self.plan.stored_dtcs:
                        await self._snapshot(client, journal)

                    due = {p: self.clock.now() for p in sorted(supported & self.plan.rates.keys())}
                    if not due:
                        journal.event("no_supported_channels")
                        return
                    failures = 0
                    prior_fuel: tuple[float, float, int] | None = None
                    while polls is None or count < polls:
                        pid = min(due, key=due.__getitem__)
                        await self.clock.sleep(due[pid] - self.clock.now())
                        count += 1
                        try:
                            prior_fuel = await self._poll_one(client, journal, pid, prior_fuel)
                        except (DiagnosticError, OSError) as exc:
                            failures += 1
                            if pid == 0x5E:
                                prior_fuel = None
                            if (
                                isinstance(
                                    exc, (LinkLost, UnexpectedResponder, AdapterError, OSError)
                                )
                                or failures >= 3
                            ):
                                raise
                        else:
                            retries = failures = 0
                        due[pid] = self.clock.now() + 1 / self.plan.rates[pid]
                    return
            except (DiagnosticError, OSError) as exc:
                journal.event("disconnected", {"quality": quality_of(exc), "detail": str(exc)})
                if isinstance(exc, (UnexpectedResponder, AdapterError)):
                    journal.event("suspended", str(exc))
                    raise Unavailable(str(exc)) from exc
                if polls is not None and count >= polls:
                    return
                if retries == 5:
                    journal.event("suspended")
                    raise Unavailable("connection retries exhausted") from exc
                await self.clock.sleep(2**retries)
                retries += 1

    async def _snapshot(self, client: DiagnosticClient, journal: Journal) -> None:
        previous = journal.exchange_id
        try:
            codes = await client.stored_codes()
        except (DiagnosticError, OSError, asyncio.CancelledError) as exc:
            if journal.exchange_id != previous:
                journal.codes(None, quality_of(exc))
            if isinstance(
                exc, (LinkLost, UnexpectedResponder, AdapterError, OSError, asyncio.CancelledError)
            ):
                raise
        else:
            journal.codes(codes, "valid")

    async def _poll_one(
        self,
        client: DiagnosticClient,
        journal: Journal,
        pid: int,
        prior_fuel: tuple[float, float, int] | None,
    ) -> tuple[float, float, int] | None:
        previous = journal.exchange_id
        fields = REGISTRY[pid].fields
        try:
            values = await client.read(pid)
        except (DiagnosticError, OSError, asyncio.CancelledError) as exc:
            # Cancellation while waiting for a time slot has no exchange to annotate.
            if journal.exchange_id != previous:
                with journal.db:
                    for signal in fields:
                        journal.sample(signal, None, quality_of(exc))
            raise

        with journal.db:
            for signal, value in zip(fields, values, strict=True):
                journal.sample(
                    signal, value, "valid" if value is not None else "unavailable_subfield"
                )
                self._afr(journal, signal, value)
            if pid == 0x5E and values[0] is not None:
                return self._fuel(journal, values[0], prior_fuel)
        return prior_fuel

    def _afr(self, journal: Journal, signal: Field, value: float | None) -> None:
        if (
            self.plan.stoichiometric_afr is not None
            and signal.name.startswith("o2_slot_")
            and signal.name.endswith("_lambda")
            and value is not None
        ):
            derived = Field(
                signal.name.removesuffix("_lambda") + "_afr", "g/g", origin="application_calculated"
            )
            journal.sample(derived, value * self.plan.stoichiometric_afr, "valid")

    def _fuel(
        self, journal: Journal, rate: float, prior: tuple[float, float, int] | None
    ) -> tuple[float, float, int]:
        now = journal.received_us / 1e6
        volume = None
        if prior and 0 < now - prior[0] <= 2.5 / self.plan.rates[0x5E]:
            volume = (rate + prior[1]) / 2 * (now - prior[0]) / 3600
        journal.sample(
            Field("fuel_interval", "L", origin="application_calculated"),
            volume,
            "valid" if volume is not None else "insufficient_coverage",
            prior[2] if prior else None,
        )
        return now, rate, journal.exchange_id


def quality_of(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return exc.quality if isinstance(exc, DiagnosticError) else "transport_error"
