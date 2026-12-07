# ---- build stage: resolve and install dependencies into a venv ----
FROM python:3.12-slim AS build
WORKDIR /app
RUN python -m venv /venv
ENV PATH="/venv/bin:$PATH"
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir --upgrade pip && pip install --no-cache-dir .

# ---- runtime stage: slim image, non-root, healthcheck ----
FROM python:3.12-slim
RUN useradd --create-home --uid 10001 gateway
WORKDIR /app
COPY --from=build /venv /venv
COPY gateway.yaml ./gateway.yaml
ENV PATH="/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    GATEWAY_DB_PATH=/data/gateway.sqlite
RUN mkdir -p /data && chown gateway:gateway /data
USER gateway
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=2).status==200 else 1)"
CMD ["uvicorn", "llm_gateway.app:app", "--host", "0.0.0.0", "--port", "8080"]
