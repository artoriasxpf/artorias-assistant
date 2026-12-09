FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.10.12 /uv /bin/uv
WORKDIR /app
ARG UV_HTTP_TIMEOUT=300
ARG UV_HTTP_RETRIES=5
ENV UV_HTTP_TIMEOUT=${UV_HTTP_TIMEOUT} UV_HTTP_RETRIES=${UV_HTTP_RETRIES}
ENV UV_PYTHON_DOWNLOADS=never PATH=/app/.venv/bin:$PATH
ARG UV_EXTRA=""
COPY pyproject.toml uv.lock ./
COPY src ./src
COPY services/search/pyproject.toml ./services/search/
RUN uv sync --locked --no-dev --no-editable ${UV_EXTRA} && useradd -u 10001 -m artorias && mkdir -p /state /workspace /device-state && chown artorias:artorias /state /workspace /device-state
USER artorias
