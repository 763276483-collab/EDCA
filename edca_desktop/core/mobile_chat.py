"""Versioned phone chat API. Only the authenticated gateway supplies a peer."""
import base64
import binascii
import mimetypes
import os
from pathlib import Path
import re
import secrets
import threading
import time
import zlib

CHUNK = 80 * 1024
MAX_FILE = 100 * 1024 * 1024
MAX_FILES = 8
MAX_STAGED = 512 * 1024 * 1024
TTL = 3600
PREFIX = "/api/mobile/v1/groups/"
POLICY = {"auto_effort_enabled", "quota_auto_wakeup", "quota_wakeup_buffer_minutes",
          "quota_fallback_wait_minutes", "quota_max_retries", "watchdog_check_minutes", "agent_timeout_minutes"}
POOLS = {("codex", "codex"), ("antigravity", "gemini"), ("antigravity", "claude_gpt")}


def error(msg, status=400):
    return status, {"ok": False, "error": msg}


class MobileChat:
    def __init__(self, app):
        self.app = app
        self.root = Path(app.paths.root_data_dir) / "mobile_staging"
        self.lock = threading.RLock()
        self.items = {}
        self.receipts = {}
        self.next_gc = 0

    def cleanup(self, closing=False):
        now = time.monotonic()
        if not closing and now < self.next_gc:
            return
        with self.lock:
            self.next_gc = now + 60
            for uid, item in list(self.items.items()):
                if closing or item["touched"] + TTL < now:
                    self._discard(uid)
            self.receipts = {k: v for k, v in self.receipts.items() if v[0] + TTL > now}
            if self.root.is_dir():
                for p in self.root.glob("*.part"):
                    if p.stem not in self.items and p.stat().st_mtime < time.time() - TTL:
                        p.unlink(missing_ok=True)

    def _discard(self, uid):
        item = self.items[uid]
        item["temp"].unlink(missing_ok=True)
        del self.items[uid]

    def handle(self, method, path, body, peer):
        match = re.fullmatch(PREFIX + r"(grp_[\w-]+)/(.+)", path)
        if not match or not isinstance(body, dict):
            return error("请求无效")
        gid, op = match.groups()
        db = self.app.active_db
        group = db.get_group(gid)
        if not group:
            return error("群聊不存在", 404)
        chat = self.app.group_chat
        if method == "GET" and op == "capabilities":
            return 200, dict(ok=True, version=1, chunk_bytes=CHUNK, max_bytes=MAX_FILE,
                             max_files=MAX_FILES, budgets=True, modes=["dev", "council", "goal"], local_groups=True)
        if method == "PATCH" and op == "policy":
            if not body or set(body) - POLICY:
                return error("不支持的群设置")
            limits = {"quota_wakeup_buffer_minutes": (0, 60), "quota_fallback_wait_minutes": (5, 720),
                      "quota_max_retries": (1, 30), "agent_timeout_minutes": (20, 720), "watchdog_check_minutes": (1, 120)}
            for key, value in body.items():
                if key in limits:
                    lo, hi = limits[key]
                    if type(value) is not int or not lo <= value <= hi:
                        return error("唤醒参数超出范围")
                elif type(value) is not bool:
                    return error("开关参数无效")
            return 200, chat.update_group_policy(gid, body)
        if method != "POST":
            return error("不支持的操作", 404)
        client = body.get("client_id")
        if not isinstance(client, str) or not re.fullmatch("[a-f0-9]{32}", client):
            return error("缺少手机标识")
        owner = (peer, client, db.db_path, gid, group.get("space_id"))
        data = {k: v for k, v in body.items() if k != "client_id"}
        try:
            self.cleanup()
            with self.lock:
                if self.app.active_db is not db:
                    return error("空间已切换", 409)
                if op == "uploads":
                    return self._start(owner, data)
                upload = re.fullmatch(r"uploads/([a-f0-9]{32})/(chunk|finish|cancel)", op)
                if upload:
                    uid, action = upload.groups()
                    item = self.items.get(uid)
                    if not item or owner != item["owner"]:
                        return error("附件已失效，请重新选择", 404)
                    item["touched"] = time.monotonic()
                    if action == "cancel":
                        self._discard(uid)
                        return 200, {"ok": True}
                    return self._write(item, uid, action, data)
                request_id = data.pop("request_id", "")
                if not isinstance(request_id, str) or not re.fullmatch("[a-f0-9]{32}", request_id):
                    return error("缺少请求标识")
                key = owner + (request_id,)
                if key in self.receipts:
                    _, old_op, old_data, result = self.receipts[key]
                    return result if (op, data) == (old_op, old_data) else error("请求编号重复", 409)
                if len(self.receipts) >= 4096:
                    return error("请求过多，请稍后再试", 429)
                if op == "messages":
                    result = self._send(owner, gid, data)
                else:
                    mission = re.fullmatch(r"missions/(gmis_[\w-]+)/(topup|cancel|resume)", op)
                    if not mission:
                        return error("未知操作", 404)
                    mid, action = mission.groups()
                    current = db.get_group_mission(mid)
                    if not current or current["group_id"] != gid:
                        return error("任务不存在", 404)
                    if action == "topup":
                        if set(data) - {"add_calls", "add_window_pct", "rebase_windows", "auto_resume"}:
                            return error("追加参数无效")
                        res = chat.topup_mission_budget(gid, mid, data)
                    elif action == "cancel":
                        res = chat.cancel_mission(gid, mid)
                    else:
                        res = chat.resume_mission(gid, mid, trigger="manual")
                    result = self._result(res)
                self.receipts[key] = (time.monotonic(), op, data, result)
                return result
        except (ValueError, TypeError, binascii.Error, OverflowError):
            return error("参数或文件内容无效")
        except OSError:
            return error("电脑端文件写入失败，请检查磁盘空间", 507)

    def _start(self, owner, data):
        size = data.get("size")
        if type(size) is not int or not 0 < size <= MAX_FILE:
            return error("文件为空或超过 100 MiB", 413)
        token = data.get("upload_key")
        if not isinstance(token, str) or not re.fullmatch("[a-f0-9]{32}", token):
            return error("上传标识无效")
        name = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]+', "_", str(data.get("name", ""))).strip(" .")
        if not name:
            return error("文件名无效")
        if len(name) > 90:
            name = name[:60] + "…" + name[-28:]
        for uid, item in self.items.items():
            if item["owner"] == owner and item["key"] == token:
                if item["size"] != size or item["name"] != name:
                    return error("文件信息不一致", 409)
                return 200, dict(ok=True, upload_id=uid)
        if len(self.items) >= 64 or sum(i["size"] for i in self.items.values()) + size > MAX_STAGED:
            return error("临时附件空间不足，请先发送或移除其他文件", 429)
        self.root.mkdir(parents=True, exist_ok=True)
        uid = secrets.token_hex(16)
        temp = self.root / (uid + ".part")
        temp.touch(exist_ok=False)
        self.items[uid] = dict(owner=owner, key=token, size=size, name=name, temp=temp, crc=0,
                               touched=time.monotonic(), ready=False)
        return 200, dict(ok=True, upload_id=uid)

    def _write(self, item, uid, action, data):
        temp = item["temp"]
        pos = temp.stat().st_size
        if action == "finish":
            if pos != item["size"] or data.get("crc32") != item["crc"]:
                return error("附件校验失败，请重新上传", 409)
            item["ready"] = True
            return 200, dict(ok=True, attachment_id=uid, size=pos)
        offset = data.get("offset")
        encoded = data.get("data")
        if type(offset) is not int or not 0 <= offset <= pos or not isinstance(encoded, str) or len(encoded) > 109228:
            return error("文件分片位置或长度异常", 409)
        chunk = base64.b64decode(encoded, validate=True)
        if not chunk or len(chunk) > CHUNK or offset + len(chunk) > item["size"]:
            return error("分片大小无效")
        if offset < pos:
            with temp.open("rb") as f:
                f.seek(offset)
                if f.read(len(chunk)) != chunk:
                    return error("重复分片内容不一致", 409)
        else:
            with temp.open("ab") as f:
                f.write(chunk)
            item["crc"] = zlib.crc32(chunk, item["crc"])
        return 200, dict(ok=True, offset=offset + len(chunk))

    @staticmethod
    def _result(res):
        fields = ("ok", "error", "run_id", "mission_id", "queued", "queued_followup", "delivery_mode",
                  "queue_length", "resumed", "resume_error")
        return (200 if res.get("ok") else 400), {k: res[k] for k in fields if k in res}

    def _send(self, owner, gid, data):
        if set(data) - {"attachment_ids", "content", "target_member_id", "delivery_mode",
                        "effort_mode", "manual_effort", "budget", "mode", "council_rounds", "max_steps", "budget_minutes"}:
            return error("消息包含不支持的参数")
        mode = data.get("mode", "dev")
        if mode not in ("dev", "council", "goal"):
            return error("协作模式无效")
        if mode != "dev" and (data.get("target_member_id") or data.get("delivery_mode") == "interject"):
            return error("参谋讨论和持久推进须发给全群，运行中请排队")
        for key, lo, hi in (("council_rounds", 1, 2), ("max_steps", 1, 12), ("budget_minutes", 5, 240)):
            if key in data and (type(data[key]) is not int or not lo <= data[key] <= hi):
                return error("协作参数超出范围")
        if not isinstance(data.get("content", ""), str):
            return error("正文格式无效")
        ids = data.get("attachment_ids", [])
        if not isinstance(ids, list) or len(ids) > MAX_FILES or len(set(ids)) != len(ids):
            return error("附件列表无效")
        if data.get("effort_mode", "follow_group") not in ("follow_group", "manual", "auto"):
            return error("思考强度无效")
        budget = data.get("budget", {})
        if not isinstance(budget, dict) or set(budget) - {"max_calls", "window_budgets"}:
            return error("任务预算无效")
        for w in budget.get("window_budgets", []):
            if not isinstance(w, dict) or (w.get("agent_type"), w.get("pool")) not in POOLS or w.get("window_key") not in ("weekly", "5h"):
                return error("额度窗口无效")
        chat = self.app.group_chat
        attachments = []
        for uid in ids:
            item = self.items.get(uid)
            if not item or owner != item["owner"] or not item["ready"]:
                return error("附件未完成或已失效，请重新上传", 409)
            name = item["name"]
            mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
            aid = "gatt_" + uid
            saved = aid + "_" + name
            attachments.append(dict(id=aid, name=name, stored_name=saved, mime_type=mime,
                                    path=str(chat._attachments_dir(gid) / saved), size=item["size"],
                                    is_image=mime.startswith("image/")))
        moved = []
        try:
            for uid, att in zip(ids, attachments):
                dest = Path(att["path"])
                os.replace(self.items[uid]["temp"], dest)
                moved.append((uid, dest))
            kwargs = {k: v for k, v in data.items() if k not in ("attachment_ids", "content")}
            res = chat.send_user_message(gid, data.get("content", ""), attachments=attachments, **kwargs)
            if res.get("ok"):
                for uid in ids:
                    del self.items[uid]
                moved.clear()
            return self._result(res)
        finally:
            for uid, dest in moved:
                os.replace(dest, self.items[uid]["temp"])

