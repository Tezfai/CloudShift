"""Bounded in-cluster planning traffic for the same batch mix as invoice v6."""

import http.client
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor

EXPECTED = {
    "lines": 32768,
    "subtotal_cents": 743014962,
    "discount_cents": 43342066,
    "total_cents": 699672896,
}


def arrivals(tick: int) -> int:
    if tick < 0 or tick >= 960:
        return 1
    if 160 <= tick % 480 < 320:
        return 2
    return int(tick % 2 == 0)


def request() -> None:
    conn = http.client.HTTPConnection("invoice", timeout=2)
    try:
        conn.request("GET", "/invoice/batch")
        response = conn.getresponse()
        if response.status != 200 or json.load(response) != EXPECTED:
            raise RuntimeError("Invalid invoice batch")
    finally:
        conn.close()


def main(start: int) -> None:
    # Bracket two complete minutes with 10 seconds of traffic at each edge.
    if not 10 <= start - time.time() <= 30:
        raise SystemExit("Missed invoice planning start")
    origin = time.monotonic() + (start - time.time())
    completed = 0
    with ThreadPoolExecutor(max_workers=2) as pool:
        for tick in range(-80, 1040):
            count = arrivals(tick)
            if not count:
                continue
            scheduled = origin + tick / 8
            time.sleep(max(0, scheduled - time.monotonic()))
            if abs(time.monotonic() - scheduled) >= 0.0625:
                raise SystemExit("Missed planning arrival")
            futures = [pool.submit(request) for _ in range(count)]
            for future in futures:
                future.result()
                completed += 1
    print(
        json.dumps(
            dict(
                completed=completed,
                elapsed=time.monotonic() - origin + 10,
                end=time.time(),
                profile="invoice-32768-fan-in-v1",
            )
        )
    )


if __name__ == "__main__":
    main(int(sys.argv[1]))
