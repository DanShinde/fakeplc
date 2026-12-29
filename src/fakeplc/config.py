"""Load and validate a fakeplc YAML file."""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .expr import Expression, ExpressionError
from .types import (
    DEFAULT_STRING_LENGTH,
    MAX_STRING_LENGTH,
    REGISTER_COUNT,
    TYPES,
    coerce,
    default_value,
    s7_byte_count,
    string_register_count,
)

__all__ = [
    "ConfigError",
    "EnipSpec",
    "ModbusAddress",
    "ModbusRtuSpec",
    "ModbusSpec",
    "OpcUaSpec",
    "PLCConfig",
    "Rule",
    "S7Address",
    "S7Spec",
    "TagSpec",
    "load_config",
]

_TAG_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
_RULE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_.]*)\s*=(?!=)\s*(.+?)\s*$", re.S)
_TABLES = ("coil", "discrete", "holding", "input")
_TABLE_ALIASES = {
    "coil": "coil",
    "coils": "coil",
    "co": "coil",
    "discrete": "discrete",
    "di": "discrete",
    "discrete_input": "discrete",
    "holding": "holding",
    "hr": "holding",
    "holding_register": "holding",
    "input": "input",
    "ir": "input",
    "input_register": "input",
}
_TOP_KEYS = {"plc", "scan_ms", "autoscan", "seed", "opcua", "modbus", "modbus_rtu", "s7", "enip", "tags", "logic"}
_TAG_KEYS = {"type", "value", "modbus", "s7", "readonly", "sim", "unit", "description", "length"}
_S7_AREAS = {"I": "I", "E": "I", "Q": "Q", "A": "Q", "M": "M"}
_S7_DB = re.compile(r"^DB(\d+)\.(?:DB([XBWD]))?(\d+)(?:\.(\d+))?$")
_S7_AREA = re.compile(r"^([IEQAM])([XBWD]?)(\d+)(?:\.(\d+))?$")
_S7_WIDTH = {"B": 1, "W": 2, "D": 4}


class ConfigError(ValueError):
    """Raised when a configuration is not valid."""


@dataclass(frozen=True)
class ModbusAddress:
    table: str
    address: int

    def __str__(self) -> str:
        return f"{self.table} {self.address}"


@dataclass(frozen=True)
class S7Address:
    """Where a tag lives in S7 memory: area ``I``, ``Q``, ``M`` or ``DB``."""

    area: str
    db: int
    byte: int
    bit: int | None = None
    width: str = ""

    def __str__(self) -> str:
        bit = "" if self.bit is None else f".{self.bit}"
        if self.area == "DB":
            letter = "X" if self.bit is not None else self.width
            return f"DB{self.db}.DB{letter}{self.byte}{bit}" if letter else f"DB{self.db}.{self.byte}{bit}"
        return f"{self.area}{self.width}{self.byte}{bit}"


@dataclass
class TagSpec:
    name: str
    type: str
    value: Any
    modbus: ModbusAddress | None = None
    s7: S7Address | None = None
    readonly: bool = False
    sim: Expression | None = None
    unit: str | None = None
    description: str | None = None
    length: int = DEFAULT_STRING_LENGTH

    @property
    def register_count(self) -> int:
        if self.type == "bool":
            return 1
        if self.type == "string":
            return string_register_count(self.length)
        return REGISTER_COUNT[self.type]


@dataclass
class Rule:
    target: str
    expression: Expression

    def __str__(self) -> str:
        return f"{self.target} = {self.expression.source}"


@dataclass
class OpcUaSpec:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 4840
    namespace: str = "urn:fakeplc"


@dataclass
class ModbusSpec:
    enabled: bool = True
    host: str = "127.0.0.1"
    port: int = 5020
    word_order: str = "big"
    unmapped: str = "error"


@dataclass
class ModbusRtuSpec:
    """Modbus RTU frames, served over TCP ("RTU over TCP") or a serial port."""

    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 5021
    serial: str | None = None
    baudrate: int = 9600
    parity: str = "N"
    stopbits: int = 1
    bytesize: int = 8
    unit: int = 1


@dataclass
class S7Spec:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 102
    pdu_size: int = 960


@dataclass
class EnipSpec:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 44818
    product_name: str = "fakeplc"


