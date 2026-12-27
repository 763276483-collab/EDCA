from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest import TestCase
from unittest.mock import Mock
from core.daily_brief import daily_brief
from learn.scheduler import LearnScheduler
from learn.config import LearnConfig


class DailyTests(TestCase):
    def test_catch_up(self):
        callback=Mock()
        scheduler=LearnScheduler(lambda:LearnConfig(enabled=True,schedule_enabled=True),callback)
        scheduler.check_and_trigger_once(datetime(2026,12,27,0,30,tzinfo=timezone.utc))
        callback.assert_not_called()
        for hour in (2,4,9):
            scheduler.check_and_trigger_once(datetime(2026,12,27,hour,tzinfo=timezone.utc))
        callback.assert_called_once_with("2026-12-27T09:00")
        scheduler.check_and_trigger_once(datetime(2026,12,28,2,tzinfo=timezone.utc))
        self.assertEqual(callback.call_count,2)

    def test_brief(self):
        db=Mock()
        db.list_spaces.return_value=[dict(space_id="private",excluded=True)]
        db.list_experience_runs.return_value=[dict(created_at="2026-12-26T23:00:00Z",status="completed",
            saved_memory_ids=["gone","restricted","a","a","b","c"])]
        db.get_memory.side_effect=lambda mid,**kw: None if mid=="gone" else dict(status="active",
            summary="场景：示例｜解法/避坑："+mid,space_id="private" if mid=="restricted" else "personal")
        learn=Mock(cfg=LearnConfig(enabled=True,schedule_enabled=True))
        learn.scheduler.busy=False
        learn.reader.lock.locked.return_value=False
        learn.reader.history.return_value=[dict(date="2026-12-27",repo="demo/test",idea="use cache",done=True)]
        learn.ledger.list_collector_runs.return_value=[dict(started_at="2026-12-27T01:00:00Z",status="completed",run_id="real")]
        app=NS(active_db=db,learn=learn,experience=NS(get_config=lambda:dict(schedule_enabled=True)))
        day=daily_brief(app,datetime(2026,12,27,4,tzinfo=timezone.utc))["days"][0]
        self.assertEqual(day["personal"],["a","b"])
        self.assertEqual(day["saved"],3)
        self.assertEqual(len(day["public"]),1)
        self.assertTrue(day["ready"])
        learn.scheduler.busy=True
        self.assertFalse(daily_brief(app,datetime(2026,12,27,4,tzinfo=timezone.utc))["days"][0]["ready"])
