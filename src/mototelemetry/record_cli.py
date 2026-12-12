"""Start a local recording. Physical endpoints must be explicitly selected."""

import argparse
import asyncio
import sqlite3
import sys
import tomllib
from functools import partial
from pathlib import Path

from .acquisition import PollPlan, Recorder, Unavailable
from .clock import Clock, VirtualClock
from .signals import PID_BY_NAME
from .simulation import RideECU
from .transports import (
    Connector,
    cx_connection,
    serial_connection,
    simulation_connection,
    tcp_connection,
)


def load_plan(path: Path | None) -> PollPlan:
    if path is None:
        return PollPlan()
    with path.open("rb") as file:
        config = tomllib.load(file)
    if config.keys() - {"rates_hz", "stored_dtcs", "stoichiometric_afr"}:
        raise ValueError("unknown polling configuration key")
    rates = config.get("rates_hz")
    dtcs = config.get("stored_dtcs", True)
    afr = config.get("stoichiometric_afr")
    if type(dtcs) is not bool or (afr is not None and type(afr) not in (float, int)):
        raise ValueError("invalid stored_dtcs or stoichiometric_afr")
    if rates is None:
        return PollPlan(stored_dtcs=dtcs, stoichiometric_afr=afr)
    if not isinstance(rates, dict) or rates.keys() - PID_BY_NAME.keys():
        raise ValueError("rates_hz must contain registered request names")
    return PollPlan({PID_BY_NAME[k]: v for k, v in rates.items()}, dtcs, afr)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="mototelemetry record", description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--config", type=Path, help="TOML polling plan")
    parser.add_argument(
        "--polls", type=int, help="number of data requests (excludes discovery/DTCs)"
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--simulate", choices=["reported", "extended"])
    source.add_argument("--cx", metavar="BLE_ID", help="stationary OBDLink CX pilot")
    source.add_argument(
        "--tcp", metavar=("HOST", "PORT"), nargs=2, help="stationary Wi-Fi ELM pilot"
    )
    source.add_argument("--serial", metavar="DEVICE", help="stationary USB/SPP serial pilot")
    parser.add_argument("--baud", type=int, default=38400)
    args = parser.parse_args(argv)
    try:
        plan = load_plan(args.config)
        physical = bool(args.cx or args.tcp or args.serial)
        clock = Clock() if physical else VirtualClock()
        connect: Connector
        if args.cx:
            endpoint = "cx:" + args.cx
            connect = partial(cx_connection, args.cx)
        elif args.tcp:
            host, port = args.tcp[0], int(args.tcp[1])
            if not 1 <= port <= 65535:
                raise ValueError("port out of range")
            endpoint = f"tcp:{host}:{port}"
            connect = partial(tcp_connection, host, port)
        elif args.serial:
            if args.baud <= 0:
                raise ValueError("baud must be positive")
            device = str(Path(args.serial).resolve())
            endpoint = "serial:" + device
            connect = partial(serial_connection, device, args.baud)
        else:
            profile = args.simulate or "reported"
            endpoint = "simulation:" + profile
            ecu = RideECU(clock.now, full=profile == "extended")
            connect = partial(simulation_connection, ecu)
        polls = args.polls if args.polls is not None or physical else 40
        recorder = Recorder(
            connect,
            clock,
            plan,
            source="physical" if physical else "simulation",
            profile=endpoint,
            headers=physical,
        )
        session = asyncio.run(recorder.run(args.database, polls=polls))
        print(session)
    except ModuleNotFoundError as exc:
        parser.exit(2, f"Install the adapter dependencies with uv sync --extra hardware ({exc})\n")
    except (ValueError, RuntimeError, OSError, sqlite3.Error, Unavailable) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        print("Recording stopped.", file=sys.stderr)
