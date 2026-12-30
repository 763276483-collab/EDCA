"""Strict ISO/Chinese date handling for both clocks, independent of the DB."""
import unittest
from datetime import datetime

from core.memory_clock import (checked_as_of, iso_lte, parse_iso_dt,
                               resolve_temporal_perspective, safe_parse_dt)


NOW = "2026-06-20T09:00:00+08:00"
END = "2026-06-04T23:59:59.999999+08:00"


def view(text, snapshot=None, now=NOW, **kwargs):
    return resolve_temporal_perspective(text, now, explicit_as_of=snapshot, **kwargs)


class TimestampTests(unittest.TestCase):
    def test_explicit_date_means_local_midnight(self):
        midnight = "2026-06-04T00:00:00+08:00"
        for stamp in ("2026-06-04", "2026-06-04 00:00", "2026-06-04T00:00:00", midnight):
            self.assertEqual(checked_as_of(stamp), midnight)
            p = view("默认端口", stamp)
            self.assertEqual((p.knowledge_cutoff, p.effective_date), (midnight, midnight))
            self.assertEqual(p.source, "explicit_as_of")
        self.assertEqual(parse_iso_dt(datetime(2026, 6, 4)), parse_iso_dt("2026-06-03T16:00Z"))
        self.assertTrue(iso_lte("2026-06-03T16:00Z", midnight))
        self.assertFalse(iso_lte("2026-06-03T16:00:00.000001Z", midnight))

    def test_fractional_seconds_round_trip_without_precision_loss(self):
        for n in range(1, 7):
            fraction = "123456"[:n]
            for suffix in ("Z", "z", "+00:00", "-05:00", ""):
                stamp = "2026-06-04T15:59:59." + fraction + suffix
                dt = parse_iso_dt(stamp)
                self.assertEqual(dt.microsecond, int(fraction.ljust(6, "0")))
                self.assertEqual(checked_as_of(stamp), dt.isoformat())
                self.assertEqual(safe_parse_dt(dt), dt)

    def test_invalid_offsets_and_calendar_values_are_never_corrected(self):
        bad = (None, {}, [], b"", 0, "", " ", "2026-06-04 ", "2026-06-04T", "2026-06-04Z",
               "2026-02-29", "2026-02-30", "2026-00-00", "0000-01-01", "2026-13-01",
               "2026-06-04X12:00:00", "2026-06-04T12:60", "2026-06-04T24:00:00",
               "2026-06-04T12:00:60", "2026-06-04T12:00:00+24:00", "2026-06-04T12:00+08:60",
               "2026-06-04T12:00:00-08:70", "2026-06-04T12:00:00.1234567Z",
               "2026-06-04T12:00:00+08:00:01", "0001-01-01", "9999-12-31T23:00:00-02:00")
        for stamp in bad:
            with self.subTest(stamp=stamp):
                self.assertIsNone(safe_parse_dt(stamp))
                self.assertFalse(iso_lte(stamp, NOW))
                self.assertFalse(iso_lte(NOW, stamp))
                self.assertFalse(iso_lte(stamp, stamp))
                with self.assertRaises(ValueError):
                    checked_as_of(stamp)
        with self.assertRaises(ValueError):
            checked_as_of(datetime.now())
        self.assertEqual(parse_iso_dt("2024-02-29").day, 29)


