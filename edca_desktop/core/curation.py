"""Scoped, short-lived curator batches. No draft or model credential goes to disk."""
from __future__ import annotations

import http.client
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Optional

from .curation_contract import (
    EMPTY, INSTRUCTIONS, KINDS, REFUSAL, InvalidDraft, field, manual_messages,
    parse_draft, require, sanitize,
)
from .db import DesktopDB, new_id
from .privacy import is_curation_exchange

TTL = 30 * 60


def unique_ids(value, maximum=100):
    require(isinstance(value, list) and len(value) <= maximum and
            all(isinstance(i, str) and 0 < len(i) <= 512 for i in value)
            and len(set(value)) == len(value), "选择过多或存在无效编号，请重新选择。")
    return value


class AmbiguousSessionError(InvalidDraft):
    def __init__(self, message: str, candidates: list):
        super().__init__(message)
        self.candidates = candidates


def _session(db, sid, space, connection_id=None):
    row, err, cands = db.resolve_session_scope(
        sid, space_id=space, connection_id=connection_id, include_deleted=False
    )
    if err == "session_ambiguous":
        safe = [
            {k: c[k] for k in ("internal_session_id", "space_id", "connection_id")}
            for c in cands
            if c.get("deleted_at") is None
        ]
        raise AmbiguousSessionError("同名会话属于多个连接，请改用具体会话编号重新选择。", safe)
    require(not err and row is not None and not row["excluded"] and row["deleted_at"] is None,
            "会话已排除、删除或不在本次空间。")
    messages = db.get_session_messages(
        row["internal_session_id"], space_id=space, connection_id=row["connection_id"]
    )
    require(all(m["owner_id"] == "local_user" and m["space_id"] == space and
                m["connection_id"] == row["connection_id"] for m in messages),
            "会话包含不同用户、连接或空间，请分开整理。")
    require(not any(REFUSAL.search(m["text"]) for m in messages
                    if m["role"] == "user" and not is_curation_exchange(m["text"])),
            "选中的会话含隐私或拒绝保存标记，已暂停整理。请改选会话或粘贴获准的片段。")
    return row["internal_session_id"], row["session_id"], row["agent_type"], messages


def _existing(db, mid, space):
    m = db.get_memory(mid)
    require(m and m["owner_id"] == "local_user" and m["space_id"] == space and m["status"] == "active",
            "已有记忆不在授权范围、已失效或已被修订，请重新选择。")
    mids = {r[0] for r in db.conn.execute("SELECT message_id FROM curation_sources WHERE memory_id=?", (mid,))}
    if m["source_message_id"]:
        mids.add(m["source_message_id"])
    for msg_id in mids:
        r = db.conn.execute("SELECT session_id, connection_id FROM messages WHERE message_id=? AND deleted_at IS NULL "
                            "AND tombstoned_no_regen=0 AND owner_id='local_user' AND space_id=?", (msg_id, space)).fetchone()
        require(r, "已有记忆的来源已失效。")
        _session(db, r["session_id"], space, connection_id=r["connection_id"])
    require(not REFUSAL.search(m["summary"] + "\n" + m["verbatim_quote"]), "已有记忆包含隐私或拒绝保存标记。")
    c = m.get("curation", {})
    return {"existing_id": mid, "memory": sanitize(m["summary"]), "topic": sanitize(c.get("topic", "")),
            "kind": sanitize(c.get("kind", m["kind"])), "status": c.get("status", m["status"]),
            "effective_at": c.get("effective_at", sanitize(m["effective_at"]))}


def _snapshot(db, space, sessions, manual, existing, batch_id):
    sp = next((s for s in db.list_spaces() if s["space_id"] == space and not s["excluded"]), None)
    require(sp and space != "all", "请选择一个可用的记忆空间。")
    messages, sources, resolved_sessions = list(manual), {}, []
    seen_isids = set()
    for index, sid in enumerate(sessions, 1):
        isid, host_sid, agent, rows = _session(db, sid, space)
        require(isid not in seen_isids, "选择了重复的会话，请重新选择。")
        seen_isids.add(isid)
        resolved_sessions.append(isid)
        for m in rows:
            if m["tombstoned_no_regen"] or m["role"] not in ("user", "assistant", "tool") or is_curation_exchange(m["text"]):
                continue
            text = sanitize(m["text"])
            if not text or REFUSAL.search(text):
                continue
            mid = m["message_id"]
            messages.append({"id": mid, "text": text, "role": m["role"], "recorded_at": sanitize(m["recorded_at"]),
                             "conversation": index})
            sources[mid] = (host_sid, sanitize(agent))
    require(messages, EMPTY)
    data = {"batch_id": batch_id, "space": sanitize(sp["name"]), "messages": messages,
            "existing_memories": [_existing(db, i, space) for i in existing]}
    require(len(messages) <= 500 and len(json.dumps(data, ensure_ascii=False)) <= 120000,
            "批次过大，请减少会话或按话题分批粘贴。每批最多 500 条、12 万字符，不会截断原文。")
    return data, sources, resolved_sessions


