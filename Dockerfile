FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /app

# Dependencias primero (cachea la capa si solo cambia el código)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev

# Usuario sin privilegios; los datos (token de Gmail + índice) viven en /data
RUN useradd --system --uid 10001 --no-create-home app
USER 10001
ENV EMAIL_MCP_HOME=/data PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1

CMD ["safe-mail-mcp", "serve", "--http"]
