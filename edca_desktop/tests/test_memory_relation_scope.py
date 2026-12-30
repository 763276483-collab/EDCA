"""Conservative scope exceptions must keep genuinely conflicting evidence."""
from __future__ import annotations

import unittest

from core.semantic import assess_memory_relation


class TestMemoryRelationScope(unittest.TestCase):
    def check(self, expected, left, right, entities_a=(), entities_b=(), keywords_a=(), keywords_b=()):
        a = left, entities_a, keywords_a
        b = right, entities_b, keywords_b
        for first, second in ((a, b), (b, a)):
            relation, reason = assess_memory_relation(
                first[0], first[1], second[0], second[1],
                keywords_a=first[2], keywords_b=second[2],
            )
            self.assertIn(relation, expected, (first[0], second[0], relation, reason))

    def test_explicit_local_project_and_platform_settings_can_coexist(self):
        compatible = ("unrelated", "complement")
        for args in (
            ("《云桥》项目，服务端口设为3100", "《星涧》项目，服务端口设为7200"),
            ("水杉项目，培训人数设为20人", "秋汀项目，培训人数设为30人", ["水杉"], ["秋汀"]),
            ("云桥，预算设为250元", "星涧，预算设为500元", [], [], ["云桥项目"], ["星涧项目"]),
            ("云桥项目，手机端，开启消息通知", "云桥项目，桌面端，关闭消息通知", ["云桥"], ["云桥"]),
            ("安卓端，默认主题设为浅色", "iOS端，默认主题设为深色"),
            ("《云桥》项目，预算为800元，负责人是林沐", "《星涧》项目，预算为500元，负责人是陆青"),
        ):
            with self.subTest(pair=args[:2]):
                self.check(compatible, *args)

    def test_missing_or_ambiguous_ownership_cannot_waive_conflicts(self):
        for args in (
            ("服务端口设为3100", "服务端口设为7200", ["云桥"], ["星涧"], ["云桥项目"], ["星涧项目"]),
            ("《云桥》项目，服务端口设为3100", "《云桥》项目，服务端口设为7200", ["云桥"], ["星涧"]),
            ("《云桥》项目，预算为250元", "《星涧》项目，预算为500元", ["云桥", "曾用名星涧"], ["星涧"]),
            ("《云桥》项目，预算为250元", "《星涧》项目，预算为500元", ["云桥", "共同库"], ["星涧", "共同库"]),
            ("《云桥》项目，预算为250元", "《云桥新版》项目，预算为500元"),
            ("这个项目，预算为250元", "当前项目，预算为500元"),
            ("服务端口设为3100", "支付服务端口设为7200"),
            ("甲组负责采购，乙组负责验收", "乙组负责采购，甲组负责验收"),
        ):
            with self.subTest(pair=args[:2]):
                self.check(("conflict",), *args)

    def test_shared_targets_and_overlapping_devices_remain_protected(self):
        for args in (
            ("手机端，开启通知", "安卓端，关闭通知"),
            ("移动端，开启通知", "平板端，关闭通知"),
            ("PC端，服务端口设为3100", "Windows版，服务端口设为7200"),
            ("桌面端，服务端口设为3100", "手机端，服务端口设为7200", ["手机端"], ["手机端"]),
            ("《云桥》项目，端口为3100；公司统一网关开启备份", "《星涧》项目，端口为7200；公司统一网关关闭备份"),
            ("《云桥》项目，旧称星涧，负责人是林沐", "《星涧》项目，负责人是陆青"),
            ("云桥项目，其他配置不变，系统端口设为3200", "星涧项目，其他配置不变，系统端口设为5100", ["云桥"], ["星涧"]),
        ):
            with self.subTest(pair=args[:2]):
                self.check(("conflict",), *args)

    def test_ambiguous_names_and_shared_device_evidence_veto_an_exception(self):
        for tag in ("手机", "安卓平板", "iOS", "平台：Android", "手机和电脑", "平板/桌面",
                    "多端共享", "跨设备同步", "演示机17", "公共账户"):
            with self.subTest(tag=tag):
                self.check(("conflict",), "桌面端，开启通知", "手机端，关闭通知", [tag], [tag])
        for name in ("云桥助手", "云桥手机端", "云桥二期", "云乔"):
            with self.subTest(name=name):
                self.check(("conflict",), "《云桥》项目，端口设为3300", f"《{name}》项目，端口设为7200")

    def test_existing_equivalence_and_complement_are_unchanged(self):
        self.check(("equivalent",), "《水杉》项目，预算为500元", "《水杉》项目，预算为500元")
        self.check(("complement",), "下周三上午开会", "下周三下午复盘", ["教学组"], ["教学组"])


if __name__ == "__main__":
    unittest.main()
