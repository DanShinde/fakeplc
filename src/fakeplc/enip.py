"""A small EtherNet/IP server that looks like a Logix controller.

Every tag is reachable by its name with the Logix tag services (Read Tag,
Write Tag, their fragmented forms, Read Modify Write and Multiple Service
Packet), over unconnected or connected (Forward Open) messaging. That is
what st-ethernet-ip (FUXA's "generic EtherNet/IP" driver), pycomm3 and
similar clients use.

Dotted names become structures, as in a real controller: ``Motor.Speed``
is the member ``Speed`` of a tag ``Motor``. The tag list (Get Instance
Attribute List on the symbol class) and the structure templates are
served too, so clients that upload the tag list first, such as pycomm3's
``LogixDriver``, work. Strings are Logix ``STRING`` (82 characters).

ListIdentity is answered over TCP and UDP on the same port.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import random
import socket
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .config import EnipSpec
from .tags import TagTable

__all__ = ["EnipServer"]

log = logging.getLogger(__name__)

# encapsulation commands
NOP = 0x00
LIST_SERVICES = 0x04
LIST_IDENTITY = 0x63
LIST_INTERFACES = 0x64
REGISTER_SESSION = 0x65
UNREGISTER_SESSION = 0x66
SEND_RR_DATA = 0x6F
SEND_UNIT_DATA = 0x70

# CIP general status codes
SUCCESS = 0x00
CONNECTION_FAILURE = 0x01
PATH_SEGMENT_ERROR = 0x04
PATH_UNKNOWN = 0x05
PARTIAL = 0x06
NOT_SUPPORTED = 0x08
INVALID_VALUE = 0x09
PRIVILEGE = 0x0F
NOT_ENOUGH_DATA = 0x13
ATTRIBUTE_NOT_SUPPORTED = 0x14
EMBEDDED_ERROR = 0x1E
GENERAL_ERROR = 0xFF

# CIP services
GET_ATTRIBUTES_ALL = 0x01
GET_ATTRIBUTE_LIST = 0x03
MULTIPLE_SERVICE = 0x0A
GET_ATTRIBUTE_SINGLE = 0x0E
READ_TAG = 0x4C
WRITE_TAG = 0x4D
READ_MODIFY_WRITE = 0x4E
FORWARD_CLOSE = 0x4E
READ_FRAGMENTED = 0x52
UNCONNECTED_SEND = 0x52
WRITE_FRAGMENTED = 0x53
FORWARD_OPEN = 0x54
LARGE_FORWARD_OPEN = 0x5B
GET_INSTANCE_ATTRIBUTE_LIST = 0x55

STRUCT = 0x02A0
STRING_HANDLE = 0x0FCE
STRING_TEMPLATE = 0x0FCE
STRING_CHARS = 82
STRING_SIZE = 88  # DINT LEN + SINT[82] DATA + 2 pad bytes

#: fakeplc type -> (CIP type code, struct format, size)
ATOMIC: dict[str, tuple[int, str, int]] = {
    "bool": (0xC1, "<B", 1),
    "int": (0xC3, "<h", 2),
    "uint": (0xC7, "<H", 2),
    "dint": (0xC4, "<i", 4),
    "udint": (0xC8, "<I", 4),
    "real": (0xCA, "<f", 4),
    "lreal": (0xCB, "<d", 8),
}
#: every atomic type a client may write with -> struct format
WRITE_FORMATS: dict[int, str] = {
    0xC1: "<B",
    0xC2: "<b",
    0xC3: "<h",
    0xC4: "<i",
    0xC5: "<q",
    0xC6: "<B",
    0xC7: "<H",
    0xC8: "<I",
    0xC9: "<Q",
    0xCA: "<f",
    0xCB: "<d",
}

MAX_REPLY = 480  # bytes of tag data per reply before a fragmented read must continue

VENDOR = 1
DEVICE_TYPE = 0x0E  # programmable logic controller
PRODUCT_CODE = 0x0FAC
REVISION = (32, 11)


class _CipError(Exception):
    def __init__(self, status: int, extended: int | None = None) -> None:
        super().__init__(status)
        self.status = status
        self.extended = extended


@dataclass
class _Struct:
    """A folder of dotted tag names, served as a Logix structure (UDT)."""

    name: str
    instance: int
    handle: int
    members: list[tuple[str, str]] = field(default_factory=list)  # member name, full name
    offsets: dict[str, int] = field(default_factory=dict)
    size: int = 0
    align: int = 1
    definition: bytes = b""


def _segments(path: bytes) -> list[tuple[str, Any]]:
    """Decode a padded EPATH into (kind, value) pairs."""
    out: list[tuple[str, Any]] = []
    pos = 0
    while pos < len(path):
        seg = path[pos]
        if seg == 0x91:
            length = path[pos + 1]
            out.append(("symbol", path[pos + 2 : pos + 2 + length].decode("ascii", errors="replace")))
            pos += 2 + length + (length & 1)
        elif seg in (0x20, 0x24, 0x28, 0x2C, 0x30):
            kind = {0x20: "class", 0x24: "instance", 0x28: "element", 0x2C: "point", 0x30: "attribute"}[seg]
            out.append((kind, path[pos + 1]))
            pos += 2
        elif seg in (0x21, 0x25, 0x29, 0x2D, 0x31):
            kind = {0x21: "class", 0x25: "instance", 0x29: "element", 0x2D: "point", 0x31: "attribute"}[seg]
            out.append((kind, struct.unpack("<H", path[pos + 2 : pos + 4])[0]))
            pos += 4
        elif seg in (0x2A, 0x26):
            kind = "element" if seg == 0x2A else "instance"
            out.append((kind, struct.unpack("<I", path[pos + 2 : pos + 6])[0]))
            pos += 6
        elif seg & 0xE0 == 0x00:  # port segment
            if seg & 0x10:
                length = path[pos + 1]
                pos += 2 + length + (length & 1)
            else:
                pos += 2
            out.append(("port", seg & 0x0F))
        else:
            raise _CipError(PATH_SEGMENT_ERROR)
    return out


def _reply(service: int, status: int = SUCCESS, data: bytes = b"", extended: int | None = None) -> bytes:
    ext = b"" if extended is None else struct.pack("<H", extended)
    return bytes([service | 0x80, 0, status, len(ext) // 2]) + ext + data


class EnipServer:
    def __init__(
        self,
        table: TagTable,
        spec: EnipSpec,
        plc_name: str = "plc",
        on_change: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.table = table
        self.spec = spec
        self.plc_name = plc_name
        self.on_change = on_change
        self.port = spec.port
        self.serial = random.Random(plc_name).getrandbits(32)
        self._server: asyncio.base_events.Server | None = None
        self._udp: asyncio.DatagramTransport | None = None
        self._clients: set[asyncio.StreamWriter] = set()
        self._sessions = itertools.count(0x1001)
        self._connection_ids = itertools.count(0x10000001)
        self._lower = {name.lower(): name for name in table.specs}
        self._fragments: dict[str, bytes] = {}
        self._connections: dict[bytes, bytes] = {}  # O->T connection id -> T->O connection id
        self._build_symbols()

    # symbol directory --------------------------------------------------------

    def _build_symbols(self) -> None:
        self._folders: dict[str, _Struct] = {}
        self._top: list[str] = []  # top-level symbols; instance id = index + 1
        templates = itertools.count(0x100)
        for name in self.table.specs:
            parts = name.split(".")
            if parts[0] not in self._top:
                self._top.append(parts[0])
            for depth in range(1, len(parts)):
                folder = ".".join(parts[:depth])
                if folder not in self._folders:
                    tid = next(templates)
                    self._folders[folder] = _Struct(folder, tid, 0x1000 + tid)
                member = parts[depth]
                full = ".".join(parts[: depth + 1])
                if all(m != member for m, _ in self._folders[folder].members):
                    self._folders[folder].members.append((member, full))
        self._lower.update({folder.lower(): folder for folder in self._folders})
        # lay out the structures, deepest first
        for folder in sorted(self._folders, key=lambda f: -f.count(".")):
            self._layout(self._folders[folder])

    def _member_shape(self, full: str) -> tuple[int, int, int, int]:
        """(symbol type, info, size, alignment) of a symbol."""
        if full in self._folders:
            folder = self._folders[full]
            return 0x8000 | folder.instance, 0, folder.size, folder.align
        tag = self.table.specs[full]
        if tag.type == "string":
            return 0x8000 | STRING_TEMPLATE, 0, STRING_SIZE, 4
        code, _fmt, size = ATOMIC[tag.type]
        return code, 0, size, size

    def _layout(self, folder: _Struct) -> None:
        offset = 0
        align = 1
        info = b""
        for _member, full in folder.members:
            symbol_type, member_info, size, member_align = self._member_shape(full)
            offset = -(-offset // member_align) * member_align
            folder.offsets[full] = offset
            info += struct.pack("<HHI", member_info, symbol_type & 0xFFFF, offset)
            offset += size
            align = max(align, member_align)
        align = max(align, 4)
        folder.size = -(-offset // align) * align
        folder.align = align
        type_name = folder.name.replace(".", "_")
        names = f"{type_name};n{folder.handle:08X}\x00" + "".join(f"{m}\x00" for m, _ in folder.members)
        folder.definition = info + names.encode("ascii")

    def _string_definition(self) -> bytes:
        info = struct.pack("<HHI", 0, 0xC4, 0) + struct.pack("<HHI", STRING_CHARS, 0xC2, 4)
        return info + b"ASCIISTRING82;n0FCE0000\x00LEN\x00DATA\x00"

    def _resolve(self, segments: list[tuple[str, Any]]) -> str:
        """Full symbol name (tag or folder) addressed by a request path."""
        parts: list[str] = []
        kinds = [kind for kind, _ in segments]
        if kinds[:2] == ["class", "instance"] and segments[0][1] == 0x6B:
            index = segments[1][1] - 1
            if not 0 <= index < len(self._top):
                raise _CipError(PATH_UNKNOWN)
            parts.append(self._top[index])
            segments = segments[2:]
        for kind, value in segments:
            if kind == "symbol":
                parts.append(value)
            elif kind == "element":
                if value != 0:
                    raise _CipError(GENERAL_ERROR, 0x2105)
            else:
                raise _CipError(PATH_SEGMENT_ERROR)
        if not parts:
            raise _CipError(PATH_SEGMENT_ERROR)
        name = self._lower.get(".".join(parts).lower())
        if name is None:
            raise _CipError(PATH_SEGMENT_ERROR)
        return name

    # value encoding ------------------------------------------------------------

    def _encode(self, name: str, values: dict[str, Any]) -> tuple[bytes, bytes]:
        """(type field, data) of a symbol's current value."""
        if name in self._folders:
            folder = self._folders[name]
            return struct.pack("<HH", STRUCT, folder.handle), self._struct_bytes(folder, values)
        tag = self.table.specs[name]
        if tag.type == "string":
            return struct.pack("<HH", STRUCT, STRING_HANDLE), _string_bytes(values[name])
        code, fmt, _size = ATOMIC[tag.type]
        value = (1 if values[name] else 0) if tag.type == "bool" else values[name]
        return struct.pack("<H", code), struct.pack(fmt, value)

    def _struct_bytes(self, folder: _Struct, values: dict[str, Any]) -> bytes:
        data = bytearray(folder.size)
        for _member, full in folder.members:
            _type, member = self._encode(full, values)
            offset = folder.offsets[full]
            data[offset : offset + len(member)] = member
        return bytes(data)

    def _decode(self, name: str, type_field: bytes, data: bytes) -> Any:
        tag = self.table.specs.get(name)
        if tag is None:
            raise _CipError(PRIVILEGE)  # whole-structure writes are not supported
        code = struct.unpack("<H", type_field[:2])[0]
        if tag.type == "string":
            if code == STRUCT:
                length = struct.unpack("<i", data[:4])[0]
                raw = data[4 : 4 + max(0, min(length, STRING_CHARS))]
            elif code == 0xDA:  # SHORT_STRING
                raw = data[1 : 1 + data[0]]
            elif code == 0xD0:  # STRING (UINT length)
                raw = data[2 : 2 + struct.unpack("<H", data[:2])[0]]
            else:
                raise _CipError(GENERAL_ERROR, 0x2107)
            return raw.decode("ascii", errors="replace")
        fmt = WRITE_FORMATS.get(code)
        if fmt is None:
            raise _CipError(GENERAL_ERROR, 0x2107)
        size = struct.calcsize(fmt)
        if len(data) < size:
            raise _CipError(NOT_ENOUGH_DATA)
        value = struct.unpack(fmt, data[:size])[0]
        if tag.type == "bool":
            return bool(value)
        if tag.type in ("real", "lreal") or code not in (0xCA, 0xCB):
            return value
        if not float(value).is_integer():
            raise _CipError(GENERAL_ERROR, 0x2107)
        return int(value)

    def _store(self, name: str, value: Any) -> None:
        tag = self.table.specs[name]
        if tag.readonly:
            raise _CipError(PRIVILEGE)
        try:
            self.table.set(name, value, protocol="enip")
        except (TypeError, ValueError):
            raise _CipError(INVALID_VALUE) from None

    # CIP services --------------------------------------------------------------

    async def _request(self, message: bytes, changed: list[bool]) -> bytes:
        if len(message) < 2:
            return _reply(0, NOT_ENOUGH_DATA)
        service, words = message[0], message[1]
        path = message[2 : 2 + words * 2]
        data = message[2 + words * 2 :]
        try:
            segments = _segments(path)
            return await self._dispatch(service, segments, data, changed)
        except _CipError as exc:
            return _reply(service, exc.status, extended=exc.extended)
        except (struct.error, IndexError):
            return _reply(service, NOT_ENOUGH_DATA)

    async def _dispatch(self, service: int, segments: list[tuple[str, Any]], data: bytes, changed: list[bool]) -> bytes:
        cls = segments[0][1] if segments and segments[0][0] == "class" else None
        instance = segments[1][1] if len(segments) > 1 and segments[1][0] == "instance" else None
        if cls == 0x06:
            if service == UNCONNECTED_SEND:
                length = struct.unpack("<H", data[2:4])[0]
                return await self._request(data[4 : 4 + length], changed)
            if service in (FORWARD_OPEN, LARGE_FORWARD_OPEN):
                return self._forward_open(service, data)
            if service == FORWARD_CLOSE:
                return _reply(service, data=data[2:10] + b"\x00\x00")
            raise _CipError(NOT_SUPPORTED)
        if cls == 0x02 and service == MULTIPLE_SERVICE:
            return await self._multiple(data, changed)
        if cls == 0x01:
            return self._identity(service, segments)
        if cls == 0x64 and service == GET_ATTRIBUTES_ALL:
            name = self.plc_name.encode("ascii", errors="replace")
            return _reply(service, data=struct.pack("<H", len(name)) + name)
        if cls == 0x6B and service == GET_INSTANCE_ATTRIBUTE_LIST:
            return self._tag_list(instance or 0, data)
        if cls == 0x6C:
            return self._template(service, instance or 0, data)
        if service in (READ_TAG, READ_FRAGMENTED):
            return self._read(service, self._resolve(segments), data)
        if service in (WRITE_TAG, WRITE_FRAGMENTED, READ_MODIFY_WRITE):
            response = self._write(service, self._resolve(segments), data)
            changed[0] = True
            return response
        if cls is not None:
            raise _CipError(PATH_UNKNOWN)
        raise _CipError(NOT_SUPPORTED)

    def _read(self, service: int, name: str, data: bytes) -> bytes:
        count = struct.unpack("<H", data[:2])[0] if len(data) >= 2 else 1
        if count != 1:
            raise _CipError(GENERAL_ERROR, 0x2105)
        type_field, value = self._encode(name, self.table.snapshot())
        if service == READ_TAG:
            if len(value) > MAX_REPLY:
                raise _CipError(GENERAL_ERROR, 0x2104)  # too big: use a fragmented read
            return _reply(service, data=type_field + value)
        offset = struct.unpack("<I", data[2:6])[0]
        if offset > len(value):
            raise _CipError(GENERAL_ERROR, 0x2105)
        chunk = value[offset : offset + MAX_REPLY]
        status = PARTIAL if offset + len(chunk) < len(value) else SUCCESS
        return _reply(service, status, type_field + chunk)

    def _write(self, service: int, name: str, data: bytes) -> bytes:
        if service == READ_MODIFY_WRITE:
            tag = self.table.specs.get(name)
            if tag is None or tag.type not in ("int", "uint", "dint", "udint"):
                raise _CipError(GENERAL_ERROR, 0x2107)
            size = struct.unpack("<H", data[:2])[0]
            or_mask = int.from_bytes(data[2 : 2 + size], "little")
            and_mask = int.from_bytes(data[2 + size : 2 + 2 * size], "little")
            _code, fmt, width = ATOMIC[tag.type]
            current = int.from_bytes(struct.pack(fmt, self.table.get(name)), "little")
            raw = ((current | or_mask) & and_mask & ((1 << (8 * width)) - 1)).to_bytes(width, "little")
            self._store(name, struct.unpack(fmt, raw)[0])
            return _reply(service)
        type_code = struct.unpack("<H", data[:2])[0]
        type_len = 4 if type_code == STRUCT else 2
        type_field = data[:type_len]
        count = struct.unpack("<H", data[type_len : type_len + 2])[0]
        if count != 1:
            raise _CipError(GENERAL_ERROR, 0x2105)
        if service == WRITE_TAG:
            payload = data[type_len + 2 :]
        else:
            offset = struct.unpack("<I", data[type_len + 2 : type_len + 6])[0]
            payload = data[type_len + 6 :]
            pending = self._fragments.get(name, b"")
            if offset != len(pending) and offset != 0:
                raise _CipError(GENERAL_ERROR, 0x2105)
            payload = (pending if offset else b"") + payload
            _type, full = self._encode(name, self.table.snapshot())
            if len(payload) < len(full):
                self._fragments[name] = payload
                return _reply(service)
            self._fragments.pop(name, None)
        self._store(name, self._decode(name, type_field, payload))
        return _reply(service)

    async def _multiple(self, data: bytes, changed: list[bool]) -> bytes:
        count = struct.unpack("<H", data[:2])[0]
        offsets = list(struct.unpack(f"<{count}H", data[2 : 2 + 2 * count]))
        bounds = [*offsets, len(data)]
        replies = []
        for index in range(count):
            replies.append(await self._request(data[bounds[index] : bounds[index + 1]], changed))
        status = SUCCESS if all(r[2] in (SUCCESS, PARTIAL) for r in replies) else EMBEDDED_ERROR
        out = struct.pack("<H", count)
        position = 2 + 2 * count
        table = b""
        body = b""
        for reply in replies:
            table += struct.pack("<H", position + len(body))
            body += reply
        return _reply(MULTIPLE_SERVICE, status, out + table + body)

    def _forward_open(self, service: int, data: bytes) -> bytes:
        large = service == LARGE_FORWARD_OPEN
        t_o_id = data[6:10]
        serials = data[10:18]  # connection serial, vendor id, originator serial
        rpi_o_t = data[22:26]
        rpi_t_o = data[28:32] if large is False else data[30:34]
        o_t_id = next(self._connection_ids)
        self._connections[struct.pack("<I", o_t_id)] = t_o_id
        body = struct.pack("<I", o_t_id) + t_o_id + serials + rpi_o_t + rpi_t_o + b"\x00\x00"
        return _reply(service, data=body)

    def _identity_bytes(self) -> bytes:
        name = self.spec.product_name.encode("ascii", errors="replace")[:32]
        return (
            struct.pack("<HHHBBHI", VENDOR, DEVICE_TYPE, PRODUCT_CODE, REVISION[0], REVISION[1], 0x3060, self.serial)
            + bytes([len(name)])
            + name
        )

    def _identity(self, service: int, segments: list[tuple[str, Any]]) -> bytes:
        if service == GET_ATTRIBUTES_ALL:
            return _reply(service, data=self._identity_bytes())
        if service == GET_ATTRIBUTE_SINGLE:
            attribute = dict(segments).get("attribute")
            raw = self._identity_bytes()
            slices = {1: raw[0:2], 2: raw[2:4], 3: raw[4:6], 4: raw[6:8], 5: raw[8:10], 6: raw[10:14], 7: raw[14:]}
            if attribute not in slices:
                raise _CipError(ATTRIBUTE_NOT_SUPPORTED)
            return _reply(service, data=slices[attribute])
        raise _CipError(NOT_SUPPORTED)

    def _tag_list(self, start: int, data: bytes) -> bytes:
        count = struct.unpack("<H", data[:2])[0]
        attributes = struct.unpack(f"<{count}H", data[2 : 2 + 2 * count])
        out = b""
        status = SUCCESS
        for index, name in enumerate(self._top):
            instance = index + 1
            if instance < start:
                continue
            symbol_type, _info, size, _align = self._member_shape(name)
            readonly = name in self.table.specs and self.table.specs[name].readonly
            entry = struct.pack("<I", instance)
            for attribute in attributes:
                if attribute == 1:
                    raw = name.encode("ascii")
                    entry += struct.pack("<H", len(raw)) + raw
                elif attribute == 2:
                    entry += struct.pack("<H", symbol_type)
                elif attribute in (3, 6):
                    entry += struct.pack("<I", 1 << 26 if attribute == 6 else 0)
                elif attribute == 5:
                    entry += struct.pack("<I", instance)
                elif attribute == 7:
                    entry += struct.pack("<H", size)
                elif attribute == 8:
                    entry += bytes(12)
                elif attribute == 10:
                    entry += bytes([2 if readonly else 0])
                else:
                    raise _CipError(ATTRIBUTE_NOT_SUPPORTED)
            if out and len(out) + len(entry) > MAX_REPLY:
                status = PARTIAL
                break
            out += entry
        return _reply(GET_INSTANCE_ATTRIBUTE_LIST, status, out)

    def _template(self, service: int, instance: int, data: bytes) -> bytes:
        if instance == STRING_TEMPLATE:
            definition, size, members, handle = self._string_definition(), STRING_SIZE, 2, STRING_HANDLE
        else:
            folder = next((f for f in self._folders.values() if f.instance == instance), None)
            if folder is None:
                raise _CipError(PATH_UNKNOWN)
            definition, size, members, handle = folder.definition, folder.size, len(folder.members), folder.handle
        words = -(-(len(definition) + 21) // 4)
        if service == GET_ATTRIBUTE_LIST:
            count = struct.unpack("<H", data[:2])[0]
            out = struct.pack("<H", count)
            for attribute in struct.unpack(f"<{count}H", data[2 : 2 + 2 * count]):
                if attribute == 1:
                    out += struct.pack("<HHH", attribute, 0, handle)
                elif attribute == 2:
                    out += struct.pack("<HHH", attribute, 0, members)
                elif attribute == 4:
                    out += struct.pack("<HHI", attribute, 0, words)
                elif attribute == 5:
                    out += struct.pack("<HHI", attribute, 0, size)
                else:
                    out += struct.pack("<HH", attribute, ATTRIBUTE_NOT_SUPPORTED)
            return _reply(service, data=out)
        if service == READ_TAG:
            offset, length = struct.unpack("<IH", data[:6])
            padded = definition + bytes(words * 4 - 21 - len(definition))
            chunk = padded[offset : offset + min(length, MAX_REPLY)]
            status = PARTIAL if offset + len(chunk) < len(padded) else SUCCESS
            return _reply(service, status, chunk)
        raise _CipError(NOT_SUPPORTED)

    # encapsulation -------------------------------------------------------------

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.spec.host, self.spec.port)
        self.port = self._server.sockets[0].getsockname()[1]
        try:
            loop = asyncio.get_running_loop()
            transport, _protocol = await loop.create_datagram_endpoint(
                lambda: _Discovery(self), local_addr=(self.spec.host, self.port)
            )
            self._udp = transport
        except OSError as exc:
            log.warning("EtherNet/IP: no UDP ListIdentity on port %s: %s", self.port, exc)
        log.info("EtherNet/IP listening on %s:%s", self.spec.host, self.port)

    async def stop(self) -> None:
        if self._udp is not None:
            self._udp.close()
            self._udp = None
        if self._server is None:
            return
        self._server.close()
        for writer in list(self._clients):
            writer.close()
        await self._server.wait_closed()
        self._server = None

    def list_identity(self, address: str) -> bytes:
        try:
            ip = socket.inet_aton(address)
        except OSError:
            ip = bytes(4)
        name = self.spec.product_name.encode("ascii", errors="replace")[:32]
        item = (
            struct.pack("<H", 1)
            + struct.pack(">hH", 2, self.port)
            + ip
            + bytes(8)
            + struct.pack("<HHHBBHI", VENDOR, DEVICE_TYPE, PRODUCT_CODE, REVISION[0], REVISION[1], 0x3060, self.serial)
            + bytes([len(name)])
            + name
            + b"\x03"
        )
        return struct.pack("<HHH", 1, 0x0C, len(item)) + item

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._clients.add(writer)
        session = 0
        local = writer.get_extra_info("sockname")
        local_ip = local[0] if local else "0.0.0.0"
        try:
            while True:
                header = await reader.readexactly(24)
                command, length, handle, _status = struct.unpack("<HHII", header[:12])
                context = header[12:20]
                body = await reader.readexactly(length)
                status = 0
                reply = b""
                if command == NOP:
                    continue
                if command == LIST_IDENTITY:
                    reply = self.list_identity(local_ip)
                elif command == LIST_SERVICES:
                    reply = struct.pack("<HHHHH", 1, 0x100, 20, 1, 0x0120) + b"Communications\x00\x00"
                elif command == LIST_INTERFACES:
                    reply = struct.pack("<H", 0)
                elif command == REGISTER_SESSION:
                    session = next(self._sessions)
                    handle = session
                    reply = body[:4]
                elif command == UNREGISTER_SESSION:
                    break
                elif command in (SEND_RR_DATA, SEND_UNIT_DATA):
                    if session == 0 or handle != session:
                        status = 0x64  # invalid session handle
                    else:
                        reply = await self._send_data(command, body)
                        if not reply:
                            continue
                else:
                    status = 0x01  # invalid or unsupported command
                out = struct.pack("<HHII", command, len(reply), handle, status) + context + header[20:24] + reply
                writer.write(out)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self._clients.discard(writer)
            writer.close()

    async def _send_data(self, command: int, body: bytes) -> bytes:
        items = _cpf_items(body[6:])
        changed = [False]
        if command == SEND_RR_DATA:
            message = next((data for kind, data in items if kind == 0xB2), None)
            if message is None:
                return b""
            response = await self._request(message, changed)
            reply_items = [(0x0000, b""), (0xB2, response)]
        else:
            address = next((data for kind, data in items if kind == 0xA1), b"\x00\x00\x00\x00")
            message = next((data for kind, data in items if kind == 0xB1), None)
            if message is None or len(message) < 2:
                return b""
            response = await self._request(message[2:], changed)
            reply_items = [(0xA1, self._connections.get(address, address)), (0xB1, message[:2] + response)]
        if changed[0] and self.on_change is not None:
            await self.on_change()
        cpf = struct.pack("<H", len(reply_items)) + b"".join(
            struct.pack("<HH", kind, len(data)) + data for kind, data in reply_items
        )
        return body[:4] + b"\x00\x00" + cpf


def _cpf_items(data: bytes) -> list[tuple[int, bytes]]:
    count = struct.unpack("<H", data[:2])[0]
    items = []
    pos = 2
    for _ in range(count):
        kind, length = struct.unpack("<HH", data[pos : pos + 4])
        items.append((kind, data[pos + 4 : pos + 4 + length]))
        pos += 4 + length
    return items


def _string_bytes(value: str) -> bytes:
    raw = value.encode("ascii", errors="replace")[:STRING_CHARS]
    return struct.pack("<i", len(raw)) + raw + bytes(STRING_SIZE - 4 - len(raw))


class _Discovery(asyncio.DatagramProtocol):
    """Answers ListIdentity broadcasts on UDP."""

    def __init__(self, server: EnipServer) -> None:
        self.server = server
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) < 24 or self.transport is None:
            return
        command = struct.unpack("<H", data[:2])[0]
        if command != LIST_IDENTITY:
            return
        local = self.server.spec.host
        reply = self.server.list_identity(local if local not in ("", "0.0.0.0") else "127.0.0.1")
        header = struct.pack("<HHII", command, len(reply), 0, 0) + data[12:24]
        self.transport.sendto(header + reply, addr)
