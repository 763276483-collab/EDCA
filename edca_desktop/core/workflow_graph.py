"""Validated dataflow for EDCA's canvas. No code or expressions are evaluated."""
from collections import defaultdict

START = "$in"
END = "$out"


class InvalidFlow(ValueError):
    pass


def normalize_canvas(data, doc):
    ids = {s["id"] for s in doc["steps"]} | {START, END}
    if "positions" in data:
        coords = data["positions"]
        if not isinstance(coords, dict) or not set(coords) <= ids:
            raise InvalidFlow("节点位置无效，请重新排列。")
        positions = {}
        for sid, point in coords.items():
            if not isinstance(point, dict) or any(
                    type(point.get(axis)) not in (float, int) or not -50000 <= point[axis] <= 50000
                    for axis in ("x", "y")):
                raise InvalidFlow("节点位置超出范围，请重新排列。")
            positions[sid] = {k: round(point[k], 1) for k in ("x", "y")}
        doc["positions"] = positions
    if "edges" not in data:
        return
    raw = data["edges"]
    if not isinstance(raw, list) or not 2 <= len(raw) <= 160:
        raise InvalidFlow("请从输入连到步骤，再连到输出。最多支持 160 条连线。")
    edges, seen = [], set()
    conditions = {s["id"] for s in doc["steps"] if s["kind"] == "condition"}
    for edge in raw:
        if not isinstance(edge, dict):
            raise InvalidFlow("无法识别连线。")
        src, dst, port = edge.get("from"), edge.get("to"), edge.get("port", "")
        if (not isinstance(src, str) or not isinstance(dst, str)
                or src not in ids or dst not in ids or src == dst
                or src == END or dst == START or (src == START and dst == END)):
            raise InvalidFlow("连线的起点或终点无效。")
        if (src in conditions and port not in ("yes", "no")) or (src not in conditions and port != ""):
            raise InvalidFlow("条件节点请分别从「是」「否」两个端口连线。")
        if (src, dst, port) in seen:
            raise InvalidFlow("请移除重复的连线。")
        seen.add((src, dst, port))
        edges.append({"from": src, "to": dst, **({"port": port} if port else {})})
    doc["edges"] = edges
    Plan(doc)


def _reachable(start, links):
    visited, remaining = set(), [start]
    while remaining:
        current = remaining.pop()
        if current not in visited:
            visited.add(current)
            remaining.extend(links[current])
    return visited


class Plan:
    """Collapse guarded loops before scheduling split and join nodes in dependency order."""

    def __init__(self, flow):
        self.steps = {s["id"]: s for s in flow["steps"]}
        self.titles = {sid: step["title"] for sid, step in self.steps.items()}
        self.titles.update({START: "初始输入", END: "输出结果"})
        self.outputs = defaultdict(list)
        forward, reverse = defaultdict(set), defaultdict(set)
        for edge in flow["edges"]:
            src, dst = edge["from"], edge["to"]
            self.outputs[src, edge.get("port", "")].append(dst)
            forward[src].add(dst)
            reverse[dst].add(src)
        order = [START, *self.steps, END]
        reach = {k: _reachable(k, forward) for k in order}
        for sid, step in self.steps.items():
            title = step["title"]
            if sid not in reach[START]:
                raise InvalidFlow(f"「{title}」还没有从输入接入。")
            if step["kind"] == "condition" and not all(self.outputs[sid, p] for p in ("yes", "no")):
                raise InvalidFlow(f"请连接「{title}」的两个条件出口。")
            if END not in reach[sid]:
                raise InvalidFlow(f"「{title}」无法到达输出，请检查连线或循环。")

        # With at most 24 steps, pairwise reachability keeps the cycle rules explicit.
        self.blocks = []
        remaining = set(order)
        while remaining:
            for sid in order:
                if sid not in remaining:
                    continue
                block = {k for k in reach[sid] if sid in reach[k]}
                if any((reverse[k] - block) & remaining for k in block):
                    continue
                if len(block) > 1:
                    entries = [k for k in block if reverse[k] - block]
                    if len(entries) != 1 or not any(self.steps[k]["kind"] == "condition" for k in block):
                        raise InvalidFlow("回路必须有一个入口和判断是否继续的条件步骤。")
                    if any(len(self.outputs[k, p]) > 1 for k in block for p in ("", "yes", "no")):
                        raise InvalidFlow("请在回路外分线，回路内每个端口只能接一个目标。")
                    sid = entries[0]
                self.blocks.append((sid, block))
                remaining -= block
                break
            else:
                raise InvalidFlow("无法确定步骤的执行顺序。")

    def _merge(self, values):
        if len(values) == 1:
            return next(iter(values.values()))
        return "\n\n".join(f"【{self.titles[k]}】\n{values[k]}"
                             for k in (START, *self.steps) if k in values)

    def execute(self, initial, execute_step):
        inbox = defaultdict(dict)
        for dst in self.outputs[START, ""]:
            inbox[dst][START] = initial
        for sid, block in self.blocks:
            if sid == START or not inbox[sid]:
                continue  # Inactive condition branch, including downstream-only joins.
            value = self._merge(inbox[sid])
            if len(value) > 16000:
                raise InvalidFlow(f"「{self.titles[sid]}」合并的内容超过 16000 字，请缩短分支输出。")
            if sid == END:
                return value
            visits, path = defaultdict(int), set()
            while True:
                path.add(sid)
                step = self.steps[sid]
                note, port = "", ""
                if step["kind"] == "condition":
                    hit = step["text"] in value
                    port = "yes" if hit else "no"
                    note = ("包含" if hit else "不包含") + f"「{step['text']}」 → "
                    note += "、".join(self.titles[d] for d in self.outputs[sid, port])
                targets = self.outputs[sid, port]
                value = execute_step(step, value, note, list(inbox[sid]))
                if targets[0] in block:
                    if targets[0] in path:
                        gate = step if port else next(self.steps[n] for n in self.steps
                                                     if n in path and self.steps[n]["kind"] == "condition")
                        visits[gate["id"]] += 1
                        if visits[gate["id"]] > gate["limit"]:
                            raise InvalidFlow(f"「{gate['title']}」已达回跳上限。")
                        path.clear()
                    src, sid = sid, targets[0]
                    inbox[sid] = {src: value}
                    continue
                for dst in targets:
                    inbox[dst][sid] = value
                break
        raise InvalidFlow("没有结果抵达输出，请检查连线。")
