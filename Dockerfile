FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    ORQAD_REACH_HOME=/app

# System deps (curl needed for the Claude CLI installer)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Python deps first (cached layer — rebuilds only when requirements change),
# then Chromium + its system libraries in the same layer cleanup pass.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* /root/.cache

# Match the checkout owner on Linux; remain non-root.
ARG ORQAD_REACH_UID=1000
ARG ORQAD_REACH_GID=1000
RUN test "$ORQAD_REACH_UID" -gt 0 && test "$ORQAD_REACH_GID" -gt 0 \
    && groupadd --gid "$ORQAD_REACH_GID" orqad-reach \
    && useradd --create-home --uid "$ORQAD_REACH_UID" --gid "$ORQAD_REACH_GID" orqad-reach \
    && mkdir -p /app/data \
    && chown -R orqad-reach:orqad-reach /app /ms-playwright

# Copy project (config/prompts are typically bind-mounted over these at runtime)
COPY --chown=orqad-reach:orqad-reach orqad_reach/ orqad_reach/
COPY --chown=orqad-reach:orqad-reach prompts/ prompts/
COPY --chown=orqad-reach:orqad-reach skills/ skills/
COPY --chown=orqad-reach:orqad-reach orqad-reach.yaml .

USER orqad-reach
ENV PATH="/home/orqad_reach/.local/bin:${PATH}"

# Claude Code CLI, installed as the runtime user so ~/.local/bin is correct.
# Download separately so fetch failures cannot be hidden by a shell pipeline.
# Fail the build if installation or Orqad Reach's CLI isolation check fails.
RUN installer="$(mktemp)" \
    && curl -fsSL https://claude.ai/install.sh -o "$installer" \
    && bash "$installer" \
    && rm "$installer" \
    && python -c "from orqad_reach.claude_runtime import check_cli; print(check_cli())"

# Healthy = the dashboard is accepting connections on its loopback port. The
# heartbeat loop is started from the dashboard on demand, so database activity
# is not a reliable liveness signal for the container's main process.
HEALTHCHECK --interval=1m --timeout=10s --start-period=1m --retries=3 \
  CMD python -c "import socket; socket.create_connection(('127.0.0.1', 5555), timeout=5).close()"

# WebUI first: `docker run` serves the dashboard; it starts/stops the
# heartbeat loop itself. Any arguments replace the default command, so
# `docker compose run --rm orqad-reach setup` runs the setup wizard.
ENTRYPOINT ["python", "-m", "orqad_reach"]
CMD ["dashboard"]
