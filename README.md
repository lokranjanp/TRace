# Speed 400 telemetry

## Simulate engine RPM

From the repository root with uv installed, run:

```sh
uv sync --locked
uv run --locked mototelemetry --profile idle-v1 --samples 3
```

The command uses an in-memory ECU and needs no diagnostic hardware. The first JSON Line lists the advertised current-data PIDs. Each following line reports simulated elapsed seconds, RPM and quality. The idle fixture advertises PID `0C` and omits speed (`0D`). At virtual second zero the adapter replies `41 0C 1A F8`, yielding **1,726 rpm**. The clock advances one second per sample without waiting in real time.

Use `missing-rpm-v1` for an empty mask or `corrupt-rpm-v1` for a truncated RPM payload at second one. The former skips the RPM request and returns null with quality `unsupported`. The latter emits null with quality `invalid_reply` and resumes at the next complete sample. These versioned synthetic fixtures represent a single engine responder with adapter headers off. Their idle values are test inputs.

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
