import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from core.daemon import EDCACoreApp
from core.group_chat import GroupChatService


class TestGroupSchedules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.app = EDCACoreApp(self.tmp.name, auto_load_models=False)
        self.addCleanup(self.app.close)
        self.gid = self.app.group_chat.create_group({"name": "定时测试群"})["group"]["group_id"]

    def test_compute_next_run_daily_and_interval(self):
        base = datetime(2026, 12, 21, 10, 0, 0).astimezone()
        # Later today
        n1 = datetime.fromisoformat(GroupChatService.compute_next_run("daily", "14:30", 60, base))
        self.assertEqual((n1.year, n1.month, n1.day, n1.hour, n1.minute), (2026, 12, 21, 14, 30))
        # Earlier than now -> tomorrow
        n2 = datetime.fromisoformat(GroupChatService.compute_next_run("daily", "09:00", 60, base))
        self.assertEqual((n2.year, n2.month, n2.day, n2.hour, n2.minute), (2026, 12, 22, 9, 0))
        # Interval 180 minutes
        n3 = datetime.fromisoformat(GroupChatService.compute_next_run("interval", "09:00", 180, base))
        self.assertEqual(n3, base + timedelta(minutes=180))

    def test_crud_and_poll_due_schedules(self):
        code, created = self.app.handle_request(
            "POST",
            f"/api/groups/{self.gid}/schedules",
            {},
            {
                "title": "每2小时巡检",
                "prompt": "汇总项目进展",
                "schedule_type": "interval",
                "interval_minutes": 120,
                "enabled": True,
            },
        )
        self.assertEqual(code, 200, created)
        sched = created["schedule"]
        sid = sched["schedule_id"]
        self.assertTrue(sched["enabled"])
        self.assertTrue(sched["next_run_at"])

        # Included in group detail
        code, detail = self.app.handle_request("GET", f"/api/groups/{self.gid}", {}, {})
        self.assertEqual(code, 200)
        self.assertEqual(len(detail["schedules"]), 1)

        # Force due time into the past and verify poll_due_schedules triggers send_user_message
        past = (datetime.now().astimezone() - timedelta(minutes=5)).isoformat(timespec="seconds")
        self.app.active_db.update_group_schedule(sid, {"next_run_at": past})
        with patch.object(self.app.group_chat, "send_user_message", return_value={"ok": True, "run_id": "run_test"}) as send:
            triggered = self.app.group_chat.poll_due_schedules()
            self.assertEqual(len(triggered), 1)
            self.assertTrue(triggered[0]["ok"])
            send.assert_called_once()
            self.assertIn("每2小时巡检", send.call_args.args[1])

        updated = self.app.active_db.get_group_schedule(sid)
        self.assertEqual(updated["run_count"], 1)
        self.assertEqual(updated["last_status"], "ok")
        self.assertGreater(datetime.fromisoformat(updated["next_run_at"]), datetime.now().astimezone())

        # Pause & delete
        code, paused = self.app.handle_request(
            "PATCH", f"/api/groups/{self.gid}/schedules/{sid}", {}, {"enabled": False}
        )
        self.assertEqual(code, 200)
        self.assertFalse(paused["schedule"]["enabled"])
        self.assertEqual(paused["schedule"]["next_run_at"], "")

        code, deleted = self.app.handle_request(
            "DELETE", f"/api/groups/{self.gid}/schedules/{sid}", {}, {}
        )
        self.assertEqual(code, 200)
        self.assertTrue(deleted["ok"])


if __name__ == "__main__":
    unittest.main()
