# Changelog

## 0.1.1 (2026-12-27)

### Fixed
- `fakeplc serve` and the pytest plugin crashed on start with asyncua 3.0 (`ns must be of type int`).
  Variables are now created with `add_variable_with_id` when asyncua has it, so both 1.x and 3.x work.
  Tests and examples pass node ids as `ua.NodeId.from_string(plc.node_id(...))`, which asyncua 3 needs.
- Values the PLC changes are now sent over OPC UA with source and server timestamps. They had none,
  so clients that subscribe with `TimestampsToReturn.Both` (FUXA, for example) got null timestamps.

### Added
- `string` tag type: ASCII text with a configurable `length` (default 32, required on
  Modbus), stored as two bytes per register (`ceil(length / 2)` registers, NUL padded),
  exposed as `ua.VariantType.String` over OPC UA, and allowed as string constants in
  `sim`/`logic` expressions.
- New `examples/fastapi/` worked example: a small FastAPI app (`GET /tank` reads `Tank.Level` over
  OPC UA, `POST /pump` writes `Pump.Setpoint` over Modbus, addresses from env/settings), tested
  with `TestClient` and `@pytest.mark.fakeplc("../line1.yaml")`; CI runs `pytest examples/fastapi`.
- Docker image published to `ghcr.io/danshinde/fakeplc` on version tags (linux/amd64 and
  linux/arm64), with a CI smoke test that boots the container and reads holding register 0
  (42.5 from `examples/line1.yaml`) over Modbus TCP. See the new "Docker" section in the
  README and the root `Dockerfile`.

## 0.1.0 (2026-11-22)

First release.

- YAML tag table with `bool`, `int`, `uint`, `dint`, `udint`, `real` and `lreal` tags
- OPC UA server (asyncua) with folders from dotted tag names
- Built-in Modbus TCP server: function codes 1 to 6, 15 and 16, configurable word order
- Scan engine with simulated signals and one-line logic rules
- Write journal, `wait_for`, `scan`, `reset`
- pytest plugin with `fake_plc` and `fake_plc_factory` fixtures
- `fakeplc serve` and `fakeplc check` commands
