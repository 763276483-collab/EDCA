"""Planned events and formal substitutions have separate visibility rules."""
import random
import unittest
from datetime import datetime, timedelta, timezone

from core.memory_time import prepare_revisions, resolve_revisions


def instant(n):
    return datetime(2026, 5, 1, tzinfo=timezone(timedelta(hours=8))) + timedelta(hours=n)


def row(mid, recorded, effective, previous=None, *, plan=True, end=None, status="active"):
    return dict(memory_id=mid, space_id="unit", recorded_at=instant(recorded).isoformat(),
                effective_at=instant(effective).isoformat(), supersedes_id=previous,
                valid_to=instant(end).isoformat() if end is not None else None,
                modality="planned" if plan else "actual", status=status)


def materialize(rows):
    # Reproduce the write path: a child stores its effective_at on the parent.
    data = {r["memory_id"]: r.copy() for r in rows}
    for r in data.values():
        if r["supersedes_id"] in data:
            data[r["supersedes_id"]].update(status="superseded", valid_to=r["effective_at"])
    return list(data.values())


def at(records, k, v, compare=False):
    return resolve_revisions(records, knowledge_cutoff=instant(k), effective_date=instant(v), compare=compare)


class PlanProjectionTests(unittest.TestCase):
    def test_appending_future_amendments_does_not_erase_a_plan_from_known_history(self):
        original = row("a", 1, 30)
        amended = materialize([original, row("b", 8, 15, "a"), row("c", 12, 3, "a", plan=False)])
        for records in (amended, prepare_revisions(reversed(amended))):
            for k in (0, 1, 5, 7):
                for v in (0, 1, 3, 12, 15, 30, 40):
                    prior = at([original], k, v)
                    later = at(records, k, v)
                    self.assertEqual(later.hidden, prior.hidden | {"b", "c"})
                    self.assertFalse(later.conflicts)
            self.assertEqual(at(records, 8, 14).restored, {"a"})
            self.assertEqual(at(records, 8, 15).hidden, {"a", "c"})
            self.assertEqual(at(records, 12, 3).hidden, {"a", "b"})
            self.assertEqual(set(at(records, 12, 15).conflicts), {"b", "c"})

    def test_scheduled_replacement_does_not_supersede_a_fact_early(self):
        records = materialize([row("fact", 1, 1, plan=False), row("plan", 3, 12, "fact")])
        self.assertEqual(at(records, 2, 15).hidden, {"plan"})
        self.assertEqual(at(records, 20, 11).hidden, {"plan"})
        self.assertEqual(at(records, 20, 12).hidden, {"fact"})
        self.assertEqual(at(records, 20, 11, compare=True).historical, set())
        self.assertEqual(at(records, 20, 12, compare=True).historical, {"fact"})

    def test_backdated_plan_cannot_be_visible_or_retire_a_fact_before_recording(self):
        records = materialize([row("fact", 1, 1, plan=False), row("plan", 8, 2, "fact")])
        # The materialized end remains the child's original effective time,
        # even when planned visibility is delayed until recording.
        records[0]["valid_to"] = instant(2).astimezone(timezone.utc).isoformat()
        self.assertEqual(at(records, 20, 7).hidden, {"plan"})
        self.assertEqual(at(records, 20, 7).restored, {"fact"})
        self.assertEqual(at(records, 20, 8).hidden, {"fact"})
        self.assertEqual(at(records, 7, 20).hidden, {"plan"})
        self.assertEqual(at(records, 20, 7, compare=True).historical, set())
        # Independent facts can still be backfilled.
        factual = materialize([row("fact", 1, 1, plan=False), row("new", 8, 2, "fact", plan=False)])
        self.assertEqual(at(factual, 20, 2).hidden, {"fact"})

    def test_earlier_hindsight_never_displays_a_later_plan_as_previous_fact(self):
        for start in (1, 30):
            records = materialize([row("plan", 8, start), row("fact", 10, 2, "plan", plan=False)])
            decision = at(records, 12, 5, compare=True)
            self.assertEqual(decision.hidden, {"plan"})
            self.assertEqual(decision.suppressed_previous, {"fact"})
            self.assertFalse(decision.historical)

    def test_hard_expiry_withdrawal_and_missing_predecessor(self):
        bounded = [row("plan", 1, 9, end=12, status="superseded"), row("b", 8, 20, "plan")]
        self.assertEqual(at(bounded, 7, 3).restored, {"plan"})
        self.assertEqual(at(bounded, 10, 12).hidden, {"plan", "b"})
        self.assertEqual(at(bounded, 20, 20).hidden, {"plan"})
        lost = [row("b", 5, 15, "missing")]
        self.assertEqual(at(lost, 20, 5).hidden, {"b"})
        self.assertEqual(at(lost, 20, 15).suppressed_previous, {"b"})
        withdrawn = materialize([row("plan", 1, 30), row("stop", 4, 15, "plan", status="withdrawn")])
        self.assertEqual(at(withdrawn, 10, 14).restored, {"plan"})
        self.assertEqual(at(withdrawn, 20, 15).hidden, {"plan", "stop"})

    def test_mixed_trees_agree_with_replay_of_every_known_prefix(self):
        # An independent event replay uses neither stored statuses nor ends.
        rng = random.Random(31076)
        for _ in range(24):
            events = [(0, rng.randrange(-2, 24), None, True)]
            for i in range(1, 15):
                events.append((i // 2 + 1, rng.randrange(-2, 24), rng.randrange(i), rng.random() < .6))
            raw = [row(str(i), r, s, str(parent) if parent is not None else None, plan=planned)
                   for i, (r, s, parent, planned) in enumerate(events)]
            shuffled = materialize(raw)
            rng.shuffle(shuffled)
            full = prepare_revisions(shuffled)
            for k in (-1, 0, 1, 3, 5, 8, 20):
                written = {str(i) for i, (r, *_) in enumerate(events) if r <= k}
                before = prepare_revisions(materialize([r for r in raw if r["memory_id"] in written]))
                for v in (-2, 0, 1, 2, 4, 7, 11, 24):
                    valid = set()
                    for i, (recorded, effective, parent, planned) in enumerate(events):
                        if recorded > k or (planned and recorded > v):
                            continue
                        if (not planned or parent is not None) and effective > v:
                            continue
                        valid.add(i)
                    tips = set(valid)
                    for i in valid:
                        parent = events[i][2]
                        while parent is not None:
                            tips.discard(parent)
                            parent = events[parent][2]
                    expected = set(map(str, tips))
                    all_ids = set(map(str, range(len(events))))
                    out = at(full, k, v)
                    self.assertEqual(all_ids - out.hidden, expected)
                    self.assertEqual(written - at(before, k, v).hidden, expected)
                    self.assertEqual(set(out.conflicts), expected if len(expected) > 1 else set())
                    historical = at(full, k, v, compare=True)
                    self.assertEqual(historical.historical, set(map(str, valid - tips)))


if __name__ == "__main__":
    unittest.main()
