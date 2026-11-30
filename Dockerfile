ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE} AS gateway
ARG RELEASE_VERSION
ARG SOURCE_COMMIT
LABEL org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.revision="${SOURCE_COMMIT}"
WORKDIR /app
COPY pyproject.toml README.md alembic.ini ./
COPY alembic ./alembic
COPY src ./src
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 app \
    && chown -R app:app /app
USER app
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM gateway AS development
USER root
# A fresh named volume inherits the ownership of its mount point.
RUN install -d -o app -g app /var/lib/botx-emulator
COPY scripts/botx_emulator.py ./
USER app

FROM gateway AS production
