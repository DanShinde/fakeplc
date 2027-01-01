from __future__ import annotations

from collections.abc import Iterator

import pytest

from fakeplc import FakePLC

pycomm3 = pytest.importorskip("pycomm3")

CONFIG = {
    "plc": "eiptest",
    "opcua": False,
    "modbus": False,
    "enip": {"port": 0},
    "tags": {
        "Tank.Level": {"type": "real", "value": 42.5},
        "Motor.Start": {"type": "bool"},
        "Motor.Fault": {"type": "bool", "value": True},
        "Motor.Drive.Speed": {"type": "uint", "value": 1500},
        "Count": {"type": "dint", "value": -7},
        "Mode": {"type": "int", "value": 3},
        "Energy": {"type": "lreal", "value": 1.25},
        "Total": {"type": "udint", "value": 4000000000},
        "Recipe": {"type": "string", "value": "abc"},
        "Status": {"type": "uint", "readonly": True, "value": 7},
    },
}


@pytest.fixture(scope="module")
def plc() -> Iterator[FakePLC]:
    with FakePLC(CONFIG, autoscan=False) as plc:
        yield plc


@pytest.fixture
def logix(plc: FakePLC) -> Iterator[pycomm3.LogixDriver]:
    plc.reset()
    with pycomm3.LogixDriver(f"127.0.0.1:{plc.enip_port}") as driver:
        yield driver


def values(driver: pycomm3.LogixDriver, *names: str) -> list[object]:
    results = driver.read(*names)
    results = results if isinstance(results, list) else [results]
    assert all(r.error is None for r in results), results
    return [r.value for r in results]


def test_identity_and_tag_list(logix: pycomm3.LogixDriver) -> None:
    assert logix.info["product_name"] == "fakeplc"
    assert logix.info["name"] == "eiptest"
    assert set(logix.tags) == {"Tank", "Motor", "Count", "Mode", "Energy", "Total", "Recipe", "Status"}
    assert logix.tags["Motor"]["data_type"]["name"] == "Motor"
    assert logix.tags["Recipe"]["data_type_name"] == "STRING"
    assert logix.tags["Status"]["external_access"] == "Read Only"


def test_read_atomic_and_members(logix: pycomm3.LogixDriver) -> None:
    assert values(logix, "Tank.Level", "Motor.Fault", "Motor.Drive.Speed", "Count", "Mode", "Energy", "Total") == [
        42.5,
        True,
        1500,
        -7,
        3,
        1.25,
        4000000000,
    ]


def test_read_string_and_structure(logix: pycomm3.LogixDriver) -> None:
    recipe, motor = values(logix, "Recipe", "Motor")
    assert recipe == "abc"
    assert motor == {"Start": False, "Fault": True, "Drive": {"Speed": 1500}}


def test_writes_are_journaled(plc: FakePLC, logix: pycomm3.LogixDriver) -> None:
    results = logix.write(("Tank.Level", 5.5), ("Motor.Start", True), ("Recipe", "pycomm"), ("Count", 99))
    assert all(r.error is None for r in results), results
    assert plc.get("Tank.Level") == 5.5
    assert plc.get("Motor.Start") is True
    assert plc.get("Recipe") == "pycomm"
    assert plc.writes("Count") == [99]
    assert plc.journal("Count")[0].protocol == "enip"


def test_readonly_and_unknown_tags(plc: FakePLC, logix: pycomm3.LogixDriver) -> None:
    assert logix.write("Status", 9).error
    assert plc.get("Status") == 7
    assert logix.read("Nope").error


def test_plc_side_changes_are_visible(plc: FakePLC, logix: pycomm3.LogixDriver) -> None:
    plc.set("Mode", -2)
    assert values(logix, "Mode") == [-2]


def test_unconnected_messaging(plc: FakePLC) -> None:
    with pycomm3.CIPDriver(f"127.0.0.1:{plc.enip_port}") as driver:
        identity = driver.list_identity(f"127.0.0.1:{plc.enip_port}")
        assert identity["product_name"] == "fakeplc"
        response = driver.generic_message(
            service=pycomm3.Services.get_attributes_all,
            class_code=pycomm3.ClassCode.identity_object,
            instance=1,
            connected=False,
        )
        assert response and response.value[-8:] == b"\x07fakeplc"
