FROM node:26.14.0-trixie@sha256:7cac8c49096be811e6fd4b965ace0998580f863837b09ad882cc236c461ac48a AS web

WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web ./
ARG VITE_TENANT_ID
ARG VITE_WEB_CLIENT_ID
ARG VITE_API_CLIENT_ID
RUN npm run build

FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY --from=web /build/src/dispute_casework/static ./src/dispute_casework/static
RUN uv sync --locked --no-default-groups --no-editable

RUN useradd --no-create-home --uid 10001 app
USER app
ENV PATH="/app/.venv/bin:$PATH"

ENTRYPOINT ["uvicorn", "dispute_casework.api:create_app", "--factory", "--host", "0.0.0.0"]
CMD ["--port", "8000"]
