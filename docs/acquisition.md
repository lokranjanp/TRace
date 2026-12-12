# Recording engine telemetry

The default recorder is hardware-free. Its **reported** profile produces synthetic data for six PIDs observed in a published Speed 400 experiment. Its **extended** profile exercises a wider set of standard signals. The acquisition path is the same for both. Data that the bike can actually supply is established anew from an engine capability reply on each connection. [Feasibility and signal evidence](feasibility.md)

## Run a session

```sh
uv run --locked mototelemetry record --database rides.sqlite --simulate extended --polls 120
uv run --locked mototelemetry record --database rides.sqlite --config profiles/engine-pilot.toml --polls 30
```

Every run creates a session UUID. The database can hold many sessions and permits one recorder at a time. Use an existing parent directory on a local filesystem. The default simulation advances virtual time and finishes after 40 data requests. A physical session runs until Ctrl-C unless given a poll budget. The budget counts attempted data requests, including failed ones. Initialization, discovery and the DTC snapshot have separate journal entries. A successful discovery with zero selected channels ends the session immediately.

### Poll selection

Pass a TOML file containing a `[rates_hz]` table. Its keys select requests and its values set maximum polling frequencies. Without the table the recorder schedules every registered, advertised PID at up to 0.1 Hz each. Start with the [stationary pilot plan](../profiles/engine-pilot.toml). A single outstanding request and at least one second between writes apply across all channels, discovery pages, code reads and reconnects. If the budget is oversubscribed, the oldest due request runs next. A delayed poll schedules its successor from completion and never sends a catch-up burst.

```toml
stored_dtcs = true
# Example only. Set this to the stoichiometric mass ratio of the known fuel blend
# to enable calculated AFR from a measured wide-range lambda channel.
# stoichiometric_afr = 14.2

[rates_hz]
rpm = 0.4
speed = 0.25
coolant_temperature = 0.1
fuel_rate = 0.1
o2_slot_2_wide_voltage_lambda = 0.1
```

Core request names are `engine_load`, `coolant_temperature`, `manifold_pressure`, `rpm`, `speed`, `ignition_advance`, `intake_temperature`, `mass_airflow`, `throttle`, `engine_runtime`, `barometric_pressure`, `module_voltage`, `commanded_lambda`, `ambient_temperature`, `fuel_rate` and `gear`. Gear and gear ratio are gated separately by the response subfield flags. Voltage is measured at the control module. Actual battery capacity and rider grip position require different evidence.

