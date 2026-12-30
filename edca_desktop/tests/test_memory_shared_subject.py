"""Distinct service IDs do not cancel a separate, explicitly global assignment."""
import unittest

from core.memory_shared_subject import shared_subject_conflict
from core.semantic import assess_memory_relation


class TestMemorySharedSubject(unittest.TestCase):
    def check(self, conflict, a, b, ea=(), eb=(), ka=(), kb=()):
        expected = (("conflict", "shared_exclusive_setting") if conflict else
                    ("unrelated", "distinct_subject_identifiers"))
        for x, y in (((a, ea, ka), (b, eb, kb)), ((b, eb, kb), (a, ea, ka))):
            with self.subTest(left=x[0], right=y[0]):
                self.assertEqual(expected, assess_memory_relation(
                    x[0], x[1], y[0], y[1], keywords_a=x[2], keywords_b=y[2]))

    def test_matching_single_shared_assignment(self):
        self.check(True, "《云桥》项目，服务 S0，本项目统一网关的端口设为3100",
                   "《云桥》项目，服务 S1，本项目统一网关的端口设为7200",
                   ["云桥", "S0"], ["云桥", "S1"], ["云桥项目"], ["云桥项目"])
        self.check(True, "项目《云桥》，组件M1，项目全局总预算为1200元",
                   "项目《云桥》，组件M2，项目全局总预算为1350元")
        self.check(True, "来源记录K8：公司统一后台开启自动备份",
                   "来源记录K9：公司统一后台关闭自动备份")
        self.check(True, "工单A1，全校共用的报名系统的名额设为20人",
                   "工单A2，全校共用的报名系统的名额设为30人")

    def test_never_ignore_other_facts_or_change_the_scope(self):
        self.check(False, "《云桥》项目，服务S0，端口设为3100", "《云桥》项目，服务S1，端口设为7200")
        self.check(False, "《云桥》项目，服务S0，本项目统一网关的端口设为3100",
                   "《星港》项目，服务S1，本项目统一网关的端口设为7200")
        self.check(False, "《云桥》项目，服务S0，端口为3000。公司统一后台端口设为6200",
                   "《云桥》项目，服务S1，端口为4000。公司统一后台端口设为7300")
        self.check(False, "《Orca》项目，服务端口为3100。公司统一后台的端口设为6800",
                   "《Lumen》项目，服务端口为7200。公司统一后台的端口设为7100")
        self.check(False, "服务S0，公司统一后台端口为3100", "服务S1，公司统一后台端口为7200",
                   [], [], ["租户甲"], ["租户乙"])
        self.check(False, "服务S0，项目全局端口为3100", "服务S1，项目全局端口为7200")
        self.check(False, "假设项目，服务S0，本项目统一网关端口为3100",
                   "假设项目，服务S1，本项目统一网关端口为7200", ["假设"], ["假设"])

    def test_abstain_on_values_without_proven_opposition(self):
        for a, b in (
            ("端口为4100", "端口为04100"), ("端口为4100", "端口为4 200"),
            ("端口为4100", "端口为4101至4110"), ("超时时间为60秒", "超时时间为1分钟"),
            ("超时时间为5.5秒", "超时时间为5.500秒"), ("缓存上限为1GB", "缓存上限为1024MB"),
            ("主题为深色", "主题为暗色"), ("开启通知", "打开通知"),
            ("开启通知", "不允许开启通知"), ("开启通知", "关闭通知，仅限试用"),
            ("端口设为4100", "端口设为5200吗？"),
        ):
            self.check(False, "服务S0：公司统一后台" + a, "服务S1：公司统一后台" + b)

    def test_wrong_reason_and_malformed_metadata_must_not_trigger(self):
        left, right = "工单K1，公司统一后台端口为3100", "工单K2，公司统一后台端口为7200"
        for why in ("", "proven_equivalent", "opposite_polarity"):
            self.assertFalse(shared_subject_conflict(left, [], right, [], reason=why))
        for invalid in ("K1", ["K1"] * 33, [None], [""]):
            self.assertFalse(shared_subject_conflict(
                left, invalid, right, [], reason="distinct_subject_identifiers"))
