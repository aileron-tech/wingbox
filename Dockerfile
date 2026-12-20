# Wingbox in a container: nothing to install on the machine that holds the code.
#
#   docker build -t wingbox .
#
# Air-gapped, read-only evaluation of a repository: the code is mounted read-only, the report goes to /out and
# nothing leaves the machine:
#
#   mkdir -p audit
#   docker run --rm --network none -v "$PWD":/repo:ro -v "$PWD/audit":/out wingbox audit /repo --out /out
#
#   writes audit/index.html (Executive Audit Report), map.html, gate.json and audit-summary.json.
#   On Linux add --user "$(id -u):$(id -g)" so that the container may write to ./audit and the files belong to you.
#
# Build the code graph of the mounted repository (writes .wingbox/ into it, so the mount must be writable):
#
#   docker run --rm --network none -v "$PWD":/repo wingbox
#   docker run --rm --network none -v "$PWD":/repo wingbox impact src/app.ts      # any other wingbox command
#
# The container needs no network: --network none proves that nothing leaves the machine.
# It runs as the unprivileged user "wingbox" (uid 10001). On Linux add --user "$(id -u):$(id -g)" when the mounted
# folder belongs to another uid.
FROM python:3.12-slim

LABEL org.opencontainers.image.title="wingbox" \
      org.opencontainers.image.description="Code graph, blast radius and read-only audit report; offline" \
      org.opencontainers.image.source="https://github.com/aileron-tech/wingbox" \
      org.opencontainers.image.licenses="MIT"

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*' \
    && useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin wingbox \
    && mkdir /repo /out \
    && chown wingbox:wingbox /repo /out

COPY pyproject.toml README.md LICENSE SKILL.md /src/
COPY references /src/references
COPY src /src/src
COPY scripts /src/scripts
RUN pip install --no-cache-dir /src && rm -rf /src

ENV PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER wingbox
WORKDIR /repo
ENTRYPOINT ["wingbox"]
CMD ["build", "."]