Oxygen presence requests are `oxygen_presence_two_bank` and `oxygen_presence_four_bank`. For each slot N from 1 through 8, select `o2_slot_N_voltage`, `o2_slot_N_wide_voltage_lambda` or `o2_slot_N_wide_current_lambda`. A request returns all of its defined subfields for the price of one poll. A narrowband trim byte of FF yields null. If exactly one sensor-layout PID is advertised, observations include the corresponding bank and sensor ordinal. Otherwise the slot remains identified and bank/sensor stay null. Measured lambda, commanded lambda and calculated AFR have distinct channel names. [Standard signal inventory](feasibility.md#signal-inventory) · [J1979 parameter and subfield reference](https://pelican.clutch.engineering/cars/saej1979/parameters)

## What a recording contains

- **session** holds source, profile/endpoint, config, clock boundaries and lifecycle status. **event** holds structured connection, discovery, suspension and clock-change details. A new epoch begins on each connection attempt. An engine restart can occur within the same session.
- **capability** records advertised and selected flags by epoch for the union of configured and advertised PIDs. Only a fully validated discovery produces a snapshot. A missing snapshot means unknown. A valid snapshot with an absent bit means unsupported. Unknown advertised PIDs are retained as evidence without sending a data request.
- **exchange** stores host TX/RX blobs, monotonic session-relative send and receipt times (µs), UTC receipt (µs since Unix epoch), epoch and framing status. An incomplete or truncated exchange retains available bytes. Complete framing alone does not imply valid diagnostic data. Host receipt time can lag the physical measurement. A wall-clock discontinuity above 500 ms produces an event; monotonic order is preserved.
- **observations** is the downstream SQL view. It joins samples with source, session, epoch, elapsed time, UTC, request latency, channel, value, unit, quality and derivation. An unsupported channel appears in the capability snapshot without fabricated samples. A failed poll produces a null value with its cause. A valid zero persists as zero. Derived AFR links to its oxygen exchange. `fuel_interval` integrates adjacent fuel-rate samples using the trapezoid rule, with both exchange IDs. The first observation, a failed predecessor, reconnect, or interval longer than 2.5 requested periods breaks integration. Summing valid intervals counts only covered fuel use.
- **dtc_snapshot** stores the result of service 03 once after each successful discovery when enabled. `[]` is a successful scan with zero codes; SQL NULL plus quality records a failed scan. Raw emissions codes are preserved without assigning a mechanical diagnosis. Multi-frame CAN replies must have matching responder, order, declared length and code count.
- Exact raw exchange bytes commit before derived samples. A hard process exit can leave a final exchange without decoded rows or lose the in-flight request. Opening the database for the next recording marks abandoned sessions interrupted and preserves committed data. Ctrl-C releases the connection and closes the session as stopped.

An example downstream query:

```sql
SELECT channel, unit, count(value) AS valid_values, count(*) AS attempted,
       round(avg(latency_us) / 1000.0, 1) AS mean_latency_ms
FROM observations WHERE session_id = :session
GROUP BY channel, unit ORDER BY channel;
```

The injected connection factory, clock and PollPlan let another Python component use Recorder.run directly. Cancel its asyncio task to stop it. For offline protocol regression, replay_connection(database, session_id, epoch) exposes the saved replies as a ByteStream and checks request order. Use the session config's headers setting when creating a DiagnosticClient, then initialize, discover and issue the recorded reads. Replay retains the bytes; wall-clock latency and host transport errors are available separately in the database.

## Stationary hardware pilot

Follow the [connector and stationary commissioning procedure](hardware.md#stationary-commissioning-record) before using a physical endpoint. These are candidate transports. None has been tested on the owner's motorcycle. The implemented engine profile assumes ISO 15765-4, 11-bit CAN at 500 kbit/s, physical request address 7E0 and reply 7E8. Confirm those addressing assumptions for the target engine. There is no protocol/address scan. Profiles can narrow polling but cannot supply new commands or frames.

The fixed initialization restores adapter defaults, sets headers and formatting, selects that protocol and engine address, and requires OK at every step. The diagnostic allowlist contains support-page queries, registered service 01 reads after discovery, and the service 03 stored-code read. Unexpected sender and explicit adapter bus errors suspend collection. A lost connection opens a fresh stream with fresh discovery. Consecutive connection failures back off for 1, 2, 4, 8 and 16 seconds before suspension. Three consecutive failed data polls also trigger reconnection. A DB error ends recording. The CLI takes an advisory lock on the chosen physical endpoint and a separate database writer lock on macOS/Linux.

For an OBDLink CX use its already identified BLE address (CoreBluetooth identifier on macOS). The connector subscribes to FFF1 and writes to FFF2 with response. Classic Bluetooth needs an OS-exposed SPP serial device, or use a USB serial device. Select the adapter's configured baud rate. Wi-Fi requires its documented raw ELM TCP host and port. These Python collectors target macOS/Linux. Native phone acquisition remains a separate integration. [OBDLink CX developer notes](https://support.obdlink.com/support/solutions/articles/43000746707-obdlink-cx-adapter-notes) · [ELM CAN formatting reference](https://www.elmelectronics.com/wp-content/uploads/2016/07/ELM327L_Data_Sheet.pdf)

```sh
uv run --locked --extra hardware mototelemetry record --database pilot.sqlite --config profiles/engine-pilot.toml --cx BLE_IDENTIFIER --polls 10
uv run --locked --extra hardware mototelemetry record --database pilot.sqlite --config profiles/engine-pilot.toml --serial /path/to/serial-device --baud 38400 --polls 10
uv run --locked mototelemetry record --database pilot.sqlite --config profiles/engine-pilot.toml --tcp ADAPTER_HOST 35000 --polls 10
```

Run the optional transport tests with `uv run --locked --extra hardware pytest`. These exercise BLE notifications with a mock client, serial with a pseudo-terminal, and TCP with a local ELM/ECU fixture.
