# System design

One local Python process owns acquisition and recording. A browser renders its output. The application can start, run and close a simulated session with networking and Bluetooth disabled. The first physical backend changes how bytes arrive; the downstream decoder, timestamps, storage and UI follow the same path. A serializable profile narrows available channels and requested cadence. Profiles cannot introduce executable code, arbitrary commands or additional diagnostic services.

```mermaid
flowchart LR
    UI[Browser instruments and playback] <-->|REST / WebSocket| API[Local FastAPI]
    API --> S[Session manager]
    S --> A[Scheduler and PID discovery]
    A --> P[Typed requests and read allowlist]
    P --> E[ELM interpreter and reply parser]
    E <-->|byte stream| T[BLE / serial / TCP]
    T <--> D[Adapter and motorcycle]
    E <-->|same byte stream| V[Scenario ECU and simulated adapter]
    E --> X[Raw exchange journal]
    E --> R[PID registry and decoder]
    R --> W[SQLite session writer]
    X --> W
    W --> Q[Snapshot and history queries]
    Q --> API
    Q --> F[CSV / Parquet]
    Q --> H[Ride analytics]
    H --> M[Future read-only MCP]
    Q --> M
```

## Component contracts

- **SessionManager** owns exactly one connection and writer. Start creates an ID and captures the immutable configuration. Stop cancels future polls, bounds the wait for an in-flight reply, records the outcome, flushes committed batches, closes the link and finalizes exactly once. Concurrent start requests return the active session or a conflict. A dropped browser connection has no effect on recording.
- **ByteTransport** is an internal async interface for open, write bytes, read chunks with deadline, and close. Serial/SPP, BLE, TCP, transcript and simulated endpoints implement it. Only the reviewed interpreter can access it. Reassemble chunks up to a prompt with length/time bounds. Capture echo, headers, multiline data and adapter errors. On timeout, resynchronize before accepting another reply; if attribution is uncertain, reopen. Keep responders identifiable and validate complete payloads including multi-frame DTC replies.
- **DiagnosticClient** offers discover capabilities, read one registered signal, and read stored codes. Use an enum/closed union of requests. Encode it behind the final transmission boundary. Adapter-local initialization is a separate fixed, audited sequence. Every ECU request must be a reviewed service 01 support-page/read or service 03 read. No user-provided hex, header, prompt escape, AT console, auto-probing of proprietary services, frame-send API, flashing, remap, actuator commands, safety-controller targeting, security access or DTC clearing. Exercise rejection at the final boundary, including invalid combinations of otherwise valid fields.
- **PidRegistry** maps typed channel IDs to request, length/subfield checks, pure decoder, units and provenance. A supported signal must satisfy both discovery and profile policy. Keep negative response, adapter failure, timeout, malformed payload and unsupported bit distinct.
- **AcquisitionEngine** uses monotonic deadlines and one in-flight transaction across discovery, reads and retries. Enforce minimum spacing independent of configured rates. Skip overdue ticks, count misses, and use fair allocation so slow channels make progress. A stalled disk stops collection with an explicit reason; a slow UI client can discard superseded updates. Suggested physical policy: after three consecutive failures pause, bounded reconnect delays of 1, 2, 4, 8 and 16 s, then suspend with a visible reason. On reconnection record a new connection epoch, reinitialize and rediscover at the same rate cap. Do not replay missed requests.
- **SessionStore** appends raw exchanges, decoded observations and session events transactionally. Keep diagnostics queryable after abnormal exit. Recover a dangling open session as interrupted, preserving committed rows. **RideQueries** supplies latest with age, time-windowed readings, supported signals, DTC snapshots and exports. **RideAnalytics** consumes the query interface with no connection handle.
- **Presentation** serves browser assets locally. Start/stop changes the recorder only. REST handles sessions, capability snapshots, codes and exports. WebSocket streams committed sample sequence numbers; reconnect can resume from the store. Default to loopback. If a phone later needs LAN access, add explicit binding and access control as a separate deployment choice.

## Technology choices

