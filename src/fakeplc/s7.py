"""A small Siemens S7 server (S7comm over ISO-on-TCP, port 102).

It speaks enough of the protocol for Snap7, nodes7 and similar clients:
the COTP connect, PDU size negotiation, and the Read Var and Write Var
jobs on the I, Q, M and DB areas. Tags are placed with addresses such as
``DB1.DBD0``, ``DB1.DBX4.0``, ``MW10`` or ``Q0.1``.

Bytes that no tag covers behave like plain memory: they read as zero and
keep what a client writes there. A data block exists when at least one tag
lives in it; reading any other block fails with "object does not exist",
as on a real CPU.
"""

from __future__ import annotations

import asyncio
import logging
import struct
import zlib
from collections.abc import Awaitable, Callable

from .config import S7Spec
from .tags import TagTable
from .types import from_s7_bytes, s7_byte_count, to_s7_bytes

__all__ = ["S7Server"]

log = logging.getLogger(__name__)

AREA_CODES = {0x81: "I", 0x82: "Q", 0x83: "M", 0x84: "DB"}

# Read Var / Write Var item return codes
OK = 0xFF
ACCESS_DENIED = 0x03
OUT_OF_RANGE = 0x05
TYPE_NOT_SUPPORTED = 0x06
TYPE_INCONSISTENT = 0x07
NO_OBJECT = 0x0A

# request transport size -> bytes per element (0 = one bit)
_ELEMENT_SIZE = {0x01: 0, 0x02: 1, 0x03: 1, 0x04: 2, 0x05: 2, 0x06: 4, 0x07: 4, 0x08: 4}

_AreaKey = tuple[str, int]


class _Area:
    """One memory area (I, Q, M or one data block) and the tags in it."""

    def __init__(self) -> None:
        self.memory = bytearray()
        self.tags: list[tuple[str, int, int, int | None]] = []  # name, byte, size, bit

    def ensure(self, end: int) -> None:
        if len(self.memory) < end:
            self.memory.extend(bytes(end - len(self.memory)))


