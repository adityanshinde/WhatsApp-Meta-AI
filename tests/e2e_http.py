"""Live HTTP E2E against a running `wa-meta-ai serve` instance.

Covers the whole REST surface in one pass: health/auth, OpenAI-compatible
generation (url + b64_json), async job submit/poll, batch with clear_after,
media listing, and media file fetch.

Usage:
    .\\.venv\\Scripts\\python.exe tests\\e2e_http.py --base http://127.0.0.1:8000
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
import time
import urllib.error
import urllib.request

BASE = "http://127.0.0.1:8000"
fails: list[str] = []


def call(method: str, path: str, body: dict | None = None, timeout: int = 180) -> tuple[int, bytes]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def check(name: str, cond: bool, extra: str = "") -> None:
    print(("  [PASS] " if cond else "  [FAIL] ") + name + (f" {extra}" if extra else ""))
    if not cond:
        fails.append(name)


def run() -> int:
    st, raw = call("GET", "/health")
    print("health:", st, raw[:120])
    check("health ok", st == 200 and b'"ok":true' in raw)

    st, raw = call("GET", "/auth/status")
    check("auth READY", st == 200 and b"READY" in raw, raw[:60].decode(errors="replace"))

    st, raw = call("GET", "/debug/ui")
    check("debug/ui reachable", st == 200, str(st))

    # OpenAI-compatible, url response
    st, raw = call(
        "POST",
        "/v1/images/generations",
        {"prompt": "Generate an image of a tiny red square centered on white, minimal, no text",
         "n": 1, "response_format": "url"},
        timeout=220,
    )
    check("openai url 200", st == 200, str(st))
    if st == 200:
        url = json.loads(raw)["data"][0]["url"]
        try:
            with urllib.request.urlopen(url, timeout=30) as r:
                png = r.read()
            check("openai url serves PNG", png[:8] == b"\x89PNG\r\n\x1a\n", f"{len(png)} bytes")
        except Exception as exc:  # noqa: BLE001
            check("openai url fetch", False, repr(exc))

    # OpenAI-compatible, b64_json response
    st, raw = call(
        "POST",
        "/v1/images/generations",
        {"prompt": "Generate an image of a tiny blue square centered on white, minimal, no text",
         "n": 1, "response_format": "b64_json"},
        timeout=220,
    )
    check("openai b64 200", st == 200, str(st))
    if st == 200:
        blob = base64.b64decode(json.loads(raw)["data"][0]["b64_json"])
        check("openai b64 is PNG", blob[:8] == b"\x89PNG\r\n\x1a\n", f"{len(blob)} bytes")

    # Async job
    st, raw = call(
        "POST",
        "/generate?async=true",
        {"prompt": "Generate an image of a tiny green triangle centered on white, minimal, no text",
         "timeout": 150, "name": "async_tri"},
        timeout=30,
    )
    check("async accepted 202", st == 202, str(st))
    if st == 202:
        job_id = json.loads(raw)["job_id"]
        job: dict = {}
        for _ in range(90):
            _, jraw = call("GET", f"/jobs/{job_id}", timeout=30)
            job = json.loads(jraw)
            if job.get("status") in ("completed", "failed"):
                break
            time.sleep(2)
        check("async job completed", job.get("status") == "completed",
              str(job.get("status")) + " " + (job.get("error") or ""))
        if job.get("status") == "completed":
            check("async produced media", len(job["result"]["media"]) >= 1,
                  str([m["filename"] for m in job["result"]["media"]]))

    # Batch with clear_after
    st, raw = call(
        "POST",
        "/generate/batch",
        {
            "prompts": [
                "Generate an image of a tiny yellow star centered on white, minimal, no text",
                "Generate an image of a tiny purple diamond centered on white, minimal, no text",
            ],
            "names": ["b_star", "b_diamond"],
            "clear_after": True,
            "async_mode": False,
            "timeout": 150,
        },
        timeout=420,
    )
    check("batch 200", st == 200, str(st))
    if st == 200:
        batch = json.loads(raw)
        check("batch produced >=2 media", batch["total_media"] >= 2, f"{batch['total_media']}")
        check("batch cleared_after", batch.get("cleared_after") is True, str(batch.get("cleared_after")))

    # Media listing + file fetch
    st, raw = call("GET", "/media?limit=5")
    check("media list 200", st == 200, str(st))
    if st == 200:
        items = json.loads(raw)["items"]
        check("media list non-empty", len(items) > 0, str(len(items)))
        if items:
            st3, body = call("GET", items[0]["url"])
            check("media fetch", st3 == 200 and len(body) > 1000, f"{st3} {len(body)} bytes")

    print("\nFAILURES:", fails or "none")
    return 1 if fails else 0


def main() -> int:
    global BASE
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE)
    BASE = ap.parse_args().base.rstrip("/")
    return run()


if __name__ == "__main__":
    sys.exit(main())
