# One-line fake PLC for non-Python tools (Node-RED, Grafana, Ignition, docker-compose demos).
# Published as ghcr.io/danshinde/fakeplc on version tags by .github/workflows/docker.yml.
FROM python:3.13-slim

WORKDIR /app

# Install the package before copying the rest so dependency layers stay cached.
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[serial]"

COPY examples ./examples

# 4840 = OPC UA, 5020 = Modbus TCP, 5021 = Modbus RTU over TCP, 102 = S7, 44818 = EtherNet/IP.
# The last three are only served when the YAML file turns them on.
EXPOSE 4840 5020 5021 102 44818

# Run as non-root. Docker lets containers bind ports below 1024 (S7's 102) without root.
RUN useradd --create-home --uid 1000 plc
USER plc

ENTRYPOINT ["fakeplc"]
CMD ["serve", "/app/examples/line1.yaml", "--host", "0.0.0.0"]
