# Speed 400 telemetry

## Record a ride without hardware

Run the recorder against a simulated ECU that advertises the six channels reported in the Speed 400 field research:

```sh
uv run --locked mototelemetry record --database rides.sqlite --polls 60
```

The command prints a session ID. It uses a virtual clock and writes discovery, request/response bytes, stored-code snapshots, timestamps, units and sample quality to SQLite. Read the resulting samples with:

```sh
sqlite3 -header rides.sqlite 'SELECT elapsed_us,channel,value,unit,quality FROM observations ORDER BY exchange_id LIMIT 10;'
```

Use `--simulate extended` to exercise optional standard PIDs, including RPM, voltage, oxygen sensors, fuel rate and gear. Both profiles produce synthetic data. The [acquisition guide](docs/acquisition.md) covers polling configuration, error recovery, data access and the BLE, serial and Wi-Fi pilot transports.

## Run the original RPM fixture

From the repository root with uv installed, run:

```sh
uv sync --locked
uv run --locked mototelemetry --profile idle-v1 --samples 3
```

The command uses an in-memory ECU and needs no diagnostic hardware. The first JSON Line lists the advertised current-data PIDs. Each following line reports simulated elapsed seconds, RPM and quality. The idle fixture advertises PID `0C` and omits speed (`0D`). At virtual second zero the adapter replies `41 0C 1A F8`, yielding **1,726 rpm**. The clock advances one second per sample without waiting in real time.

Use `missing-rpm-v1` for an empty mask or `corrupt-rpm-v1` for a truncated RPM payload at second one. The former skips the RPM request and returns null with quality `unsupported`. The latter emits null with quality `invalid_reply` and resumes at the next complete sample. These versioned synthetic fixtures represent a single engine responder with adapter headers off. Their idle values are test inputs.

The RPM fixture keeps its original output format. The recorder uses the same diagnostic client with the reviewed service 01 registry and service 03 stored-code read. Simulation and TCP recording use Python’s standard library. BLE and serial dependencies are optional.

## Development checks

```sh
uv run --locked pytest
uv run --locked mypy
uv run --locked ruff check .
uv run --locked ruff format --check .
```

## Research and design

**Decision, 12 December 2026.** Proceed with a simulation-first recorder. A community capture makes standard engine telemetry on the Speed 400 a credible hardware target. The first hardware milestone is a repeatable stationary read on the owner's Indian-market 2024 398.15 cc motorcycle. Its connector wiring, ECU capabilities and sustainable sample rates still need direct verification. [Speed 400 capture notes](https://github.com/tbtanmay111/triumph-speed-400-can-map/blob/3650e2b3b384c597c4ebaebb3f58940302b8f518/SIGNALS.md)

1. [Feasibility, signal inventory and open-source comparison](docs/feasibility.md) — evidence for the first-generation motorcycle, protocol boundaries, discovery and sampling budget.
2. [Hardware and procurement in India](docs/hardware.md) — connector crosswalk, adapter and host choices, prices, and the stationary acceptance procedure.
3. [System architecture and telemetry model](docs/design.md) — diagram, interfaces, technology decisions, proposed repository layout, schema and simulator.
4. [Roadmap, risks and acceptance criteria](docs/roadmap.md) — deliverable gates from a hardware-free MVP to ride analysis and read-only MCP.

The documents describe the larger proposed platform. The acquisition layer is implemented. The dashboard and analytics remain later milestones. Physical compatibility remains unverified.
