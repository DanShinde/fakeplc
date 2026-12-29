from __future__ import annotations

import struct
from collections.abc import Iterator

import pytest

from fakeplc import FakePLC

snap7 = pytest.importorskip("snap7")
from snap7.util import get_bool, get_int, get_real, set_real  # noqa: E402

CONFIG = {
    "plc": "s7test",
    "opcua": False,
    "modbus": False,
    "s7": {"port": 0},
    "tags": {
        "Tank.Level": {"type": "real", "s7": "DB1.DBD0", "value": 42.5},
        "Motor.Start": {"type": "bool", "s7": "DB1.DBX4.0"},
        "Motor.Fault": {"type": "bool", "s7": "DB1.DBX4.1", "value": True},
        "Batch.Count": {"type": "dint", "s7": "DB1.DBD6", "value": -7},
        "Energy": {"type": "lreal", "s7": "DB1.DBB10", "value": 1234.5678},
        "Status": {"type": "uint", "s7": "DB1.DBW18", "readonly": True, "value": 7},
        "Mode": {"type": "int", "s7": "MW10", "value": 3},
        "Lamp": {"type": "bool", "s7": "Q0.1"},
        "Button": {"type": "bool", "s7": "I0.0", "value": True},
        "Recipe": {"type": "string", "s7": "DB2.DBB0", "length": 10, "value": "abc"},
    },
    "logic": ["Lamp = Motor.Start and not Motor.Fault"],
}


@pytest.fixture(scope="module")
def plc() -> Iterator[FakePLC]:
    with FakePLC(CONFIG, autoscan=False) as plc:
        yield plc


@pytest.fixture
def client(plc: FakePLC) -> Iterator[snap7.Client]:
    plc.reset()
    client = snap7.Client()
    client.connect("127.0.0.1", 0, 1, plc.s7_port)
    yield client
    client.disconnect()


def test_connect_negotiates_pdu(client: snap7.Client) -> None:
    assert client.get_connected()
    assert 240 <= client.get_pdu_length() <= 960


def test_read_db_block(client: snap7.Client) -> None:
    data = client.db_read(1, 0, 20)
    assert get_real(data, 0) == 42.5
    assert get_bool(data, 4, 0) is False
    assert get_bool(data, 4, 1) is True
    assert struct.unpack(">i", data[6:10])[0] == -7
    assert struct.unpack(">d", data[10:18])[0] == 1234.5678
    assert struct.unpack(">H", data[18:20])[0] == 7


def test_unmapped_bytes_read_as_zero_and_keep_writes(client: snap7.Client) -> None:
    assert client.db_read(1, 100, 4) == bytearray(4)
    client.db_write(1, 100, bytearray(b"\x01\x02"))
    assert client.db_read(1, 100, 2) == bytearray(b"\x01\x02")


def test_marker_input_output_areas(client: snap7.Client) -> None:
    assert get_int(client.mb_read(10, 2), 0) == 3
    assert client.eb_read(0, 1)[0] & 1 == 1
    assert client.ab_read(0, 1)[0] == 0


def test_write_real_is_journaled(plc: FakePLC, client: snap7.Client) -> None:
    data = bytearray(4)
    set_real(data, 0, 99.5)
    client.db_write(1, 0, data)
    assert plc.get("Tank.Level") == 99.5
    assert plc.writes("Tank.Level") == [99.5]
    assert plc.journal("Tank.Level")[0].protocol == "s7"


def test_byte_write_over_bits_changes_only_those_bits(plc: FakePLC, client: snap7.Client) -> None:
    client.db_write(1, 4, bytearray([0b01]))  # Start on, Fault off
    assert plc.get("Motor.Start") is True
    assert plc.get("Motor.Fault") is False
    plc.scan()
    assert client.ab_read(0, 1)[0] == 0b10  # Lamp = Q0.1


def test_bit_write_with_write_area(plc: FakePLC, client: snap7.Client) -> None:
    client.write_area(snap7.Area.DB, 1, 4 * 8 + 0, bytearray([1]), snap7.WordLen.Bit)
    assert plc.get("Motor.Start") is True
    assert plc.get("Motor.Fault") is True
    assert plc.writes("Motor.Fault") == []


def test_plc_side_changes_are_visible(plc: FakePLC, client: snap7.Client) -> None:
    plc.set("Batch.Count", 123456)
    assert struct.unpack(">i", client.db_read(1, 6, 4))[0] == 123456


def test_s7_string(plc: FakePLC, client: snap7.Client) -> None:
    raw = client.db_read(2, 0, 12)
    assert raw[0] == 10 and raw[1] == 3 and raw[2:5] == b"abc"
    client.db_write(2, 0, bytearray([10, 5]) + b"hello" + bytes(5))
    assert plc.get("Recipe") == "hello"


def test_readonly_tag_rejects_writes(plc: FakePLC, client: snap7.Client) -> None:
    with pytest.raises(Exception, match="(?i)not allowed|access"):
        client.db_write(1, 18, bytearray(b"\x00\x09"))
    assert plc.get("Status") == 7


def test_unknown_db_does_not_exist(client: snap7.Client) -> None:
    with pytest.raises(Exception, match="(?i)not exist"):
        client.db_read(9, 0, 2)


def test_cpu_state_and_info(client: snap7.Client) -> None:
    assert client.get_cpu_state() == "S7CpuStatusRun"
    assert client.get_cpu_info().ASName == b"s7test"


def test_read_multi_vars(client: snap7.Client) -> None:
    items = [
        (snap7.Area.DB, 1, 0, 4),
        (snap7.Area.MK, 0, 10, 2),
    ]
    data = [client.read_area(area, db, start, size) for area, db, start, size in items]
    assert get_real(data[0], 0) == 42.5
    assert get_int(data[1], 0) == 3