class S7Server:
    def __init__(
        self,
        table: TagTable,
        spec: S7Spec,
        on_change: Callable[[], Awaitable[None]] | None = None,
        plc_name: str = "plc",
    ) -> None:
        self.table = table
        self.plc_name = plc_name
        self.serial = zlib.crc32(plc_name.encode())
        self.spec = spec
        self.on_change = on_change
        self.port = spec.port
        self._server: asyncio.base_events.Server | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._areas: dict[_AreaKey, _Area] = {("I", 0): _Area(), ("Q", 0): _Area(), ("M", 0): _Area()}
        for name, tag in table.specs.items():
            if tag.s7 is None:
                continue
            area = self._areas.setdefault((tag.s7.area, tag.s7.db), _Area())
            area.tags.append((name, tag.s7.byte, s7_byte_count(tag.type, tag.length), tag.s7.bit))

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.spec.host, self.spec.port)
        self.port = self._server.sockets[0].getsockname()[1]
        log.info("S7 listening on %s:%s", self.spec.host, self.port)

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        for writer in list(self._clients):
            writer.close()
        await self._server.wait_closed()
        self._server = None

    # transport -------------------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        pdu_size = self.spec.pdu_size
        try:
            while True:
                version, _, length = struct.unpack(">BBH", await reader.readexactly(4))
                if version != 3 or length < 7:
                    break
                body = await reader.readexactly(length - 4)
                cotp_len, cotp_type = body[0], body[1]
                if cotp_type == 0xE0:  # connection request
                    writer.write(_tpkt(_connect_confirm(body[: cotp_len + 1])))
                elif cotp_type == 0xF0:  # data
                    payload = body[cotp_len + 1 :]
                    if not payload:
                        continue
                    response, pdu_size = await self._process(payload, pdu_size)
                    if response is not None:
                        writer.write(_tpkt(b"\x02\xf0\x80" + response))
                elif cotp_type == 0x80:  # disconnect request
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._clients.discard(writer)
            writer.close()

    async def _process(self, pdu: bytes, pdu_size: int) -> tuple[bytes | None, int]:
        if len(pdu) < 10 or pdu[0] != 0x32:
            return None, pdu_size
        rosctr = pdu[1]
        ref = pdu[4:6]
        param_len, data_len = struct.unpack(">HH", pdu[6:10])
        if rosctr == 0x07:  # userdata: system status list reads, nothing else
            return self._userdata(pdu, ref, param_len, data_len), pdu_size
        if rosctr != 0x01:
            return None, pdu_size
        params = pdu[10 : 10 + param_len]
        data = pdu[10 + param_len : 10 + param_len + data_len]
        function = params[0] if params else 0
        if function == 0xF0:  # setup communication
            requested = struct.unpack(">H", params[6:8])[0] if len(params) >= 8 else pdu_size
            pdu_size = max(240, min(requested, self.spec.pdu_size))
            reply = params[:6] + struct.pack(">H", pdu_size)
            return _ack(ref, reply, b""), pdu_size
        if function == 0x04:
            items = _parse_items(params)
            if items is None:
                return _ack(ref, b"", b"", error=0x8104), pdu_size
            return _ack(ref, bytes([0x04, len(items)]), self._read_items(items)), pdu_size
        if function == 0x05:
            items = _parse_items(params)
            if items is None:
                return _ack(ref, b"", b"", error=0x8104), pdu_size
            codes, changed = self._write_items(items, data)
            if changed and self.on_change is not None:
                await self.on_change()
            return _ack(ref, bytes([0x05, len(items)]), bytes(codes)), pdu_size
        # function not implemented
        return _ack(ref, params[:1], b"", error=0x8104), pdu_size

    # memory ----------------------------------------------------------------

    def _image(self, area: _Area, start: int, end: int) -> bytearray:
        """Bytes ``start..end`` of an area with every tag value filled in."""
        area.ensure(end)
        values = self.table.snapshot()
        for name, byte, size, bit in area.tags:
            if byte + size <= start or byte >= end:
                continue
            tag = self.table.specs[name]
            if bit is not None:
                if values[name]:
                    area.memory[byte] |= 1 << bit
                else:
                    area.memory[byte] &= ~(1 << bit) & 0xFF
            else:
                area.memory[byte : byte + size] = to_s7_bytes(tag.type, values[name], tag.length)
        return area.memory[start:end]

    def _locate(self, item: tuple[int, int, int, int, int]) -> tuple[_Area, int, int, int | None] | int:
        """Resolve a request item to (area, first byte, byte count, bit) or a return code."""
        transport, amount, db, area_code, address = item
        name = AREA_CODES.get(area_code)
        if name is None or transport not in _ELEMENT_SIZE:
            return TYPE_NOT_SUPPORTED if name is not None else NO_OBJECT
        area = self._areas.get((name, db if name == "DB" else 0))
        if area is None:
            return NO_OBJECT
        byte = address >> 3
        if _ELEMENT_SIZE[transport] == 0:
            if amount != 1:
                return TYPE_INCONSISTENT
            return area, byte, 1, address & 7
        count = amount * _ELEMENT_SIZE[transport]
        if byte + count > 65536:
            return OUT_OF_RANGE
        return area, byte, count, None

    def _read_items(self, items: list[tuple[int, int, int, int, int]]) -> bytes:
        out = bytearray()
        for index, item in enumerate(items):
            located = self._locate(item)
            if isinstance(located, int):
                chunk = bytes([located, 0x00, 0x00, 0x00])
            else:
                area, byte, count, bit = located
                image = self._image(area, byte, byte + count)
                if bit is not None:
                    chunk = bytes([OK, 0x03, 0x00, 0x01, (image[0] >> bit) & 1])
                else:
                    chunk = bytes([OK, 0x04]) + struct.pack(">H", count * 8) + bytes(image)
            out += chunk
            if len(chunk) % 2 and index < len(items) - 1:
                out += b"\x00"
        return bytes(out)

    def _write_items(self, items: list[tuple[int, int, int, int, int]], data: bytes) -> tuple[list[int], bool]:
        codes: list[int] = []
        changed = False
        pos = 0
        for index, item in enumerate(items):
            if pos + 4 > len(data):
                codes.append(TYPE_INCONSISTENT)
                continue
            transport, length = data[pos + 1], struct.unpack(">H", data[pos + 2 : pos + 4])[0]
            size = length if transport in (0x03, 0x07, 0x09) else length // 8
            payload = data[pos + 4 : pos + 4 + size]
            pos += 4 + size
            if size % 2 and index < len(items) - 1:
                pos += 1
            located = self._locate(item)
            if isinstance(located, int):
                codes.append(located)
                continue
            area, byte, count, bit = located
            if len(payload) != count:
                codes.append(TYPE_INCONSISTENT)
                continue
            code = self._write(area, byte, bytes(payload), bit)
            codes.append(code)
            changed = changed or code == OK
        return codes, changed

    def _write(self, area: _Area, start: int, payload: bytes, bit: int | None) -> int:
        end = start + len(payload)
        image = bytearray(self._image(area, start, end))
        if bit is not None:
            if payload[0] & 1:
                image[0] |= 1 << bit
            else:
                image[0] &= ~(1 << bit) & 0xFF
        else:
            image[:] = payload
        updates: dict[str, object] = {}
        current = self.table.snapshot()
        for name, byte, size, tag_bit in area.tags:
            if byte + size <= start or byte >= end:
                continue
            if bit is not None and tag_bit is not None and (byte != start or tag_bit != bit):
                continue
            tag = self.table.specs[name]
            if tag_bit is not None:
                value: object = bool(image[byte - start] >> tag_bit & 1)
            else:
                full = bytearray(self._image(area, byte, byte + size))
                lo, hi = max(start, byte), min(end, byte + size)
                full[lo - byte : hi - byte] = image[lo - start : hi - start]
                try:
                    value = from_s7_bytes(tag.type, bytes(full), tag.length)
                except (UnicodeDecodeError, IndexError, struct.error):
                    return TYPE_INCONSISTENT
            if value == current[name]:
                continue
            if tag.readonly:
                return ACCESS_DENIED
            updates[name] = value
        try:
            self.table.set_many(updates, protocol="s7")
        except (TypeError, ValueError):
            return TYPE_INCONSISTENT
        # keep what the client wrote to bytes that no tag covers
        area.memory[start:end] = image
        return OK

    def _userdata(self, pdu: bytes, ref: bytes, param_len: int, data_len: int) -> bytes:
        params = pdu[10 : 10 + param_len]
        data = pdu[10 + param_len : 10 + param_len + data_len]
        group, subfunction = (params[5] & 0x0F, params[6]) if len(params) >= 8 else (0, 0)
        if group == 4 and subfunction == 1 and len(data) >= 8:
            szl_id, index = struct.unpack(">HH", data[4:8])
            records = self._szl(szl_id)
            if records is not None:
                size = len(records[0]) if records else 0
                body = struct.pack(">HHHH", szl_id, index, size, len(records)) + b"".join(records)
                return _userdata_reply(params, ref, 0, bytes([OK, 0x09]) + struct.pack(">H", len(body)) + body)
        return _userdata_reply(params, ref, 0xD401, b"\x0a\x00\x00\x00")

    def _szl(self, szl_id: int) -> list[bytes] | None:
        """Records of the few system status lists clients ask for."""
        if szl_id == 0x0424:  # operating mode: RUN
            return [b"\x44\x33\x01\x08" + bytes(16)]
        if szl_id == 0x001C:  # component identification
            texts = {
                1: self.plc_name,
                2: "fakeplc CPU",
                3: "",
                4: "fakeplc, a simulated PLC",
                5: f"S FAKE-{self.serial:08X}",
                7: "fakeplc",
                8: "",
            }
            return [
                struct.pack(">H", i) + text.encode("ascii", "replace")[:32].ljust(32, b"\x00")
                for i, text in texts.items()
            ]
        if szl_id == 0x0011:  # module identification (order number)
            return [struct.pack(">H", 1) + b"FAKEPLC-S7".ljust(20, b" ") + b"\x00\x00\x00\x01\x00\x01"]
        return None


