"""Validation of one host snapshot. All checks are local and side-effect free."""

from __future__ import annotations

from typing import NamedTuple

from . import memory_lineage


class MirrorError(Exception):
    """Only static reason codes and messages may cross the sync status API."""

    def __init__(self, code, hint):
        super().__init__(hint)
        self.code = code
        self.hint = hint


class Version(NamedTuple):
    updated_at: str
    pinned: bool
    revision: str
    space_id: str = ""


class Manifest(NamedTuple):
    full: bool
    versions: dict


def _identifier(value):
    return isinstance(value, str) and bool(value) and value == value.strip()


def _flag(value):
    return type(value) in (int, bool) and value in (0, 1)


def checked_previous_state(row):
    """Only an explicit Boolean flag on history may mark a pending revision."""
    value = row.get("pending_before_revision", 0)
    if not _flag(value) or (value and row.get("status") != "superseded"):
        raise MirrorError("invalid_batch", "历史记忆确认状态无效，本轮未更新。")
    return int(value)


def _incomplete(data):
    return (not isinstance(data, dict) or data.get("ok", True) is not True
            or any(data.get(k) for k in ("error", "has_more", "partial", "truncated", "next_cursor")))


def checked_spaces(data):
    spaces = data.get("spaces") if isinstance(data, dict) else None
    invalid = MirrorError("invalid_spaces", "主电脑返回的空间列表不完整，已暂停本轮同步。")
    # A valid EDCA library has at least the personal space.
    if _incomplete(data) or not isinstance(spaces, list) or not spaces:
        raise invalid
    by_id = {}
    for space in spaces:
        if not isinstance(space, dict):
            raise invalid
        sid = space.get("space_id")
        if not _identifier(sid) or sid in by_id or not _flag(space.get("excluded", False)):
            raise invalid
        # Discard any excluded-space metadata returned by a legacy host.
        by_id[sid] = {"space_id": sid, "excluded": True} if space.get("excluded") else space
    if "personal" not in by_id:
        raise invalid
    return by_id


def checked_manifest(data, spaces=None):
    """An empty list proves removal only with an explicit matching total."""
    invalid = MirrorError("invalid_manifest", "主电脑返回的记忆清单不完整，未清理本机镜像。")
    if _incomplete(data) or not isinstance(data.get("items"), list):
        raise invalid
    items = data["items"]
    if type(data.get("total")) is not int or data["total"] != len(items):
        raise invalid
    # Old hosts ignore the mirror query and return a narrower active-only list.
    if "mirror" in data and data["mirror"] is not True:
        raise invalid
    full = data.get("mirror") is True
    versions = {}
    for row in items:
        if not isinstance(row, dict):
            raise invalid
        mid, updated, pin = row.get("memory_id"), row.get("updated_at"), row.get("pinned")
        if not _identifier(mid) or mid in versions or not _identifier(updated) or not _flag(pin):
            raise invalid
        rev = row.get("revision")
        if ("revision" in row and not _identifier(rev)) or (full and not rev):
            raise invalid
        space = row.get("space_id")
        if ("space_id" in row and (not _identifier(space)
                or (spaces is not None and (space not in spaces or spaces[space].get("excluded"))))):
            raise invalid
        versions[mid] = Version(updated, bool(pin), rev or "", space or "")
    return Manifest(full, versions)


def current(local, expected, *, equivalent=False):
    """Content equivalence alone never grants a host write authority."""
    if local is None or (not equivalent and not local.get("mirrored", True)):
        return False
    if expected.revision and local.get("revision") and local["revision"] != expected.revision:
        return False
    return (local.get("updated_at") == expected.updated_at
            and bool(local.get("pinned", False)) == expected.pinned)


def checked_batch(data, requested, manifest, spaces):
    """Never accept a partial, oversized, duplicated or unrequested batch."""
    invalid = MirrorError("invalid_batch", "记忆批次缺失或内容不匹配，未清理本机镜像。")
    rows = data.get("memories") if isinstance(data, dict) else None
    if (_incomplete(data) or not isinstance(rows, list) or len(rows) != len(requested)
            or ("total" in data and (type(data["total"]) is not int or data["total"] != len(rows)))):
        raise invalid
    outstanding = set(requested)
    accepted = []
    for row in rows:
        if not isinstance(row, dict):
            raise invalid
        mid, space = row.get("memory_id"), row.get("space_id")
        if not _identifier(mid) or mid not in outstanding:
            raise invalid
        outstanding.remove(mid)
        if (not _identifier(space) or space not in spaces or spaces[space].get("excluded")
                or row.get("owner_id", "local_user") != "local_user"
                or row.get("status") == "deleted" or row.get("deleted_at") is not None
                or not isinstance(row.get("summary"), str)
                or not isinstance(row.get("verbatim_quote"), str)):
            raise invalid
        checked_previous_state(row)
        version = manifest.versions[mid]
        matches = ((not version.space_id or version.space_id == space)
                   and row.get("recorded_at") == version.updated_at
                   and _flag(row.get("pinned", False))
                   and bool(row.get("pinned", False)) == version.pinned)
        if version.revision:
            matches = (matches and row.get("revision", version.revision) == version.revision
                       and memory_lineage.mirror_revision(row) == version.revision)
        if not matches:
            raise MirrorError("manifest_changed", "主电脑记忆正在更新，下轮将重新核对镜像。")
        if row.get("kind") == "fused":
            curation = row.get("curation")
            meta = curation.get("fusion") if isinstance(curation, dict) else None
            refs = memory_lineage.link_ids(meta)
            if not (memory_lineage.is_overlay(row) and refs and mid not in refs
                    and all(ref in manifest.versions for ref in refs)
                    and meta.get("summary_stamp") == memory_lineage.digest(row["summary"])
                    and isinstance(meta.get("source_stamps"), list)
                    and len(meta["source_stamps"]) == len(refs)):
                if manifest.full:
                    raise invalid
                # The only tolerated omission: a legacy summary with no
                # verifiable lineage. Keep all other checks, including count.
                continue
        accepted.append(row)
    return accepted
