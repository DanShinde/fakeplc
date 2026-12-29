"""Modbus RTU: the same register map as Modbus TCP, in RTU frames.

RTU frames (unit id, PDU, CRC-16) are served either over TCP, which FUXA
and modbus-serial call "RTU over TCP", or over a serial port when
``modbus_rtu.serial`` names one (needs ``pip install fakeplc[serial]``).
The server answers its own unit id only; unit 0 is a broadcast, so writes
to it are applied without a reply. Frames with a bad CRC are dropped, as
a real device would.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from .config import ModbusRtuSpec, ModbusSpec
from .modbus import ModbusServer
from .tags import TagTable

__all__ = ["ModbusRtuServer", "crc16"]

log = logging.getLogger(__name__)


def crc16(data: bytes) -> int:
    """Modbus CRC-16 (polynomial 0xA001, start 0xFFFF)."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _with_crc(frame: bytes) -> bytes:
    return frame + crc16(frame).to_bytes(2, "little")


def request_length(buffer: bytes) -> int | None:
    """Length of the request frame that starts ``buffer``, CRC included.

    ``None`` means more bytes are needed to tell, ``-1`` an unknown function
    code whose length can only be found from the gap after it.
    """
    if len(buffer) < 2:
        return None
    function = buffer[1]
    if function in (1, 2, 3, 4, 5, 6):
        return 8
    if function in (15, 16):
        return None if len(buffer) < 7 else 9 + buffer[6]
    return -1


class ModbusRtuServer:
    def __init__(
        self,
        table: TagTable,
        modbus: ModbusSpec,
        spec: ModbusRtuSpec,
        on_change: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.spec = spec
        self.core = ModbusServer(table, modbus, on_change, protocol="modbus_rtu")
        self.port = spec.port
        self._server: asyncio.base_events.Server | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._serial: Any = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    async def start(self) -> None:
        if self.spec.serial:
            await self._start_serial()
            return
        self._server = await asyncio.start_server(self._handle, self.spec.host, self.spec.port)
        self.port = self._server.sockets[0].getsockname()[1]
        log.info("Modbus RTU over TCP listening on %s:%s, unit %s", self.spec.host, self.port, self.spec.unit)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            for writer in list(self._clients):
                writer.close()
            await self._server.wait_closed()
            self._server = None
        if self._thread is not None:
            self._stop.set()
            await asyncio.to_thread(self._thread.join, 5)
            self._thread = None
        if self._serial is not None:
            self._serial.close()
            self._serial = None

    async def answer(self, frame: bytes) -> bytes | None:
        """Response frame for one request frame, or ``None`` when no reply is due."""
        if len(frame) < 4 or crc16(frame[:-2]) != int.from_bytes(frame[-2:], "little"):
            log.debug("Modbus RTU: dropped a frame with a bad CRC")
            return None
        unit = frame[0]
        if unit not in (0, self.spec.unit):
            return None
        response = await self.core.process(frame[1:-2])
        if unit == 0:
            return None
        return _with_crc(bytes([unit]) + response)

    # RTU over TCP ------------------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        try:
            while True:
                frame = await reader.readexactly(2)
                length = request_length(frame)
                while length is None:
                    frame += await reader.readexactly(1)
                    length = request_length(frame)
                if length == -1:
                    frame += await _read_until_quiet(reader)
                else:
                    frame += await reader.readexactly(length - len(frame))
                response = await self.answer(frame)
                if response is None:
                    if crc16(frame[:-2]) != int.from_bytes(frame[-2:], "little"):
                        await _read_until_quiet(reader)  # resync after garbage
                    continue
                writer.write(response)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._clients.discard(writer)
            writer.close()

    # serial port -------------------------------------------------------------

    async def _start_serial(self) -> None:
        try:
            import serial
        except ImportError:
            raise RuntimeError("modbus_rtu.serial needs pyserial: pip install 'fakeplc[serial]'") from None
        spec = self.spec
        char_time = 11 / spec.baudrate
        self._serial = serial.Serial(
            spec.serial,
            baudrate=spec.baudrate,
            parity=spec.parity,
            stopbits=spec.stopbits,
            bytesize=spec.bytesize,
            timeout=0.05,
            inter_byte_timeout=max(3.5 * char_time, 0.002),
        )
        self._stop.clear()
        loop = asyncio.get_running_loop()
        self._thread = threading.Thread(target=self._serial_loop, args=(loop,), name="fakeplc-rtu", daemon=True)
        self._thread.start()
        log.info("Modbus RTU on %s at %s baud, unit %s", spec.serial, spec.baudrate, spec.unit)

    def _serial_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        port = self._serial
        buffer = b""
        while not self._stop.is_set():
            try:
                chunk = port.read(256)
            except Exception:
                if self._stop.is_set():
                    return
                log.exception("Modbus RTU: serial read failed")
                return
            if not chunk:
                buffer = b""  # a gap ends any partial frame
                continue
            buffer += chunk
            while buffer:
                length = request_length(buffer)
                if length is None:
                    break
                if length == -1:
                    length = len(buffer)
                if len(buffer) < length:
                    break
                frame, buffer = buffer[:length], buffer[length:]
                future = asyncio.run_coroutine_threadsafe(self.answer(frame), loop)
                try:
                    response = future.result(5)
                except Exception:
                    log.exception("Modbus RTU: request failed")
                    response = None
                if response is not None:
                    with contextlib.suppress(Exception):
                        port.write(response)
                        port.flush()


async def _read_until_quiet(reader: asyncio.StreamReader, gap: float = 0.02) -> bytes:
    data = b""
    while True:
        try:
            chunk = await asyncio.wait_for(reader.read(256), gap)
        except asyncio.TimeoutError:
            return data
        if not chunk:
            return data
        data += chunk
