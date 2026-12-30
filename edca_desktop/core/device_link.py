"""Desktop controller for EDCA Device Link (Host & Client PC dual-role over embedded/system Tailscale)."""
import gzip
import http.client
import json
import os
import re
import shutil
import socket
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

from .link_gateway import Gateway
from .tsnet_bridge import DEFAULT_PROTO_PORT, TsnetHelperClient, TsnetHelperConfig


HELPER = Path(__file__).resolve().parents[1] / "net_engine/windows/dist/edca-link.exe"
CLIENT_PROTO_PORT = 47842


def _default_client_hostname() -> str:
    raw = ""
    try:
        raw = socket.gethostname()
    except OSError:
        raw = ""
    clean = re.sub(r"[^a-zA-Z0-9-]+", "-", raw).strip("-").lower()
    if not clean:
        return "edca-pc-client"
    return f"edca-pc-{clean[:28]}"


def trusted_login(url):
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and parsed.netloc in
                {"login.tailscale.com", "controlplane.tailscale.com"}
                and parsed.path.startswith("/a/") and not any(c in url for c in "\\\r\n\t"))
    except (ValueError, TypeError):
        return False


class DeviceLink:
    def __init__(self, root, dispatch=None, sync_mcp_peer=None, health_extra=None, mirror_sync=None, mirror_host_id=None):
        self.root = Path(root)
        self.directory = self.root / "device-link"
        self.mirror_sync = mirror_sync
        self.gateway = Gateway(
            self.directory,
            dispatch,
            sync_mcp_peer=sync_mcp_peer,
            health_extra=health_extra,
            mirror_host_id=mirror_host_id,
        )
        self.flag = self.directory / "auto-start"
        self.role_file = self.directory / "role_config.json"
        self.lock = threading.Lock()
        self.client = None
        self.closed = False
        self.failed = False
        self.last_probe: Optional[Dict[str, Any]] = None
        self.role_config: Dict[str, Any] = self._load_role_config()

    def _load_role_config(self) -> Dict[str, Any]:
        cfg: Dict[str, Any] = {
            "role": "host",
            "client_transport": "tsnet",
            "target_host": "",
            "target_hostname": "edca-desktop",
            "target_port": DEFAULT_PROTO_PORT,
            "local_hostname": _default_client_hostname(),
        }
        if self.role_file.is_file():
            try:
                saved = json.loads(self.role_file.read_text("utf8"))
                if isinstance(saved, dict):
                    if saved.get("role") in ("host", "client"):
                        cfg["role"] = saved["role"]
                    if saved.get("client_transport") in ("tsnet", "direct"):
                        cfg["client_transport"] = saved["client_transport"]
                    if isinstance(saved.get("target_host"), str):
                        cfg["target_host"] = saved["target_host"].strip()
                    if isinstance(saved.get("target_hostname"), str) and saved["target_hostname"].strip():
                        cfg["target_hostname"] = saved["target_hostname"].strip()
                    tp = saved.get("target_port")
                    if isinstance(tp, int) and 1 <= tp <= 65535 and tp != 47821:
                        cfg["target_port"] = tp
                    if isinstance(saved.get("local_hostname"), str) and saved["local_hostname"].strip():
                        cfg["local_hostname"] = saved["local_hostname"].strip()
            except (ValueError, OSError):
                pass
        return cfg

    def _save_role_config(self, pending=None) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        tmp = self.role_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(pending if pending is not None else self.role_config, ensure_ascii=False, indent=2) + "\n", "utf8")
        tmp.replace(self.role_file)

    def is_client_mode(self) -> bool:
        return self.role_config.get("role") == "client"

    def effective_hostname(self) -> str:
        if self.is_client_mode():
            return str(self.role_config.get("local_hostname") or _default_client_hostname())
        return "edca-desktop"

    def restore(self):
        if self.flag.is_file():
            if self.is_client_mode() and self.role_config.get("client_transport") == "direct":
                return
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

    def _start_locked(self) -> None:
        # Both Primary (host) and Secondary (client) PCs expose local Gateway on 47841 so:
        # 1) Mobile can create/manage group chats on either PC independently, and
        # 2) Secondary PC can serve its mirrored memory DB seamlessly when Primary PC is offline.
        port, key = self.gateway.start()
        hostname = self.effective_hostname() if self.is_client_mode() else "edca-desktop"
        self.client = TsnetHelperClient(TsnetHelperConfig(
            HELPER,
            self.directory / "identity",
            hostname=hostname,
            ipc_port=0,
            proto_port=DEFAULT_PROTO_PORT,
            link_port=port,
            link_key=key,
        ))
        self.client.launch()
        self.client.start_engine()
        self.failed = False

    def _call_direct_http(
        self, target_host: str, target_port: int, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 35.0
    ) -> Tuple[int, Dict[str, Any]]:
        conn = http.client.HTTPConnection(target_host, target_port, timeout=timeout)
        try:
            envelope = json.dumps(
                {"method": method, "path": path, "body": body or {}},
                ensure_ascii=False,
            ).encode("utf-8")
            conn.request(
                "POST",
                "/edca-link/request",
                envelope,
                {"Content-Type": "application/json", "Accept-Encoding": "gzip"},
            )
            resp = conn.getresponse()
            raw = resp.read()
            if (resp.getheader("Content-Encoding") or "").lower() == "gzip":
                raw = gzip.decompress(raw)
            obj = json.loads(raw.decode("utf-8")) if raw else {}
            if not isinstance(obj, dict):
                obj = {"data": obj}
            return resp.status, obj
        except TimeoutError:
            return 504, {"ok": False, "error": "remote_host_timeout"}
        except (OSError, ValueError, http.client.HTTPException) as exc:
            return 502, {"ok": False, "error": f"remote_host_unreachable: {type(exc).__name__}"}
        finally:
            conn.close()

    def call_host(
        self, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 35.0
    ) -> Tuple[int, Dict[str, Any]]:
        """Forward a business API request from this Client PC to the configured Host PC."""
        with self.lock:
            cfg = dict(self.role_config)
            client = self.client if (self.client and self.client.is_running()) else None

        target_host = str(cfg.get("target_host") or "").strip()
        target_port = int(cfg.get("target_port") or DEFAULT_PROTO_PORT)
        transport = str(cfg.get("client_transport") or "tsnet")

        if not target_host:
            return 503, {"ok": False, "error": "remote_host_not_configured", "hint": "请先在「设备互联」副电脑模式中填写或选择主电脑 IP。"}
        if target_port == 47821 or not 1 <= target_port <= 65535:
            return 400, {"ok": False, "error": "invalid_target_port"}

        if transport == "direct":
            return self._call_direct_http(target_host, target_port, method, path, body, timeout=timeout)

        if client is None:
            return 503, {"ok": False, "error": "tsnet_client_not_running", "hint": "副电脑内嵌 Tailscale 引擎未启动，请在「设备互联」中启动并登录（或切换到系统 Tailscale 直连模式）。"}

        try:
            res = client.call_peer(target_host, target_port, method, path, body or {}, timeout=timeout)
        except Exception as exc:
            return 502, {"ok": False, "error": f"tsnet_call_failed: {exc}"}

        status_code = int(res.get("status_code") or 0)
        resp_body = res.get("body")
        if not isinstance(resp_body, dict):
            resp_body = {"ok": bool(res.get("ok")), "error": res.get("error") or "remote_host_unreachable"}
        if status_code <= 0:
            return 502, {"ok": False, "error": res.get("error") or "remote_host_unreachable"}
        return status_code, resp_body

    def probe_host(self) -> Dict[str, Any]:
        t0 = time.perf_counter()
        code, health = self.call_host("GET", "/api/health", {}, timeout=12.0)
        latency_ms = int((time.perf_counter() - t0) * 1000)
        result: Dict[str, Any] = {
            "ok": False,
            "status_code": code,
            "mcp_ready": False,
            "memory_ready": False,
            "connected_needs_mcp": False,
            "scopes": [],
            "allowed_spaces": [],
            "retrieval_mode": "",
            "latency_ms": latency_ms,
            "error": "",
            "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        if code == 200 and isinstance(health, dict) and health.get("ok"):
            result["ok"] = True
            scopes = health.get("scopes") if isinstance(health.get("scopes"), list) else []
            result["scopes"] = scopes
            result["mcp_ready"] = bool(health.get("mcp_ready") or ("mcp" in scopes))
            result["memory_ready"] = "memory" in scopes
            if not result["mcp_ready"]:
                result["connected_needs_mcp"] = True
            else:
                hs_code, hs = self.call_host("POST", "/api/agent/handshake", {"agent_type": "remote_probe"}, timeout=10.0)
                if hs_code == 200 and isinstance(hs, dict):
                    result["allowed_spaces"] = hs.get("allowed_spaces") or []
                    result["retrieval_mode"] = str(hs.get("retrieval_mode") or "")
        else:
            result["error"] = str(health.get("hint") or health.get("error") or f"HTTP {code}")
            if code == 403:
                result["connected_needs_mcp"] = True
        with self.lock:
            self.last_probe = result
        return result

    def _status(self, raw):
        mirror_st = None
        if self.mirror_sync is not None:
            try:
                mirror_st = self.mirror_sync.status()
            except Exception:
                mirror_st = None
        return dict(ok=True, available=HELPER.is_file(), auto_start=self.flag.is_file(),
                    role=self.role_config.get("role", "host"),
                    client_transport=self.role_config.get("client_transport", "tsnet"),
                    target_host=self.role_config.get("target_host", ""),
                    target_hostname=self.role_config.get("target_hostname", "edca-desktop"),
                    target_port=self.role_config.get("target_port", DEFAULT_PROTO_PORT),
                    local_hostname=self.effective_hostname(),
                    last_probe=self.last_probe,
                    mirror_sync=mirror_st,
                    state=raw.get("state", "error" if self.failed else "stopped"),
                    mode=raw.get("mode", "tsnet"), hostname=raw.get("hostname", self.effective_hostname()),
                    proto_port=raw.get("proto_port", DEFAULT_PROTO_PORT),
                    tailscale_ips=raw.get("tailscale_ips") or [], peers=[
                        dict(p, recent_request=self.gateway.active(p.get("id")))
                        for p in raw.get("peers") or []],
                    can_login=trusted_login(raw.get("auth_url", "")), grants=self.gateway.grants, business_connected=False)

    def _export_client_kit(self, raw):
        if not HELPER.is_file():
            return 404, {"error": "helper_binary_missing"}
        hostname = str(raw.get("hostname") or "edca-desktop")
        proto_port = int(raw.get("proto_port") or DEFAULT_PROTO_PORT)
        ips = [str(x) for x in (raw.get("tailscale_ips") or []) if x]
        ipv4 = next((ip for ip in ips if ":" not in ip), "")
        target_host = ipv4 or (ips[0] if ips else hostname)

        exports_dir = self.root / "exports"
        kit_dir = exports_dir / "EDCA-Remote-Client"
        kit_dir.mkdir(parents=True, exist_ok=True)
        zip_path = exports_dir / "EDCA-Remote-Client.zip"

        shutil.copy2(HELPER, kit_dir / "edca-link.exe")

        preset = {
            "mode": "tsnet",
            "target_host": target_host,
            "target_hostname": hostname,
            "target_port": proto_port,
            "host_ips": ips,
        }
        (kit_dir / "remote_preset.json").write_text(
            json.dumps(preset, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        vbs_content = (
            'Set fso = CreateObject("Scripting.FileSystemObject")\r\n'
            'Set sh = CreateObject("WScript.Shell")\r\n'
            'dir = fso.GetParentFolderName(WScript.ScriptFullName)\r\n'
            'cmd = """" & dir & "\\edca-link.exe"" relay --data-dir """ & dir & "\\data"" --open-ui"\r\n'
            'sh.Run cmd, 0, False\r\n'
        )
        (kit_dir / "后台静默启动.vbs").write_text(vbs_content, encoding="utf-8")

        bat_content = (
            "@echo off\r\n"
            "chcp 65001 >nul\r\n"
            'cd /d "%~dp0"\r\n'
            'wscript.exe //nologo "%~dp0后台静默启动.vbs"\r\n'
        )
        (kit_dir / "启动EDCA远程接入.bat").write_text(bat_content, encoding="utf-8")

        readme = (
            "EDCA 远程电脑接入套件（EDCA Remote Client）\n"
            "===========================================\n\n"
            "无需在副机电脑安装 Python、PyTorch 或本地大模型，直接通过 Tailscale 私网加密通道\n"
            "连接主电脑的本地 EDCA 记忆库（完整支持语义检索、原文读取与结构化写入）。\n\n"
            f"预置主电脑信息：\n"
            f"  - 主机名称：{hostname}\n"
            f"  - 私网 IP ：{target_host or '（连接后自动发现）'}\n"
            f"  - 互联端口：{proto_port}\n\n"
            "使用步骤（3 步完成）：\n"
            "1. 将整个 EDCA-Remote-Client 文件夹拷贝到另一台 Windows 电脑的任意目录（建议不要放在临时目录）。\n"
            "2. 双击「启动EDCA远程接入.bat」（无黑框静默运行），浏览器会自动打开本地配置页 http://127.0.0.1:47825/ 。\n"
            "   - 如果另一台电脑未装 Tailscale：保持「内嵌 Tailscale」模式，点「启动并登录 Tailscale」，用与主电脑相同的账号登录。\n"
            "   - 如果另一台电脑已安装并登录了系统 Tailscale：可直接切到「系统 Tailscale 直连」模式，无需二次登录。\n"
            "3. 点击页面上的「测试连接 / 请求主电脑授权」，然后回到主电脑 EDCA「设备互联」页，\n"
            "   找到标有「最近 20 秒有请求」的设备，勾选「允许远程电脑 AI 接入（MCP 读写记忆库）」。\n"
            "4. 回到副机配置页，点击「一键接入」自动为 Antigravity / Claude Code / Codex / Cursor 等工具写入 MCP 配置，重启对应 AI 客户端即可。\n"
        )
        (kit_dir / "使用说明.txt").write_text(readme, encoding="utf-8")

        files_to_pack = [
            "edca-link.exe",
            "remote_preset.json",
            "启动EDCA远程接入.bat",
            "后台静默启动.vbs",
            "使用说明.txt",
        ]
        tmp_zip = exports_dir / "EDCA-Remote-Client.zip.tmp"
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name in files_to_pack:
                zf.write(kit_dir / name, arcname=f"EDCA-Remote-Client/{name}")
        tmp_zip.replace(zip_path)

        return 200, {
            "ok": True,
            "zip_path": str(zip_path),
            "folder_path": str(kit_dir),
            "host_hostname": hostname,
            "host_ips": ips,
            "target_host": target_host,
            "proto_port": proto_port,
            "size_bytes": zip_path.stat().st_size,
        }

    def handle(self, method, action, body):
        if (method, action) not in {("GET", "status"), ("POST", "start"),
                                    ("POST", "stop"), ("POST", "login"), ("POST", "grant"),
                                    ("POST", "config"), ("POST", "role"), ("POST", "probe-host"),
                                    ("POST", "sync-now"), ("POST", "export-client-kit")}:
            return 404, {"error": "unknown_device_link_action"}
        if action == "sync-now":
            if not self.is_client_mode():
                return 400, {"error": "not_in_client_mode"}
            if self.mirror_sync is None:
                return 503, {"error": "mirror_sync_unavailable"}
            sync_res = self.mirror_sync.sync_once()
            with self.lock:
                raw = self.client.status() if (self.client and self.client.is_running()) else {}
                st = self._status(raw)
                st["sync_result"] = sync_res
                return 200, st
        if action == "probe-host":
            if not self.is_client_mode():
                return 400, {"error": "not_in_client_mode"}
            self.probe_host()
            if self.mirror_sync is not None and self.last_probe and self.last_probe.get("memory_ready"):
                self.mirror_sync.trigger_soon(0.5)
            with self.lock:
                raw = self.client.status() if (self.client and self.client.is_running()) else {}
                return 200, self._status(raw)

        with self.lock:
            if self.closed:
                return 503, {"error": "desktop_closed"}
            try:
                if action == "role":
                    if not isinstance(body, dict):
                        return 400, {"error": "invalid_role_payload"}
                    for field in ("target_host", "target_hostname", "local_hostname"):
                        if field in body and (not isinstance(body[field], str) or
                                              any(ord(c) < 32 for c in body[field])):
                            return 400, {"error": "invalid_role_payload"}
                    prev_role = self.role_config.get("role", "host")
                    prev_hostname = self.effective_hostname()
                    pending_role = dict(self.role_config)
                    if "role" in body:
                        if body["role"] not in ("host", "client"):
                            return 400, {"error": "role must be host or client"}
                        pending_role["role"] = body["role"]
                    if "client_transport" in body:
                        if body["client_transport"] not in ("tsnet", "direct"):
                            return 400, {"error": "client_transport must be tsnet or direct"}
                        pending_role["client_transport"] = body["client_transport"]
                    if "target_host" in body and isinstance(body["target_host"], str):
                        pending_role["target_host"] = body["target_host"].strip()
                    if "target_hostname" in body and isinstance(body["target_hostname"], str):
                        pending_role["target_hostname"] = body["target_hostname"].strip() or "edca-desktop"
                    if "target_port" in body:
                        tp = body["target_port"]
                        if type(tp) is not int or not 1 <= tp <= 65535 or tp == 47821:
                            return 400, {"error": "invalid target_port"}
                        pending_role["target_port"] = tp
                    if "local_hostname" in body and isinstance(body["local_hostname"], str) and body["local_hostname"].strip():
                        clean_hn = re.sub(r"[^a-zA-Z0-9-]+", "-", body["local_hostname"].strip()).strip("-").lower()[:40]
                        if clean_hn:
                            pending_role["local_hostname"] = clean_hn
                    # Validate the entire change before any readers can see it.
                    target_changed = any(self.role_config.get(k) != pending_role.get(k) for k in
                                         ("target_host", "target_port", "client_transport"))
                    self._save_role_config(pending_role)
                    self.role_config = pending_role
                    role_changed = prev_role != self.role_config["role"]
                    hostname_changed = prev_hostname != self.effective_hostname()
                    if role_changed or target_changed:
                        self.last_probe = None
                    if self.client and self.client.is_running() and (role_changed or hostname_changed):
                        self._stop()
                        if not (self.is_client_mode() and self.role_config.get("client_transport") == "direct"):
                            self._start_locked()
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
                    self._start_locked()
                raw = self.client.status() if self.client else {}
                if action == "export-client-kit":
                    return self._export_client_kit(raw)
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
                if action in ("start", "role"):
                    self._stop()
                    self.failed = True
                return 503, {"error": "device_link_" + action + "_failed"}
