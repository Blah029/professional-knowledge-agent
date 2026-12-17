# pk-processor — Professional Knowledge System pipeline image.
#
# Base: the same pi-sandbox image family as the development container
# (see ~/Documents/github/linux/docker/pi-coding-agent/Dockerfile.pi and
# Dockerfile.pk). Because the base carries the Pi CLI, the Milestone-2
# analysis worker can subprocess `pi` inside this same container — no
# cross-container RPC in version 1.
#
# Python dependencies are installed inside the image (decision D7): the
# pipeline never depends on an external venv. The repo-local .venv is a
# development convenience only.
FROM pi-sandbox:latest

# OCR + PDF extraction (identical to Dockerfile.pk)
RUN dnf install -y tesseract tesseract-langpack-eng poppler-utils \
    && dnf clean all

# Runtime Python dependencies, in-image.
# jsonschema (Milestone 2): validates the analysis worker's JSON output
# against schemas/*.json. Pure Python; no system packages.
RUN python3 -m venv /opt/pk/.venv \
    && /opt/pk/.venv/bin/pip install --no-cache-dir PyYAML pypdf jsonschema

# Container entrypoint: resolve the project root and exec the CLI.
COPY entrypoint.sh /opt/pk/entrypoint.sh
RUN chmod +x /opt/pk/entrypoint.sh

# Project root inside the container (overridable via PK_ROOT).
ENV PK_ROOT=/workspace
WORKDIR /workspace

# One-shot by design: manual end-of-day processing only (spec: no scheduler,
# no daemon, no restart policy).
ENTRYPOINT ["/opt/pk/entrypoint.sh"]
CMD ["process"]
