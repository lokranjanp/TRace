"""Reviewed SAE J1979 current-data definitions. One request may return several fields."""

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Field:
    name: str
    unit: str
    start: int = 0
    width: int = 1
    scale: float = 1
    offset: float = 0
    origin: str = "ecu_reported"
    supported_bit: int = 0
    unavailable_raw: int | None = None
    shift: int = 0

    def decode(self, data: bytes) -> float | None:
        if self.supported_bit and not data[0] & self.supported_bit:
            return None
        raw = int.from_bytes(data[self.start : self.start + self.width], "big") >> self.shift
        return None if raw == self.unavailable_raw else raw * self.scale + self.offset


@dataclass(frozen=True)
class Definition:
    size: int
    fields: tuple[Field, ...]


def scalar(
    name: str,
    unit: str,
    width: int = 1,
    scale: float = 1,
    offset: float = 0,
    origin: str = "ecu_reported",
) -> Definition:
    return Definition(
        width, (Field(name, unit, width=width, scale=scale, offset=offset, origin=origin),)
    )


def _registry() -> dict[int, Definition]:
    result = {
        0x04: scalar("engine_load", "%", scale=100 / 255, origin="ecu_calculated"),
        0x05: scalar("coolant_temperature", "degC", offset=-40),
        0x0B: scalar("manifold_pressure", "kPa"),
        0x0C: scalar("rpm", "rev/min", 2, 0.25),
        0x0D: scalar("speed", "km/h"),
        0x0E: scalar("ignition_advance", "deg", scale=0.5, offset=-64),
        0x0F: scalar("intake_temperature", "degC", offset=-40),
        0x10: scalar("mass_airflow", "g/s", 2, 0.01),
        0x11: scalar("throttle", "%", scale=100 / 255),
        0x13: scalar("oxygen_presence_two_bank", "bitmask"),
        0x1D: scalar("oxygen_presence_four_bank", "bitmask"),
        0x1F: scalar("engine_runtime", "s", 2),
        0x33: scalar("barometric_pressure", "kPa"),
        0x42: scalar("module_voltage", "V", 2, 0.001),
        0x44: scalar("commanded_lambda", "ratio", 2, 1 / 32768, origin="ecu_commanded"),
        0x46: scalar("ambient_temperature", "degC", offset=-40),
        0x5E: scalar("fuel_rate", "L/h", 2, 0.05, origin="ecu_calculated"),
        0xA4: Definition(
            4,
            (
                Field("gear", "gear", 1, supported_bit=1, shift=4),
                Field("gear_ratio", "ratio", 2, 2, 0.001, supported_bit=2),
            ),
        ),
    }
    for i in range(8):
        sensor = f"o2_slot_{i + 1}"
        result[0x14 + i] = Definition(
            2,
            (
                Field(sensor + "_voltage", "V", scale=0.005),
                Field(
                    sensor + "_trim",
                    "%",
                    1,
                    scale=100 / 128,
                    offset=-100,
                    unavailable_raw=255,
                    origin="ecu_calculated",
                ),
            ),
        )
        for base, quantity, unit, scale, offset in (
            (0x24, "voltage", "V", 1 / 8192, 0),
            (0x34, "current", "mA", 1 / 256, -128),
        ):
            prefix = f"{sensor}_wide_{quantity}"
            result[base + i] = Definition(
                4,
                (
                    Field(prefix + "_lambda", "ratio", 0, 2, 1 / 32768),
                    Field(prefix, unit, 2, 2, scale, offset),
                ),
            )
    return result


REGISTRY = MappingProxyType(_registry())
# Profile names always select a whole request, including all its returned subfields.
PID_BY_NAME = MappingProxyType({spec.fields[0].name: pid for pid, spec in REGISTRY.items()})