def _tpkt(payload: bytes) -> bytes:
    return struct.pack(">BBH", 3, 0, len(payload) + 4) + payload


def _connect_confirm(request: bytes) -> bytes:
    # request: length, 0xE0, dst ref (2), src ref (2), class, parameters...
    src_ref = request[4:6]
    params = request[7:]
    reply = b"\xd0" + src_ref + b"\x00\x01" + b"\x00" + params
    return bytes([len(reply)]) + reply


def _parse_items(params: bytes) -> list[tuple[int, int, int, int, int]] | None:
    if len(params) < 2:
        return None
    count = params[1]
    items = []
    pos = 2
    for _ in range(count):
        spec = params[pos : pos + 12]
        if len(spec) < 12 or spec[0] != 0x12 or spec[2] != 0x10:
            return None
        transport = spec[3]
        amount, db = struct.unpack(">HH", spec[4:8])
        area = spec[8]
        address = int.from_bytes(spec[9:12], "big")
        items.append((transport, amount, db, area, address))
        pos += 2 + spec[1]
    return items


def _ack(ref: bytes, params: bytes, data: bytes, error: int = 0) -> bytes:
    header = b"\x32\x03\x00\x00" + ref + struct.pack(">HHH", len(params), len(data), error)
    return header + params + data


def _userdata_reply(request_params: bytes, ref: bytes, error: int, data: bytes) -> bytes:
    params = bytearray(request_params[:8].ljust(8, b"\x00"))
    params[3] = 0x08  # parameter length of a response
    params[4] = 0x12  # method is "response"
    params[5] = (params[5] & 0x0F) | 0x80  # kind is "response"
    params += b"\x00\x00" + struct.pack(">H", error)  # data unit ref, last data unit, error code
    header = b"\x32\x07\x00\x00" + ref + struct.pack(">HH", len(params), len(data))
    return header + bytes(params) + data
