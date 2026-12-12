import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from functools import partial
from itertools import pairwise
from pathlib import Path

import pytest

from mototelemetry.acquisition import PollPlan, Recorder, Unavailable
from mototelemetry.clock import VirtualClock
from mototelemetry.diagnostics import ByteStream
from mototelemetry.elm import InvalidReply, can_payload, dtc_codes
from mototelemetry.record_cli import load_plan
from mototelemetry.signals import REGISTRY
from mototelemetry.simulation import RideECU
from mototelemetry.storage import recording
from mototelemetry.transports import simulation_connection, tcp_connection


@pytest.mark.parametrize(
    ("pid", "hex_data", "expected"),
    [
        (0x04, "FF", (100.0,)),
        (0x05, "00", (-40,)),
        (0x0B, "64", (100,)),
        (0x0D, "00", (0,)),
        (0x0E, "00", (-64,)),
        (0x0F, "60", (56,)),
        (0x10, "0100", (2.56,)),
        (0x11, "FF", (100,)),
        (0x1F, "1234", (4660,)),
        (0x33, "60", (96,)),
        (0x42, "36B0", (14.0,)),
        (0x44, "8000", (1,)),
        (0x46, "40", (24,)),
        (0x5E, "0064", (5,)),
        (0x14, "80FF", (0.64, None)),
        (0x2B, "8000A000", (1, 5)),
        (0x34, "C0004000", (1.5, -64)),
        (0xA4, "03400410", (4, 1.04)),
        (0xA4, "00000000", (None, None)),
    ],
)
def test_standard_decoder_vectors(
    pid: int, hex_data: str, expected: tuple[float | None, ...]
) -> None:
    data = bytes.fromhex(hex_data)
    assert len(data) == REGISTRY[pid].size
    for signal, wanted in zip(REGISTRY[pid].fields, expected, strict=True):
        assert signal.decode(data) == (pytest.approx(wanted) if wanted is not None else None)


@pytest.mark.parametrize(
    "lines",
    [
        [b"7E9 04 41 0C 1A F8"],
        [b"7E8 04 41 0C"],
        [b"7E8 02 43 00", b"7E9 02 43 00"],
        [b"7E8 10 0A 43 04 04 20 01 33"],
        [b"7E8 10 0A 43 04 04 20 01 33", b"7E8 22 00 01 40 20"],
    ],
)
def test_rejects_wrong_responder_and_bad_frames(lines: list[bytes]) -> None:
    with pytest.raises(InvalidReply):
        can_payload(lines)


