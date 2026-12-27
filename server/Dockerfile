# AgentCore Runtime は linux/arm64 が必要。--platform はビルドするときに指定する。
FROM python:3.13-slim AS build
COPY --from=astral/uv:0.11.32 /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked
COPY gen_data.py ./
RUN .venv/bin/python gen_data.py data

FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH" DUCKDB_THREADS=2
WORKDIR /app
COPY --from=build /app/.venv .venv
COPY --from=build /app/data data
COPY server.py ./
USER 10001:10001
EXPOSE 8000
CMD ["python", "server.py"]
