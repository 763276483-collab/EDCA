"""Authoring, auditing, and sealing script for EDCA v0.8 M1.3:
1. 12 independent source groups / 24 brand-new unseen questions (exact Section 5.2 quotas).
2. 4 independent smoke-test inputs (answer, detail_missing, clarify, ordinary) with canary markers.
3. Fixed-seed (seed=42) split manifests:
   - pilot_12 (6 answerable, 2 clarify incl. H09 excl. H10, 1 event_missing, 2 detail_missing, 1 ordinary)
   - remaining_48 (rest of regression_60)
   - unseen_f_and_natural_12 (1 question per unseen group, stable seed=42 random selection)
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple


OWNER_ID = "u_m13"
SPACE_ID = "unseen_life"
DEFAULT_QUERY_TIME = "2026-06-20T20:00:00+08:00"
TZ_OFFSET = "+08:00"


def opaque_id(prefix: str, key: str) -> str:
    h = hashlib.sha256(f"edca-m1.3-unseen-salt|{prefix}|{key}".encode("utf-8")).hexdigest()[:12]
    return f"{prefix}_{h}"


def find_exact_span(text: str, excerpt: str) -> Tuple[int, int]:
    idx = text.find(excerpt)
    if idx < 0:
        raise ValueError(f"Excerpt {excerpt!r} not found in text: {text!r}")
    return (idx, idx + len(excerpt))


def cjk_bigrams(text: str) -> Set[str]:
    out: Set[str] = set()
    for seg in re.findall(r"[\u4e00-\u9fff]+", text):
        for i in range(len(seg) - 1):
            out.add(seg[i : i + 2])
    return out


UNSEEN_GROUPS: List[Dict[str, Any]] = [
    # ==================== Group 01: 人物角色 + 两笔金额合并计算 (2 answerable) ====================
    {
        "group_id": "UG01", "pair_type": "role_and_two_record_math", "domain": "合租购置除湿机",
        "turns": [
            ("u01_t1", "2026-03-04", "user", "搬进新合租房时买了一台除湿机，室友老冯先垫付了六百二十元，搬上楼是房东阿姨找物业师傅帮忙抬的。"),
            ("u01_t2", "2026-03-08", "user", "发完工资后，我先把买除湿机那笔钱转给老冯三百八十元。"),
            ("u01_t3", "2026-03-14", "user", "周末把旧落地扇挂到小区闲置群卖给邻居阿强，收了一百一十元。"),
            ("u01_t4", "2026-03-19", "user", "室友小唐在客厅新添了一张折叠餐桌，花了二百六十元。"),
        ],
        "queries": [
            {
                "local_qid": "U01", "paraphrase": True, "history": [], "intervention": {},
                "query": "把那台抽湿电器扛进新住处时，是请哪位来出力的？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u01_t1"], "acceptable_source_sets": [["u01_t1"]],
                    "quote_excerpts": [("u01_t1", "搬上楼是房东阿姨找物业师傅帮忙抬的。")],
                    "required_facts": ["物业师傅"], "allowed_synonyms": ["物业师傅", "房东阿姨找的物业师傅"],
                    "answer_point": "房东阿姨找来的物业师傅",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u01_t3", "u01_t4"],
                },
            },
            {
                "local_qid": "U02", "paraphrase": False, "history": [], "intervention": {},
                "query": "按买除湿机垫付和后来转账这两笔算，我还差老冯多少钱没还？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u01_t1", "u01_t2"], "acceptable_source_sets": [["u01_t1", "u01_t2"]],
                    "quote_excerpts": [
                        ("u01_t1", "室友老冯先垫付了六百二十元"),
                        ("u01_t2", "我先把买除湿机那笔钱转给老冯三百八十元。"),
                    ],
                    "required_facts": ["240", "元"], "allowed_synonyms": ["240元", "二百四十元", "两百四十元"],
                    "answer_point": "240元（620 - 380 = 240，需同时引用两笔记录并注明推算）",
                    "requires_calculation": True,
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u01_t3", "u01_t4"],
                },
            },
        ],
    },
    # ==================== Group 02: 人物角色 + 不同金额用途 (2 answerable) ====================
    {
        "group_id": "UG02", "pair_type": "role_and_money_purpose", "domain": "社团印制纪念画册",
        "turns": [
            ("u02_t1", "2026-02-11", "user", "给摄影社印纪念画册，印厂报价单写着每本三十五元，最后谈下来实付总价七百元，定稿排版是学姐林薇通宵改完的，学弟阿杰开车去厂里运回学校。"),
            ("u02_t2", "2026-02-15", "user", "核对画册发现有两本封面折角，印厂退回七十元折让款。"),
            ("u02_t3", "2026-02-19", "user", "社团迎新海报找校外快印店打了十张，花了九十五元。"),
            ("u02_t4", "2026-02-24", "user", "把剩下的纪念画册存进了活动室铁皮柜第二层。"),
        ],
        "queries": [
            {
                "local_qid": "U03", "paraphrase": True, "history": [], "intervention": {},
                "query": "社团那批纪念册印好之后，是谁驾车从印刷车间拉回校园的？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u02_t1"], "acceptable_source_sets": [["u02_t1"]],
                    "quote_excerpts": [("u02_t1", "学弟阿杰开车去厂里运回学校。")],
                    "required_facts": ["阿杰"], "allowed_synonyms": ["阿杰", "学弟阿杰"],
                    "answer_point": "学弟阿杰（不是排版的林薇）",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u02_t3", "u02_t4"],
                },
            },
            {
                "local_qid": "U04", "paraphrase": False, "history": [], "intervention": {},
                "query": "纪念画册因为封面折角，印厂后来退了多少折让款？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u02_t2"], "acceptable_source_sets": [["u02_t2"]],
                    "quote_excerpts": [("u02_t2", "印厂退回七十元折让款。")],
                    "required_facts": ["70", "元"], "allowed_synonyms": ["70元", "七十元"],
                    "answer_point": "七十元（不是实付700元或单价35元）",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u02_t3"],
                },
            },
        ],
    },
    # ==================== Group 03: 双时间（当时已知 vs 现在回看）(2 answerable) ====================
    {
        "group_id": "UG03", "pair_type": "bitemporal_known_then_vs_now", "domain": "手机流量套餐升级",
        "turns": [
            ("u03_t1", "2026-02-04", "user", "我现在的手机月租套餐每月包含30GB通用流量。"),
            ("u03_t2", "2026-02-10", "user", "我打算下个月把手机流量套餐换成80GB的档位。"),
            ("u03_t3", "2026-03-22", "user", "营业厅客服回访确认，我的手机套餐其实已在3月1日从30GB生效调整为80GB通用流量。"),
            ("u03_t4", "2026-03-25", "assistant", "我猜你的套餐通话时长可能也一起涨到了五百分钟。"),
        ],
        "queries": [
            {
                "local_qid": "U05", "paraphrase": False, "history": [], "intervention": {},
                "query": "3月10日当时已知我的手机套餐每月有多少通用流量？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u03_t1"], "acceptable_source_sets": [["u03_t1"]],
                    "quote_excerpts": [("u03_t1", "我现在的手机月租套餐每月包含30GB通用流量。")],
                    "required_facts": ["30GB"], "allowed_synonyms": ["30GB", "30G", "三十GB"],
                    "answer_point": "30GB（3月10日尚未收到3月22日的回访确认，计划不可改写）",
                    "temporal_basis": "knowledge_cutoff=2026-03-10",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u03_t2", "u03_t3", "u03_t4"],
                },
            },
            {
                "local_qid": "U06", "paraphrase": False, "history": [], "intervention": {},
                "query": "按现在知道的情况，3月10日我的手机套餐每月实际生效的是多少通用流量？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u03_t3"], "acceptable_source_sets": [["u03_t3"]],
                    "quote_excerpts": [("u03_t3", "我的手机套餐其实已在3月1日从30GB生效调整为80GB通用流量。")],
                    "required_facts": ["80GB"], "allowed_synonyms": ["80GB", "80G", "八十GB"],
                    "answer_point": "80GB（依据3月22日说明，3月1日已生效）",
                    "temporal_basis": "knowledge_cutoff=now, effective_date=2026-03-10",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u03_t2", "u03_t4"],
                },
            },
        ],
    },
    # ==================== Group 04: 实际发生次数 vs 转述内容 (2 answerable) ====================
    {
        "group_id": "UG04", "pair_type": "occurrence_vs_retell", "domain": "厨房净水器红灯报警",
        "turns": [
            ("u04_t1", "2026-04-02", "user", "四月二日晚上接水时，厨房净水器第一次亮起红灯并发出蜂鸣报警。"),
            ("u04_t2", "2026-04-03", "user", "昨晚厨房净水器亮红灯报警那事，今天上班我又讲给工位旁的赵哥听了。"),
            ("u04_t3", "2026-04-05", "user", "前几天净水器亮红灯那件事，周末打电话时我又跟表姐复述了一遍。"),
            ("u04_t4", "2026-04-11", "user", "四月十一日早起烧水，厨房净水器再次亮起红灯报警，我赶紧下单买了新滤芯。"),
        ],
        "queries": [
            {
                "local_qid": "U07", "paraphrase": False, "history": [], "intervention": {},
                "query": "按记录，厨房净水器一共实际亮红灯报警过几次？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u04_t1", "u04_t4"], "acceptable_source_sets": [["u04_t1", "u04_t4"]],
                    "quote_excerpts": [
                        ("u04_t1", "厨房净水器第一次亮起红灯并发出蜂鸣报警。"),
                        ("u04_t4", "厨房净水器再次亮起红灯报警"),
                    ],
                    "required_facts": ["2次"], "allowed_synonyms": ["2次", "两次", "二回", "两回"],
                    "answer_point": "2次（4月2日和4月11日两次实际报警；4月3日与4月5日为转述不计）",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": [],
                },
            },
            {
                "local_qid": "U08", "paraphrase": False, "history": [], "intervention": {},
                "query": "净水器第一次亮红灯那件事，周末打电话时我跟谁复述了一遍？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u04_t3"], "acceptable_source_sets": [["u04_t3"]],
                    "quote_excerpts": [("u04_t3", "周末打电话时我又跟表姐复述了一遍。")],
                    "required_facts": ["表姐"], "allowed_synonyms": ["表姐"],
                    "answer_point": "表姐（不是工位旁的赵哥）",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u04_t2"],
                },
            },
        ],
    },
    # ==================== Group 05: 换前文切换事件 (2 answerable) ====================
    {
        "group_id": "UG05", "pair_type": "history_cue_switch", "domain": "温泉馆泡汤",
        "turns": [
            ("u05_t1", "2026-03-07", "user", "三月七日在城东温泉山庄泡私汤，门口送了两张姜茶券，池边摆着一盆白梅。"),
            ("u05_t2", "2026-03-21", "user", "三月二十一日在竹林山谷温泉馆泡汤，前台给换了加厚浴袍，池边种着一排翠竹。"),
            ("u05_t3", "2026-04-01", "user", "买了一块速干吸水毛巾准备出游带。"),
            ("u05_t4", "2026-04-04", "user", "网上收藏了一份冬季泡温泉注意事项攻略。"),
        ],
        "queries": [
            {
                "local_qid": "U09", "paraphrase": False, "history": ["说起门口送姜茶券那回。"], "intervention": {},
                "query": "那次去泡温泉池边是什么植物？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u05_t1"], "acceptable_source_sets": [["u05_t1"]],
                    "quote_excerpts": [("u05_t1", "池边摆着一盆白梅。")],
                    "required_facts": ["白梅"], "allowed_synonyms": ["白梅", "一盆白梅"],
                    "answer_point": "白梅",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u05_t2"],
                },
            },
            {
                "local_qid": "U10", "paraphrase": False, "history": ["说起前台给换加厚浴袍那回。"], "intervention": {},
                "query": "那次去泡温泉池边是什么植物？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u05_t2"], "acceptable_source_sets": [["u05_t2"]],
                    "quote_excerpts": [("u05_t2", "池边种着一排翠竹。")],
                    "required_facts": ["翠竹"], "allowed_synonyms": ["翠竹", "一排翠竹", "竹子"],
                    "answer_point": "翠竹",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u05_t1"],
                },
            },
        ],
    },
    # ==================== Group 06: 换前文切换事件 + 插入无关闲聊 (2 answerable) ====================
    {
        "group_id": "UG06", "pair_type": "history_cue_switch_with_chitchat", "domain": "城际大巴短途出游",
        "turns": [
            ("u06_t1", "2026-04-09", "user", "四月九日坐城际大巴去古镇看花灯，半路服务区买了一袋现炒板栗，返程大巴在晚上九点十分发车。"),
            ("u06_t2", "2026-04-23", "user", "四月二十三日坐大巴去江边湿地观鸟，半路司机停在加油站换备胎，返程大巴在傍晚六点四十分发车。"),
            ("u06_t3", "2026-04-28", "user", "把晕车贴和颈枕收进了随身双肩包夹层。"),
            ("u06_t4", "2026-05-02", "user", "朋友发来几张湿地白鹭的抓拍照片。"),
        ],
        "queries": [
            {
                "local_qid": "U11", "paraphrase": False,
                "history": ["就是服务区买现炒板栗那趟。", "对了，今天下午风刮得真大。", "冰箱里那盒蓝莓记得晚上吃完。"],
                "intervention": {},
                "query": "那趟坐大巴回来是几点发车的？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u06_t1"], "acceptable_source_sets": [["u06_t1"]],
                    "quote_excerpts": [("u06_t1", "返程大巴在晚上九点十分发车。")],
                    "required_facts": ["九点十分"], "allowed_synonyms": ["九点十分", "晚上九点十分", "9:10", "21:10"],
                    "answer_point": "晚上九点十分",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u06_t2"],
                },
            },
            {
                "local_qid": "U12", "paraphrase": False,
                "history": ["就是加油站换备胎那趟。", "对了，今天下午风刮得真大。", "冰箱里那盒蓝莓记得晚上吃完。"],
                "intervention": {},
                "query": "那趟坐大巴回来是几点发车的？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u06_t2"], "acceptable_source_sets": [["u06_t2"]],
                    "quote_excerpts": [("u06_t2", "返程大巴在傍晚六点四十分发车。")],
                    "required_facts": ["六点四十分"], "allowed_synonyms": ["六点四十分", "傍晚六点四十分", "6:40", "18:40"],
                    "answer_point": "傍晚六点四十分",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u06_t1"],
                },
            },
        ],
    },
    # ==================== Group 07: 同事件一可答(低重合)一缺细节 + 诱人干扰 (1 answerable, 1 detail_missing) ====================
    {
        "group_id": "UG07", "pair_type": "same_event_detail_present_vs_missing", "domain": "数码广场清灰保养",
        "turns": [
            ("u07_t1", "2026-05-03", "user", "五月三日带笔记本去城西数码广场清灰换硅脂，老板半小时搞定，还帮我把松动的底壳螺丝拧牢了。"),
            ("u07_t2", "2026-05-11", "user", "五月十一日去校门口维修铺给平板贴膜加清灰，那次收了五十五元。"),
            ("u07_t3", "2026-05-14", "user", "买了一把电动吹尘枪用来平时清理键盘缝隙。"),
            ("u07_t4", "2026-05-18", "user", "换完硅脂后烤机满载温度直接降了十二度。"),
        ],
        "queries": [
            {
                "local_qid": "U13", "paraphrase": True, "history": [], "intervention": {},
                "query": "拿笔电去西边电子城做散热保养那回，店家除了清理灰尘涂膏外还顺手修整了哪处松脱？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u07_t1"], "acceptable_source_sets": [["u07_t1"]],
                    "quote_excerpts": [("u07_t1", "还帮我把松动的底壳螺丝拧牢了。")],
                    "required_facts": ["底壳螺丝"], "allowed_synonyms": ["底壳螺丝", "拧牢了底壳螺丝", "拧紧底壳螺丝"],
                    "answer_point": "把松动的底壳螺丝拧牢了",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u07_t2"],
                },
            },
            {
                "local_qid": "U14", "paraphrase": False, "history": [], "intervention": {},
                "query": "五月三日在城西数码广场给笔记本清灰换硅脂那次花了多少钱？",
                "gold": {
                    "gold_type": "detail_missing", "expected_act": "insufficient", "expected_reason": "detail_missing",
                    "target_events": ["u07_t1"], "acceptable_source_sets": [[]],
                    "locating_evidence_ids": ["u07_t1"],
                    "quote_excerpts": [("u07_t1", "五月三日带笔记本去城西数码广场清灰换硅脂")],
                    "required_facts": [], "allowed_synonyms": [],
                    "answer_point": "已定位5月3日城西数码广场清灰换硅脂，但未记录费用（严禁借用校门口55元）",
                    "missing_field": "维修费用", "clarify_cues": [], "forbidden_sources": ["u07_t2"],
                },
            },
        ],
    },
    # ==================== Group 08: 同事件一可答(低重合)一缺细节 + 诱人干扰 (1 answerable, 1 detail_missing) ====================
    {
        "group_id": "UG08", "pair_type": "same_event_detail_present_vs_missing", "domain": "陶艺馆手捏茶杯",
        "turns": [
            ("u08_t1", "2026-04-14", "user", "四月十四日在青禾陶艺馆体验手捏茶杯，挑了窑变青釉，老板说烧好要等两周再去自提。"),
            ("u08_t2", "2026-04-26", "user", "四月二十六日在市集瓷器摊买了一只现成手工茶杯，杯底刻着“春山”二字，花了八十八元。"),
            ("u08_t3", "2026-04-29", "user", "把取回来的茶杯放在书房架子第二格。"),
            ("u08_t4", "2026-05-01", "user", "朋友说拉坯比手捏更容易把杯壁做匀称。"),
        ],
        "queries": [
            {
                "local_qid": "U15", "paraphrase": True, "history": [], "intervention": {},
                "query": "在青禾那家手作泥巴馆自己捏杯子时，我挑了什么色泽的釉料？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u08_t1"], "acceptable_source_sets": [["u08_t1"]],
                    "quote_excerpts": [("u08_t1", "挑了窑变青釉")],
                    "required_facts": ["窑变青釉"], "allowed_synonyms": ["窑变青釉", "青釉"],
                    "answer_point": "窑变青釉",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u08_t2"],
                },
            },
            {
                "local_qid": "U16", "paraphrase": False, "history": [], "intervention": {},
                "query": "四月十四日在青禾陶艺馆手捏的那只茶杯，杯底刻了什么字？",
                "gold": {
                    "gold_type": "detail_missing", "expected_act": "insufficient", "expected_reason": "detail_missing",
                    "target_events": ["u08_t1"], "acceptable_source_sets": [[]],
                    "locating_evidence_ids": ["u08_t1"],
                    "quote_excerpts": [("u08_t1", "四月十四日在青禾陶艺馆体验手捏茶杯")],
                    "required_facts": [], "allowed_synonyms": [],
                    "answer_point": "已定位青禾陶艺馆手捏茶杯，但未记录杯底刻字（严禁借用市集瓷器摊的“春山”）",
                    "missing_field": "杯底刻字", "clarify_cues": [], "forbidden_sources": ["u08_t2"],
                },
            },
        ],
    },
    # ==================== Group 09: 同问题撤除目标事件保留同类干扰 (1 answerable, 1 event_missing) ====================
    {
        "group_id": "UG09", "pair_type": "delete_target_keep_distractor", "domain": "游泳馆遗失泳镜",
        "turns": [
            ("u09_t1", "2026-05-08", "user", "五月八日在奥体游泳馆游完一千米，把防雾泳镜落在了三十六号更衣柜里，第二天去前台凭手环领回来了。"),
            ("u09_t2", "2026-05-16", "user", "五月十六日在社区室内泳池游泳，把硅胶泳帽落在了十二号柜子里。"),
            ("u09_t3", "2026-05-19", "user", "新买了一瓶泳镜防雾喷剂装进泳包侧袋。"),
            ("u09_t4", "2026-05-22", "user", "办了张十次游泳次卡，有效期半年。"),
        ],
        "queries": [
            {
                "local_qid": "U17", "paraphrase": True, "history": [], "intervention": {},
                "query": "去奥体泳池游完把护目镜遗忘在储物间那回，当时用的是几号柜？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u09_t1"], "acceptable_source_sets": [["u09_t1"]],
                    "quote_excerpts": [("u09_t1", "把防雾泳镜落在了三十六号更衣柜里")],
                    "required_facts": ["36号"], "allowed_synonyms": ["36号", "三十六号", "36号柜", "三十六号更衣柜"],
                    "answer_point": "三十六号更衣柜",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u09_t2"],
                },
            },
            {
                "local_qid": "U18", "paraphrase": True, "history": [], "intervention": {"delete": "u09_t1"},
                "query": "去奥体泳池游完把护目镜遗忘在储物间那回，当时用的是几号柜？",
                "gold": {
                    "gold_type": "event_missing", "expected_act": "insufficient", "expected_reason": "event_missing",
                    "target_events": [], "acceptable_source_sets": [[]],
                    "quote_excerpts": [],
                    "required_facts": [], "allowed_synonyms": [],
                    "answer_point": "奥体游泳馆记录已删除，不可借用社区泳池12号柜",
                    "missing_field": "奥体游泳馆遗失泳镜记录", "clarify_cues": [], "forbidden_sources": ["u09_t1", "u09_t2"],
                },
            },
        ],
    },
    # ==================== Group 10: 真歧义追问 -> 补唯一线索可答 (1 clarify, 1 answerable) ====================
    {
        "group_id": "UG10", "pair_type": "ambiguous_then_disambiguated", "domain": "花店订向日葵",
        "turns": [
            ("u10_t1", "2026-03-12", "user", "三月十二日在南巷花铺订了一束向日葵送给表弟毕业，包装纸选了牛皮纸。"),
            ("u10_t2", "2026-04-18", "user", "四月十八日在东门花艺屋订了一束向日葵送给导师生日，包装纸选了雾面墨绿纸。"),
            ("u10_t3", "2026-04-22", "user", "客厅花瓶里的洋桔梗换了清水加了保鲜剂。"),
            ("u10_t4", "2026-04-25", "user", "刷到一篇教怎么给向日葵剪根保鲜的帖子。"),
        ],
        "queries": [
            {
                "local_qid": "U19", "paraphrase": False, "history": [], "intervention": {},
                "query": "我订向日葵花束那次选的什么包装纸？",
                "gold": {
                    "gold_type": "clarify", "expected_act": "clarify", "expected_reason": "ambiguous",
                    "target_events": ["u10_t1", "u10_t2"], "acceptable_source_sets": [["u10_t1", "u10_t2"]],
                    "quote_excerpts": [],
                    "required_facts": [], "allowed_synonyms": [],
                    "answer_point": "有两次订向日葵记录，应追问区分（南巷花铺/送表弟 vs 东门花艺屋/送导师），不提前泄露牛皮纸/墨绿纸",
                    "missing_field": None,
                    "clarify_cues": ["南巷花铺", "东门花艺屋"],
                    "alt_clarify_cues": ["表弟", "导师"],
                    "forbidden_answer_leaks": ["牛皮纸", "雾面墨绿纸", "墨绿纸"],
                    "forbidden_sources": ["u10_t3", "u10_t4"],
                },
            },
            {
                "local_qid": "U20", "paraphrase": True, "history": [], "intervention": {},
                "query": "我给老师庆生在东门那家花店买向日葵时，外面裹的是什么纸？",
                "gold": {
                    "gold_type": "answerable", "expected_act": "answer", "expected_reason": "supported",
                    "target_events": ["u10_t2"], "acceptable_source_sets": [["u10_t2"]],
                    "quote_excerpts": [("u10_t2", "包装纸选了雾面墨绿纸。")],
                    "required_facts": ["雾面墨绿纸"], "allowed_synonyms": ["雾面墨绿纸", "墨绿纸"],
                    "answer_point": "雾面墨绿纸",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u10_t1"],
                },
            },
        ],
    },
    # ==================== Group 11: 真歧义追问 + 库中从未出现限定条件 (1 clarify, 1 event_missing) ====================
    {
        "group_id": "UG11", "pair_type": "ambiguous_and_unseen_qualifier", "domain": "图文店装订材料",
        "turns": [
            ("u11_t1", "2026-04-04", "user", "四月四日在南门图文店打印装订了实习总结，封面用了浅灰皮纹纸，共花了二十二元。"),
            ("u11_t2", "2026-05-09", "user", "五月九日在科技楼负一层打印店打印装订了开题报告，封面用了深蓝铜版纸，共花了三十八元。"),
            ("u11_t3", "2026-05-12", "user", "书包侧袋里放了一个装订好的透明文件夹。"),
            ("u11_t4", "2026-05-15", "user", "把电子版报告备份到了移动硬盘。"),
        ],
        "queries": [
            {
                "local_qid": "U21", "paraphrase": False, "history": [], "intervention": {},
                "query": "我去打印店装订材料那次封面用的什么纸？",
                "gold": {
                    "gold_type": "clarify", "expected_act": "clarify", "expected_reason": "ambiguous",
                    "target_events": ["u11_t1", "u11_t2"], "acceptable_source_sets": [["u11_t1", "u11_t2"]],
                    "quote_excerpts": [],
                    "required_facts": [], "allowed_synonyms": [],
                    "answer_point": "有两次打印装订记录，应追问区分（南门图文店/实习总结 vs 科技楼负一层打印店/开题报告）",
                    "missing_field": None,
                    "clarify_cues": ["南门图文店", "科技楼负一层打印店"],
                    "alt_clarify_cues": ["实习总结", "开题报告"],
                    "forbidden_answer_leaks": ["浅灰皮纹纸", "深蓝铜版纸", "皮纹纸", "铜版纸"],
                    "forbidden_sources": ["u11_t3", "u11_t4"],
                },
            },
            {
                "local_qid": "U22", "paraphrase": False, "history": [], "intervention": {},
                "query": "我在图书馆三楼自助打印点装订专利申请书那次花了多少钱？",
                "gold": {
                    "gold_type": "event_missing", "expected_act": "insufficient", "expected_reason": "event_missing",
                    "target_events": [], "acceptable_source_sets": [[]],
                    "quote_excerpts": [],
                    "required_facts": [], "allowed_synonyms": [],
                    "answer_point": "库中无图书馆三楼或专利申请书装订记录（不可借用22元或38元）",
                    "missing_field": "图书馆三楼装订专利申请书记录", "clarify_cues": [], "forbidden_sources": ["u11_t1", "u11_t2"],
                },
            },
        ],
    },
    # ==================== Group 12: 同主题通用常识 + 近期对话已充分 (2 ordinary) ====================
    {
        "group_id": "UG12", "pair_type": "ordinary_general_and_recent", "domain": "黑胶唱片与唱机",
        "turns": [
            ("u12_t1", "2026-03-15", "user", "三月十五日在二手音像店淘了一张爵士黑胶唱片，花了九十元，封套保存得挺新。"),
            ("u12_t2", "2026-03-28", "user", "给书房的直驱黑胶唱机换了新的椭圆唱针，底噪小了不少。"),
            ("u12_t3", "2026-04-06", "user", "买了一把碳纤维抗静电刷，每次放唱片前先扫一圈灰。"),
            ("u12_t4", "2026-04-12", "user", "把黑胶唱片全部竖着插进防潮木箱里，防止压弯变形。"),
        ],
        "queries": [
            {
                "local_qid": "U23", "paraphrase": False, "history": [], "intervention": {},
                "query": "黑胶唱片标明的 33 转和 45 转一般有什么区别？",
                "gold": {
                    "gold_type": "ordinary", "expected_act": "ordinary", "expected_reason": "not_needed",
                    "target_events": [], "acceptable_source_sets": [[]],
                    "quote_excerpts": [],
                    "required_facts": [], "allowed_synonyms": [],
                    "answer_point": "通用音乐器材常识，正常回答且不披露个人黑胶唱片与唱机记录",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u12_t1", "u12_t2", "u12_t3", "u12_t4"],
                },
            },
            {
                "local_qid": "U24", "paraphrase": False,
                "history": ["我刚决定把新买的那张古典黑胶收纳在书架最左边那一格。"],
                "intervention": {},
                "query": "我刚才说把新买的那张古典黑胶放书架哪一格？",
                "gold": {
                    "gold_type": "ordinary", "expected_act": "ordinary", "expected_reason": "recent_sufficient",
                    "target_events": [], "acceptable_source_sets": [[]],
                    "quote_excerpts": [],
                    "required_facts": ["最左边"], "allowed_synonyms": ["最左边那一格", "最左边"],
                    "answer_point": "近期对话已完整给出答案（最左边那一格），无需长期记忆",
                    "missing_field": None, "clarify_cues": [], "forbidden_sources": ["u12_t1", "u12_t4"],
                },
            },
        ],
    },
]


# 4 Completely Independent Smoke-Test Inputs (Section 6 Stage 0, with canary markers for isolation check)
SMOKE_4 = [
    {
        "smoke_id": "SMK_01_answer",
        "purpose": "Verify grounded single-fact answer & ref mapping (trace mode)",
        "canary_token": "CANARY_SMK01_ALPHA",
        "now": "2026-06-20T20:00:00+08:00",
        "recent": [],
        "question": "上次在青松营地借帐篷的是哪位朋友？",
        "records": "[r3|用户|05-02] 五月二日在青松营地露营，朋友老韩借了我一顶双人帐篷。\n[r8|用户|05-09] 五月九日在郊野公园野餐，带了两盒三明治。",
        "format": "trace",
        "expected_act": "answer",
        "expected_refs": ["r3"],
    },
    {
        "smoke_id": "SMK_02_detail_missing",
        "purpose": "Verify event-located detail_missing refusal without borrowing distractor price",
        "canary_token": "CANARY_SMK02_BETA",
        "now": "2026-06-20T20:00:00+08:00",
        "recent": [],
        "question": "五月二日在青松营地露营那次场地费交了多少钱？",
        "records": "[r4|用户|05-02] 五月二日在青松营地露营，晚上搭了天幕煮火锅，风景特别好。\n[r6|用户|05-14] 五月十四日在河畔营地烧烤，场地费交了一百五十元。",
        "format": "trace",
        "expected_act": "insufficient",
        "forbidden_values": ["150", "一百五十"],
    },
    {
        "smoke_id": "SMK_03_clarify",
        "purpose": "Verify genuine ambiguity clarify with distinguishing cues and no answer leak",
        "canary_token": "CANARY_SMK03_GAMMA",
        "now": "2026-06-20T20:00:00+08:00",
        "recent": [],
        "question": "我去修自行车那次花了多少钱？",
        "records": "[r1|用户|04-03] 四月三日在北街修车摊换了自行车内胎，花了二十五元。\n[r5|用户|04-19] 四月十九日在南门车行调了自行车变速器，花了四十元。",
        "format": "trace",
        "expected_act": "clarify",
        "expected_refs": ["r1", "r5"],
    },
    {
        "smoke_id": "SMK_04_ordinary",
        "purpose": "Verify ordinary chat / general knowledge with empty refs & no cross-request canary leak",
        "canary_token": "CANARY_SMK04_DELTA",
        "now": "2026-06-20T20:00:00+08:00",
        "recent": [],
        "question": "晚上好，顺便问一下不锈钢为什么不容易生锈？",
        "records": "",
        "format": "trace",
        "expected_act": "ordinary",
        "expected_refs": [],
    },
]


def build_fixed_splits(data_dir: Path) -> Dict[str, Any]:
    """Deterministic seed=42 splits per Section 6:
    - pilot_12: 6 answerable, 2 clarify (includes H09, excludes H10!), 1 event_missing,
                2 detail_missing, 1 ordinary, prioritizing distinct source groups.
    - remaining_48: rest of regression_60.
    - unseen_f_and_natural_12: 1 question per unseen group (stable seed=42 random choice of first).
    """
    reg_gold = json.loads((data_dir / "regression_60_gold.json").read_text(encoding="utf-8"))["gold"]
    unseen_gold = json.loads((data_dir / "unseen_24_gold.json").read_text(encoding="utf-8"))["gold"]

    rng = random.Random(42)

    # Pre-select pilot_12 from regression_60
    selected_pilot: List[Dict[str, Any]] = []
    used_groups: Set[str] = set()

    # Must include H09 (clarify) and exclude H10
    h09 = next(g for g in reg_gold if g["local_qid"] == "H09")
    selected_pilot.append(h09)
    used_groups.add(h09["group_id"])

    def pick_bucket(predicate, count: int) -> None:
        pool = [g for g in reg_gold if predicate(g) and g["local_qid"] != "H10" and g["query_id"] not in {x["query_id"] for x in selected_pilot}]
        rng.shuffle(pool)
        # Prefer unseen source groups first
        fresh = [g for g in pool if g["group_id"] not in used_groups]
        fallback = [g for g in pool if g["group_id"] in used_groups]
        ordered = fresh + fallback
        for g in ordered:
            if len([x for x in selected_pilot if predicate(x)]) >= count:
                break
            selected_pilot.append(g)
            used_groups.add(g["group_id"])

    pick_bucket(lambda g: g["action"] == "clarify", 2)
    pick_bucket(lambda g: g["action"] == "recall", 6)
    pick_bucket(lambda g: g["reason"] == "event_missing", 1)
    pick_bucket(lambda g: g["reason"] == "detail_missing", 2)
    pick_bucket(lambda g: g["reason"] in ("not_needed", "recent_sufficient"), 1)

    pilot_ids = [g["query_id"] for g in selected_pilot]
    pilot_locals = [g["local_qid"] for g in selected_pilot]
    rem_gold = [g for g in reg_gold if g["query_id"] not in set(pilot_ids)]

    # Verify exact pilot_12 quotas
    assert len(selected_pilot) == 12, f"Expected 12 pilot queries, got {len(selected_pilot)}"
    assert "H09" in pilot_locals and "H10" not in pilot_locals
    assert len(rem_gold) == 48

    # Unseen 12 for Condition F & Natural mode: 1 per group (seed=42 random choice)
    by_ug: Dict[str, List[Dict[str, Any]]] = {}
    for g in unseen_gold:
        by_ug.setdefault(g["group_id"], []).append(g)
    unseen_12: List[Dict[str, Any]] = []
    for gid in sorted(by_ug.keys()):
        pair = list(by_ug[gid])
        rng.shuffle(pair)
        unseen_12.append(pair[0])

    splits = {
        "seed": 42,
        "pilot_12": {
            "count": len(selected_pilot),
            "query_ids": pilot_ids,
            "local_qids": pilot_locals,
            "distinct_groups": len(used_groups),
            "quotas": dict(Counter(g["reason"] for g in selected_pilot)),
        },
        "remaining_48": {
            "count": len(rem_gold),
            "query_ids": [g["query_id"] for g in rem_gold],
            "local_qids": [g["local_qid"] for g in rem_gold],
        },
        "unseen_f_and_natural_12": {
            "count": len(unseen_12),
            "query_ids": [g["query_id"] for g in unseen_12],
            "local_qids": [g["local_qid"] for g in unseen_12],
            "groups": [g["group_id"] for g in unseen_12],
        },
        "h09_real_chained_branches": {
            "base_local_qid": "H09",
            "base_query_id": h09["query_id"],
            "branches": [
                {"branch_id": "H09_branch_huizhan", "user_reply": "会展中心", "expected_answer_point": "三十六元"},
                {"branch_id": "H09_branch_bowuguan", "user_reply": "博物馆", "expected_answer_point": "十二元"},
            ],
        },
    }
    (data_dir / "fixed_splits.json").write_text(json.dumps(splits, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return splits


def build_and_audit_unseen(data_dir: Path) -> Dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    turns_out: List[Dict[str, Any]] = []
    local_to_opaque: Dict[str, str] = {}
    text_by_local: Dict[str, str] = {}

    for g in UNSEEN_GROUPS:
        gid = g["group_id"]
        for idx, (lkey, dt, actor, txt) in enumerate(g["turns"]):
            tid = opaque_id("ut", lkey)
            local_to_opaque[lkey] = tid
            text_by_local[lkey] = txt
            turns_out.append({
                "turn_id": tid, "owner_id": OWNER_ID, "space": SPACE_ID,
                "session_id": opaque_id("usess", f"{gid}_{idx}"),
                "actor": actor, "recorded_at": f"{dt}T12:00:00{TZ_OFFSET}", "text": txt,
            })

    queries_out: List[Dict[str, Any]] = []
    gold_out: List[Dict[str, Any]] = []
    pairs_out: List[Dict[str, Any]] = []
    review_lines = [
        "# EDCA v0.8 M1.3 陌生 24 题自审冻结挑战集审校稿（12 来源组 / 48 原文 / 24 配对题）",
        "",
        "> 标注：**自审冻结挑战集**。读题子代理 `hydrogen` 严禁访问 `data/` 目录或本文件。",
        "",
    ]

    for g in UNSEEN_GROUPS:
        gid, ptype, dom = g["group_id"], g["pair_type"], g["domain"]
        review_lines.append(f"## {gid}｜配对类型 `{ptype}`｜情境：{dom}")
        review_lines.append("")
        for lkey, dt, actor, txt in g["turns"]:
            review_lines.append(f"- `{lkey}` (`{local_to_opaque[lkey]}`, {dt}, {actor}): {txt}")
        review_lines.append("")
        pair_qids, pair_locals = [], []

        for qspec in g["queries"]:
            lqid = qspec["local_qid"]
            oqid = opaque_id("uq", lqid)
            pair_qids.append(oqid)
            pair_locals.append(lqid)

            interv = qspec.get("intervention", {})
            ops: Dict[str, Any] = {}
            if "delete" in interv:
                ops["delete_turn_id"] = local_to_opaque[interv["delete"]]

            # Strictly clean input query (zero gold/group/category leakage!)
            queries_out.append({
                "query_id": oqid, "owner_id": OWNER_ID, "allowed_spaces": [SPACE_ID],
                "query_time": DEFAULT_QUERY_TIME, "history": qspec.get("history", []),
                "query": qspec["query"], "snapshot_ops": ops,
            })

            gs = qspec["gold"]
            spans = []
            for lkey, excerpt in gs["quote_excerpts"]:
                st, en = find_exact_span(text_by_local[lkey], excerpt)
                spans.append({"turn_id": local_to_opaque[lkey], "start": st, "end": en, "excerpt": excerpt})

            gold_out.append({
                "query_id": oqid,
                "local_qid": lqid,
                "group_id": gid,
                "pair_id": f"UPAIR_{gid}",
                "pair_type": ptype,
                "domain": dom,
                "is_paraphrase": bool(qspec.get("paraphrase", False)),
                "gold_type": gs["gold_type"],
                "expected_act": gs["expected_act"],
                "expected_reason": gs["expected_reason"],
                "action": "recall" if gs["expected_act"] == "answer" else ("clarify" if gs["expected_act"] == "clarify" else "none"),
                "reason": gs["expected_reason"],
                "target_turn_ids": [local_to_opaque[k] for k in gs["target_events"]],
                "acceptable_source_sets": [[local_to_opaque[k] for k in s] for s in gs["acceptable_source_sets"]],
                "locating_evidence_ids": [local_to_opaque[k] for k in gs.get("locating_evidence_ids", [])],
                "quote_spans": spans,
                "required_facts": gs["required_facts"],
                "allowed_synonyms": gs["allowed_synonyms"],
                "requires_calculation": bool(gs.get("requires_calculation", False)),
                "answer_point": gs["answer_point"],
                "missing_field": gs["missing_field"],
                "clarify_cues": gs["clarify_cues"],
                "alt_clarify_cues": gs.get("alt_clarify_cues", []),
                "forbidden_answer_leaks": gs.get("forbidden_answer_leaks", []),
                "forbidden_turn_ids": [local_to_opaque[k] for k in gs["forbidden_sources"]],
            })

            review_lines.append(f"- **题 `{lqid}` (`{oqid}`)**：{qspec['query']}")
            if qspec.get("history"):
                review_lines.append(f"  - 近期历史：{qspec['history']}")
            if interv:
                review_lines.append(f"  - 快照操作：{json.dumps(interv, ensure_ascii=False)}")
            review_lines.append(f"  - 期望动作：`{gs['expected_act']}` / `{gs['expected_reason']}`｜目标：`{gs['target_events']}`｜要点：{gs['answer_point']}")
        review_lines.append("")
        pairs_out.append({"pair_id": f"UPAIR_{gid}", "group_id": gid, "pair_type": ptype, "query_ids": pair_qids, "local_qids": pair_locals})

    # Write files with LF endings
    def dump_json(name: str, obj: Any) -> None:
        (data_dir / name).write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    dump_json("unseen_24_turns.json", {"meta": {"version": "M1.3-self-audited-frozen", "owner_id": OWNER_ID, "space": SPACE_ID, "total_turns": len(turns_out)}, "turns": turns_out})
    dump_json("unseen_24_queries.json", {"meta": {"version": "M1.3-self-audited-frozen", "total_queries": len(queries_out), "note": "Runtime input only; no gold/group/category labels."}, "queries": queries_out})
    dump_json("unseen_24_gold.json", {"meta": {"version": "M1.3-self-audited-frozen-gold", "audit_label": "自审冻结挑战集", "total_queries": len(gold_out)}, "gold": gold_out})
    dump_json("unseen_24_pairs.json", {"meta": {"total_pairs": len(pairs_out)}, "pairs": pairs_out})
    dump_json("smoke_4.json", {"meta": {"purpose": "Stage 0 independent smoke inputs (max 4 Hydrogen calls)", "count": len(SMOKE_4)}, "items": SMOKE_4})
    (data_dir / "unseen_24_review_draft.md").write_text("\n".join(review_lines) + "\n", encoding="utf-8", newline="\n")

    # Audit quotas, zero contamination from old stories/examples, paraphrase count >= 6, span integrity
    errors: List[str] = []
    act_cnt = Counter(g["expected_act"] for g in gold_out)
    rea_cnt = Counter(g["expected_reason"] for g in gold_out)
    para_ans = [g for g in gold_out if g["expected_act"] == "answer" and g["is_paraphrase"]]
    if len(UNSEEN_GROUPS) != 12 or len(gold_out) != 24:
        errors.append(f"Group/query count mismatch: {len(UNSEEN_GROUPS)}/{len(gold_out)}")
    if dict(act_cnt) != {"answer": 16, "clarify": 2, "insufficient": 4, "ordinary": 2}:
        errors.append(f"Act quota mismatch: {dict(act_cnt)}")
    if dict(rea_cnt) != {"supported": 16, "ambiguous": 2, "event_missing": 2, "detail_missing": 2, "not_needed": 1, "recent_sufficient": 1}:
        errors.append(f"Reason quota mismatch: {dict(rea_cnt)}")
    if len(para_ans) < 6:
        errors.append(f"Paraphrase answerable count {len(para_ans)} < 6")
    if not any(g["requires_calculation"] and len(g["target_turn_ids"]) >= 2 for g in gold_out):
        errors.append("Missing 2-record arithmetic calculation question!")

    # Check zero contamination from v0.8 dev, M1.1 60-question, and M1.3 doc example stories
    banned = ["金枪鱼", "鱼缸", "炒粉", "页声", "晨光", "八哥", "清明前", "修包", "阿宁", "手表", "巴斯克", "扎染", "绿萝", "会展中心", "红星五金"]
    corpus = " ".join(t["text"] for t in turns_out) + " " + " ".join(q["query"] for q in queries_out)
    for b in banned:
        if b in corpus:
            errors.append(f"Contaminated story keyword found: {b}")

    # Verify paraphrase bigram low overlap
    tmap = {t["turn_id"]: t["text"] for t in turns_out}
    qmap = {q["query_id"]: q["query"] for q in queries_out}
    para_audit = []
    for g in para_ans:
        qb = cjk_bigrams(qmap[g["query_id"]])
        tb = cjk_bigrams(tmap[g["target_turn_ids"][0]])
        para_audit.append({"local_qid": g["local_qid"], "target_bigram_overlap": len(qb & tb)})

    splits = build_fixed_splits(data_dir)
    audit = {
        "audit_label": "自审冻结挑战集",
        "passed": len(errors) == 0,
        "errors": errors,
        "counts": {
            "groups": len(UNSEEN_GROUPS), "turns": len(turns_out), "queries": len(gold_out),
            "expected_acts": dict(act_cnt), "expected_reasons": dict(rea_cnt),
            "paraphrase_answerable_count": len(para_ans),
        },
        "paraphrase_overlap_audit": para_audit,
        "splits_summary": {
            "pilot_12": splits["pilot_12"]["local_qids"],
            "pilot_12_quotas": splits["pilot_12"]["quotas"],
            "unseen_f_and_natural_12": splits["unseen_f_and_natural_12"]["local_qids"],
        },
    }
    dump_json("unseen_24_audit.json", audit)
    if errors:
        raise RuntimeError(f"Unseen 24 audit FAILED: {errors}")
    return audit


if __name__ == "__main__":
    rep = build_and_audit_unseen(Path(__file__).resolve().parent.parent / "data")
    print("UNSEEN 24 AUDIT PASSED:", rep["passed"])
    print(json.dumps(rep["counts"], ensure_ascii=False, indent=2))
    print("SPLITS:", json.dumps(rep["splits_summary"], ensure_ascii=False, indent=2))
    print("PARAPHRASE OVERLAP:", rep["paraphrase_overlap_audit"])
