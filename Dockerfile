# TraceCode HTTP service (phase 5). See docker-compose.yml.
FROM python:3.12-slim

# uv for the locked install; the Docker CLI for the per-call shell sandbox
# (it talks to the host daemon through the mounted socket).
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
COPY --from=docker:27-cli /usr/local/bin/docker /usr/local/bin/docker

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev

ENV PATH="/app/.venv/bin:$PATH" TRACECODE_HOST=0.0.0.0 TRACECODE_PORT=8000 TRACECODE_DATA=/data
EXPOSE 8000
CMD ["tracecode-server"]
