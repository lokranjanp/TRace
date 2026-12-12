"""Run the hardware-free diagnostic slice and emit JSON Lines."""

import argparse
import asyncio
import json
import sys

from . import record_cli
from .diagnostics import RPM, DiagnosticClient, InvalidReply
from .simulation import PROFILES, SimulatedAdapter, SimulatedECU


async def simulate(profile: str, samples: int) -> None:
    ecu = SimulatedECU(PROFILES[profile])
    client = DiagnosticClient(SimulatedAdapter(ecu))
    supported = await client.discover()
    print(
        json.dumps(
            {
                "source": "simulation",
                "profile": profile,
                "supported_pids": [f"{pid:02X}" for pid in sorted(supported)],
            }
        )
    )
    for _ in range(samples):
        rpm: float | None = None
        quality = "unsupported"
        if RPM in supported:
            try:
                rpm = await client.read_rpm()
                quality = "valid"
            except InvalidReply:
                quality = "invalid_reply"
        print(
            json.dumps(
                {
                    "source": "simulation",
                    "elapsed_s": ecu.elapsed_seconds,
                    "rpm": rpm,
                    "quality": quality,
                }
            )
        )
        ecu.tick()


def main() -> None:
    if sys.argv[1:2] == ["record"]:
        record_cli.main(sys.argv[2:])
        return
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="Use 'mototelemetry record --help' for session acquisition."
    )
    parser.add_argument("--profile", choices=PROFILES, default="idle-v1")
    parser.add_argument("--samples", type=int, default=3)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    asyncio.run(simulate(args.profile, args.samples))
