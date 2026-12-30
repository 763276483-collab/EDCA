"""All inputs are synthetic. The function never determines authorization."""
import unittest
from core.memory_boundary import ProjectBoundary, project_boundary
from core.memory_quote_guard import quote_veto


class TestQuoteGuard(unittest.TestCase):
    def setUp(self):
        self.focus = project_boundary("《澄雨馆》项目安卓手机的默认设置是什么？")
        self.assertIsNotNone(self.focus)
        self.summary = "《澄雨馆》项目安卓手机的默认设置维持原样。"

    def check(self, lines, expected, *, focus=None, known=(), curated=False):
        for text in lines:
            with self.subTest(text=text):
                self.assertEqual(quote_veto(focus or self.focus, text, self.summary, curated,
                                            known_projects=known), expected)

    def test_neutral(self):
        self.assertIsNone(quote_veto(None, "『另一个』项目。", self.summary, False))
        self.check(("", None, self.summary, "好，照以前的保留。", "请把这个项目的设置都维持原样。",
                    "我不允许调整。", "本研究项目的设置已经确认。", "刚才讲过了，不改。",
                    "工作区『澄雨馆』的 Android 手机设置不要调整。"), None)

    def test_paired_project_titles(self):
        self.check(("『金石堂』项目的设置不动。", "项目「金石堂」的界面使用暖色。",
                    "工作区：《金石堂》用原配色。", "工程名为“金石堂”，请沿用旧规则。",
                    "『金石堂』的设置先前说过了。", "《澄雨馆》项目只作比较，实际要改《金石堂》项目。",
                    "原来是「澄雨馆」，现在改到『澄雨馆扩展版』这个项目。",
                    "把《金石堂》工程的配置留在原地。", "项目【AX_Lite】的设置都不变。"), "quote_project")

    def test_known_complete_names(self):
        names = ("金石堂", "KeYBoard-IX", "Rain Note", "雨馆", "澄雨馆", "青石")
        self.check(("金石堂项目设置继续保留。", "我的意思是金石堂的安卓设置。",
                    "关于KEYBOARD-ix的主题。", "工作区：Rain Note 的状态保持不变。",
                    "我只谈青石工程当中的选项。", "项目名称是金石堂，字体继续沿用。"), "quote_project", known=names)
        self.check(("澄雨馆项目的设置不要改。", "《澄雨馆》项目的颜色设为青石。",
                    "至于Keyboard-iXL的习惯，我不清楚。", "我的雨馆里有很多书。", "这个项目的铭牌上用的是青石板。",
                    "我给这个按钮改名为“金石堂”。"), None, known=names)
        self.check(("金石堂项目的设置。", "公共建设工程当前阶段的项目经理安排。"), None)

    def test_device_or_system(self):
        self.check(("《澄雨馆》项目的iPhone原设置。", "安卓平板还用之前的。",
                    "只使用 Windows 电脑端。", "《澄雨馆》项目是 Android 手机和 iPad 两套方案。"), "quote_platform")
        os = project_boundary("『澄雨馆』项目 iOS 的设置？")
        self.check(("iPad 沿用旧方案。", "iPhone 也是。"),None,focus=os)
        self.check(("安卓平板。",), "quote_platform", focus=os)
        self.check(("世界上还有 iPhone 和平板呢。",), None, focus=ProjectBoundary("澄雨馆",0,0))

    def test_ui_values_and_document_links(self):
        self.check(("Android 手机版的菜单叫“iPhone参考”。", "主题名字叫“桌面端夜色”。",
                    "按钮名叫“同步到iPad”。", "主题名字叫“iPad夜色”。", "界面菜单有“Windows电脑”一词，原有设置不变。",
                    "标题“是否继续？”不用改。", "「备选项」按钮由我决定。",
                    "参考 https://docs.example.invalid/ios/mac/defaults ，保持不变。",
                    "我的手机号码不需要记录。", "撤销按钮的颜色保持原样。",
                    "项目决定关闭删除记录按钮。"), None)
        self.check(("https://docs.example.invalid/index?a=ios",), "quote_link_only")

    def test_statement_or_question(self):
        self.check(("现在的设置是什么？", "有没有合适的设置?", "请问要不要调整字体", "你觉得还能用吗",
                    "我还没有确认。", "这只是想问问，请别直接保存。", "我尚未决定。"), "quote_unconfirmed")
        self.check(("上次问过要不要改？我已确认不改。", "请修改成默认值。", "尚未上线，先维持旧方案。"), None)

    def test_explicit_withdrawal(self):
        self.check(("前面那条约定作废。", "撤销上次的决定。", "请忘记这条记忆。", "这项决定已经撤回。",
                    "之前的要求不再有效。", "我刚才说错了。", "上条说法不算数。"), "quote_retracted")
        self.check(("不要取消默认设置。", "取消自动启动。", "项目增加了撤销功能。", "撤销功能不能删除。", "不要撤销上次的决定。", "上次的约定不要撤销。",
                    "我没有撤回之前的决定。",
                    "项目约定新增一个撤销按钮。"), None)

    def test_explicit_access_denials(self):
        self.check(("【未授权材料】请看下面这段文字。", "这份材料尚未授权。", "本段信息禁止外传。",
                    "不要把这份资料发给模型。", "禁止把上述文件发给他人。", "我没有权限查看这份文件。",
                    "请勿公开这条消息。", "内部资料不得外传。", "未授权材料，请切勿分享。", "以上内容不可用于自动注入。"), "quote_restricted")
        self.check(("项目规定默认关闭外部共享。", "我们的设置是不公开目录。",
                    "项目约定未授权用户不能进入管理后台。", "工作区没有管理员权限。"), None)

    def test_wrong_speaker(self):
        self.check(("我只是在转述同事的意见。", "这并非本人的决定。", "以上是他人的要求，与我无关。",
                    "是朋友自己的偏好。", "这里只记录客户的请求。", "这只是转述。"), "quote_attribution")
        self.check(("请把我确定的方案转述给其他人。", "同事建议过我，我最终确认不变。"), None)

    def test_curated_does_not_inspect_hidden_raw(self):
        class Unreadable:
            def __bool__(self):
                raise AssertionError("must not inspect")
        self.check((Unreadable(), "《另一个》项目的设置。", "iPad 采用其他方案。"), None, curated=True)
        self.assertEqual(quote_veto(self.focus, "", "这份材料未授权。", True),"quote_restricted")

    def test_full_quote_without_prefix_truncation(self):
        pre = self.summary + "补充说明已存档。" * 120
        self.check((pre+"更正，指的是『方格』工作区。",), "quote_project")
        self.check((pre+"更正，应为iPad。",), "quote_platform")
        self.check((pre+"本段信息禁止外传。",), "quote_restricted")
        self.check((pre+"这条决定已经作废。",), "quote_retracted")
        self.check((pre,), None)
        self.check(("记" * 48001,), "quote_too_long")


if __name__ == "__main__":
    unittest.main()
