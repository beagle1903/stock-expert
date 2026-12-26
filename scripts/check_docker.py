"""Check the Docker setup against a scratch folder; used by CI and local verification (#22).

Never point --data-dir at the live data/: it starts the console on that folder.
Needs a built image for STOCK_EXPERT_COMMIT. No routine is run.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PROJECT = "stock-expert-check"


def compose(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["docker", "compose", "--project-name", PROJECT, *arguments],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    if check and result.returncode != 0:
        raise SystemExit(f"docker compose {" ".join(arguments)} failed:\n{result.stderr[-4000:]}")
    return result


def expect(condition: bool, label: str) -> None:
    if not condition:
        raise SystemExit(f"FAILED: {label}")
    print(f"ok: {label}")


def request(port: int, method: str, path: str, headers: dict[str, str], body: str | None = None) -> int:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers)
        return connection.getresponse().status
    finally:
        connection.close()


IMAGE_PROBE = """
import datetime, json, os, pathlib
names = [str(p) for p in pathlib.Path('/app').rglob('*')]
print(json.dumps({
    'uid': os.getuid(),
    'offset': datetime.datetime.now().astimezone().utcoffset().total_seconds(),
    'forbidden': [n for n in names if n.endswith(('.csv', '.db')) or '/.env' in n or '/.git' in n],
    'commit': os.environ['STOCK_EXPERT_IMAGE_COMMIT'],
}))
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, help="empty scratch folder")
    arguments = parser.parse_args()
    data_dir = Path(arguments.data_dir).resolve()
    if data_dir == REPO_ROOT / "data" or any(data_dir.iterdir()):
        raise SystemExit("--data-dir must be an empty scratch folder")
    commit = os.environ["STOCK_EXPERT_COMMIT"]
    port = int(os.environ.get("STOCK_EXPERT_UI_PORT") or 5173)
    os.environ["STOCK_EXPERT_DATA_DIR"] = str(data_dir)
    os.environ["OPENROUTER_API_KEY"] = ""

    probe = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "python", f"stock-expert-api:{commit}", "-c", IMAGE_PROBE],
        capture_output=True, text=True, check=True,
    )
    image = json.loads(probe.stdout)
    expect(image["uid"] != 0, "the API image runs as a non-root user")
    expect(image["offset"] == 3 * 3600, "the API image uses Istanbul time")
    expect(image["forbidden"] == [], "the API image has no .env, CSV, database or .git")
    expect(image["commit"] == commit, "the API image knows its commit")

    refused = compose("--profile", "cli", "run", "--rm", "cli", "coverage", check=False)
    expect(refused.returncode != 0 and "refusing to start" in refused.stderr, "a missing database is refused")
    expect(not any(data_dir.iterdir()), "the refusal created no database")
    compose("--profile", "cli", "run", "--rm", "-e", "STOCK_EXPERT_ALLOW_NEW_DB=1", "cli", "coverage")
    expect((data_dir / "stock_expert.db").is_file(), "the CLI writes stock_expert.db in the mounted folder")
    expect([p.name for p in data_dir.glob("*.db")] == ["stock_expert.db"], "no other database was created")

    try:
        compose("up", "--detach", "--wait", "--wait-timeout", "120")
        container = compose("ps", "--quiet", "api").stdout.strip()
        inspected = json.loads(subprocess.run(
            ["docker", "inspect", "--format", "{{json .NetworkSettings.Ports}}", container],
            capture_output=True, text=True, check=True,
        ).stdout)
        bindings = [binding for values in inspected.values() for binding in values or []]
        expect(bindings == [{"HostIp": "127.0.0.1", "HostPort": str(port)}], "only the UI port is published, on 127.0.0.1")

        host = f"127.0.0.1:{port}"
        origin = {"Host": host, "Origin": f"http://{host}", "Content-Type": "application/json"}
        expect(request(port, "GET", "/", {"Host": host}) == 200, "the UI is served")
        expect(request(port, "GET", "/api/health", {"Host": host}) == 200, "proxied health passes")
        expect(request(port, "GET", "/api/health", {"Host": "evil.example"}) == 403, "a forged Host is refused")
        expect(request(port, "GET", "/api/health", {"Host": f"127.0.0.1:{port + 1}"}) == 403, "another port in Host is refused")
        expect(request(port, "POST", "/api/routine", {**origin, "Origin": "http://evil.example"}, "{}") == 403, "a forged Origin is refused")
        expect(request(port, "POST", "/api/routine", {**origin, "Content-Type": "text/plain"}, "{}") == 415, "a non-JSON POST is refused")
        # An empty request reaches the API's own validation and runs nothing.
        expect(request(port, "POST", "/api/routine", origin, "{}") == 400, "a same-origin POST passes the checks")
    finally:
        compose("down", check=False)
    print("Docker checks passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
