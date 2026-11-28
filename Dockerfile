ARG BASE_IMAGE=python:3.12-slim
FROM ${BASE_IMAGE}
ARG RELEASE_VERSION
ARG SOURCE_COMMIT
LABEL org.opencontainers.image.version="${RELEASE_VERSION}" \
      org.opencontainers.image.revision="${SOURCE_COMMIT}"
WORKDIR /app
COPY pyproject.toml README.md alembic.ini ./
COPY alembic ./alembic
COPY src ./src
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# The emulator volume mount point must exist in the image so a fresh named
# volume inherits the app ownership instead of root.
RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 10001 app \
    && mkdir -p /var/lib/botx-emulator \
    && chown -R app:app /app /var/lib/botx-emulator
USER app
CMD ["uvicorn", "gateway.main:app", "--host", "0.0.0.0", "--port", "8000"]
