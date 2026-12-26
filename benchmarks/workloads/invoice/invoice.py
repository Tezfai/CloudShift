"""Isolated synthetic invoice workload. One request always processes the same batch."""

import json
from http.server import BaseHTTPRequestHandler, HTTPServer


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


class Handler(BaseHTTPRequestHandler):
    timeout = 3

    def do_GET(self) -> None:
        if self.path == "/healthz":
            body = b'{"status":"ok"}'
        elif self.path == "/invoice":
            body = json.dumps(calculate_invoice()).encode()
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    with HTTPServer(("0.0.0.0", 8080), Handler) as server:
        server.serve_forever()
