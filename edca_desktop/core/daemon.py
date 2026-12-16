"""Single-Instance Per-User EDCA Local Core Daemon (Loopback 127.0.0.1 HTTP+JSON IPC)."""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import signal
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, urlparse

from .adapters.config_patcher import apply_config_patch, preview_config_patch, rollback_config_patch
from .adapters.registry import AGENT_CATALOG, generate_copy_prompt_for_agent, generate_minimal_mcp_snippet, get_agent_spec
from .auth import PairingManager, load_or_create_ipc_secret, verify_token
from .curation import Curator, InvalidDraft
from .db import DesktopDB, now_iso
from .history_importer import import_agent_history, scan_agent_history
from .paths import EDCAPaths, resolve_paths
from .remote_mcp_server import RemoteMCPManager
from .retrieval_service import RetrievalAndMemoryService, SharedBGEHolder, SharedUIEHolder, seed_isolated_demo_db

_APP_ROOT = Path(__file__).resolve().parent.parent
_DIST_DIR = _APP_ROOT / "dist"


def _discover_bundled_model(sub_name: str, data_models_dir: Path) -> str:
    for candidate in (_APP_ROOT / "models" / sub_name, data_models_dir / sub_name):
        if candidate.exists() and candidate.is_dir():
            return str(candidate.resolve())
    return ""


def _sync_windows_autostart(enabled: bool, data_dir: Path) -> Dict[str, Any]:
    """Register or remove HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run\\EDCADesktop."""
    if os.name != "nt":
        return {"supported": False, "enabled": enabled}
    try:
        import winreg  # type: ignore
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        vbs_path = (_APP_ROOT / "scripts" / "launch_edca_silent.vbs").resolve()
        cmd = f'wscript.exe "{vbs_path}" -DataDir "{data_dir.resolve()}" -NoBrowser'
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, "EDCADesktop", 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(k, "EDCADesktop")
                except FileNotFoundError:
                    pass
        return {"supported": True, "enabled": enabled, "command": cmd if enabled else None}
    except Exception as exc:
        return {"supported": True, "enabled": False, "error": f"{type(exc).__name__}: {exc}"}