def test_elm_tcp_recorder_over_loopback(tmp_path: Path) -> None:
    requests: list[bytes] = []
    setup = [
        b"ATD",
        b"ATE0",
        b"ATL0",
        b"ATS1",
        b"ATH1",
        b"ATD0",
        b"ATSP6",
        b"ATCAF1",
        b"ATCFC1",
        b"ATSH7E0",
    ]

    async def adapter(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        replies = {
            b"0100": b"7E8 06 41 00 00 10 00 00",
            b"03": b"7E8 10 0A 43 04 04 20 01 33\r7E8 21 C1 01 40 20 00 00 00",
            b"010C": b"7E8 04 41 0C 1A F8 00 00 00",
        }
        try:
            while True:
                request = (await reader.readuntil(b"\r"))[:-1]
                requests.append(request)
                writer.write(b"OK" if request in setup else replies[request])
                writer.write(b"\r>")
                await writer.drain()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
            await writer.wait_closed()

    path = tmp_path / "session.db"

    async def run() -> None:
        server = await asyncio.start_server(adapter, "127.0.0.1", 0)
        async with server:
            port = server.sockets[0].getsockname()[1]
            recorder = Recorder(
                partial(tcp_connection, "127.0.0.1", port),
                VirtualClock(),
                PollPlan({0x0C: 1}),
                source="simulation",
                profile="tcp-fixture",
                headers=True,
            )
            await recorder.run(path, polls=2)

    asyncio.run(run())
    assert requests == [*setup, b"0100", b"03", b"010C", b"010C"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select value from sample").fetchall() == [(1726.0,)] * 2
        codes, quality = db.execute("select codes,quality from dtc_snapshot").fetchone()
        assert json.loads(codes) == ["P0420", "P0133", "U0101", "C0020"]
        assert quality == "valid"
        stamps = [r[0] for r in db.execute("select sent_us from exchange order by id")]
        assert all(b - a >= 1_000_000 for a, b in pairwise(stamps))


def test_reconnect_changes_mask_and_keeps_failed_raw_reply(tmp_path: Path) -> None:
    class Link:
        def __init__(self, epoch: int) -> None:
            self.epoch = epoch
            self.rx = b""

        async def write(self, data: bytes) -> None:
            writes.append((self.epoch, data))
            if data == b"0100\r":
                self.rx = b"410000100000\r>" if self.epoch == 1 else b"410000080000\r>"
            elif data == b"010C\r":
                self.rx = b"41 0C"
            elif data == b"010D\r":
                self.rx = b"410D00\r>"
            else:
                pytest.fail("unadvertised request")

        async def read(self) -> bytes:
            chunk, self.rx = self.rx, b""
            return chunk

    writes: list[tuple[int, bytes]] = []
    closed: list[int] = []

    @asynccontextmanager
    async def connect() -> AsyncIterator[ByteStream]:
        epoch = len(closed) + 1
        try:
            yield Link(epoch)
        finally:
            closed.append(epoch)

    recorder = Recorder(
        connect,
        VirtualClock(),
        PollPlan({12: 1, 13: 1}, False),
        source="simulation",
        profile="intermittent",
        headers=False,
    )
    path = tmp_path / "reconnect.db"
    asyncio.run(recorder.run(path, polls=2))
    assert closed == [1, 2]
    assert writes == [(1, b"0100\r"), (1, b"010C\r"), (2, b"0100\r"), (2, b"010D\r")]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "select channel,value,quality,rx from sample join exchange on exchange_id=id order by id"
        ).fetchall() == [
            ("rpm", None, "disconnected", b"41 0C"),
            ("speed", 0, "valid", b"410D00\r>"),
        ]
        assert db.execute(
            "select epoch,advertised from capability where pid=12 order by epoch"
        ).fetchall() == [(1, 1), (2, 0)]


def test_persistent_connection_failure_is_bounded(tmp_path: Path) -> None:
    @asynccontextmanager
    async def connect() -> AsyncIterator[ByteStream]:
        raise ConnectionError("offline")
        yield

    clock = VirtualClock()
    recorder = Recorder(
        connect, clock, PollPlan(), source="simulation", profile="offline", headers=False
    )
    path = tmp_path / "failed.db"
    with pytest.raises(Unavailable):
        asyncio.run(recorder.run(path))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select status from session").fetchone() == ("failed",)
        assert db.execute("select count(*) from event where kind='connecting'").fetchone() == (6,)
    assert clock.now() == 31


def test_extended_profile_derivations_and_recovery(tmp_path: Path) -> None:
    clock = VirtualClock()
    path = tmp_path / "extended.db"
    plan = PollPlan({0x25: 0.25, 0x5E: 0.25, 0x34: 1}, stoichiometric_afr=14.2)
    recorder = Recorder(
        partial(simulation_connection, RideECU(clock.now, full=True)),
        clock,
        plan,
        source="simulation",
        profile="extended",
        headers=False,
    )
    session = asyncio.run(recorder.run(path, polls=6))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "select distinct value,derivation from sample where channel like '%_afr'"
        ).fetchall() == [(14.2, "application_calculated")]
        assert db.execute(
            "select value from sample where channel='fuel_interval' order by exchange_id limit 1"
        ).fetchone() == (None,)
        assert db.execute(
            "select count(*) from sample where channel='fuel_interval' and prior_exchange_id is not null and value>0"
        ).fetchone() == (2,)
        assert db.execute("select advertised from capability where pid=52").fetchone() == (0,)
        assert db.execute("select codes from dtc_snapshot").fetchone() == ("[]",)
        db.execute("update session set status='recording',ended_utc_us=NULL")
        db.commit()
    with (
        recording(path, clock, "simulation", "next", {}),
        pytest.raises(RuntimeError, match="already owns"),
        recording(path, clock, "simulation", "concurrent", {}),
    ):
        pytest.fail()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select status from session where id=?", (session,)).fetchone() == (
            "interrupted",
        )


