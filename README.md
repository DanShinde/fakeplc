# fakeplc

[![CI](https://github.com/DanShinde/fakeplc/actions/workflows/ci.yml/badge.svg)](https://github.com/DanShinde/fakeplc/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/fakeplc)](https://pypi.org/project/fakeplc/)
[![Python](https://img.shields.io/pypi/pyversions/fakeplc)](https://pypi.org/project/fakeplc/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**A fake PLC for your test suite.** One YAML file gives you a PLC that speaks
**OPC UA** and **Modbus TCP** at the same time (and, if you turn them on, **Modbus RTU**,
**Siemens S7** and **EtherNet/IP**), plus a pytest plugin, so code
that talks to PLCs (SCADA, HMIs, Django and FastAPI dashboards, gateways, data
loggers) can be tested in CI without hardware.

![fakeplc serve showing client writes, then a pytest run passing](https://raw.githubusercontent.com/DanShinde/fakeplc/main/docs/demo.gif)

```python
import pytest

pytestmark = pytest.mark.fakeplc("line1.yaml")

def test_start_button_starts_the_motor(fake_plc):
    start_line(fake_plc.modbus_host, fake_plc.modbus_port)   # your code
    assert fake_plc.writes("Motor.Start") == [True]           # what it wrote
    fake_plc.scan(5)                                          # five PLC scans, no sleep()
    assert fake_plc.get("Motor.Speed") == 750.0
```

## Why fakeplc

- **One tag, every protocol.** `Tank.Level` is OPC UA node `ns=2;s=Tank.Level`,
  holding registers 0 to 1, `DB1.DBD6` over S7 and the Logix tag `Tank.Level` over
  EtherNet/IP. Write it one way, read it another, as on a real PLC.
- **Assert what your app did.** Every client write is recorded with tag, value
  and protocol: `fake_plc.writes("Pump.Setpoint") == [12.5]`.
- **No flaky sleeps.** Simulated signals and logic run on PLC scans. Tests call
  `scan(n)` and get the same result every time, however slow the CI runner is.
- **Fast.** One server per config for the whole test session, reset before each
  test in milliseconds.
- **PLC logic without Python.** One-line rules such as
  `Motor.Running = Motor.Start and not Motor.Fault`, checked by a safe
  expression evaluator (no `eval`).

## Install

```bash
pip install fakeplc
```

Python 3.10 or newer. OPC UA comes from [asyncua](https://github.com/FreeOpcUa/opcua-asyncio);
the Modbus, S7 and EtherNet/IP servers are built in and need nothing else. Modbus RTU on a
real serial port needs pyserial: `pip install "fakeplc[serial]"`.

## Docker

A ready-made image is published to `ghcr.io/danshinde/fakeplc` on every version tag
(linux/amd64 and linux/arm64), so non-Python tools (Node-RED, Grafana, Ignition,
docker-compose demos) can start a fake PLC with one line:

```console
$ docker run --rm -p 4840:4840 -p 5020:5020 ghcr.io/danshinde/fakeplc
# serves the bundled examples/line1.yaml: OPC UA on 4840, Modbus TCP on 5020

$ docker run --rm -p 4840:4840 -p 5020:5020 -v "$PWD/plc.yaml:/plc.yaml" \
    ghcr.io/danshinde/fakeplc serve /plc.yaml --host 0.0.0.0

$ docker run --rm -p 4840:4840 -p 5020:5020 -p 5021:5021 -p 102:102 -p 44818:44818 \
    ghcr.io/danshinde/fakeplc serve /app/examples/all-protocols.yaml --host 0.0.0.0
# every protocol, including S7 on port 102 (fine inside a container)
```

The image is built from `python:3.13-slim` and installs the package from the checkout at build time (`pip install .` in the Dockerfile — not `pip install fakeplc` at runtime), with `ENTRYPOINT ["fakeplc"]`,
so anything after the image name is passed to the `fakeplc` CLI; the default command
serves `examples/line1.yaml`. Build it yourself with `docker build -t fakeplc .`.

## Quick start

`line1.yaml`:

```yaml
plc: line1
scan_ms: 100            # one PLC scan every 100 ms
opcua:  {port: 4840}    # 0 = any free port, false = off
modbus: {port: 5020, word_order: big}

tags:
  Motor.Start:   {type: bool, modbus: coil 0}
  Motor.Fault:   {type: bool, modbus: coil 1}
  Motor.Running: {type: bool, modbus: discrete 0}
  Motor.Speed:   {type: real, modbus: input 0, unit: rpm}
  Tank.Level:    {type: real, modbus: holding 0, value: 42.5}
  Pump.Setpoint: {type: real, modbus: holding 2}
  Batch.Count:   {type: dint, modbus: holding 4}
  Line.Temp:     {type: real, modbus: input 2, sim: "noise(21.5, 0.3)"}

logic:
  - Motor.Running = Motor.Start and not Motor.Fault
  - Motor.Speed = min(Motor.Speed + 150, 1500) if Motor.Running else 0
  - Batch.Count = Batch.Count + 1 if Motor.Running else Batch.Count
```

Run it:

```console
$ fakeplc serve line1.yaml
fakeplc 0.1.0: PLC 'line1' with 8 tags
  OPC UA      opc.tcp://127.0.0.1:4840   node ids ns=2;s=<tag>
  Modbus TCP  127.0.0.1:5020   word order big
  Scan        every 100 ms

TAG            TYPE  MODBUS      ACCESS      START  SOURCE
Motor.Start    bool  coil 0      read/write  False
...
Press Ctrl+C to stop.
14:02:11.480  modbus wrote Motor.Start = True
14:02:15.122  opcua  wrote Pump.Setpoint = 12.5
```

Point any OPC UA or Modbus client at it (UaExpert, Node-RED, Ignition, pymodbus,
asyncua). Client writes are printed as they happen.

## In pytest

Installing fakeplc adds two fixtures.

| Fixture | What you get |
| --- | --- |
| `fake_plc` | A running PLC, reset to its start values before the test. One server per config for the whole session. |
| `fake_plc_factory(config, **kwargs)` | Extra PLCs (path or dict), stopped when the test ends. |

Choose the config, in order of priority:

```python
@pytest.mark.fakeplc("line1.yaml")          # relative to the test file, or a dict
```

```console
pytest --fakeplc tests/line1.yaml
```

```ini
[pytest]
fakeplc_config = tests/line1.yaml           # relative to rootdir
```

Under pytest, ports are picked free (so `pytest-xdist` works) and scans only run
when the test calls `scan()`. Use `@pytest.mark.fakeplc("x.yaml", keep_ports=True)`
to keep the ports from the file, and `autoscan=True` for a free-running PLC.

Give the addresses to the code under test, for example with pytest-django:

```python
@pytest.fixture(autouse=True)
def plc_settings(settings, fake_plc):
    settings.PLC_OPCUA_URL = fake_plc.opcua_url
    settings.PLC_MODBUS_PORT = fake_plc.modbus_port
```

For a web framework, [examples/fastapi](examples/fastapi/) is a worked example: a small FastAPI
app whose `GET /tank` reads `Tank.Level` over OPC UA and whose `POST /pump` writes
`Pump.Setpoint` over Modbus, tested with `TestClient` and
`@pytest.mark.fakeplc("../line1.yaml")` — run `pytest examples/fastapi` (CI does).

### The PLC API

| Call | Does |
| --- | --- |
| `get(tag)`, `values()` | Current value of one tag, or all |
| `set(tag, value)`, `set_many({...})` | Force values, as the PLC program would (not journaled) |
| `scan(n=1)` | Run n scans: `sim` signals, then `logic` rules in order |
| `writes(tag, protocol=None)` | Values clients wrote to a tag, oldest first |
| `journal(tag=None, protocol=None)` | Full `Write` records: tag, value, protocol, timestamp, scan |
| `wait_for(tag, value_or_predicate, timeout=5, written=False)` | Wait for a value, or for a client write with `written=True` |
| `await wait_for_async(...)` | The same for async tests |
| `reset()` | Start values back, journal cleared, simulated time to zero |
| `opcua_url`, `node_id(tag)`, `modbus_host`, `modbus_port` | Where to connect |
| `s7_port`, `enip_port`, `modbus_rtu_port` | Same for the other protocols, when they are on |

`FakePLC` also works outside pytest:

```python
from fakeplc import FakePLC

with FakePLC("line1.yaml", autoscan=False) as plc:
    ...
```

## YAML reference

| Key | Default | Meaning |
| --- | --- | --- |
| `plc` | `plc` | Name; the OPC UA folder under Objects |
| `scan_ms` | `100` | Scan period; simulated time `t` advances by this per scan |
| `autoscan` | `true` | Scan on a timer (`fakeplc serve`); pytest turns it off |
| `seed` | `0` | Seed for `noise()` |
| `opcua.port` / `host` / `namespace` | `4840` / `127.0.0.1` / `urn:fakeplc` | `port: false` turns OPC UA off |
| `modbus.port` / `host` | `5020` / `127.0.0.1` | `port: false` turns Modbus off |
| `modbus.word_order` | `big` | `big` = high word first (AB CD), `little` = CD AB |
| `modbus.unmapped` | `error` | Reads of unmapped addresses: `error` (exception 02) or `zero` |
| `modbus_rtu` | off | `true` or `{port: 5021}` for RTU frames over TCP, `{serial: COM3}` for a serial port |
| `modbus_rtu.unit` / `baudrate` / `parity` / `stopbits` / `bytesize` | `1` / `9600` / `N` / `1` / `8` | Serial settings; parity `N`, `E` or `O` |
| `s7` | off | `true` or `{port: 102, host: ..., pdu_size: 960}` |
| `enip` | off | `true` or `{port: 44818, host: ..., product_name: fakeplc}` |

**Tags.** Names are dotted (`Area.Machine.Signal`); the dots become OPC UA
folders. Each tag has:

| Field | Values |
| --- | --- |
| `type` | `bool`, `int` (16 bit), `uint`, `dint` (32 bit), `udint`, `real` (float32), `lreal` (float64), `string` |
| `modbus` | `coil N`, `discrete N`, `holding N`, `input N` (0-based); 32-bit types take 2 registers, `lreal` 4, a string `ceil(length / 2)` |
| `s7` | `DB1.DBD0`, `DB1.DBW4`, `DB1.DBX6.0`, `MW10`, `M0.1`, `I0.0` (or `E0.0`), `QD4` (or `AD4`); `lreal` and `string` use `DB1.DBB8` or `DB1.8` |
| `value` | Start value |
| `length` | String tags: max characters (default 32, required on Modbus). Over Modbus a string takes `ceil(length / 2)` registers, two ASCII bytes per register, NUL padded |
| `readonly` | Default: true for discrete inputs, input registers and tags driven by `sim` or `logic` |
| `sim` | Expression evaluated every scan |
| `unit`, `description` | Free text; `description` shows in OPC UA |

**Expressions** (`sim` and `logic`) use tag names, `t` (simulated seconds),
numbers, strings, `+ - * / // % **`, comparisons, `and or not`, `x if cond else y`, and
these functions:

| Function | Value |
| --- | --- |
| `sine(amplitude=1, period=10, offset=0)` | Sine wave over `t` |
| `ramp(low=0, high=100, period=10)` | Sawtooth from low to high |
| `square(low=0, high=1, period=10)` | Square wave |
| `noise(center=0, spread=1)` | Random within ±spread, repeatable with `seed` |
| `counter(step=1, period=1)` | Counts up every period |
| `limit(x, low, high)`, `min`, `max`, `abs`, `round`, `int`, `float`, `bool` | Helpers |

Logic rules run in order every scan, each seeing the results of the rules
before it, like rungs in a PLC program.

`fakeplc check line1.yaml` validates a file and prints its tag table.

## Modbus details

Function codes 1, 2, 3, 4, 5, 6, 15 and 16. Any unit id is answered. A write
that touches an unmapped or read-only address is rejected with exception 02 and
changes nothing, even when it spans several tags. Writing one half of a 32-bit
value with function 6 updates that half.

## Modbus RTU

Same register map as Modbus TCP, in RTU frames with a CRC. With `modbus_rtu: {port: 5021}`
the frames go over TCP, which is what FUXA calls the "Telnet" connection option and what
serial-to-Ethernet converters do. With `modbus_rtu: {serial: COM3}` (or `/dev/ttyUSB0`) it
listens on a real port; for a test on one machine, pair two virtual ports with com0com on
Windows or `socat -d -d pty,raw,echo=0 pty,raw,echo=0` on Linux and macOS.

Only the configured unit id is answered. Unit 0 is a broadcast: writes are applied and
nothing is sent back. Frames with a bad CRC are dropped. Writes show up in the journal
with protocol `modbus_rtu`.

## S7 details

A Siemens S7 server (S7comm over ISO-on-TCP) for Snap7, python-snap7, nodes7 and the
like. Any rack and slot connect. It does PDU size negotiation, Read Var and Write Var on
the I, Q, M and DB areas (one or many items per request), and the CPU state and
identification lists that `get_cpu_state()` and `get_cpu_info()` read. Values are big
endian, as on the CPU; strings use the S7 `STRING[n]` layout (max length, current length,
then the characters).

Memory works like memory: bytes no tag covers read as zero and keep what a client
writes to them. A data block exists once a tag lives in it; reading another block gives
"object does not exist". A write to a read-only tag is refused with "access denied".
Journal protocol: `s7`.

Port 102 is below 1024, so on Linux and macOS run as root, in Docker, or pick another
port (`s7: {port: 1102}` or `--s7-port`) if your client can connect to one.

## EtherNet/IP details

Looks like a Logix controller to pycomm3, st-ethernet-ip and similar clients. Every tag
can be read and written by name, over unconnected messaging or a Forward Open
connection: Read Tag, Write Tag, both fragmented forms, Read Modify Write and Multiple
Service Packet. Types map to BOOL, INT, UINT, DINT, UDINT, REAL, LREAL and STRING.

Dotted names become structures, like UDTs on a real controller: `Motor.Speed` is the
member `Speed` of the tag `Motor`, and reading `Motor` gives the whole structure. The tag
list and the structure templates are served too, so pycomm3's `LogixDriver` uploads them
on connect and just works. ListIdentity is answered on TCP and UDP. Journal protocol: `enip`.

## Using it with FUXA

[examples/all-protocols.yaml](examples/all-protocols.yaml) turns everything on. In FUXA
add a device per protocol and point it at the machine running `fakeplc serve`:

| FUXA device | Settings |
| --- | --- |
| OPCUA | `opc.tcp://host:4840`, browse the tags |
| ModbusTCP | `host:5020`, any slave id |
| ModbusTCP, connection "Telnet" | `host:5021`, slave id 1 (RTU frames over TCP) |
| ModbusRTU | the serial port in `modbus_rtu.serial` |
| SiemensS7 | `host`, rack 0, slot 1 (port 102); tags such as `DB1.DBD6` type REAL |
| GenericEthernetIP | `host`, symbolic tags such as `Tank.Level` |

FUXA's older `EthernetIP` device talks PCCC (SLC 500 and MicroLogix style addresses such as
`N7:0`), which fakeplc does not serve yet. These were checked against the same client libraries FUXA uses: node-snap7 and nodes7 for
S7, st-ethernet-ip for EtherNet/IP and modbus-serial for Modbus RTU.

## When to use something else

- [opcua-sim](https://pypi.org/project/opcua-sim/) simulates OPC UA *devices*
  with alarms, NE 107 health and fault injection. Pick it when you test OPC UA
  edge cases in depth; pick fakeplc when you need a PLC tag table over both
  protocols and test assertions on what your app wrote.
- pymodbus ships a Modbus simulator with a web UI, without OPC UA.

## Related projects

- [tagbridge](https://github.com/DanShinde/tagbridge) bridges Modbus and OPC UA tags to MQTT (Sparkplug B). Its demo runs against `examples/line1.yaml`.

## Roadmap

- Array tags
- OPC UA security and users
- Record from a real PLC and replay

Ideas and bug reports are welcome in the [issues](https://github.com/DanShinde/fakeplc/issues).

## Development

```bash
git clone https://github.com/DanShinde/fakeplc
cd fakeplc
pip install -e ".[test]" ruff mypy
pytest
ruff check . && ruff format --check . && mypy
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Issues labelled
[good first issue](https://github.com/DanShinde/fakeplc/labels/good%20first%20issue) are a good place to start.

## License

MIT