class EDCACoreApp:
    def __init__(self, data_dir: Optional[str | Path] = None, auto_load_models: bool = True) -> None:
        self.paths: EDCAPaths = resolve_paths(data_dir)
        self.master_secret: str = load_or_create_ipc_secret(self.paths.secret_file)
        self.main_db = DesktopDB(self.paths.main_db_path)
        self.demo_db = DesktopDB(self.paths.demo_db_path)
        self.bge_holder = SharedBGEHolder()
        self.uie_holder = SharedUIEHolder()
        self.pairing = PairingManager(ttl_seconds=600)
        self.remote_mcp = RemoteMCPManager(
            str(self.paths.root_data_dir),
            self.main_db.get_settings,
            self.main_db.update_settings,
            lambda cid: self.active_db.get_connection(cid),
        )
        self.started_at = now_iso()
        self.shutdown_event = threading.Event()
        self.curator = Curator(self)
        st = self.main_db.get_settings()
        # Ensure defaults for auto_connect_enabled and close_to_tray
        init_patch: Dict[str, Any] = {}
        if "auto_connect_enabled" not in st:
            init_patch["auto_connect_enabled"] = True
        if "close_to_tray" not in st:
            init_patch["close_to_tray"] = True
        if init_patch:
            st = self.main_db.update_settings(init_patch)
        # Auto-reconnect all previously authorized connections on startup when enabled,
        # and normalize legacy '需授权' capabilities on already-authorized connections to '已授权'.
        for c in self.main_db.list_connections():
            if c.get("authorized"):
                caps = dict(c.get("capabilities") or {})
                changed = False
                for k, v in list(caps.items()):
                    if v == "需授权":
                        caps[k] = "已授权"
                        changed = True
                if changed:
                    self.main_db.upsert_connection(
                        c["connection_id"], c["agent_type"], c["display_name"],
                        c.get("client_version", "unknown"), c.get("status", "connected"),
                        True, c.get("allowed_spaces", ["personal"]), c.get("perms"), caps, c.get("config_backup_path"),
                    )
                if st.get("auto_connect_enabled", True) and c.get("status") != "paused":
                    self.main_db.set_connection_status(c["connection_id"], "connected", authorized=True)
        if auto_load_models and os.environ.get("EDCA_DISABLE_MODEL_AUTOLOAD") != "1":
            bge_dir = st.get("bge_model_dir") or _discover_bundled_model("bge-small-zh-v1.5", self.paths.models_dir)
            if bge_dir:
                if not st.get("bge_model_dir"):
                    self.main_db.update_settings({"bge_model_dir": bge_dir})
                self.bge_holder.load_async(bge_dir)
            uie_dir = st.get("uie_model_dir") or _discover_bundled_model("uie-nano", self.paths.models_dir)
            if uie_dir:
                if not st.get("uie_model_dir"):
                    self.main_db.update_settings({"uie_model_dir": uie_dir})
                self.uie_holder.load_async(uie_dir)

    @property
    def active_db(self) -> DesktopDB:
        return self.demo_db if self.main_db.get_settings().get("active_db_mode", "main") == "demo" else self.main_db

    def service(self) -> RetrievalAndMemoryService:
        return RetrievalAndMemoryService(self.active_db, self.bge_holder, self.uie_holder)

    def close(self) -> None:
        self.curator.clear()
        self.shutdown_event.set()
        try:
            self.remote_mcp.stop()
        except Exception:
            pass
        if self.paths.runtime_port_file.exists():
            try:
                self.paths.runtime_port_file.unlink()
            except Exception:
                pass
        self.main_db.close()
        self.demo_db.close()

    def _build_memory_graph(self, space_filter: str, q_str: str) -> Dict[str, Any]:
        from edca.tokenizer import tokenize_terms
        visible = self.active_db.list_memories(space_id=space_filter or "all", include_superseded=False)
        q_clean = (q_str or "").strip()
        q_terms = tokenize_terms(q_clean) if q_clean else set()
        q_lower = q_clean.lower()

        term_sets: Dict[str, set] = {}
        kw_sets: Dict[str, set] = {}
        nodes = []
        for m in visible:
            m.pop("_vector", None)
            fus = m.get("fusion") or {}
            cur = m.get("curation") or {}
            hay = f"{m['summary']} {m['verbatim_quote']} {' '.join(m.get('keywords', []))} {fus.get('topic', '')} {cur.get('topic', '')}"
            t_set = tokenize_terms(hay)
            term_sets[m["memory_id"]] = t_set
            kw_sets[m["memory_id"]] = {k.lower() for k in m.get("keywords", []) if isinstance(k, str) and k.strip()}

            match_score = 0.0
            match_clues = []
            if q_clean:
                match_clues = sorted(qt for qt in q_terms if qt in t_set)
                match_score = (len(match_clues) / len(q_terms)) if q_terms else 0.0
                if q_lower in hay.lower():
                    match_score = max(match_score, 0.9)
                    if not match_clues:
                        match_clues = [q_clean]

            nodes.append({
                **m,
                "is_fused": bool(m.get("is_fused")),
                "match_score": round(match_score, 4),
                "match_clues": match_clues[:8],
            })

        node_ids = {n["memory_id"] for n in nodes}
        edges = []
        edge_keys = set()

        for n in nodes:
            fus = n.get("fusion")
            if isinstance(fus, dict) and fus.get("source_ids"):
                for src_id in fus["source_ids"]:
                    if src_id in node_ids:
                        key = f"fusion:{src_id}->{n['memory_id']}"
                        edge_keys.add(key)
                        edges.append({
                            "id": key,
                            "source": src_id,
                            "target": n["memory_id"],
                            "kind": "fusion",
                            "weight": 1.0,
                            "shared_terms": list(fus.get("shared_clues") or []),
                        })

        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                a, b = nodes[i], nodes[j]
                aid, bid = a["memory_id"], b["memory_id"]
                if f"fusion:{aid}->{bid}" in edge_keys or f"fusion:{bid}->{aid}" in edge_keys:
                    continue
                shared_kw = sorted(kw_sets[aid] & kw_sets[bid])
                t_a, t_b = term_sets[aid], term_sets[bid]
                inter = len(t_a & t_b)
                union = len(t_a | t_b)
                jaccard = (inter / union) if union > 0 else 0.0
                if len(shared_kw) >= 1 or jaccard >= 0.14:
                    is_cross = a.get("source_agent") != b.get("source_agent")
                    w = min(0.92, 0.32 + len(shared_kw) * 0.22 + jaccard * 0.8)
                    edges.append({
                        "id": f"sem:{aid}-{bid}",
                        "source": aid,
                        "target": bid,
                        "kind": "cross_agent" if (is_cross and len(shared_kw) >= 2) else "semantic",
                        "weight": round(w, 3),
                        "shared_terms": shared_kw[:5],
                    })
                elif a["space_id"] == b["space_id"] and a["kind"] == b["kind"] and inter >= 2:
                    edges.append({
                        "id": f"sp:{aid}-{bid}",
                        "source": aid,
                        "target": bid,
                        "kind": "space",
                        "weight": 0.24,
                        "shared_terms": [],
                    })

        existing_fused_sets = [set(n["fusion"]["source_ids"]) for n in nodes if isinstance(n.get("fusion"), dict) and n["fusion"].get("source_ids")]
        suggestions = []
        non_fused = [n for n in nodes if not n["is_fused"]]
        visited = set()
        for i, seed in enumerate(non_fused):
            if seed["memory_id"] in visited:
                continue
            group = [seed]
            shared_pool: set = set()
            for j in range(i + 1, len(non_fused)):
                cand = non_fused[j]
                if cand["memory_id"] in visited or cand["space_id"] != seed["space_id"]:
                    continue
                skw = kw_sets[seed["memory_id"]] & kw_sets[cand["memory_id"]]
                if len(skw) >= 1:
                    group.append(cand)
                    shared_pool.update(skw)
                if len(group) >= 4:
                    break
            if len(group) >= 2:
                mids = [g["memory_id"] for g in group]
                if any(set(mids).issubset(fs) for fs in existing_fused_sets):
                    continue
                for g in group:
                    visited.add(g["memory_id"])
                terms = sorted(shared_pool)[:5]
                topic = terms[0] if terms else "主题记忆融合"
                proposed = f"【融合】{topic}：" + "；".join(g["summary"].rstrip("。！!") for g in group) + "。"
                suggestions.append({
                    "id": f"sug_{i}_{len(mids)}",
                    "topic": topic,
                    "space_id": seed["space_id"],
                    "reason": f"检测到 {len(mids)} 条同空间记忆共享关键词（{'、'.join(terms[:3]) or '语义相近'}），建议融合为一条精简记忆以节省 Token。",
                    "shared_terms": terms,
                    "memory_ids": mids,
                    "proposed_summary": proposed,
                })
                if len(suggestions) >= 6:
                    break

        return {
            "nodes": nodes,
            "edges": edges,
            "suggestions": suggestions,
            "spaces": self.active_db.list_spaces(),
            "stats": {
                "memory_count": len(nodes),
                "fused_count": sum(1 for n in nodes if n["is_fused"]),
                "edge_count": len(edges),
                "fusion_edge_count": sum(1 for e in edges if e["kind"] == "fusion"),
                "suggestion_count": len(suggestions),
            },
        }

    def _fuse_memories(self, body: Dict[str, Any]) -> Any:
        raw_ids = body.get("source_ids") or []
        source_ids = list(dict.fromkeys(str(x) for x in raw_ids if x))
        if len(source_ids) < 2:
            return (400, {"error": "至少需要选择 2 条记忆才能执行融合。"})
        sources = [m for sid in source_ids if (m := self.active_db.get_memory(sid)) is not None and m.get("status") != "deleted"]
        if len(sources) < 2:
            return (404, {"error": "所选源记忆不足 2 条或已被删除。"})

        kw_counts: Dict[str, int] = {}
        all_kws = []
        for s in sources:
            for k in s.get("keywords", []):
                if k not in all_kws:
                    all_kws.append(k)
                kw_counts[k] = kw_counts.get(k, 0) + 1
        shared_clues = [k for k, c in kw_counts.items() if c >= 2][:6]
        topic = str(body.get("topic") or (shared_clues[0] if shared_clues else "多源记忆融合")).strip()
        strategy = "supersede_sources" if body.get("strategy") == "supersede_sources" else "merge_keep_sources"
        target_space = str(body.get("space_id") or sources[0]["space_id"] or "personal")
        default_summary = f"【融合】{topic}：" + "；".join(s["summary"].replace("【融合】", "").rstrip("。！!") for s in sources) + "。"
        summary = str(body.get("summary") or default_summary).strip()
        ts = now_iso()
        combined_quote = " / ".join(f"({idx + 1}) [{s['source_agent']}] {s['verbatim_quote']}" for idx, s in enumerate(sources))
        source_refs = [
            {
                "memory_id": s["memory_id"],
                "summary": s["summary"],
                "verbatim_quote": s["verbatim_quote"],
                "source_agent": s["source_agent"],
                "recorded_at": s["recorded_at"],
                "kind": s["kind"],
                "space_id": s["space_id"],
            }
            for s in sources
        ]
        if strategy == "supersede_sources":
            for s in sources:
                self.active_db.conn.execute(
                    "UPDATE memories SET status = 'superseded', valid_to = ? WHERE memory_id = ? AND deleted_at IS NULL",
                    (ts, s["memory_id"]),
                )
            self.active_db.conn.commit()

        vec, v_model = None, None
        if self.bge_holder.status == "ready" and self.bge_holder.adapter is not None:
            try:
                vecs, _ = self.bge_holder.adapter.encode_memories([summary])
                vec, v_model = vecs[0], self.bge_holder.adapter.model_path
            except Exception:
                pass

        fusion_meta = {
            "topic": topic,
            "strategy": strategy,
            "fused_at": ts,
            "source_ids": [s["memory_id"] for s in sources],
            "sources": source_refs,
            "shared_clues": shared_clues,
        }
        fused = self.active_db.create_memory(
            space_id=target_space,
            summary=summary,
            verbatim_quote=combined_quote,
            source_agent="edca_fusion",
            speaker="user",
            kind="fused",
            modality="actual",
            source_message_id=sources[0].get("source_message_id"),
            keywords=list(dict.fromkeys([*all_kws[:10], "融合记忆"])),
            recorded_at=ts,
            effective_at=ts,
            status="active",
            pinned=bool(body.get("pinned", True)),
            vector=vec,
            vector_model=v_model,
            fusion=fusion_meta,
        )
        if fused:
            fused.pop("_vector", None)
        return (201, {"memory": fused})

    def handle_request(self, method: str, path: str, query: Dict[str, Any], body: Dict[str, Any]) -> Any:
        if method == "POST" and path.startswith("/api/curation/"):
            try:
                return 200, self.curator.handle(path[len("/api/curation/"):], body)
            except InvalidDraft as exc:
                return 400, {"error": str(exc)}
            except Exception:
                return 500, {"error": "整理服务暂时不可用，请检查本机数据库和模型状态。"}

        if ((method == "POST" and path in ("/api/demo/clear", "/api/demo/enter", "/api/pause"))
                or (method == "PATCH" and path == "/api/settings" and
                    any(k in body for k in ("private_mode", "active_db_mode", "paused_manual", "paused_until")))):
            self.curator.clear()

        if method == "GET" and path == "/api/health":
            st = self.main_db.get_settings()
            return (200, {"ok": True, "version": "0.9.0", "started_at": self.started_at, "active_db_mode": st.get("active_db_mode", "main"), "is_paused": st.get("is_paused", False), "private_mode": st.get("private_mode", False), "paused_until": st.get("paused_until"), "bge": self.bge_holder.info(), "uie": self.uie_holder.info(), "paths": {"data_dir": str(self.paths.root_data_dir), "main_db": str(self.paths.main_db_path), "models_dir": str(self.paths.models_dir)}})

        if method == "POST" and path == "/api/demo/enter":
            if len(self.demo_db.list_memories()) == 0:
                seed_isolated_demo_db(self.demo_db)
            self.main_db.update_settings({"active_db_mode": "demo", "onboarding_completed": True})
            return (200, {"mode": "demo", "memories": len(self.demo_db.list_memories())})

        if method == "POST" and path == "/api/demo/clear":
            self.demo_db.close()
            if self.paths.demo_db_path.exists():
                self.paths.demo_db_path.unlink()
            self.demo_db = DesktopDB(self.paths.demo_db_path)
            self.main_db.update_settings({"active_db_mode": "main"})
            return (200, {"cleared": True, "mode": "main"})

        if method == "GET" and path == "/api/spaces":
            return (200, {"spaces": self.active_db.list_spaces()})
        if method == "POST" and path == "/api/spaces":
            return (201, {"space": self.active_db.create_space(body.get("name", "未命名项目"), body.get("kind", "project"), body.get("description", ""), body.get("space_id"))})

        if method == "GET" and path == "/api/memories/graph":
            space = query.get("space", ["all"])[0]
            q_str = query.get("q", [""])[0].strip()
            return (200, self._build_memory_graph(space, q_str))

        if method == "POST" and path == "/api/memories/fuse":
            return self._fuse_memories(body)

        if method == "GET" and path == "/api/memories":
            space, tab, agent, q_str = query.get("space", ["all"])[0], query.get("tab", ["all"])[0], query.get("agent", ["all"])[0], query.get("q", [""])[0].strip()
            if q_str:
                spaces_list = [s["space_id"] for s in self.active_db.list_spaces()] if space == "all" else [space]
                res = self.service().retrieve_k2_pack(q_str, spaces_list, max_k=20, budget_chars=4000, record_delivery=False)
                mems = [m for it in res["items"] if (m := self.active_db.get_memory(it["memory_id"])) is not None]
                for m, it in zip(mems, res["items"]):
                    m.pop("_vector", None)
                    m["search_clues"], m["raw_score"] = it["match_clues"], it["raw_score"]
                return (200, {"memories": mems, "retrieval_mode": res["retrieval_mode"], "elapsed_ms": res["elapsed_ms"]})
            mems = self.active_db.list_memories(space_id=space, tab=tab, source_agent=agent)
            for m in mems:
                m.pop("_vector", None)
            return (200, {"memories": mems, "retrieval_mode": self.bge_holder.info()["retrieval_mode"]})

        if method == "POST" and path == "/api/memories":
            m = self.active_db.create_memory(
                body.get("space_id", "personal"),
                body.get("summary") or body.get("text", "")[:80],
                body.get("text") or body.get("verbatim_quote", ""),
                "manual", "user", body.get("kind", "fact"),
                keywords=body.get("keywords"),
                pinned=bool(body.get("pinned", False)),
            )
            if m:
                m.pop("_vector", None)
            return (201, {"memory": m})

        if method == "POST" and path.startswith("/api/memories/") and path.endswith("/revise"):
            m = self.active_db.revise_memory(path.split("/")[3], body.get("summary", ""), body.get("verbatim_quote"), body.get("effective_at"))
            if m:
                m.pop("_vector", None)
            return (200 if m else 404, {"memory": m})

        if method == "POST" and path.startswith("/api/memories/") and path.endswith("/pin"):
            m = self.active_db.confirm_or_pin_memory(path.split("/")[3], pinned=body.get("pinned"), confirm=bool(body.get("confirm", False)))
            if m:
                m.pop("_vector", None)
            return (200 if m else 404, {"memory": m})

        if method == "DELETE" and path.startswith("/api/memories/"):
            return (200, self.active_db.delete_memory(path.split("/")[3], mode=body.get("mode") or query.get("mode", ["memory_and_source"])[0]))

        if method == "GET" and path == "/api/sessions":
            return (200, {"sessions": self.active_db.list_sessions(query.get("space", [None])[0], query.get("agent", [None])[0], query.get("q", [""])[0])})
        if method == "GET" and path.startswith("/api/sessions/") and path.endswith("/messages"):
            return (200, {"messages": self.active_db.get_session_messages(path.split("/")[3])})
        if method == "POST" and path.startswith("/api/sessions/") and path.endswith("/exclude"):
            sid = path.split("/")[3]
            self.active_db.set_session_excluded(sid, bool(body.get("excluded", True)))
            return (200, {"session_id": sid, "excluded": bool(body.get("excluded", True))})
        if method == "DELETE" and path.startswith("/api/sessions/"):
            return (200, self.active_db.delete_session_cascade(path.split("/")[3]))

        if method == "GET" and path == "/api/connections/catalog":
            return (200, {"catalog": AGENT_CATALOG, "connections": self.active_db.list_connections()})
        if method == "POST" and path == "/api/connections":
            spec = get_agent_spec(body["agent_type"]) or {}
            conn = self.active_db.upsert_connection(body.get("connection_id") or f"conn_{body['agent_type']}", body["agent_type"], body.get("display_name") or spec.get("display_name", body["agent_type"]), body.get("client_version", "unknown"), body.get("status", "connected"), bool(body.get("authorized", True)), body.get("allowed_spaces", ["personal"]), body.get("perms"), body.get("capabilities") or spec.get("default_capabilities"), body.get("config_backup_path"))
            return (201, {"connection": conn})
        if method == "POST" and path == "/api/connections/pairing-prompt":
            import sys as _sys
            at, cid, sps = body["agent_type"], body.get("connection_id") or f"conn_{body['agent_type']}", list(body.get("allowed_spaces", ["personal"]))
            pr = self.pairing.issue(at, tuple(sps))
            default_bridge = body.get("bridge_path") or _sys.executable
            guide_path = str((_APP_ROOT / "docs" / "AGENT_CONNECT_GUIDE.md").resolve())
            return (200, {
                "pairing_code": pr.code,
                "expires_in_sec": 600,
                "copy_prompt": generate_copy_prompt_for_agent(
                    at, default_bridge, pr.code, cid, sps,
                    app_root=str(_APP_ROOT.resolve()),
                    data_dir=str(self.paths.root_data_dir.resolve()),
                    guide_path=guide_path,
                    remote_status=self.remote_mcp.status() if at == "chatgpt_web" else None,
                ),
            })
        if method == "POST" and path == "/api/connections/config-preview":
            return (200, preview_config_patch(Path(body["target_path"]).expanduser(), generate_minimal_mcp_snippet(body["agent_type"], body.get("bridge_path", "edca-bridge.exe"), body["connection_id"])))
        if method == "POST" and path == "/api/connections/config-apply":
            return (200, apply_config_patch(Path(body["target_path"]).expanduser(), generate_minimal_mcp_snippet(body["agent_type"], body.get("bridge_path", "edca-bridge.exe"), body["connection_id"]), self.paths.backups_dir))
        if method == "POST" and path == "/api/connections/disconnect":
            if body.get("connection_id") == self.remote_mcp.status().get("connection_id"):
                self.remote_mcp.revoke_all_credentials()
            self.active_db.set_connection_status(body["connection_id"], "disconnected", authorized=False)
            return (200, {"disconnected": True, "rollback": rollback_config_patch(Path(body["target_path"]).expanduser()) if body.get("target_path") else {"rolled_back": False}})

        if method == "GET" and path == "/api/remote-mcp/status":
            return (200, self.remote_mcp.status())
        if method == "POST" and path == "/api/remote-mcp/start":
            if body.get("public_url"):
                self.remote_mcp.set_public_url(str(body["public_url"]))
            return (200, self.remote_mcp.start(port=body.get("port")))
        if method == "POST" and path == "/api/remote-mcp/stop":
            return (200, self.remote_mcp.stop())
        if method == "POST" and path == "/api/remote-mcp/config":
            return (200, self.remote_mcp.set_public_url(str(body.get("public_url", ""))))
        if method == "POST" and path == "/api/remote-mcp/revoke":
            return (200, self.remote_mcp.revoke_all_credentials())
        if method == "POST" and path == "/api/remote-mcp/tunnel/start":
            return (200, self.remote_mcp.start_cloudflared_tunnel())
        if method == "POST" and path == "/api/remote-mcp/tunnel/stop":
            self.remote_mcp.stop_cloudflared_tunnel()
            return (200, self.remote_mcp.status())

        if method == "POST" and path == "/api/connections/history/scan":
            at = body.get("agent_type", "")
            if not at:
                return (400, {"error": "missing agent_type"})
            res = scan_agent_history(
                at,
                custom_path=body.get("custom_path"),
                max_files=int(body.get("max_files", 25)),
                max_turns=int(body.get("max_turns", 200)),
                exclude_roots=(_APP_ROOT, self.paths.root_data_dir),
            )
            res.pop("_records", None)
            return (200, res)

        if method == "POST" and path == "/api/connections/history/import":
            at = body.get("agent_type", "")
            if not at:
                return (400, {"error": "missing agent_type"})
            cid = body.get("connection_id") or f"conn_{at}"
            sp = body.get("space_id") or "personal"
            if body.get("archive_only") is True:
                cfg = self.main_db.get_settings()
                conn = self.active_db.get_connection(cid)
                if cfg.get("is_paused") or cfg.get("private_mode"):
                    return 403, {"error": "私密模式或暂停记录期间不能归档。"}
                if (not conn or not conn["authorized"] or conn["agent_type"] != at or
                        conn["status"] != "connected" or sp not in conn["allowed_spaces"]):
                    return 403, {"error": "请先在连接向导中授权该客户端访问所选空间。"}
            res = import_agent_history(
                self.service(),
                connection_id=cid,
                agent_type=at,
                space_id=sp,
                custom_path=body.get("custom_path"),
                max_files=int(body.get("max_files", 25)),
                max_turns=int(body.get("max_turns", 200)),
                only_extractable=bool(body.get("only_extractable", True)),
                archive_only=body.get("archive_only") is True,
                exclude_roots=(_APP_ROOT, self.paths.root_data_dir),
            )
            return (200, res)

        if method == "POST" and path == "/api/connections/history/import-all":
            conns = [c for c in self.active_db.list_connections() if c.get("authorized") and c.get("status") == "connected"]
            results = []
            tot_files = tot_imported = tot_mems = tot_skipped = 0
            for c in conns:
                sp = body.get("space_id") or (c["allowed_spaces"][0] if c.get("allowed_spaces") else "personal")
                r = import_agent_history(
                    self.service(),
                    connection_id=c["connection_id"],
                    agent_type=c["agent_type"],
                    space_id=sp,
                    max_files=int(body.get("max_files", 20)),
                    max_turns=int(body.get("max_turns", 150)),
                    only_extractable=bool(body.get("only_extractable", True)),
                    exclude_roots=(_APP_ROOT, self.paths.root_data_dir),
                )
                results.append(r)
                tot_files += r["file_count"]
                tot_imported += r["imported_turns"]
                tot_mems += r["created_memories"]
                tot_skipped += r["skipped_existing"]
            return (200, {
                "ok": True,
                "connected_agents": len(conns),
                "total_files": tot_files,
                "total_imported_turns": tot_imported,
                "total_created_memories": tot_mems,
                "total_skipped_existing": tot_skipped,
                "results": results,
            })

        if method == "POST" and path == "/api/agent/handshake":
            conn = self.active_db.get_connection(body["connection_id"])
            if not conn or not conn["authorized"]:
                return (403, {"ok": False, "reason": "unauthorized_connection"})
            self.active_db.mark_connection_handshake(body["connection_id"])
            return (200, {"ok": True, "connection_id": body["connection_id"], "allowed_spaces": conn["allowed_spaces"], "retrieval_mode": self.bge_holder.info()["retrieval_mode"]})
        if method == "POST" and path == "/api/agent/retrieve":
            return (200, self.service().retrieve_k2_pack(body.get("query", ""), body.get("spaces", []), body.get("connection_id"), body.get("agent_type", "unknown"), body.get("session_id", "default"), body.get("recent_history", []), body.get("query_time"), body.get("as_of"), record_delivery=True, explicit_search=bool(body.get("explicit_search", False))))
        if method == "POST" and path == "/api/agent/fragment":
            return self.service().read_authorized_fragment(body.get("connection_id", ""), body.get("memory_id", ""))
        if method == "POST" and path == "/api/agent/ingest":
            return (200, self.service().ingest_turn_event(
                body["connection_id"], body.get("agent_type", "unknown"), body.get("session_id", "default"),
                body.get("space_id", "personal"), body.get("turn_key", f"t_{int(time.time()*1000)}"),
                body.get("role", "user"), body.get("text", ""), int(body.get("msg_version", 1)),
                body.get("source_channel", "hook"), body.get("recorded_at"),
                source_file_path=body.get("source_file_path"),
                source_line_no=body.get("source_line_no"),
            ))

        if method == "GET" and path == "/api/settings":
            return (200, {"settings": self.main_db.get_settings(), "bge": self.bge_holder.info(), "uie": self.uie_holder.info()})
        if method == "PATCH" and path == "/api/settings":
            st = self.main_db.update_settings(body)
            autostart_res = None
            if "autostart_enabled" in body:
                autostart_res = _sync_windows_autostart(bool(body["autostart_enabled"]), self.paths.root_data_dir)
            if body.get("auto_connect_enabled"):
                for c in self.active_db.list_connections():
                    if c.get("authorized") and c.get("status") != "paused":
                        self.active_db.set_connection_status(c["connection_id"], "connected", authorized=True)
            if body.get("bge_model_dir"):
                self.bge_holder.load_async(body["bge_model_dir"])
            if body.get("uie_model_dir"):
                self.uie_holder.load_async(body["uie_model_dir"])
            return (200, {"settings": st, "bge": self.bge_holder.info(), "uie": self.uie_holder.info(), "autostart": autostart_res})
        if method == "POST" and path == "/api/pause":
            return (200, {"settings": self.main_db.set_pause(body.get("mode", "resume"))})
        if method == "GET" and path == "/api/export":
            return (200, self.active_db.export_snapshot(include_messages=True))
        if method == "POST" and path == "/api/system/shutdown":
            self.shutdown_event.set()
            return (200, {"shutting_down": True})
        return (404, {"error": f"Unknown route {method} {path}"})


