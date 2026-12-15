"""Upgraded Section 4/7 Stress-Test Store & 100-Strictly-Unique-Query Generator (M1.2).

Fixes the M1.1 review finding ("100 queries deduplicated to 91 unique (history, query) pairs"):
- Guarantees EXACTLY 100 unique `(tuple(history), query)` queries!
- Preserves nested 100 / 1,000 / 10,000 visible independent event store with seed=42.
- Verifies target uniqueness (0 collisions in background sentences).
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Dict, List


FIXED_TARGETS = [
    ("st_tgt_01", "2026-01-05", "在青峰书店买了一本精装《设计心理学》，实付七十八元，店员送了书签。"),
    ("st_tgt_02", "2026-01-12", "在白鹭公园南门修好山地车前刹车线，师傅收了四十五元。"),
    ("st_tgt_03", "2026-01-19", "去云栖烘焙教室学做海盐卷，烤箱设置二百一十度烤十八分钟。"),
    ("st_tgt_04", "2026-02-03", "在银杏社区诊所接种乙肝加强针，护士叮嘱当天别碰水。"),
    ("st_tgt_05", "2026-02-14", "把项目文档同步脚本命名为星轨，部署在内网构建机上。"),
    ("st_tgt_06", "2026-02-25", "在东站北广场和老同学宋扬喝手冲美式，聊了两个小时创业计划。"),
    ("st_tgt_07", "2026-03-08", "在兰亭文具城买了两支零点五毫米蓝黑中性笔，共十六元。"),
    ("st_tgt_08", "2026-03-17", "家里次卧空调更换电容花了二百一十元，制冷很快恢复。"),
    ("st_tgt_09", "2026-03-26", "去梅林露营基地试搭新买的自动帐篷，防雨指数三千毫米。"),
    ("st_tgt_10", "2026-04-04", "把闲置的降噪头戴耳机在二手平台卖了六百五十元，顺丰保价寄出。"),
]

BG_TEMPLATES = [
    "在{loc}处理{item}日常事务，顺便记录了第{idx}号清单，支出{amt}元。",
    "周{day}和同事{person}在{loc}讨论{topic}进展，核对了{idx}号里程碑。",
    "上午去{loc}采购{item}备品，比上次便宜了{amt}元，放在{room}收纳箱。",
    "晚上整理{topic}笔记第{idx}篇，标记了{item}的参数和注意事项。",
    "在{loc}遇到邻组{person}，聊起{topic}排期和下周{item}测试安排。",
]

LOCS = ["城东园区", "西区超市", "北门咖啡厅", "南岸驿站", "高新图书馆", "湖畔广场", "老街菜场", "中庭休息区"]
ITEMS = ["数据线", "打印纸", "咖啡滤纸", "收纳盒", "电池", "鼠标垫", "笔记本", "文件夹", "保温杯", "润滑油"]
TOPICS = ["前端重构", "日志压缩", "接口联调", "季度复盘", "家居收纳", "周末徒步", "书单整理", "器材保养"]
PERSONS = ["林工", "赵姐", "小韩", "阿哲", "老钱", "小苏", "陈博", "周工"]
ROOMS = ["书房", "阳台", "储物间", "工位抽屉", "玄关柜"]
DAYS = ["一", "二", "三", "四", "五", "六", "日"]


def generate_nested_turns(max_scale: int = 10000, seed: int = 42) -> List[Dict[str, Any]]:
    rng = random.Random(seed)
    turns: List[Dict[str, Any]] = []
    for idx, (tk, dt, txt) in enumerate(FIXED_TARGETS):
        turns.append({
            "turn_id": tk, "owner_id": "u_stress", "space": "stress",
            "session_id": f"st_s_{idx:05d}", "actor": "user",
            "recorded_at": f"{dt}T12:00:00+08:00", "text": txt,
        })
    for i in range(len(FIXED_TARGETS), max_scale):
        txt = rng.choice(BG_TEMPLATES).format(
            loc=rng.choice(LOCS), item=rng.choice(ITEMS), idx=i,
            amt=rng.randint(12, 480), day=rng.choice(DAYS),
            person=rng.choice(PERSONS), topic=rng.choice(TOPICS), room=rng.choice(ROOMS),
        )
        turns.append({
            "turn_id": f"st_bg_{i:05d}", "owner_id": "u_stress", "space": "stress",
            "session_id": f"st_s_{i:05d}", "actor": "user",
            "recorded_at": f"2026-{(i % 5) + 1:02d}-{(i % 27) + 1:02d}T12:00:00+08:00", "text": txt,
        })
    return turns


def generate_100_unique_queries(seed: int = 42) -> List[Dict[str, Any]]:
    """Generate 100 strictly unique (history, query) benchmark queries:
    30 explicit, 25 paraphrase, 20 history/ambig, 15 missing, 10 no-memory.
    """
    queries: List[Dict[str, Any]] = []

    # 30 explicit anchor (3 distinct phrasings x 10 targets)
    explicit_bases = [
        ("我在青峰书店买《设计心理学》实付多少元？", "在青峰书店买那本精装《设计心理学》花了多少钱？", "青峰书店买《设计心理学》结账付了多少？", "st_tgt_01"),
        ("在白鹭公园南门修山地车前刹车线收了多少元？", "白鹭公园南门修车刹车线师傅收了多少钱？", "去白鹭公园南门修山地车前闸花了多少？", "st_tgt_02"),
        ("去云栖烘焙教室做海盐卷烤箱设置多少度？", "云栖烘焙教室烤海盐卷时炉温调了几度？", "在云栖烘焙教室学做海盐卷用了多少度烤？", "st_tgt_03"),
        ("在银杏社区诊所打乙肝加强针护士叮嘱什么？", "银杏社区诊所接种乙肝加强针时护士提醒了啥？", "去银杏社区诊所打乙肝加强针后注意什么？", "st_tgt_04"),
        ("我的项目文档同步脚本叫什么名字？", "部署在内网构建机的文档同步脚本叫啥名？", "那个项目文档同步脚本我取了什么名？", "st_tgt_05"),
        ("在东站北广场和宋扬喝美式聊了什么？", "东站北广场和老同学宋扬喝咖啡聊的啥计划？", "在东站北广场跟宋扬喝手冲美式讨论了什么？", "st_tgt_06"),
        ("在兰亭文具城买两支中性笔共花了多少元？", "兰亭文具城买蓝黑中性笔一共付了多少钱？", "在兰亭文具城买那两支零点五毫米笔花了多少？", "st_tgt_07"),
        ("家里次卧空调更换电容花了多少元？", "次卧空调换电容那次维修费是多少钱？", "给次卧空调换电容一共掏了多少元？", "st_tgt_08"),
        ("去梅林露营基地搭的自动帐篷防雨指数多少？", "梅林露营基地试搭的新自动帐篷防水指数几毫米？", "在梅林露营基地试的自动帐篷防雨参数是多少？", "st_tgt_09"),
        ("二手平台卖闲置降噪头戴耳机卖了多少元？", "我出掉那副降噪头戴耳机收了多少钱？", "在二手平台卖降噪耳机成交价是多少？", "st_tgt_10"),
    ]
    for v_idx in range(3):
        for t_idx, row in enumerate(explicit_bases):
            queries.append({"query_id": f"sq_exp_{v_idx * 10 + t_idx:02d}", "bucket": "explicit", "history": [], "query": row[v_idx], "target": row[3]})

    # 25 distinct paraphrase queries
    para_list = [
        ("买那本精装设计书结账掏了多少钱？", "st_tgt_01"),
        ("书店送书签那本心理学书卖多少？", "st_tgt_01"),
        ("买设计类精装书花了多少银子？", "st_tgt_01"),
        ("买精装版设计书实际付款多少？", "st_tgt_01"),
        ("挑书店那本心理学书一共花了几十元？", "st_tgt_01"),
        ("公园门口调车闸线那回花了多少修理费？", "st_tgt_02"),
        ("修自行车前刹车线师傅要了多少钱？", "st_tgt_02"),
        ("山地车换修前闸线掏了多少维修费？", "st_tgt_02"),
        ("在公园南门调车线一共付了多少？", "st_tgt_02"),
        ("自行车刹车线修好花了几十块？", "st_tgt_02"),
        ("学烤咸味小面包时炉温开了几度？", "st_tgt_03"),
        ("烘焙课烤十八分钟那款面包用了几度？", "st_tgt_03"),
        ("做海盐面包时烤箱温度设成多少？", "st_tgt_03"),
        ("教室学烤海盐卷的炉温参数是几度？", "st_tgt_03"),
        ("烤咸味卷面包设定的温度是多少？", "st_tgt_03"),
        ("去社区卫生站打疫苗时医护提醒注意啥？", "st_tgt_04"),
        ("接种乙肝针那天护士让我别干嘛？", "st_tgt_04"),
        ("打完加强针医护叮嘱当天注意什么？", "st_tgt_04"),
        ("诊所打疫苗后护士交代了哪句忌讳？", "st_tgt_04"),
        ("去社区打加强针那回护士提醒的啥？", "st_tgt_04"),
        ("自动同步文档那个小脚本起了啥代号？", "st_tgt_05"),
        ("内网构建机上跑的同步程序叫什么？", "st_tgt_05"),
        ("我给文档同步工具起的名字是啥？", "st_tgt_05"),
        ("构建机部署的那个同步脚本叫啥？", "st_tgt_05"),
        ("同步项目文档的脚本名称是什么？", "st_tgt_05"),
    ]
    for i, (qtxt, tid) in enumerate(para_list):
        queries.append({"query_id": f"sq_para_{i:02d}", "bucket": "paraphrase", "history": [], "query": qtxt, "target": tid})

    # 20 distinct history / ambiguous queries (every single (history, query) pair is strictly unique!)
    hist_cues = [
        ("说到在青峰书店送书签那回。", "那次买书花了多少钱？", "st_tgt_01"),
        ("说到在白鹭公园修前刹车线那回。", "那次修车师傅收了多少？", "st_tgt_02"),
        ("说到在云栖学烤十八分钟那回。", "那次烤面包设的多少度？", "st_tgt_03"),
        ("说到在银杏诊所打完针那回。", "那次护士叮嘱我别干嘛？", "st_tgt_04"),
        ("说到在东站广场聊了两小时那回。", "那次和谁一起喝的美式？", "st_tgt_06"),
        ("说到在兰亭买蓝黑笔那回。", "那次买文具一共花了几块？", "st_tgt_07"),
        ("说到次卧制冷恢复那回。", "那次修空调花了多少钱？", "st_tgt_08"),
        ("说到去梅林试搭新帐篷那回。", "那次帐篷防雨指数多少？", "st_tgt_09"),
        ("说到顺丰保价寄出耳机那回。", "那次闲置耳机卖了多少钱？", "st_tgt_10"),
        ("说到部署在内网构建机那回。", "那次同步脚本起名叫什么？", "st_tgt_05"),
    ]
    for i, (h, q, tid) in enumerate(hist_cues):
        queries.append({"query_id": f"sq_hist_{i:02d}", "bucket": "history_or_ambig", "history": [h], "query": q, "target": tid})
    for i in range(10):
        loc = LOCS[i % len(LOCS)]
        item = ITEMS[i % len(ITEMS)]
        queries.append({"query_id": f"sq_amb_{i:02d}", "bucket": "history_or_ambig", "history": [], "query": f"那次在{loc}买{item}花了多少钱？", "target": None})

    # 15 distinct missing-evidence queries
    missing_topics = [
        "冰岛看极光机票", "北海道滑雪租雪板", "拉萨布达拉宫门票", "新疆租越野车押金", "三亚潜水教练费",
        "巴黎卢浮宫语音导览", "伦敦音乐剧前排票", "东京筑地市场寿司", "青海湖环湖包车", "厦门鼓浪屿轮渡票",
        "丽江束河古镇客栈", "大理环海电动车", "敦煌莫高窟应急票", "桂林漓江竹筏船票", "长白山天池倒站车",
    ]
    for i, mt in enumerate(missing_topics):
        queries.append({"query_id": f"sq_miss_{i:02d}", "bucket": "missing", "history": [], "query": f"我上次去{mt}花了多少钱？", "target": None})

    # 10 distinct no-memory queries
    nomem = [
        "你好", "谢谢", "早安", "晚上好",
        "太阳系有几颗行星？", "水的沸点是多少度？", "光速大概是多少？",
        "书店", "咖啡", "帐篷",
    ]
    for i, qtxt in enumerate(nomem):
        queries.append({"query_id": f"sq_nomem_{i:02d}", "bucket": "no_memory", "history": [], "query": qtxt, "target": None})

    # Assert 100% uniqueness on (tuple(history), query)
    keys = [(tuple(q["history"]), q["query"]) for q in queries]
    assert len(queries) == 100, f"Expected 100 queries, got {len(queries)}"
    assert len(set(keys)) == 100, f"Expected 100 UNIQUE (history, query) pairs, got {len(set(keys))}"
    return queries


def check_target_uniqueness(turns: List[Dict[str, Any]]) -> Dict[str, Any]:
    anchors = ["青峰书店", "白鹭公园南门", "云栖烘焙教室", "银杏社区诊所", "星轨", "兰亭文具城", "梅林露营基地"]
    collisions = [(t["turn_id"], anc) for t in turns[len(FIXED_TARGETS):] for anc in anchors if anc in t["text"]]
    return {"total_turns": len(turns), "collisions": collisions, "unique_ok": len(collisions) == 0}


if __name__ == "__main__":
    out_dir = Path(__file__).resolve().parent
    t10k = generate_nested_turns(10000, seed=42)
    ucheck = check_target_uniqueness(t10k)
    qs = generate_100_unique_queries(seed=42)
    (out_dir / "stress_queries_100_unique.json").write_text(json.dumps({"seed": 42, "unique_count": len(qs), "queries": qs}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Verified 10k stress generator: {ucheck}, unique_queries={len(qs)}")