@dataclass
class PLCConfig:
    name: str = "plc"
    scan_ms: int = 100
    autoscan: bool = True
    seed: int = 0
    opcua: OpcUaSpec = field(default_factory=OpcUaSpec)
    modbus: ModbusSpec = field(default_factory=ModbusSpec)
    modbus_rtu: ModbusRtuSpec = field(default_factory=ModbusRtuSpec)
    s7: S7Spec = field(default_factory=S7Spec)
    enip: EnipSpec = field(default_factory=EnipSpec)
    tags: dict[str, TagSpec] = field(default_factory=dict)
    logic: list[Rule] = field(default_factory=list)
    source: Path | None = None

    def copy(self) -> PLCConfig:
        return copy.deepcopy(self)


def _fail(where: str, message: str) -> ConfigError:
    return ConfigError(f"{where}: {message}")


def _parse_address(where: str, raw: Any) -> ModbusAddress:
    if isinstance(raw, dict):
        unknown = set(raw) - {"table", "address"}
        if unknown:
            raise _fail(where, f"unknown key {sorted(unknown)[0]!r} in modbus address")
        table_raw, address_raw = raw.get("table"), raw.get("address")
    elif isinstance(raw, str):
        parts = raw.replace(":", " ").split()
        if len(parts) != 2:
            raise _fail(where, f"modbus address {raw!r} should look like 'holding 10'")
        table_raw, address_raw = parts
    else:
        raise _fail(where, f"modbus address {raw!r} should look like 'holding 10'")
    table = _TABLE_ALIASES.get(str(table_raw).lower())
    if table is None:
        raise _fail(where, f"unknown modbus table {table_raw!r}; use one of {', '.join(_TABLES)}")
    try:
        address = int(address_raw)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise _fail(where, f"modbus address {address_raw!r} is not a number") from None
    if not 0 <= address <= 65535:
        raise _fail(where, f"modbus address {address} is outside 0..65535")
    return ModbusAddress(table, address)


def _parse_s7(where: str, raw: Any, type_: str, length: int) -> S7Address:
    text = str(raw).upper().replace(" ", "")
    example = "'DB1.DBD0', 'DB1.DBX4.0', 'MW10', 'M0.1', 'I0.0' or 'QW2'"
    match = _S7_DB.match(text)
    if match:
        db_text, width, byte_text, bit_text = match.groups()
        area, db = "DB", int(db_text)
        if db < 1 or db > 65535:
            raise _fail(where, f"S7 data block number {db} is outside 1..65535")
    else:
        match = _S7_AREA.match(text)
        if not match:
            raise _fail(where, f"S7 address {raw!r} should look like {example}")
        area_text, width, byte_text, bit_text = match.groups()
        area, db = _S7_AREAS[area_text], 0
    byte = int(byte_text)
    bit = None if bit_text is None else int(bit_text)
    if width == "X" and bit is None:
        raise _fail(where, f"S7 address {raw!r} needs a bit number, e.g. DB1.DBX0.0")
    if type_ == "bool":
        if bit is None:
            raise _fail(where, "bool tags need an S7 bit address such as DB1.DBX0.0 or M0.1")
        if width not in ("", "X"):
            raise _fail(where, f"bool tags need a bit address, not {raw!r}")
        if not 0 <= bit <= 7:
            raise _fail(where, f"S7 bit number {bit} is outside 0..7")
    else:
        if bit is not None:
            raise _fail(where, f"{type_} tags take a byte address, not the bit address {raw!r}")
        size = s7_byte_count(type_, length)
        if width and _S7_WIDTH[width] != size and not (width == "B" and type_ in ("lreal", "string")):
            raise _fail(where, f"{raw!r} is {_S7_WIDTH[width]} bytes wide but a {type_} takes {size}")
        if type_ == "string" and length > 254:
            raise _fail(where, "S7 strings hold at most 254 characters")
        if byte + size > 65536:
            raise _fail(where, "runs past S7 byte 65535")
    if byte > 65535:
        raise _fail(where, f"S7 byte offset {byte} is outside 0..65535")
    return S7Address(area, db, byte, bit, "" if width == "X" else width)