def run_daemon_server(host: str = "127.0.0.1", port: int = 0, data_dir: Optional[str] = None) -> Any:
    if host != "127.0.0.1":
        raise ValueError("Security policy: EDCA daemon MUST bind strictly to 127.0.0.1!")
    app = EDCACoreApp(data_dir=data_dir)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, obj: Dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _serve_ui_static(self, req_path: str) -> bool:
            if not _DIST_DIR.exists():
                return False
            rel = req_path.lstrip("/") or "index.html"
            target = (_DIST_DIR / rel).resolve()
            if not str(target).startswith(str(_DIST_DIR.resolve())) or not target.exists() or target.is_dir():
                target = (_DIST_DIR / "index.html").resolve()
                if not target.exists():
                    return False
            if target.name == "index.html":
                html = target.read_text(encoding="utf-8")
                inject = f'<script>window.__EDCA_TOKEN__={json.dumps(app.master_secret)};</script>'
                html = html.replace("</head>", f"{inject}</head>", 1) if "</head>" in html else inject + html
                raw = html.encode("utf-8")
                ctype = "text/html; charset=utf-8"
            else:
                raw = target.read_bytes()
                ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return True

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            if method == "GET" and not parsed.path.startswith("/api/"):
                if self._serve_ui_static(parsed.path):
                    return
            if not verify_token(self.headers.get("X-EDCA-Token"), app.master_secret):
                self._send_json(401, {"error": "unauthorized_local_ipc"})
                return
            try:
                clen = int(self.headers.get("Content-Length", "0"))
                if parsed.path.startswith("/api/curation/") and clen > 3000000:
                    self._send_json(413, {"error": "本次请求过大，请缩小整理范围。"})
                    return
                body = json.loads(self.rfile.read(clen).decode("utf-8")) if clen > 0 else {}
            except (ValueError, RecursionError):
                self._send_json(400, {"error": "请求格式错误。"})
                return
            code, resp = app.handle_request(method, parsed.path, parse_qs(parsed.query), body)
            self._send_json(code, resp)
            if app.shutdown_event.is_set():
                threading.Thread(target=self.server.shutdown, daemon=True).start()

        def do_GET(self) -> None: self._dispatch("GET")
        def do_POST(self) -> None: self._dispatch("POST")
        def do_PATCH(self) -> None: self._dispatch("PATCH")
        def do_DELETE(self) -> None: self._dispatch("DELETE")

    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    actual_port = srv.server_address[1]
    app.paths.runtime_port_file.write_text(json.dumps({"host": "127.0.0.1", "port": actual_port, "pid": os.getpid(), "started_at": app.started_at}, indent=2) + "\n", encoding="utf-8")
    return (srv, app, actual_port)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=47821)
    ap.add_argument("--data-dir", default=None)
    args = ap.parse_args()
    srv, app, _ = run_daemon_server("127.0.0.1", args.port, args.data_dir)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    try:
        srv.serve_forever()
    finally:
        srv.server_close()
        app.close()


if __name__ == "__main__":
    main()
