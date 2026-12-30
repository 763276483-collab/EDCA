"""Idempotence contract for user-authored offline manual entries only.

The local journal holds an opaque operation ID and a digest of the request,
not a second copy of the user's quote. A request that may have reached an
older host can neither be retried safely nor inferred from similar text.
"""
from __future__ import annotations

from uuid import uuid4

from .memory_lineage import digest
from .mirror_consistency import MirrorError
from .mirror_ownership import identified


def new_key():
    return uuid4().hex


def supported(health, origin):
    flag = health.get("mirror_manual_replay", 0)
    if type(flag) is not int or flag not in (0, 1) or (flag and not identified(origin)):
        raise MirrorError("invalid_host", "主电脑的手工记忆回执能力无法核对，已暂停本轮同步。")
    return flag == 1


def peer_changed():
    return MirrorError("invalid_peer", "设备认证身份已变化或待核对，请重新连接原身份后再回传。")


def peer_identity(health, origin, enabled):
    if "mirror_peer_id" not in health and not enabled:
        return ""
    key = health.get("mirror_peer_id")
    if not identified(origin) or not identified(key):
        raise peer_changed()
    return key


def uncertain():
    return MirrorError("manual_reply_unknown", "主电脑可能已收到此项记录，当前无法核对回执，已暂停重复发送。")


def conflict():
    return MirrorError("manual_replay_conflict", "主电脑上的记录已变更或撤回，已保留本机操作，请核对两端。")


def prepare(item, body, enabled):
    """Called with the queue lock. Persist the changed entry before sending."""
    key = item.get("manual_operation")
    prior = item.get("manual_attempt")
    if prior is not None:
        if (not enabled or not identified(key) or not isinstance(prior, dict)
                or prior.get("protected") is not True):
            raise uncertain()
        if prior.get("digest") != digest(body):
            raise MirrorError("manual_replay_changed", "上次回传尚未确认，本机内容又有改动，已保留本机版本。")
    else:
        if not identified(key):
            key = item["manual_operation"] = new_key()
        item["manual_attempt"] = {"protected": enabled, "digest": digest(body)}
    return {**body, "_mirror_operation": key} if enabled else body


def cancel_request(item, enabled):
    key = item.get("manual_operation")
    attempt = item.get("manual_attempt")
    if not enabled or not identified(key) or not isinstance(attempt, dict) or attempt.get("protected") is not True:
        raise uncertain()
    return {"_mirror_operation": key, "_mirror_cancel": True}


def check_receipt(request, reply):
    if "_mirror_operation" not in request:
        return
    if (reply.get("mirror_operation") != request["_mirror_operation"]
            or type(reply.get("replayed")) is not bool):
        raise uncertain()
    if request.get("_mirror_cancel"):
        if reply.get("cancelled") is not True:
            raise uncertain()
        return
    row = reply.get("memory")
    if (not isinstance(row, dict) or row.get("speaker") != "user" or row.get("space_id") != request["space_id"]
            or row.get("verbatim_quote") != request["text"] or row.get("summary") != request["summary"]):
        raise conflict()
