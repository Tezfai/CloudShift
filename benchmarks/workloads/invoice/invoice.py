"""Isolated synthetic invoice workload. One request always processes the same batch."""

import json
import logging
from http.server import BaseHTTPRequestHandler, HTTPServer
from time import perf_counter, process_time

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

REGISTRY = CollectorRegistry()
Gauge(
    "invoice_process_cpu_seconds",
    "Cumulative CPU time inside the invoice process",
    registry=REGISTRY,
).set_function(process_time)
REQUESTS = Counter("http_requests_total", "Completed invoice requests", registry=REGISTRY)
ERRORS = Counter("http_request_errors_total", "Invoice handler failures", registry=REGISTRY)
DURATION = Histogram(
    "http_request_duration_seconds",
    "Invoice processing and serialization time",
    buckets=(
        0.00025,
        0.0005,
        0.00075,
        0.001,
        0.0015,
        0.002,
        0.003,
        0.005,
        0.01,
        0.025,
        0.05,
        0.1,
        0.25,
        1,
    ),
    registry=REGISTRY,
)


def calculate_invoice(lines: int = 4096) -> dict[str, int]:
    """Apply a 10% volume discount to lines with six or more units, rounded down."""
    subtotal = discount = 0
    for index in range(lines):
        quantity = 1 + index % 8
        unit_cents = 99 + (index * 37) % 9901
        amount = quantity * unit_cents
        subtotal += amount
        if quantity >= 6:
            discount += amount // 10
    return {
        "lines": lines,
        "subtotal_cents": subtotal,
        "discount_cents": discount,
        "total_cents": subtotal - discount,
    }


def invoice_response(lines: int = 4096) -> tuple[int, bytes]:
    start = perf_counter()
    try:
        return 200, json.dumps(calculate_invoice(lines)).encode()
    except Exception as exc:
        ERRORS.inc()
        logging.error("Invoice request failed (%s)", type(exc).__name__)
        return 500, b'{"error":"invoice unavailable"}'
    finally:
        DURATION.observe(perf_counter() - start)
        REQUESTS.inc()


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def do_GET(self) -> None:
        status = 200
        content_type = "application/json"
        if self.path == "/healthz":
            body = b'{"status":"ok"}'
        elif self.path == "/metrics":
            body = generate_latest(REGISTRY)
            content_type = CONTENT_TYPE_LATEST
        elif self.path == "/invoice":
            status, body = invoice_response()
        elif self.path == "/invoice/batch":
            # Fixed input bound. Concurrent clients contend for this one handler.
            status, body = invoice_response(32768)
        else:
            self.send_error(404)
            return
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    with HTTPServer(("0.0.0.0", 8080), Handler) as server:
        server.serve_forever()
