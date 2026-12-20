"""Desktop-only controller for the isolated Tailscale test service."""
import os
import threading
from pathlib import Path
from urllib.parse import urlsplit

from .link_gateway import Gateway
from .tsnet_bridge import DEFAULT_PROTO_PORT, TsnetHelperClient, TsnetHelperConfig


HELPER = Path(__file__).resolve().parents[1] / "net_engine/windows/dist/edca-link.exe"


def trusted_login(url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.netloc in
                {"login.tailscale.com", "controlplane.tailscale.com"}
                and parsed.path.startswith("/a/") and not any(c in url for c in "\\\r\n\t"))
    except (ValueError, TypeError):
        return False


class DeviceLink:
    def __init__(self, root, dispatch=None):
        self.directory = Path(root) / "device-link"
        self.gateway = Gateway(self.directory, dispatch)
        self.flag = self.directory / "auto-start"
        self.lock = threading.Lock()
        self.client = None
        self.closed = False
        self.failed = False

    def restore(self):
        if self.flag.is_file():
            threading.Thread(target=self.handle, args=("POST", "start", {}),
                             daemon=True, name="device-link-start").start()

    def _stop(self):
        self.gateway.stop()
        if self.client:
            self.client.shutdown()
            self.client = None
        self.failed = False

    def close(self):
        with self.lock:
            self.closed = True
            try:
                self._stop()
            except (OSError, RuntimeError):
                self.failed = True

    def _status(self, raw):
        return dict(ok=True, available=HELPER.is_file(), auto_start=self.flag.is_file(),
                    state=raw.get("state", "error" if self.failed else "stopped"),
                    mode=raw.get("mode", "tsnet"), hostname=raw.get("hostname", "edca-desktop"),
                    proto_port=raw.get("proto_port", DEFAULT_PROTO_PORT),
                    tailscale_ips=raw.get("tailscale_ips") or [], peers=[
                        dict(p, recent_request=self.gateway.active(p.get("id")))
                        for p in raw.get("peers") or []],
                    can_login=trusted_login(raw.get("auth_url", "")), grants=self.gateway.grants, business_connected=False)

    def handle(self, method, action, body):
        if (method, action) not in {("GET", "status"), ("POST", "start"),
                                    ("POST", "stop"), ("POST", "login"), ("POST", "grant"), ("POST", "config")}:
            return 404, {"error": "unknown_device_link_action"}
        with self.lock:
            if self.closed:
                return 503, {"error": "desktop_closed"}
            try:
                if action == "config":
                    if not isinstance(body, dict) or type(body.get("auto_start")) is not bool:
                        return 400, {"error": "auto_start must be boolean"}
                    if body["auto_start"]:
                        self.directory.mkdir(parents=True, exist_ok=True)
                        self.flag.touch()
                    else:
                        self.flag.unlink(missing_ok=True)
                if action == "stop":
                    self._stop()
                if self.client and not self.client.is_running():
                    self.gateway.stop()
                    self.client = None
                    self.failed = True
                if action == "start" and not self.client:
                    port, key = self.gateway.start()
                    self.client = TsnetHelperClient(TsnetHelperConfig(
                        HELPER, self.directory / "identity", hostname="edca-desktop", ipc_port=0, link_port=port, link_key=key))
                    self.client.launch()
                    self.client.start_engine()
                    self.failed = False
                raw = self.client.status() if self.client else {}
                if action == "grant":
                    try:
                        self.gateway.grant(body if isinstance(body, dict) else {}, raw)
                    except ValueError:
                        return 400, {"error": "invalid_device_grant"}
                if action == "login":
                    url = raw.get("auth_url", "")
                    if not trusted_login(url):
                        return 409, {"error": "login_unavailable"}
                    os.startfile(url)
                return 200, self._status(raw)
            except (OSError, RuntimeError, ValueError):
                if action == "start":
                    self._stop()
                    self.failed = True
                return 503, {"error": "device_link_" + action + "_failed"}
