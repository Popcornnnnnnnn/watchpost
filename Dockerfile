FROM python:3.12-slim AS builder

WORKDIR /build

RUN python -m venv /opt/venv
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN /opt/venv/bin/pip install --no-cache-dir .

FROM python:3.12-slim

LABEL org.opencontainers.image.source="https://github.com/Popcornnnnnnnn/watchpost" \
      org.opencontainers.image.url="https://watchpost.popcornnn.xyz" \
      org.opencontainers.image.title="Watchpost" \
      org.opencontainers.image.description="Headless local background bridge for your coding agent" \
      org.opencontainers.image.licenses="Apache-2.0"

RUN sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv

RUN groupadd --gid 1000 watchpost \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash watchpost \
    && mkdir -p /home/watchpost/.config/watchpost /home/watchpost/.local/share/watchpost /workspace \
    && chown -R watchpost:watchpost /home/watchpost /workspace

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    HOME=/home/watchpost \
    WATCHPOST_CONFIG=/home/watchpost/.config/watchpost/config.json

USER watchpost
WORKDIR /workspace

EXPOSE 8787 8788

ENTRYPOINT ["watchpost"]
CMD ["--help"]