def _parse_tag(name: str, raw: Any) -> tuple[TagSpec, bool]:
    """Parse one tag; the flag says whether readonly was left to its default."""
    where = f"tag {name!r}"
    if not isinstance(name, str) or not _TAG_NAME.match(name):
        raise _fail(where, "names use letters, digits and underscores, with dots between parts")
    if isinstance(raw, str):
        raw = {"type": raw}
    if not isinstance(raw, dict):
        raise _fail(where, "expected a mapping such as {type: real, modbus: holding 0}")
    unknown = set(raw) - _TAG_KEYS
    if unknown:
        raise _fail(where, f"unknown key {sorted(unknown)[0]!r}")
    type_ = str(raw.get("type", "")).lower()
    if type_ not in TYPES:
        raise _fail(where, f"type must be one of {', '.join(TYPES)}")
    length = DEFAULT_STRING_LENGTH
    if "length" in raw:
        if (
            isinstance(raw["length"], bool)
            or not isinstance(raw["length"], int)
            or not 1 <= raw["length"] <= MAX_STRING_LENGTH
        ):
            raise _fail(where, f"length must be a whole number of characters between 1 and {MAX_STRING_LENGTH}")
        length = raw["length"]
    modbus = _parse_address(where, raw["modbus"]) if raw.get("modbus") is not None else None
    if modbus is not None:
        if type_ == "bool" and modbus.table not in ("coil", "discrete"):
            raise _fail(where, "bool tags go on a coil or a discrete input")
        if type_ != "bool" and modbus.table not in ("holding", "input"):
            raise _fail(where, f"{type_} tags go on a holding or an input register")
        if type_ == "string" and "length" not in raw:
            raise _fail(
                where,
                "string tags on Modbus need an explicit length, e.g. {type: string, length: 20, modbus: holding 10}",
            )
    s7 = _parse_s7(where, raw["s7"], type_, length) if raw.get("s7") is not None else None
    try:
        value = coerce(type_, raw["value"], length) if "value" in raw else default_value(type_)
    except (TypeError, ValueError) as exc:
        raise _fail(where, f"bad start value: {exc}") from None
    sim = None
    if raw.get("sim") is not None:
        try:
            sim = Expression(str(raw["sim"]))
        except ExpressionError as exc:
            raise _fail(where, str(exc)) from None
    readonly = raw.get("readonly")
    if readonly is not None and not isinstance(readonly, bool):
        raise _fail(where, "readonly must be true or false")
    spec = TagSpec(
        name=name,
        type=type_,
        value=value,
        modbus=modbus,
        s7=s7,
        readonly=bool(readonly),
        sim=sim,
        unit=None if raw.get("unit") is None else str(raw["unit"]),
        description=None if raw.get("description") is None else str(raw["description"]),
        length=length,
    )
    return spec, readonly is None


def _parse_port(where: str, raw: Any, default: int) -> tuple[bool, int]:
    if raw is False:
        return False, default
    if raw is None or raw is True:
        return True, default
    if isinstance(raw, int) and 0 <= raw <= 65535:
        return True, raw
    raise _fail(where, f"port must be 0..65535 or false, not {raw!r}")


def _parse_section(name: str, raw: Any, allowed: set[str]) -> dict[str, Any]:
    if raw is None or raw is True:
        return {}
    if raw is False:
        return {"port": False}
    if not isinstance(raw, dict):
        raise _fail(name, "expected a mapping or false")
    unknown = set(raw) - allowed
    if unknown:
        raise _fail(name, f"unknown key {sorted(unknown)[0]!r}")
    return raw


def _parse_extra_section(name: str, raw: Any, allowed: set[str]) -> dict[str, Any] | None:
    """A protocol that is off unless the file turns it on: ``s7: true`` or ``s7: {port: 1102}``."""
    if raw is None or raw is False:
        return None
    if raw is True:
        return {}
    if not isinstance(raw, dict):
        raise _fail(name, "expected true, false or a mapping such as {port: 0}")
    unknown = set(raw) - allowed
    if unknown:
        raise _fail(name, f"unknown key {sorted(unknown)[0]!r}")
    if raw.get("enabled", True) is False:
        return None
    return raw


