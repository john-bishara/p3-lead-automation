"""No-Docker launcher: API on 127.0.0.1:8004 (uvicorn) + UI on 127.0.0.1:3004 (next dev). Ctrl+C stops both.

    uv run --project api python scripts/demo_local.py            # offline mode (default)
    LEAD_AGENT_MODE=claude-cli uv run --project api python scripts/demo_local.py   # real model via local Claude CLI
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def wait(url: str, seconds: int = 90) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        try:
            with urllib.request.urlopen(url, timeout=2) as r:  # noqa: S310 - fixed localhost URL
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.5)
    return False


def main() -> int:
    env = {**os.environ, "LEAD_AGENT_DATA_DIR": str(ROOT / "data")}
    api = subprocess.Popen([sys.executable, "-m", "uvicorn", "lead_agent.app:create_app", "--factory",  # noqa: S603
                            "--host", "127.0.0.1", "--port", "8004"], cwd=ROOT, env=env)
    npm = shutil.which("npm") or "npm"
    ui = subprocess.Popen([npm, "--prefix", str(ROOT / "ui"), "run", "dev"], cwd=ROOT,  # noqa: S603
                          env={**env, "API_URL": "http://127.0.0.1:8004"})
    try:
        ok = wait("http://127.0.0.1:8004/api/health") and wait("http://127.0.0.1:3004/api/health")
        print("ready: open http://localhost:3004" if ok else "start-up timed out", flush=True)
        if "--smoke" in sys.argv:
            return 0 if ok else 1
        api.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for p in (ui, api):
            p.terminate()
    return 0


if __name__ == "__main__":
    sys.exit(main())
