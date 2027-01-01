from __future__ import annotations

import os
import socket
import sys
import threading
from collections.abc import Iterator

import pytest

from fakeplc import FakePLC, load_config
from fakeplc.modbus_rtu import crc16

from .conftest import base_config


def frame(*data: int) -> bytes:
    raw = bytes(data)
    return raw + crc16(raw).to_bytes(2, "little")


def test_crc16_known_value() -> None:
    # read 2 holding registers at 0 from unit 1: 01 03 00 00 00 02 C4 0B
    assert frame(1, 3, 0, 0, 0, 2)[-2:] == b"\xc4\x0b"


@pytest.fixture(scope="module")
def plc() -> Iterator[FakePLC]:
    config = base_config(opcua=False, modbus=False, modbus_rtu={"port": 0, "unit": 7})
    with FakePLC(config, autoscan=False) as plc:
        yield plc


@pytest.fixture
def sock(plc: FakePLC) -> Iterator[socket.socket]:
    plc.reset()
    with socket.create_connection(("127.0.0.1", plc.modbus_rtu_port), timeout=2) as sock:
        yield sock


def ask(sock: socket.socket, request: bytes, expect: int) -> bytes:
    sock.sendall(request)
    data = b""
    while len(data) < expect:
        data += sock.recv(256)
    return data


def test_read_over_tcp(sock: socket.socket) -> None:
    reply = ask(sock, frame(7, 3, 0, 0, 0, 2), 9)
    assert reply == frame(7, 3, 4, 0x42, 0x2A, 0x00, 0x00)  # 42.5


def test_write_is_journaled_as_rtu(plc: FakePLC, sock: socket.socket) -> None:
    reply = ask(sock, frame(7, 5, 0, 0, 0xFF, 0x00), 8)
    assert reply == frame(7, 5, 0, 0, 0xFF, 0x00)
    assert plc.get("Motor.Start") is True
    assert plc.journal("Motor.Start")[0].protocol == "modbus_rtu"


def test_other_units_and_bad_crc_get_no_reply(plc: FakePLC, sock: socket.socket) -> None:
    sock.settimeout(0.3)
    sock.sendall(frame(8, 3, 0, 0, 0, 2))
    with pytest.raises(socket.timeout):
        sock.recv(256)
    sock.sendall(frame(7, 3, 0, 0, 0, 2)[:-1] + b"\x00")
    with pytest.raises(socket.timeout):
        sock.recv(256)
    sock.settimeout(2)
    assert ask(sock, frame(7, 3, 0, 6, 0, 1), 7) == frame(7, 3, 2, 0xFF, 0xFD)  # Mode = -3


def test_broadcast_write_has_no_reply(plc: FakePLC, sock: socket.socket) -> None:
    sock.settimeout(0.3)
    sock.sendall(frame(0, 6, 0, 6, 0, 5))
    with pytest.raises(socket.timeout):
        sock.recv(256)
    assert plc.get("Mode") == 5


def test_exception_reply(sock: socket.socket) -> None:
    assert ask(sock, frame(7, 3, 0x10, 0, 0, 1), 5) == frame(7, 0x83, 2)


def test_pymodbus_rtu_framer(plc: FakePLC) -> None:
    from pymodbus import FramerType
    from pymodbus.client import ModbusTcpClient

    client = ModbusTcpClient("127.0.0.1", port=plc.modbus_rtu_port, framer=FramerType.RTU)
    assert client.connect()
    try:
        result = client.read_holding_registers(4, count=2, device_id=7)
        assert not result.isError()
        assert client.convert_from_registers(result.registers, data_type=client.DATATYPE.INT32) == 0
    finally:
        client.close()


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo terminal")
def test_serial_port_through_a_pty_pair() -> None:
    pytest.importorskip("serial")
    import select
    import tty

    server_master, server_slave = os.openpty()
    client_master, client_slave = os.openpty()
    for fd in (server_slave, client_slave):
        tty.setraw(fd)
    stop = threading.Event()

    def relay() -> None:
        while not stop.is_set():
            ready, _, _ = select.select([server_master, client_master], [], [], 0.05)
            for fd in ready:
                data = os.read(fd, 1024)
                os.write(client_master if fd == server_master else server_master, data)

    thread = threading.Thread(target=relay, daemon=True)
    thread.start()
    config = base_config(opcua=False, modbus=False, modbus_rtu={"serial": os.ttyname(server_slave), "unit": 3})
    try:
        with FakePLC(config, autoscan=False) as plc:
            import serial

            port = serial.Serial(os.ttyname(client_slave), 9600, timeout=2)
            try:
                port.write(frame(3, 6, 0, 6, 0, 12))
                assert port.read(8) == frame(3, 6, 0, 6, 0, 12)
                assert plc.get("Mode") == 12
            finally:
                port.close()
    finally:
        stop.set()
        thread.join(1)
        for fd in (server_master, server_slave, client_master, client_slave):
            os.close(fd)


def test_rtu_config_options() -> None:
    cfg = load_config(base_config(modbus_rtu={"serial": "COM3", "baudrate": 19200, "parity": "even", "unit": 5}))
    rtu = cfg.modbus_rtu
    assert (rtu.enabled, rtu.serial, rtu.baudrate, rtu.parity, rtu.unit) == (True, "COM3", 19200, "E", 5)
    assert load_config(base_config()).modbus_rtu.enabled is False
