"""Health check and graceful shutdown using EDCA's local authenticated API."""
from pathlib import Path
import json
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.ipc_client import LocalDaemonClient


def main() -> int:
    client = LocalDaemonClient(timeout_sec=5)
    endpoint = client.paths.runtime_port_file
    try:
        if sys.argv[1:] == ["stop"]:
            if not endpoint.is_file():
                print("EDCA is already stopped.")
                return 0
            result = client.call("POST", "/api/system/shutdown", {})
            client.close()
            if result.get("shutting_down"):
                for _ in range(100):
                    if not endpoint.exists():
                        print("EDCA stopped.")
                        return 0
                    time.sleep(0.15)
            print("EDCA could not confirm shutdown.")
            return 1
        if len(sys.argv) == 3 and sys.argv[1] == "check":
            health = client.call("GET", "/api/health")
            if health.get("ok") and json.loads(endpoint.read_text(encoding="utf-8"))["port"] == int(sys.argv[2]):
                print("EDCA", health["version"], "BGE", health["bge"]["status"], "UIE", health["uie"]["status"])
                return 0
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
