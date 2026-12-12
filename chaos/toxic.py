"""Small client for Toxiproxy's HTTP API (stdlib only).

    uv run chaos/toxic.py list
    uv run chaos/toxic.py add github latency latency=3000 jitter=500
    uv run chaos/toxic.py add postgres timeout timeout=0        # black hole
    uv run chaos/toxic.py add redis reset_peer timeout=0         # RST every connection
    uv run chaos/toxic.py disable redis                          # refuse connections
    uv run chaos/toxic.py enable redis
    uv run chaos/toxic.py clear                                  # remove every toxic

Toxics apply downstream (server -> client) unless ``stream=upstream`` is given.
"""

import json
import sys
import urllib.request
from typing import Any

API = "http://localhost:8474"


def call(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(  # noqa: S310 (fixed local URL)
        f"{API}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
        raw = resp.read()
    return json.loads(raw) if raw else None


def main(argv: list[str]) -> None:
    match argv:
        case ["list"]:
            for name, proxy in call("GET", "/proxies").items():
                toxics = [f"{t['name']}({t['attributes']})" for t in proxy["toxics"]]
                state = "on " if proxy["enabled"] else "off"
                print(
                    f"{state} {name:9} {proxy['listen']:>16} -> {proxy['upstream']:20} {toxics}"
                )
        case ["add", proxy, kind, *params]:
            attrs = {
                k: int(v)
                for k, v in (
                    p.split("=", 1) for p in params if p.split("=")[0] != "stream"
                )
            }
            stream = next(
                (p.split("=", 1)[1] for p in params if p.startswith("stream=")),
                "downstream",
            )
            call(
                "POST",
                f"/proxies/{proxy}/toxics",
                {
                    "name": f"{proxy}_{kind}_{stream}",
                    "type": kind,
                    "stream": stream,
                    "attributes": attrs,
                },
            )
            print(f"added {kind} to {proxy} ({stream}): {attrs}")
        case ["disable" | "enable" as action, proxy]:
            call("POST", f"/proxies/{proxy}", {"enabled": action == "enable"})
            print(f"{proxy} {action}d")
        case ["clear"]:
            for name, proxy in call("GET", "/proxies").items():
                for toxic in proxy["toxics"]:
                    call("DELETE", f"/proxies/{name}/toxics/{toxic['name']}")
                call("POST", f"/proxies/{name}", {"enabled": True})
            print("all toxics removed, all proxies enabled")
        case _:
            print(__doc__)
            raise SystemExit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