def test_toml_plan_is_an_allowlist(tmp_path: Path) -> None:
    path = tmp_path / "plan.toml"
    path.write_text("[rates_hz]\nspeed=0.4\n")
    assert dict(load_plan(path).rates) == {13: 0.4}
    for text in (
        "[rates_hz]\nspeed=100",
        "[rates_hz]\nrpm=nan",
        "[rates_hz]\nAT=0.1",
        "header='7DF'",
        "stored_dtcs='yes'",
    ):
        path.write_text(text)
        with pytest.raises(ValueError):
            load_plan(path)


def test_invalid_dtc_count_rejected() -> None:
    with pytest.raises(InvalidReply):
        dtc_codes(b"\x02\x01\x01")


def test_raw_replay_and_clock_jump(tmp_path: Path) -> None:
    from mototelemetry.diagnostics import DiagnosticClient
    from mototelemetry.transports import replay_connection

    class JumpClock(VirtualClock):
        def utc_us(self) -> int:
            return super().utc_us() - (4_000_000 if self.now() >= 2 else 0)

    clock = JumpClock()
    path = tmp_path / "jump.sqlite"
    recorder = Recorder(
        partial(simulation_connection, RideECU(clock.now)),
        clock,
        PollPlan({13: 1}),
        source="simulation",
        profile="clock-step",
        headers=False,
    )
    session = asyncio.run(recorder.run(path, polls=2))

    async def replay() -> None:
        async with replay_connection(path, session, 1) as stream:
            client = DiagnosticClient(stream)
            assert await client.discover() == {4, 5, 11, 13, 15, 51}
            assert await client.stored_codes() == ()
            assert await client.read(13) == (0,)
            assert await client.read(13) == (0,)

    asyncio.run(replay())
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select count(*) from event where kind='clock_step'").fetchone() == (1,)
        stamps = db.execute("select received_us,utc_us from exchange order by id").fetchall()
        assert all(a[0] <= b[0] for a, b in pairwise(stamps))
        assert any(a[1] > b[1] for a, b in pairwise(stamps))


def test_cancel_closes_connection_and_preserves_partial_transaction(tmp_path: Path) -> None:
    waiting = asyncio.Event()
    released = asyncio.Event()

    class Stalled:
        async def write(self, data: bytes) -> None:
            assert data == b"0100\r"

        async def read(self) -> bytes:
            waiting.set()
            await asyncio.Future[None]()
            return b""

    @asynccontextmanager
    async def connect() -> AsyncIterator[ByteStream]:
        try:
            yield Stalled()
        finally:
            released.set()

    path = tmp_path / "cancel.sqlite"

    async def run() -> None:
        recorder = Recorder(
            connect, VirtualClock(), PollPlan(), source="simulation", profile="stall", headers=False
        )
        task = asyncio.create_task(recorder.run(path))
        await waiting.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert released.is_set()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select status from session").fetchone() == ("stopped",)
        assert db.execute("select tx,framing from exchange").fetchone() == (b"0100\r", "incomplete")


@pytest.mark.parametrize(
    "reply,quality",
    [(b"NO DATA", "no_data"), (b"7F 03 11", "negative_response"), (b"43 01", "invalid_reply")],
)
def test_failed_code_snapshot_has_unknown_count(tmp_path: Path, reply: bytes, quality: str) -> None:
    clock = VirtualClock()

    class MissingCodes(RideECU):
        def respond(self, request: bytes) -> bytes:
            return reply if request == b"03\r" else super().respond(request)

    recorder = Recorder(
        partial(simulation_connection, MissingCodes(clock.now)),
        clock,
        PollPlan({13: 1}),
        source="simulation",
        profile="codes",
        headers=False,
    )
    path = tmp_path / "codes.db"
    asyncio.run(recorder.run(path, polls=1))
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select codes,quality from dtc_snapshot").fetchone() == (None, quality)
        assert db.execute("select value from observations").fetchone() == (0,)


def test_cli_records_all_field_reported_channels(tmp_path: Path) -> None:
    import subprocess

    path = tmp_path / "ride.db"
    session = subprocess.check_output(
        ["mototelemetry", "record", "--database", str(path), "--polls", "12"], text=True
    ).strip()
    with closing(sqlite3.connect(path)) as db:
        rows = db.execute(
            "select channel,count(*),source from observations where session_id=? group by channel,source",
            (session,),
        ).fetchall()
        assert {row[0] for row in rows} == {
            "engine_load",
            "coolant_temperature",
            "manifold_pressure",
            "speed",
            "intake_temperature",
            "barometric_pressure",
        }
        assert all(row[1:] == (2, "simulation") for row in rows)
