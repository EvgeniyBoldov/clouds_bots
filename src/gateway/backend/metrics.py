"""Prometheus metrics for delivery, queues, workers and outbound calls.

Everything here is process-local (the default registry). Counters are cheap and
safe to update from any coroutine; queue sizes are refreshed on scrape in
``routers.system``.
"""
from __future__ import annotations

import time

from prometheus_client import Counter, Gauge, Histogram

_HTTP_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)

HTTP_REQUESTS = Counter(
    "gateway_http_requests_total",
    "Outbound HTTP calls made by the gateway.",
    ["service", "method", "outcome"],
)
HTTP_DURATION = Histogram(
    "gateway_http_request_duration_seconds",
    "Outbound HTTP call duration.",
    ["service", "method"],
    buckets=_HTTP_BUCKETS,
)
INGRESS_DROPPED = Counter(
    "gateway_ingress_dropped_total",
    "Inbound messages dropped before a job was queued.",
    ["reason"],
)
LLM_ERRORS = Counter(
    "gateway_llm_errors_total",
    "LLM failures by classification.",
    ["code"],
)
WORKER_HEARTBEATS = Gauge(
    "gateway_worker_last_heartbeat_timestamp_seconds",
    "Unix time of the last completed step of a background loop.",
    ["worker"],
)
WORKER_RESTARTS = Counter(
    "gateway_worker_restarts_total",
    "Supervised worker restarts after an unexpected failure.",
    ["worker"],
)
WORKER_FAILED = Gauge(
    "gateway_worker_failed",
    "1 when a supervised worker exceeded the restart threshold and needs attention.",
    ["worker"],
)
QUEUE_ITEMS = Gauge(
    "gateway_queue_items",
    "Rows in a durable queue by status.",
    ["queue", "status"],
)
PENDING_JOBS = Gauge(
    "gateway_pending_jobs",
    "Number of queued jobs waiting for the worker.",
)
RETENTION_DELETED = Counter(
    "gateway_retention_deleted_total",
    "Rows removed by the retention loop, by table.",
    ["table"],
)
CHAT_RECONCILE = Counter(
    "gateway_chat_reconcile_total",
    "Chat reconciliation outcomes.",
    ["outcome"],
)


def observe_outcome(service: str, method: str, outcome: str, duration_seconds: float) -> None:
    HTTP_REQUESTS.labels(service=service, method=method, outcome=outcome).inc()
    HTTP_DURATION.labels(service=service, method=method).observe(duration_seconds)


def ingress_dropped(reason: str) -> None:
    INGRESS_DROPPED.labels(reason=reason).inc()


def llm_error(code: object) -> None:
    LLM_ERRORS.labels(code=str(code)).inc()


def heartbeat(worker: str) -> None:
    WORKER_HEARTBEATS.labels(worker=worker).set(time.time())


def worker_restarted(worker: str) -> None:
    WORKER_RESTARTS.labels(worker=worker).inc()


def worker_failed(worker: str) -> None:
    WORKER_FAILED.labels(worker=worker).set(1)


def worker_recovered(worker: str) -> None:
    WORKER_FAILED.labels(worker=worker).set(0)


def retention_deleted(table: str, rows: int) -> None:
    RETENTION_DELETED.labels(table=table).inc(rows)


def chat_reconcile(outcome: str) -> None:
    CHAT_RECONCILE.labels(outcome=outcome).inc()
