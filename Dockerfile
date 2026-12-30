FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    libopus0 \
    libsrtp2-1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.6 /uv /uvx /usr/local/bin/

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin bridge

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY hermes_voice_bridge/run.py /usr/local/bin/hermes-entrypoint.py

RUN uv sync --frozen --no-dev \
    && chmod 0755 /usr/local/bin/hermes-entrypoint.py \
    && chown -R bridge:bridge /app

LABEL io.hass.type="addon" \
      io.hass.name="Hermes Voice Bridge" \
      io.hass.description="Headless full-duplex voice bridge connecting room speakers to Hermes Agent via ChatGPT subscription GPT-Live"

EXPOSE 8765

ENTRYPOINT ["python3", "/usr/local/bin/hermes-entrypoint.py"]