def _int_option(where: str, raw: Any, low: int, high: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not low <= raw <= high:
        raise _fail(where, f"must be a whole number from {low} to {high}, not {raw!r}")
    return raw


def _parse_rtu(config: PLCConfig, raw: Any) -> None:
    section = _parse_extra_section(
        "modbus_rtu",
        raw,
        {"enabled", "host", "port", "serial", "baudrate", "parity", "stopbits", "bytesize", "unit"},
    )
    if section is None:
        return
    spec = config.modbus_rtu
    spec.enabled = True
    spec.host = str(section.get("host", spec.host))
    if "port" in section:
        spec.port = _int_option("modbus_rtu: port", section["port"], 0, 65535)
    if section.get("serial") is not None:
        spec.serial = str(section["serial"])
    if "baudrate" in section:
        spec.baudrate = _int_option("modbus_rtu: baudrate", section["baudrate"], 50, 4_000_000)
    parity = str(section.get("parity", "N")).upper()[:1]
    if parity not in ("N", "E", "O"):
        raise ConfigError("modbus_rtu: parity must be N, E or O")
    spec.parity = parity
    if "stopbits" in section:
        spec.stopbits = _int_option("modbus_rtu: stopbits", section["stopbits"], 1, 2)
    if "bytesize" in section:
        spec.bytesize = _int_option("modbus_rtu: bytesize", section["bytesize"], 7, 8)
    if "unit" in section:
        spec.unit = _int_option("modbus_rtu: unit", section["unit"], 1, 247)


def _check_overlaps(tags: dict[str, TagSpec]) -> None:
    used: dict[tuple[str, int], str] = {}
    for spec in tags.values():
        if spec.modbus is None:
            continue
        for offset in range(spec.register_count):
            key = (spec.modbus.table, spec.modbus.address + offset)
            if key[1] > 65535:
                raise _fail(f"tag {spec.name!r}", "runs past modbus address 65535")
            other = used.get(key)
            if other is not None:
                raise _fail(f"tag {spec.name!r}", f"overlaps tag {other!r} at {key[0]} {key[1]}")
            used[key] = spec.name
    s7_used: dict[tuple[str, int, int, int | None], str] = {}
    for spec in tags.values():
        if spec.s7 is None:
            continue
        a = spec.s7
        if a.bit is not None:
            keys = [(a.area, a.db, a.byte, a.bit), (a.area, a.db, a.byte, None)]
        else:
            keys = [(a.area, a.db, a.byte + i, None) for i in range(s7_byte_count(spec.type, spec.length))]
        for s7key in keys:
            other = s7_used.get(s7key)
            if other is not None and not (s7key[3] is None and a.bit is not None and tags[other].type == "bool"):
                raise _fail(f"tag {spec.name!r}", f"overlaps tag {other!r} at S7 {tags[other].s7}")
        for s7key in keys:
            s7_used.setdefault(s7key, spec.name)


def _check_prefixes(tags: dict[str, TagSpec]) -> None:
    names = set(tags)
    for name in names:
        parts = name.split(".")
        for i in range(1, len(parts)):
            prefix = ".".join(parts[:i])
            if prefix in names:
                raise _fail(f"tag {name!r}", f"{prefix!r} is a tag, so it cannot also be a folder")


def parse_config(data: dict[str, Any], source: Path | None = None) -> PLCConfig:
    """Build a :class:`PLCConfig` from already loaded YAML data."""
    if not isinstance(data, dict):
        raise ConfigError("the file should contain a mapping with at least a 'tags' key")
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise ConfigError(f"unknown top-level key {sorted(unknown)[0]!r}")
    config = PLCConfig(source=source)
    config.name = str(data.get("plc", "plc"))
    scan_ms = data.get("scan_ms", 100)
    if not isinstance(scan_ms, int) or isinstance(scan_ms, bool) or scan_ms <= 0:
        raise ConfigError("scan_ms must be a positive whole number of milliseconds")
    config.scan_ms = scan_ms
    config.autoscan = bool(data.get("autoscan", True))
    seed = data.get("seed", 0)
    if not isinstance(seed, int):
        raise ConfigError("seed must be a whole number")
    config.seed = seed

    opcua = _parse_section("opcua", data.get("opcua"), {"host", "port", "namespace"})
    config.opcua.enabled, config.opcua.port = _parse_port("opcua", opcua.get("port"), 4840)
    config.opcua.host = str(opcua.get("host", config.opcua.host))
    config.opcua.namespace = str(opcua.get("namespace", config.opcua.namespace))

    modbus = _parse_section("modbus", data.get("modbus"), {"host", "port", "word_order", "unmapped"})
    config.modbus.enabled, config.modbus.port = _parse_port("modbus", modbus.get("port"), 5020)
    config.modbus.host = str(modbus.get("host", config.modbus.host))
    word_order = str(modbus.get("word_order", "big")).lower()
    if word_order not in ("big", "little"):
        raise ConfigError("modbus: word_order must be big or little")
    config.modbus.word_order = word_order
    unmapped = str(modbus.get("unmapped", "error")).lower()
    if unmapped not in ("error", "zero"):
        raise ConfigError("modbus: unmapped must be error or zero")
    config.modbus.unmapped = unmapped

    _parse_rtu(config, data.get("modbus_rtu"))

    s7 = _parse_extra_section("s7", data.get("s7"), {"enabled", "host", "port", "pdu_size"})
    if s7 is not None:
        config.s7.enabled = True
        config.s7.host = str(s7.get("host", config.s7.host))
        if "port" in s7:
            config.s7.port = _int_option("s7: port", s7["port"], 0, 65535)
        if "pdu_size" in s7:
            config.s7.pdu_size = _int_option("s7: pdu_size", s7["pdu_size"], 240, 960)

    enip = _parse_extra_section("enip", data.get("enip"), {"enabled", "host", "port", "product_name"})
    if enip is not None:
        config.enip.enabled = True
        config.enip.host = str(enip.get("host", config.enip.host))
        if "port" in enip:
            config.enip.port = _int_option("enip: port", enip["port"], 0, 65535)
        config.enip.product_name = str(enip.get("product_name", config.enip.product_name))[:32]

    raw_tags = data.get("tags")
    if not isinstance(raw_tags, dict) or not raw_tags:
        raise ConfigError("'tags' must be a mapping with at least one tag")
    implicit: set[str] = set()
    for name, raw in raw_tags.items():
        spec, readonly_implicit = _parse_tag(name, raw)
        config.tags[name] = spec
        if readonly_implicit:
            implicit.add(name)
    _check_prefixes(config.tags)
    _check_overlaps(config.tags)

    raw_logic = data.get("logic") or []
    if not isinstance(raw_logic, list):
        raise ConfigError("'logic' must be a list of rules such as 'Motor.Running = Motor.Start'")
    for index, line in enumerate(raw_logic, start=1):
        where = f"logic rule {index}"
        match = _RULE.match(str(line))
        if not match:
            raise _fail(where, f"{line!r} should look like 'Tag.Name = expression'")
        target, source_text = match.groups()
        if target not in config.tags:
            raise _fail(where, f"unknown tag {target!r}")
        if config.tags[target].sim is not None:
            raise _fail(where, f"{target!r} already has a sim expression")
        try:
            config.logic.append(Rule(target, Expression(source_text)))
        except ExpressionError as exc:
            raise _fail(where, str(exc)) from None

    for spec in config.tags.values():
        if spec.sim is not None:
            try:
                spec.sim.check_names(config.tags)
            except ExpressionError as exc:
                raise _fail(f"tag {spec.name!r}", str(exc)) from None
    for index, rule in enumerate(config.logic, start=1):
        try:
            rule.expression.check_names(config.tags)
        except ExpressionError as exc:
            raise _fail(f"logic rule {index}", str(exc)) from None

    driven = {rule.target for rule in config.logic}
    for name in implicit:
        spec = config.tags[name]
        table = spec.modbus.table if spec.modbus else None
        spec.readonly = table in ("discrete", "input") or spec.sim is not None or name in driven
    return config


def load_config(source: str | Path | dict[str, Any] | PLCConfig) -> PLCConfig:
    """Load a configuration from a YAML file path, a YAML string, or a dict."""
    if isinstance(source, PLCConfig):
        return source.copy()
    if isinstance(source, dict):
        return parse_config(copy.deepcopy(source))
    text: str
    path: Path | None = None
    if isinstance(source, Path) or ("\n" not in str(source) and str(source).endswith((".yaml", ".yml"))):
        path = Path(source)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            raise ConfigError(f"config file not found: {path}") from None
    else:
        text = str(source)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path or 'config'}: invalid YAML: {exc}") from None
    try:
        return parse_config(data, path)
    except ConfigError as exc:
        if path is not None:
            raise ConfigError(f"{path}: {exc}") from None
        raise