def local_model(port, model=None, packet=None, *, instructions=INSTRUCTIONS):
    """Fixed loopback, no proxy, redirect, user-supplied URL, tool or EDCA token."""
    require(type(port) is int and 1024 <= port <= 65535, "请填写有效的本机端口（1024–65535）。")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=180 if packet else 5)
    try:
        if packet:
            payload = {"model": field(model, 200), "stream": False, "temperature": 0,
                       "messages": [{"role": "system", "content": instructions},
                                    {"role": "user", "content": json.dumps(packet, ensure_ascii=False)}]}
            conn.request("POST", "/v1/chat/completions", json.dumps(payload, ensure_ascii=False).encode(),
                         {"Content-Type": "application/json"})
        else:
            conn.request("GET", "/v1/models")
        response = conn.getresponse()
        require(response.status == 200, f"本机模型返回 HTTP {response.status}，请检查端口和模型名称。")
        raw = response.read(2_000_001)
        require(len(raw) <= 2_000_000, "模型返回内容过长，请缩小本次整理范围。")
        data = json.loads(raw.decode("utf-8"))
        if packet:
            answer = data["choices"][0]["message"]["content"]
            require(isinstance(answer, str) and answer.strip(), "本机模型没有返回正文。")
            return {"result": answer}
        return {"models": [item["id"] for item in data["data"][:100] if isinstance(item.get("id"), str)]}
    except InvalidDraft:
        raise
    except (OSError, http.client.HTTPException):
        raise InvalidDraft("无法连接本机模型或请求超时。请检查服务，也可以改用复制任务。")
    except (KeyError, ValueError, IndexError, TypeError, AttributeError, RecursionError):
        raise InvalidDraft("无法解析本机模型响应，请确认服务兼容 Chat Completions。")
    finally:
        conn.close()


@dataclass
class Batch:
    db: DesktopDB
    space: str
    sessions: list
    manual: list
    existing: list
    packet: dict
    sources: dict
    expires: float
    review_id: Optional[str] = None
    draft: Optional[dict] = None

    def check(self, db):
        require(time.monotonic() < self.expires, "批次已过期，请重新选择。")
        packet, sources, resolved = _snapshot(db, self.space, self.sessions, self.manual, self.existing, self.packet["batch_id"])
        require((packet, sources, resolved) == (self.packet, self.sources, self.sessions), "整理范围或原文已变化，请重新预览。")


