import asyncio
import json
import subprocess

import pytest

from mototelemetry.diagnostics import DiagnosticClient, UnsupportedPid
from mototelemetry.simulation import PROFILES, SimulatedAdapter, SimulatedECU


def test_simulator_does_not_service_unimplemented_commands() -> None:
    ecu = SimulatedECU(PROFILES["idle-v1"])
    for command in [b"010D\r", b"04\r", b"010C\r04\r"]:
        assert ecu.respond(command) == b"NO DATA"


def test_simulated_missing_pid_through_client() -> None:
    ecu = SimulatedECU(PROFILES["missing-rpm-v1"])
    client = DiagnosticClient(SimulatedAdapter(ecu))
    assert asyncio.run(client.discover()) == set()
    with pytest.raises(UnsupportedPid):
        asyncio.run(client.read_rpm())


@pytest.mark.parametrize(
    ("profile", "expected", "quality"),
    [
        ("idle-v1", [1726, 1718, 1722], ["valid"] * 3),
        ("missing-rpm-v1", [None] * 3, ["unsupported"] * 3),
        ("corrupt-rpm-v1", [1726, None, 1722], ["valid", "invalid_reply", "valid"]),
    ],
)
def test_installed_cli_runs_deterministic_discovery_and_sampling(
    profile: str,
    expected: list[int | None],
    quality: list[str],
) -> None:
    command = ["mototelemetry", "--profile", profile, "--samples", "3"]
    output = subprocess.check_output(command)
    assert subprocess.check_output(command) == output
    discovery, *samples = map(json.loads, output.splitlines())
    assert discovery == {
        "source": "simulation",
        "profile": profile,
        "supported_pids": [] if profile == "missing-rpm-v1" else ["0C"],
    }
    assert [row["rpm"] for row in samples] == expected
    assert [row["quality"] for row in samples] == quality
    assert [row["elapsed_s"] for row in samples] == [0, 1, 2]
    assert all(row["source"] == "simulation" for row in samples)