class NaturalTimeTests(unittest.TestCase):
    def test_historical_and_retrospective_modes(self):
        for target in ("6月4日", "六月四号", "2026年6月4号", "二〇二六年六月四日",
                       "2026-06-04", "2026/6/4"):
            with self.subTest(target=target):
                for prompt in ("截至" + target, "截止到 " + target, "当时已知" + target,
                               target + "那时你知道的", "在当时看" + target):
                    p = view(prompt)
                    self.assertEqual(p.mode, "historical_known_then")
                    self.assertEqual((p.parsed_date, p.knowledge_cutoff, p.effective_date),
                                     (END, END, END))
                for cue in ("现在回看", "根据后来的说明", "按现在知道", "以现在所知", "事后来看"):
                    p = view(cue + target)
                    self.assertEqual(p.mode, "retrospective_known_now")
                    self.assertEqual((p.knowledge_cutoff, p.effective_date), (NOW, END))
        self.assertEqual(view("as of 2026-06-04").knowledge_cutoff, END)
        self.assertEqual(view("现在回看截至6月4日").knowledge_cutoff, NOW)
        self.assertEqual(view("不要按现在知道，只查6月4日当时已知").knowledge_cutoff, END)

    def test_precise_time_and_exclusive_before(self):
        stamps = {"6月4日之前": "2026-06-03T23:59:59.999999+08:00",
                  "2026-06-04T00:00:00Z前": "2026-06-03T23:59:59.999999+00:00",
                  "2026年6月4日 9:30之前": "2026-06-04T09:29:59.999999+08:00",
                  "2026-06-04T01:00:00.1Z": "2026-06-04T01:00:00.100000+00:00",
                  "2026-06-04 09:00:00.000001+08:00": "2026-06-04T09:00:00.000001+08:00"}
        for prompt, expected in stamps.items():
            with self.subTest(prompt=prompt):
                self.assertEqual(view("截至" + prompt).knowledge_cutoff, expected)
        self.assertEqual(view("6月4日之前的配置").knowledge_cutoff,
                         "2026-06-03T23:59:59.999999+08:00")
        self.assertEqual(view("6月4日前后").knowledge_cutoff, NOW)

    def test_context_year_and_timezone(self):
        self.assertEqual(view("截至十二月三十一日", now="2027-01-02").parsed_date,
                         "2027-12-31T23:59:59.999999+08:00")
        self.assertEqual(view("截至1月1日", now="2025-12-31T16:15Z").parsed_date,
                         "2026-01-01T23:59:59.999999+08:00")
        self.assertEqual(view("截至2月29日", snapshot="2024-05-01").parsed_date,
                         "2024-02-29T23:59:59.999999+08:00")
        self.assertEqual(view("截至6月4日", tz_offset="-05:30").parsed_date,
                         "2026-06-04T23:59:59.999999-05:30")

    def test_explicit_and_future_dates_never_raise_K(self):
        for prompt in ("普通问题", "当时已知7月1日", "现在回看7月1日", "截至7月1日"):
            p = view(prompt, snapshot="2026-12-31")
            self.assertEqual(p.knowledge_cutoff, NOW)
        for prompt in ("截至6月4日", "现在回看6月4日"):
            p = view(prompt, snapshot="2026-06-03")
            self.assertEqual((p.knowledge_cutoff, p.effective_date),
                             ("2026-06-03T00:00:00+08:00", END))
        self.assertEqual(view("6月4日的计划", snapshot=NOW).effective_date, NOW)
        self.assertEqual(view("6月4日的计划").effective_date, NOW)
        self.assertEqual(view("6月4日的有效配置").effective_date, END)
        self.assertEqual(view("默认端口").to_dict(), {
            "mode": "current", "query_time": NOW, "explicit_as_of": None,
            "parsed_date": None, "knowledge_cutoff": NOW, "effective_date": NOW,
            "source": "default_query_time"})

    def test_incidental_days_paths_events_and_ranges_are_only_words(self):
        prompts = ("6月4日的活动在哪里举办", "今天下午安排了什么", "昨天晚上我们聊的代码",
                   "对照 2026 年 6 月 4 日的会议纪要，核对主题", "计划在 6月4日前完成设计",
                   "6月4日到6月7日的课程安排", "6月4日至6月10日生效的规则", "2026-06-02 ~ 2026-06-08",
                   "请整理 2026/06/04 的出差报销", r"路径 D:\Lab\2026-06-04\notes\work.txt",
                   "读取 /lab/2026-06-04/data.csv", "回看文件 2026-06-04.md 的内容",
                   "现在回看 D:/cache/2026-02-30/config.json", "标题里的 2025-02-29 是个错误示例",
                   "我写的 2026-06-04T12:00:00+08:70 为什么不合法", "把2月30日举为反例",
                   "明天下午的开会时间", "活动日是6月4号。今天把它做成卡片", "6月4日前后")
        for prompt in prompts:
            with self.subTest(prompt=prompt):
                self.assertEqual(view(prompt), view("普通问题"))
                self.assertEqual(view(prompt, "2026-06-03"), view("普通问题", "2026-06-03"))

    def test_explicit_validity_questions_still_move_only_V(self):
        for prompt in ("6月4日的有效配置是什么", "查询6月4日时的约定", "以6月4日为准",
                       "回看6月4日的情况", "查看2026-06-04的版本快照", "6月4日正在生效的设置"):
            with self.subTest(prompt=prompt):
                p = view(prompt, "2026-06-10")
                self.assertEqual((p.knowledge_cutoff, p.effective_date),
                                 ("2026-06-10T00:00:00+08:00", END))
                self.assertEqual(p.mode, "retrospective_known_now")

    def test_chinese_clock_spaces_and_fullwidth_digits(self):
        for prompt, expected in (
                ("截至 2026 年 6 月 4 日", "23:59:59.999999"),
                ("截至２０２６年６月４日上午９点", "09:00:00"),
                ("截至6月4日9时三刻", "09:45:00"),
                ("截至6月4日下午一点半", "13:30:00"),
                ("截止于6月4日早上九点零五分", "09:05:00"),
                ("到6月4日 09：30 为止", "09:30:00"),
                ("截至6月4日下午1点59分59秒", "13:59:59"),
                ("截至6月4日 下午2点之前", "13:59:59.999999")):
            with self.subTest(prompt=prompt):
                p = view(prompt)
                self.assertEqual(p.knowledge_cutoff, "2026-06-04T" + expected + "+08:00")
                self.assertEqual(p.mode, "historical_known_then")
        self.assertEqual(view("截至：2026-06-04T12:00:00Z.").knowledge_cutoff,
                         "2026-06-04T12:00:00+00:00")

    def test_relative_cutoffs_use_local_snapshot_calendar(self):
        p = view("截至昨天上午9点", now="2026-06-04T17:00:00Z")
        self.assertEqual(p.knowledge_cutoff, "2026-06-04T09:00:00+08:00")
        p = view("截至昨天", snapshot="2026-01-01")
        self.assertEqual(p.knowledge_cutoff, "2025-12-31T23:59:59.999999+08:00")
        p = view("截至去年6月4日")
        self.assertEqual(p.knowledge_cutoff, "2025-06-04T23:59:59.999999+08:00")
        self.assertEqual(view("现在回看前天晚上9点").effective_date, "2026-06-18T21:00:00+08:00")

    def test_multiple_days_use_the_bound_day_and_a_separate_target(self):
        p = view("6月8日的计划，截至6月4日当时已知")
        self.assertEqual((p.knowledge_cutoff, p.effective_date), (END, END))
        for prompt in ("截至6月4日，现在回看6月3日", "现在回看6月3日，以截至6月4日的记录为准"):
            p = view(prompt)
            self.assertEqual(p.knowledge_cutoff, END)
            self.assertEqual(p.effective_date, "2026-06-03T23:59:59.999999+08:00")

    def test_separate_bound_and_exclusive_validity_never_lift_knowledge(self):
        for prompt in ("截至6月4日，回看6月3日之前的有效配置",
                       "现在回看6月3日之前的有效配置，以截至6月4日的记录为准",
                       "截至6月4日，按当时知道的情况，回看6月3日以前的约定",
                       "截至6月4日，6月2日的有效设置"):
            with self.subTest(prompt=prompt):
                p = view(prompt)
                self.assertEqual(p.knowledge_cutoff, END)
                self.assertEqual(p.effective_date, "2026-06-02T23:59:59.999999+08:00")
                p = view(prompt, snapshot="2026-06-03")
                self.assertEqual(p.knowledge_cutoff, "2026-06-03T00:00:00+08:00")
        p = view("截至6月4日，回看6月3日12点前的有效配置")
        self.assertEqual(p.knowledge_cutoff, END)
        self.assertEqual(p.effective_date, "2026-06-03T11:59:59.999999+08:00")
        # An event date is still a lexical clue.
        p = view("截至6月4日，当时知道6月1日举办的活动已经结束")
        self.assertEqual((p.knowledge_cutoff, p.effective_date), (END, END))

    def test_malformed_query_rejects_the_whole_perspective(self):
        for prompt in ("当时已知2月30日", "截至13月2号", "截至6月32日", "当时已知2026-02-29",
                       "现在回看2026-00-04", "截至2026-06-04T10:00:00+08:60",
                       "截至2026-06-04T10:00:00.1234567Z", "截至2026-06-04T24:30",
                       "截至2026年6月4日9:62", "截至 2026 年 2 月 30 日",
                       "截至6月4日25点", "截至2026-06-003", "截至昨天上午9点75分"):
            with self.subTest(prompt=prompt), self.assertRaises(ValueError):
                view(prompt)
        for bad in ("2026-02-30", "broken", "", "2026-06-04T00:00:00+08:70"):
            with self.assertRaises(ValueError):
                view("默认端口", snapshot=bad)
            with self.assertRaises(ValueError):
                view("默认端口", now=bad)


if __name__ == "__main__":
    unittest.main()