class Curator:
    def __init__(self, app):
        self.app = app
        self.batches = {}
        self.lock = threading.RLock()

    def clear(self):
        with self.lock:
            self.batches.clear()

    def _active(self):
        st = self.app.main_db.get_settings()
        require(not st.get("private_mode") and not st.get("is_paused"), "私密模式或暂停记录期间不能整理，请先恢复记录。")
        return self.app.active_db

    def _get(self, key):
        b = self.batches.get(key)
        require(b and b.db is self._active(), "批次已失效或空间库已切换，请重新选择。")
        b.check(b.db)
        return b

    def handle(self, op, body):
        require(isinstance(body, dict))
        if op == "models":
            self._active()
            return local_model(body.get("port"))
        key = body.get("handle", "")
        require(isinstance(key, str))
        with self.lock:
            self.batches = {k: b for k, b in self.batches.items() if time.monotonic() < b.expires}
            if op == "discard":
                self.batches.pop(key, None)
                return {"discarded": True}
            if op == "prepare":
                db = self._active()
                space = body.get("space_id", "personal")
                sessions = unique_ids(body.get("session_ids", []), 50)
                selected = unique_ids(body.get("existing_ids", []))
                manual = manual_messages(body.get("text", ""))
                require(bool(sessions) != bool(manual), EMPTY if not sessions else "请分别整理粘贴内容和已归档会话。")
                batch_id = "manual" if manual else new_id("batch")
                packet, sources, resolved_sessions = _snapshot(db, space, sessions, manual, selected, batch_id)
                key = secrets.token_urlsafe(24)
                if len(self.batches) >= 16:
                    self.batches.pop(next(iter(self.batches)))
                self.batches[key] = Batch(db, space, resolved_sessions, manual, selected, packet, sources, time.monotonic() + TTL)
                return {"handle": key, "space_id": space, "packet": packet, "ttl_seconds": TTL}
            b = self._get(key)
            if op == "prompt":
                return {"prompt": INSTRUCTIONS + "\n\n" + json.dumps(b.packet, ensure_ascii=False, indent=2)}
            if op == "review":
                draft = parse_draft(body.get("result"), b.packet)
                b.draft, b.review_id = draft, secrets.token_urlsafe(20)
                return {"draft": draft, "review_id": b.review_id}
            if op == "save":
                # Older clients do not send this precondition. Never redirect a batch.
                if "expected_space_id" in body:
                    require(isinstance(body["expected_space_id"], str) and body["expected_space_id"] == b.space,
                            "确认的空间与批次不一致，请重新预览。")
                require(body.get("confirmed") is True and b.draft and body.get("review_id") == b.review_id,
                        "请先核对本次候选，再确认保存。")
                ids = unique_ids(body.get("item_ids"), 200)
                chosen = [it for it in b.draft["items"] if it["id"] in ids]
                require(chosen and len(chosen) == len(ids), "请勾选本次候选。")
                require(all(it["status"] != "待确认" for it in chosen), "请先澄清待确认问题，再重新整理。")
                saved = self._save(b, chosen)
                self.batches.pop(key, None)
                return {**saved, "space_id": b.space, "space_name": b.packet["space"]}
            require(op == "run", "未知整理操作。")
        # Do not hold the review lock or a SQLite transaction during inference.
        result = local_model(body.get("port"), body.get("model"), b.packet)
        with self.lock:
            self._get(key)
        return result

    def _save(self, batch, items):
        msgs = {m["id"]: m for m in batch.packet["messages"]}
        vectors, model = [None] * len(items), None
        bge = self.app.bge_holder
        adapter = bge.adapter if bge.status == "ready" else None
        if adapter is not None:
            vectors, _ = adapter.encode_memories([i["topic"] + " " + i["memory"] for i in items])
            require(len(vectors) == len(items), "向量条数异常，本批次未保存，请重试。")
            model = adapter.model_path
        saved, skipped = [], []
        require(self._active() is batch.db, "数据库已切换。")
        with batch.db.curation_transaction() as db:
            batch.check(db)
            for item, vector in zip(items, vectors):
                old = db.get_memory(item["existing_id"]) if item["existing_id"] else None
                refs = []
                for ref in item["evidence"]:
                    mid = ref["message_id"]
                    sid, agent = batch.sources.get(mid, (None, "manual"))
                    refs.append({**ref, "session_id": sid, "agent": agent,
                                 "recorded_at": msgs[mid]["recorded_at"], "role": msgs[mid]["role"]})
                if self._duplicate(db, batch.space, item, refs, old):
                    skipped.append(item["id"])
                    continue
                primary = next((e for e in refs if e["role"] == ("assistant" if item["status"] == "助手报告" else "user")), refs[0])
                # A merge retains previous evidence. An update preserves it in the previous version.
                if item["action"] == "合并":
                    prior = old.get("curation", {}).get("evidence", [])
                    if not prior and old["verbatim_quote"]:
                        mid = old["source_message_id"]
                        row = db.conn.execute("SELECT session_id FROM messages WHERE message_id=?", (mid,)).fetchone()
                        prior = [{"message_id": mid or old["memory_id"], "quote": sanitize(old["verbatim_quote"]),
                                  "session_id": row[0] if row else None, "role": old["speaker"],
                                  "recorded_at": old["recorded_at"], "agent": old["source_agent"]}]
                    refs.extend(e for e in prior if e not in refs)
                details = {k: item[k] for k in ("topic", "kind", "status", "use_when", "tags", "effective_at", "action")}
                details.update(evidence=refs, batch_id=batch.packet["batch_id"], candidate_id=item["id"])
                quote = primary["quote"]
                start = msgs[primary["message_id"]]["text"].index(quote)
                tags = item["tags"] + ([t for t in old["keywords"] if t not in item["tags"]] if item["action"] == "合并" else [])
                memory = db.create_memory(
                    space_id=batch.space, summary=item["memory"], verbatim_quote=quote,
                    source_agent=primary["agent"], speaker=primary["role"] or "unknown", kind=KINDS[item["kind"]],
                    modality={"计划中": "planned", "助手报告": "reported", "历史": "historical"}.get(item["status"], "actual"),
                    source_message_id=primary["message_id"] if primary["session_id"] else None,
                    span_start=start, span_end=start+len(quote), keywords=tags, effective_at=item["effective_at"],
                    supersedes_id=item["existing_id"], pinned=bool(old and old["pinned"]),
                    vector=vector, vector_model=model, curation=details, commit=False,
                )
                require(memory, "原文已不可用，未写入本批次。")
                saved.append(memory["memory_id"])
        return {"memory_ids": saved, "skipped": skipped}

    @staticmethod
    def _duplicate(db, space, item, refs, old):
        if old:
            if old["summary"] != item["memory"]:
                return False
            evidence = old.get("curation", {}).get("evidence", [])
            return all(e in evidence or (old["source_message_id"] and e["message_id"] == old["source_message_id"]
                                         and e["quote"] in old["verbatim_quote"]) for e in refs)
        rows = db.conn.execute("SELECT curation_json, source_message_id, verbatim_quote FROM memories "
                               "WHERE owner_id='local_user' AND space_id=? AND summary=? AND status='active' AND deleted_at IS NULL",
                               (space, item["memory"]))
        for r in rows:
            if r["curation_json"]:
                c = json.loads(r["curation_json"])
                if c["topic"] == item["topic"] and all(e in c["evidence"] for e in refs):
                    return True
            elif all((not r["source_message_id"] or e["message_id"] == r["source_message_id"]) and
                     e["quote"] in r["verbatim_quote"] for e in refs):
                return True
        return False
