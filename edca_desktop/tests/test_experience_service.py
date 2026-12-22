"""Tests for Cross-Project Experience Distillation, Scheduler, and Retrieval Boost."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.daemon import EDCACoreApp
from core.experience_service import parse_experience_cards_json

LOCAL_TZ = timezone(timedelta(hours=8))


class TestExperienceService(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["EDCA_DISABLE_MODEL_AUTOLOAD"] = "1"
        os.environ["EDCA_DISABLE_TOAST"] = "1"
        os.environ["EDCA_DISABLE_EXPERIENCE_SCHEDULER"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.app = EDCACoreApp(data_dir=self._tmp.name, auto_load_models=False)

    def tearDown(self) -> None:
        self.app.close()
        self._tmp.cleanup()

    def _seed_source_memory(self, text: str) -> None:
        self.app.active_db.create_memory(
            space_id="personal",
            summary=text[:120],
            verbatim_quote=text,
            source_agent="codex",
            speaker="user",
            kind="fact",
            modality="current",
            source_message_id=None,
            keywords=["Python3.9", "时间戳"],
            recorded_at=datetime.now(LOCAL_TZ).replace(microsecond=0).isoformat(),
            effective_at=datetime.now(LOCAL_TZ).replace(microsecond=0).isoformat(),
            status="active",
            category="项目进展",
            curation_status="llm_curated",
        )

    def test_01_parse_cards_and_dedup(self) -> None:
        raw = """```json
        [
          {
            "title": "Python 3.9 ISO时间Z兼容",
            "scenario": "数据库存在带结尾Z的UTC时间戳时调用fromisoformat",
            "root_cause": "Python 3.9的datetime.fromisoformat不支持尾部Z后缀",
            "solution": "解析前统一把尾部Z/z替换为+00:00",
            "keywords": ["Python3.9", "ISO8601", "fromisoformat"],
            "entities": ["temporal.py"],
            "importance": 0.9,
            "source_hint": "Codex 会话"
          },
          {
            "title": "Python 3.9 ISO时间Z兼容重复",
            "scenario": "数据库存在带结尾Z的UTC时间戳时调用fromisoformat",
            "root_cause": "Python 3.9的datetime.fromisoformat不支持尾部Z后缀",
            "solution": "解析前统一把尾部Z/z替换为+00:00",
            "keywords": ["Python3.9"]
          }
        ]
        ```"""
        cards = parse_experience_cards_json(raw, max_cards=5)
        self.assertEqual(len(cards), 1)
        self.assertIn("【Python 3.9 ISO时间Z兼容】", cards[0]["summary"])
        self.assertIn("场景：", cards[0]["summary"])
        self.assertIn("根因：", cards[0]["summary"])
        self.assertIn("解法/避坑：", cards[0]["summary"])

    def test_02_manual_preview_and_apply_flow(self) -> None:
        self._seed_source_memory("2026-12-22 修复 Python 3.9 fromisoformat 遇到 Z 结尾时间戳抛 ValueError 问题")
        called = {"count": 0}

        def fake_exec(**kwargs):
            called["count"] += 1
            return {
                "ok": True,
                "text": json.dumps([
                    {
                        "title": "Python3.9时间解析避坑",
                        "scenario": "Python3.9解析JS生成的Z后缀UTC时间",
                        "root_cause": "3.9版fromisoformat不识别Z",
                        "solution": "先将结尾Z替换为+00:00再解析",
                        "keywords": ["Python3.9", "ISO8601", "踩坑"],
                        "entities": ["datetime"],
                        "importance": 0.92,
                        "source_hint": "EDCA 记忆",
                    }
                ], ensure_ascii=False),
            }

        self.app.experience._custom_executor = fake_exec
        res = self.app.experience.start_run(
            trigger_type="manual",
            sources=["memories"],
            incremental_only=False,
            save_mode="preview",
            sync=True,
        )
        self.assertTrue(res["ok"])
        run = res["run"]
        self.assertEqual(run["status"], "pending_review")
        self.assertEqual(len(run["draft_items"]), 1)
        self.assertEqual(called["count"], 1)

        applied = self.app.experience.apply_run_drafts(run["run_id"])
        self.assertTrue(applied["ok"])
        self.assertEqual(applied["saved_count"], 1)
        exps = self.app.experience.list_experience_memories()
        self.assertEqual(len(exps), 1)
        self.assertEqual(exps[0]["category"], "项目经验")

        # Re-running with same output should be deduplicated to 0 new drafts
        res2 = self.app.experience.start_run(
            trigger_type="manual",
            sources=["memories"],
            incremental_only=False,
            save_mode="preview",
            sync=True,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["run"]["status"], "completed")
        self.assertEqual(len(res2["run"]["draft_items"]), 0)

    def test_03_scheduler_auto_save_and_skip_idle(self) -> None:
        self._seed_source_memory("PowerShell 策略拦截 npm.ps1，改用 npm.cmd 执行前端构建")
        calls = {"count": 0}

        def fake_exec(**kwargs):
            calls["count"] += 1
            return {
                "ok": True,
                "text": json.dumps([
                    {
                        "title": "Windows PowerShell调用npm避坑",
                        "scenario": "PowerShell 5.1执行npm命令被执行策略拦截",
                        "root_cause": "默认解析到npm.ps1受ExecutionPolicy限制",
                        "solution": "统一改用npm.cmd与npx.cmd执行构建",
                        "keywords": ["PowerShell", "npm.cmd", "Windows"],
                        "entities": ["npm.cmd"],
                        "importance": 0.88,
                    }
                ], ensure_ascii=False),
            }

        self.app.experience._custom_executor = fake_exec
        past = (datetime.now(LOCAL_TZ) - timedelta(minutes=5)).replace(microsecond=0).isoformat()
        self.app.experience.update_config({
            "sources": ["memories"],
            "schedule_enabled": True,
            "schedule_type": "interval",
            "interval_hours": 6,
            "schedule_save_mode": "auto_save",
            "incremental_only": True,
            "next_run_at": past,
        })
        fired = self.app.experience.tick_scheduler(sync=True)
        self.assertTrue(fired)
        self.assertEqual(calls["count"], 1)
        self.assertEqual(len(self.app.experience.list_experience_memories()), 1)

        # Second tick after watermark with no new memories should skip without calling LLM
        self.app.experience.update_config({"next_run_at": past})
        fired2 = self.app.experience.tick_scheduler(sync=True)
        self.assertTrue(fired2)
        self.assertEqual(calls["count"], 1)  # NOT incremented!
        runs = self.app.active_db.list_experience_runs(limit=5)
        self.assertEqual(runs[0]["status"], "skipped_no_changes")

    def test_04_retrieval_boost_for_project_experience(self) -> None:
        ts = datetime.now(LOCAL_TZ).replace(microsecond=0).isoformat()
        self.app.active_db.create_memory(
            space_id="personal",
            summary="打包前端构建遇到脚本执行报错问题记录",
            verbatim_quote="打包前端构建遇到脚本执行报错问题记录",
            source_agent="codex",
            speaker="user",
            kind="fact",
            modality="current",
            source_message_id=None,
            keywords=["前端构建", "脚本报错"],
            recorded_at=ts,
            effective_at=ts,
            status="active",
            category="项目进展",
            curation_status="llm_curated",
        )
        exp_mem = self.app.active_db.create_memory(
            space_id="personal",
            summary="打包前端构建遇到脚本执行报错问题记录",
            verbatim_quote="打包前端构建遇到脚本执行报错问题记录",
            source_agent="experience_codex",
            speaker="user",
            kind="rule",
            modality="current",
            source_message_id=None,
            keywords=["前端构建", "脚本报错"],
            recorded_at=ts,
            effective_at=ts,
            status="active",
            category="项目经验",
            curation_status="llm_curated",
        )
        # Unrelated experience should never be injected when score == 0
        self.app.active_db.create_memory(
            space_id="personal",
            summary="【蓝牙配对避坑】场景：iOS蓝牙断连｜根因：MTU不匹配｜解法：降MTU",
            verbatim_quote="【蓝牙配对避坑】场景：iOS蓝牙断连｜根因：MTU不匹配｜解法：降MTU",
            source_agent="experience_codex",
            speaker="user",
            kind="rule",
            modality="current",
            source_message_id=None,
            keywords=["蓝牙", "MTU"],
            recorded_at=ts,
            effective_at=ts,
            status="active",
            category="项目经验",
            curation_status="llm_curated",
        )

        pack = self.app.service().retrieve_k2_pack(
            "前端构建脚本报错怎么解决有什么经验",
            ["personal"],
            max_k=2,
            explicit_search=True,
        )
        self.assertEqual(pack["status"], "ok")
        self.assertGreaterEqual(len(pack["items"]), 2)
        self.assertEqual(pack["items"][0]["memory_id"], exp_mem["memory_id"])
        self.assertGreater(pack["items"][0]["raw_score"], pack["items"][1]["raw_score"])
        # Ensure unrelated bluetooth experience was NOT pulled in
        returned_ids = {it["memory_id"] for it in pack["items"]}
        self.assertEqual(len(returned_ids), 2)

    def test_05_daemon_http_routes(self) -> None:
        code, ov = self.app.handle_request("GET", "/api/experience/overview", {}, {})
        self.assertEqual(code, 200)
        self.assertTrue(ov["ok"])
        self.assertIn("config", ov)

        code2, updated = self.app.handle_request(
            "PATCH",
            "/api/experience/config",
            {},
            {"schedule_enabled": True, "schedule_type": "daily", "daily_time": "22:30"},
        )
        self.assertEqual(code2, 200)
        self.assertTrue(updated["config"]["schedule_enabled"])
        self.assertEqual(updated["config"]["daily_time"], "22:30")
        self.assertTrue(bool(updated["config"]["next_run_at"]))

        code3, srcs = self.app.handle_request("GET", "/api/experience/sources", {"lookback_hours": ["72"], "limit": ["10"]}, {})
        self.assertEqual(code3, 200)
        self.assertTrue(srcs["ok"])

        code4, mems = self.app.handle_request("GET", "/api/experience/memories", {"space": ["all"], "q": [""], "limit": ["20"]}, {})
        self.assertEqual(code4, 200)
        self.assertTrue(mems["ok"])


if __name__ == "__main__":
    unittest.main()