- **Python, asyncio, dataclasses and typing.Protocol** keep one scheduler and support swappable transport and clock implementations. Use Pydantic at profile/API boundaries where schema validation pays off. Keep samples and decoders independent of the web framework. Pin Python and dependencies with pyproject and a lockfile. Run pytest, a type checker and linting from a clean environment on macOS and Linux.
- **Bleak** fits a documented macOS GATT adapter. **pySerial** fits USB and OS-provided serial devices. Use asyncio streams for Wi-Fi. Implement one physical backend after commissioning criteria are ready. **python-OBD** is a reference for standard PIDs and a candidate for a tightly audited serial backend; a narrow interpreter makes byte logging, single ownership, BLE and the final read allowlist easier to verify. **python-can** belongs to a future offline capture importer. [Bleak](https://bleak.readthedocs.io/) · [pySerial](https://pyserial.readthedocs.io/) · [python-OBD](https://python-obd.readthedocs.io/) · [python-can](https://python-can.readthedocs.io/en/stable/)
- **SQLite** with a single writer, short transactions and WAL suits incremental recording, crash recovery and concurrent reading. **Parquet** suits completed ride exchange and columnar scans. DuckDB can export a stable snapshot or query exported rides offline; bundle dependencies for offline use, or stream typed Arrow batches to a Parquet writer. Prefer one export dependency initially (PyArrow). Add DuckDB for cross-ride SQL or Polars for column transforms when needed. Avoid maintaining two live stores. [SQLite WAL](https://sqlite.org/wal.html) · [Arrow Parquet](https://arrow.apache.org/docs/python/parquet.html) · [DuckDB Parquet](https://duckdb.org/docs/stable/data/parquet/overview)
- **FastAPI with a small static dashboard and locally bundled Plotly.js** supports a single clock for recording and multiple synchronized traces. A digital rpm bar and numeric speed can use ordinary HTML/CSS. Defer React until UI state warrants a build pipeline. Streamlit is suitable for exploratory notebooks and historical views, but its rerun lifecycle adds complexity to serial ownership. Use a native virtual environment for hardware access; Docker can package offline replay later. [FastAPI WebSockets](https://fastapi.tiangolo.com/advanced/websockets/) · [Plotly time series](https://plotly.com/javascript/time-series/) · [Streamlit execution model](https://docs.streamlit.io/develop/concepts/architecture/session-state)

## Proposed repository structure

Future modules, not directories required for the research milestone.

```text
pyproject.toml / uv.lock
profiles/                          # market, powertrain variant, policy subset, units, rates
scenarios/                         # seeded drive cycles, capability masks and fault timelines
src/mototelemetry/
  domain/                          # typed IDs, samples, capabilities, quality and clock
  transports/                      # private byte streams, cancellation and deadlines
  diagnostics/                     # request policy, ELM parser, registry and DTC decoder
  simulation/                      # plant, synthetic sensors, ECU, adapter and replay
  acquisition/                     # scheduler, connection state machine and discovery
  sessions/                        # lifecycle, durable session identity and recovery
  storage/                         # SQLite migrations, queries and snapshot exports
  analytics/                       # pure windowed summaries with coverage
  api/                             # REST, WebSocket, local application composition
  web/                             # local instruments and timeline assets
  mcp/                             # later query-only facade
tests/{unit,contract,integration}/
tests/fixtures/                    # synthetic or consented, redacted transcripts
docs/                              # evidence, hardware matrix, decisions and acceptance tests
```

## Telemetry model

Use a long-form observation per signal at its own sample time. Rows at adjacent times can originate from different requests. Preserve original readings; resampling is a query with an explicit tolerance.

- **session** — UUID primary key, schema version, vehicle/profile ID and hash, source mode (physical/simulation/replay), scenario and seed, software revision, UTC start/end in microseconds, config snapshot, open/closed/interrupted and reason. Replays reference their original session and preserve its origin.
- **connection_epoch** — session ID and epoch number, adapter model/firmware, host transport, negotiated protocol, responder IDs, UTC/monotonic clock anchors and timing uncertainty. On host suspension or wall-clock jump record a discontinuity. Host receipt time is the default sample timestamp. Preserve ECU/device time separately only when actually supplied.
- **capability** — epoch, responder, namespace, service, page/PID, advertised state (yes/no/unknown), observed outcome, raw exchange ID and registry revision. Composite identity prevents a second ECU from granting capabilities to the engine profile.
- **exchange** — session/epoch and sequence, request class, exact host TX/RX bytes (bounded with truncation flag), responder metadata, monotonic send and finish ns, parse status, timeout and retry count. Raw here means bytes seen at the adapter interface. ELM formatting can hide bus timing and framing.
- **signal_definition** — stable key, semantic revision, protocol/service/PID or derivation, sensor bank/location, canonical unit and expected type. An adapter supply-voltage sample and ECU module-voltage sample have distinct keys.
- **sample** — session, monotonic relative ns, UTC receipt µs, sequence, channel, responder, nullable typed value, unit, quality, origin (ECU/adapter/simulator), derivation (sensor-reported/ECU-calculated/application-calculated/ML-estimated), optional exchange ID, algorithm version and input lineage. Keep synthetic origin even for an application-derived value. Store an absent result as null plus reason. Preserve zero as a value. Staleness is evaluated at query time using age and configured freshness.
- **dtc_snapshot / dtc_item** — snapshot ID, epoch, time, responder, service, outcome and exchange ID; zero or more raw codes, code class, optional sourced description and version. A DTC records a reported condition. Confirming a failed part requires other evidence.
- **event** — time, epoch, severity, event type and structured context for gaps, engine restarts, clock shifts, dropped UI updates and storage errors. **analysis_result** — session/window, method version, input channels, usable coverage, result and uncertainty for reproducible reporting.

Example: a simulated reply body of `41 0C 1A F8` gives 1,726 rpm. Its sample points to that exchange, has quality valid, source simulator and unit rpm. A timeout on the next request yields null with timeout quality. Playback may show the last value with an age, then a gap; export must preserve the failed observation. One unique exchange/sample identity per committed observation makes resumed export idempotent.

## Simulator and instrument design

Use a seeded, fixed-step plant with a virtual monotonic clock. Separate the plant's hidden state from visible sensor values and ELM replies. The simulated adapter adds configurable delay, echo, fragmentation, timeouts and disconnections. Capability masks intentionally differ between scenarios so dashboards cannot depend on an always-complete bike.

The period owner's handbook gives primary reduction 88/31 and gearbox tooth pairs 34/12, 29/15, 27/19, 24/21, 22/23 and 21/25. The Speed 400 final drive entry prints both 3.36 and 43/15. Those disagree. Use 43/15 ≈ 2.867 as a **provisional simulation assumption**, pending sprocket or model-specific parts confirmation. Assume effective rolling circumference 1.95 m initially. In sixth, locked clutch, 6,000 rpm implies about 103 km/h from these assumptions. This is a regression fixture, not measured speed. [Triumph handbook 3850291-EN, transmission specifications](https://www.triumphmotorcyclesnepal.com/wp-content/uploads/2024/12/Triumph-400-Owners-handbook-V3.pdf#page=176)

For a locked clutch, wheel rpm = 60 × speed in m/s ÷ rolling circumference. Engine rpm = wheel rpm × primary × selected gear × final reduction. With clutch open, integrate engine speed toward an idle/throttle-dependent target independently. During a shift, briefly unload, disengage, change ratio, and recouple with bounded slip. Integrate longitudinal acceleration from wheel torque minus rolling drag, aerodynamic drag and braking over total mass. Use a smooth assumed torque curve constrained by the published peak torque and power. Treat tire circumference, combined mass, torque away from the peaks, grade, drag and slip as versioned assumptions.

Start coolant near ambient on a cold start. Accumulate heat with load and rpm, subtract cooling proportional to temperature difference with speed-dependent airflow and a hysteretic fan. Use an explicitly synthetic thermostat/fan band; simulated overheat reduces cooling capacity. Model intake heat soak separately, manifold pressure below barometric pressure during closed-throttle running and closer to barometric under load. Generate a brief cranking voltage dip, recovery with charging, and an alternate low-supply profile. Voltage and temperature alarms in simulated scenarios have no factory diagnostic authority.

Compose cold start, warm-up, idle, urban stops and launches, steady highway, hard acceleration/upshifts, closed-throttle engine braking and sustained high rpm. Overlay overheating, low voltage, stuck/missing sensors and radio outages independently. A seeded fault can produce a synthetic stored DTC while a lost radio link produces only a transport event. Preserve hidden ground truth solely in the test fixture. Do not allow production analytics to read it.

The live screen prioritizes a horizontal tachometer, large speed readout and strip gauges for throttle, coolant and voltage. Show unit, source, connection state, sample age and recording state. The analysis screen stacks shared-time-axis traces with a linked cursor, zoom and visible gaps. Playback uses stored timestamps and supports pause, seek and speed control. Compare two sessions by elapsed time or an explicit common event such as engine start. Disable distance alignment until both distance estimates have adequate coverage. Synthetic sessions remain visibly labeled in every view and export.
