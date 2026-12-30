"""Synthetic EDCA version tests. No database files, external models or network."""
import random
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from core.memory_time import RevisionPlan, predecessor_end, prepare_revisions, resolve_revisions


def date(hour):
    return datetime(2026, 6, 1, tzinfo=timezone(timedelta(hours=8))) + timedelta(hours=hour)


def event(mid, recorded=0, valid=None, parent=None, space="reader", **kw):
    return dict(memory_id=mid, space_id=space, recorded_at=date(recorded).isoformat(),
                effective_at=date(recorded if valid is None else valid).isoformat(),
                supersedes_id=parent, **{"status": "active", "valid_to": None, **kw})


def chain(*events):
    # Simulate the actual write-side update. A later amendment overwrites
    # predecessor status and end even for a backdated or future change.
    rows = {e["memory_id"]: e.copy() for e in events}
    for e in rows.values():
        if e["supersedes_id"] in rows:
            rows[e["supersedes_id"]].update(status="superseded", valid_to=e["effective_at"])
    return list(rows.values())


def resolve(rows, known=10, valid=None, **kw):
    return resolve_revisions(rows, knowledge_cutoff=date(known),
                             effective_date=date(known if valid is None else valid), **kw)


class PredecessorTests(unittest.TestCase):
    def test_soft_end_tracks_new_child_and_allows_backdating(self):
        row = event("a", 1, 7)
        self.assertEqual(predecessor_end(row, (), date(1), date(0)), date(0).isoformat())
        row.update(status="superseded", valid_to=date(0))
        first = date(0).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        self.assertEqual(predecessor_end(row, iter([first]), date(3), date(4)), date(4).isoformat())
        row["valid_to"] = date(4)
        self.assertEqual(predecessor_end(row, (date(0), date(4)), date(3), date(8)), date(8).isoformat())

    def test_hard_expiry_survives_later_writes_and_the_gap_stays_empty(self):
        a = event("a", 1, 1, modality="actual", valid_to=date(3))
        b, c = event("b", 5, 7, "a"), event("c", 6, 9, "a")
        a["valid_to"] = predecessor_end(a, (), b["recorded_at"], b["effective_at"])
        a["status"] = "superseded"
        a["valid_to"] = predecessor_end(a, [b["effective_at"]], c["recorded_at"], c["effective_at"])
        self.assertEqual(a["valid_to"], date(3).isoformat())
        rows = [a, b, c]
        self.assertEqual(resolve(rows, 2).restored, {"a"})
        for hour in range(3, 7):
            self.assertEqual(resolve(rows, hour).hidden, {"a", "b", "c"})
        self.assertEqual(resolve(rows, 7).hidden, {"a", "c"})
        self.assertEqual(set(resolve(rows, 9).conflicts), {"b", "c"})

    def test_expiry_collision_rejected_even_across_offsets(self):
        a = event("a", 0, 1, valid_to=date(3))
        same = date(3).astimezone(timezone.utc).isoformat()
        with self.assertRaisesRegex(ValueError, "独立到期时间重合"):
            predecessor_end(a, (), date(5), same)
        a.update(status="superseded")
        with self.assertRaisesRegex(ValueError, "独立到期时间重合"):
            predecessor_end(a, [date(2)], date(5), same)

    def test_illegal_predecessors_and_bad_clocks_rejected(self):
        for changes in ({"status": "revoked"}, {"status": "withdrawn"}, {"status": "deleted"},
                        {"status": "superseded"}, {"deleted_at": date(2)}, {"kind": "fused"},
                        {"effective_at": "invalid"}, {"recorded_at": "2026-06-01T00:00+08:70"},
                        {"valid_to": ""}, {"valid_to": date(0)}, {"valid_to": date(-1)}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                predecessor_end({**event("a"), **changes}, (), date(2), date(1))
        for children, recorded, effective in (((), date(-1), date(0)), ((), None, date(3)),
                                              ((), date(1), "invalid"), (["bad"], date(1), date(2))):
            with self.assertRaises(ValueError):
                predecessor_end(event("a"), children, recorded, effective)

    def test_sqlite_row_and_scalar_generator(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT 'pending_confirm' AS status, ? AS recorded_at,"
                           " ? AS effective_at, NULL AS valid_to, NULL AS deleted_at",
                           (date(0).isoformat(), date(1).isoformat())).fetchone()
        starts = (r[0] for r in conn.execute("SELECT ?", (date(3).isoformat(),)))
        self.assertEqual(predecessor_end(row, starts, date(2), date(4)), date(4).isoformat())


class TimeTests(unittest.TestCase):
    def test_explicit_cutoff_before_backdated_change_and_hindsight(self):
        rows = chain(event("old"), event("new", 7, 3, "old"))
        then = resolve(rows, 4)
        self.assertEqual(then.restored, {"old"})
        self.assertEqual(then.hidden, {"new"})
        self.assertFalse(then.historical)
        self.assertEqual(resolve(rows, 7, 4).hidden, {"old"})
        self.assertEqual(resolve(rows, 7, 2).restored, {"old"})
        self.assertEqual(resolve(rows, 7, 3).hidden, {"old"})
        self.assertEqual(resolve(rows, -1, 10).hidden, {"old", "new"})

    def test_future_effective_change_and_exact_boundary(self):
        rows = chain(event("a"), event("b", 2, 6, "a"))
        self.assertEqual(resolve(rows, 4).restored, {"a"})
        self.assertEqual(resolve(rows, 6).hidden, {"a"})
        self.assertEqual(resolve(rows, 4, 6).hidden, {"a"})
        self.assertEqual(resolve(rows, 1, 6).hidden, {"b"})

    def test_compare_is_explicit_and_never_discloses_future(self):
        rows = chain(event("a"), event("b", 3, 5, "a"), event("c", 9, 6, "b"))
        self.assertEqual(resolve(rows, 7, compare=True),
                         RevisionPlan(hidden=frozenset("c"), restored=frozenset("b"),
                                      historical=frozenset("a")))
        self.assertEqual(resolve(rows, compare=True).historical, {"a", "b"})
        self.assertEqual(resolve(rows, 7, 4, compare=True).hidden, {"b", "c"})
        self.assertEqual(resolve(rows, 7, 4, compare=True, include_superseded=False).hidden,
                         {"a", "b", "c"})
        self.assertEqual(resolve(rows, include_superseded=False).suppressed_previous, {"c"})

    def test_future_intermediate_revision_cannot_override_later_correction(self):
        rows = chain(event("a"), event("b", 3, 20, "a"), event("c", 5, 1, "b"))
        self.assertEqual(resolve(rows, 4).restored, {"a"})
        self.assertEqual(resolve(rows).hidden, {"a", "b"})
        self.assertEqual(resolve(rows).suppressed_previous, {"c"})
        self.assertEqual(resolve(rows, 22).hidden, {"a", "b"})
        self.assertFalse(resolve(rows, 22).suppressed_previous)

    def test_unlinked_plans_keep_their_current_search_behavior(self):
        self.assertEqual(resolve([event("plan", 1, 80, modality="planned")]), RevisionPlan())
        self.assertEqual(resolve([]), RevisionPlan())

    def test_unlinked_hindsight_uses_instant_not_date_spelling(self):
        rows = [event("same", 6, modality="actual"),
                event("same-z", 6, modality="current"),
                event("early", 6, 1, modality="actual"),
                event("known", 0, 6, modality="actual"),
                event("today", 4, 4, modality="current"),
                event("planned", 2, 80, modality="planned"),
                event("future-plan", 6, 80, modality="planned")]
        rows[1]["effective_at"] = date(6).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        snapshot = prepare_revisions(rows)
        self.assertFalse(snapshot.nodes)
        for source in (rows, snapshot):
            self.assertEqual(resolve(source, 10, 4).hidden, {"same", "same-z", "known", "future-plan"})
            self.assertEqual(resolve(source, 4, 10).hidden, {"same", "same-z", "early", "future-plan"})
            self.assertEqual(resolve(source, 4, 4).hidden,
                             {"same", "same-z", "known", "early", "future-plan"})
            self.assertFalse(resolve(source, 6, 6).hidden)
            self.assertEqual(resolve(source, 10, 4, compare=True), resolve(source, 10, 4))
            self.assertEqual(resolve_revisions(source, knowledge_cutoff="oops",
                             effective_date=date(2)).hidden, {r["memory_id"] for r in rows})

    def test_unlinked_invalid_dates_are_isolated(self):
        rows = [event("good", modality="actual")]
        for i, value in enumerate(("bad", None, "", "2026-06-01T01:00+08:65",
                                   "2026-06-01T01:00:00.1234567Z")):
            for k in ("recorded_at", "effective_at"):
                row = event(k+str(i), modality="planned" if i % 2 else "current")
                row[k] = value
                rows.append(row)
        self.assertEqual(resolve(rows).hidden, {r["memory_id"] for r in rows[1:]})

    def test_unlinked_timeline_matches_direct_visibility_with_ties(self):
        rng = random.Random(495)
        inputs = [(str(i), rng.randint(-2, 10), rng.randint(-2, 10),
                   rng.choice(("planned", "actual", "current", "reported", "historical")))
                  for i in range(500)]
        rows = [event(mid, rec, start, modality=modality)
                for mid, rec, start, modality in inputs]
        for row in rows:
            if rng.randrange(2):
                t = datetime.fromisoformat(row["recorded_at"])
                row["recorded_at"] = t.astimezone(timezone.utc).isoformat()
        rng.shuffle(rows)
        snapshot = prepare_revisions(rows)
        for k in range(-3, 12):
            for v in range(-3, 12):
                expected = {mid for mid, rec, start, modality in inputs
                            if rec > k or (rec if modality == "planned" else start) > v}
                self.assertEqual(resolve(snapshot, k, v).hidden, expected)

    def test_ordinary_current_checks_only_logarithmically_many_points(self):
        # Bound inspections instead of relying on the scheduler or wall time.
        seen = []

        class Counter(tuple):
            def __getitem__(self, index):
                seen.append(index)
                return tuple.__getitem__(self, index)

            def __iter__(self):
                raise AssertionError("a hot lookup must not walk every point")

        index = prepare_revisions(event(str(i), i, modality="actual") for i in range(4096))
        cold = index.coincident
        fast = index._replace(coincident=cold._replace(times=Counter(cold.times)))
        self.assertEqual(resolve(fast, 4095), RevisionPlan())
        self.assertLessEqual(len(seen), 13)

    def test_standalone_superseded_is_not_revived_by_a_snapshot(self):
        rows = [event("loser", status="superseded", valid_to=date(5)),
                event("merged", status="superseded")]
        self.assertEqual(resolve(rows, 3).hidden, {"loser", "merged"})
        self.assertEqual(resolve(rows).hidden, {"loser", "merged"})
        self.assertEqual(resolve(rows, 3, compare=True).hidden, {"loser"})
        self.assertEqual(resolve(rows, compare=True).historical, {"loser", "merged"})

    def test_expiry_does_not_resurrect_ancestors(self):
        rows = chain(event("a"), event("b", 1, 2, "a", valid_to=date(3)))
        self.assertEqual(resolve(rows, 2).hidden, {"a"})
        self.assertEqual(resolve(rows, 3).hidden, {"a", "b"})
        self.assertEqual(resolve(rows, 3, compare=True).historical, {"a", "b"})

    def test_withdrawal_is_effective_at_its_own_boundary(self):
        rows = chain(event("a"), event("stop", 2, 3, "a", status="withdrawn"))
        self.assertEqual(resolve(rows, 2).restored, {"a"})
        self.assertEqual(resolve(rows, 3).hidden, {"a", "stop"})
        self.assertEqual(resolve(rows, 3, compare=True).hidden, {"stop"})

    def test_deleted_child_never_restores_old_value(self):
        for erased in [{"status": "deleted"}, {"deleted_at": date(8)}, {"deleted_at": ""}]:
            rows = chain(event("a"), event("b", 1, 2, "a", **erased))
            self.assertEqual(resolve(rows).hidden, {"a", "b"})
            self.assertEqual(resolve(rows[:1]).hidden, {"a"})

    def test_deleted_parent_omits_the_link_but_not_a_standalone_revision(self):
        rows = [event("a", deleted_at=date(3)), event("b", 2, 2, "a")]
        self.assertEqual(resolve(rows).hidden, {"a"})
        self.assertEqual(resolve(rows).suppressed_previous, {"b"})

    def test_parallel_branches_have_no_winner_or_lexical_tie_break(self):
        rows = chain(event("r"), event("a", 3, 3, "r"), event("b", 4, 3, "r"),
                     event("c", 6, 7, "a"), event("d", 6, 5, "r"))
        self.assertFalse(resolve(rows, 3).conflicts)
        self.assertEqual(resolve(rows, 6).conflicts,
                         {"a": ("b", "d"), "b": ("a", "d"), "d": ("a", "b")})
        self.assertEqual(resolve(rows, 8).conflicts["b"], ("c", "d"))
        self.assertEqual(resolve(rows, 8).hidden, {"r", "a"})
        self.assertEqual(resolve(rows, 8), resolve(reversed(rows), 8))
        # At K=3, d is not yet known. Its date overwritten onto r may
        # not be disclosed in a's inline previous_version.
        self.assertEqual(resolve(rows, 3).suppressed_previous, {"a"})

    def test_orphans_on_secondary_pc_stay_in_their_space(self):
        rows = [event("a", parent="missing"), event("b", parent="missing"),
                event("c", parent="missing", space="other")]
        self.assertEqual(resolve(rows).conflicts, {"a": ("b",), "b": ("a",)})
        self.assertEqual(resolve(rows).suppressed_previous, {"a", "b", "c"})
        self.assertFalse(resolve(rows).hidden)

    def test_foreign_link_does_not_modify_visibility_in_another_space(self):
        rows = [event("a", 2, 12, space="private"), event("b", 2, 2, "a")]
        result = resolve(rows)
        self.assertEqual(result.suppressed_previous, {"b"})
        self.assertFalse(result.hidden)
        self.assertFalse(result.conflicts)

    def test_malformed_and_duplicate_metadata_fail_closed_locally(self):
        rows = [event("bad", status="superseded", valid_to="2026-02-30"),
                event("twice"), event("twice"), event("a", 3, 1, "b"),
                event("b", 3, 2, "a"), event("self", parent="self"),
                event("good", valid_to=date(20))]
        self.assertEqual(resolve(rows).hidden, {"bad", "twice", "a", "b", "self"})
        self.assertIn("good", resolve_revisions(rows, knowledge_cutoff="bad",
                                               effective_date=date(20)).hidden)

    def test_out_of_order_knowledge_is_not_a_valid_chain(self):
        rows = chain(event("a", 4), event("b", 1, 1, "a"))
        self.assertEqual(resolve(rows).hidden, {"a", "b"})

    def test_precision_timezone_and_naive_dates_match_edca(self):
        rows = chain(event("a"), event("b", 1, 1, "a"))
        rows[1]["effective_at"] = rows[0]["valid_to"] = "2026-05-31T17:00:00.000001Z"
        result = resolve_revisions(rows, knowledge_cutoff="2026-06-01T01:00:00",
                                   effective_date=date(1).replace(tzinfo=None))
        self.assertEqual(result.restored, {"a"})
        self.assertEqual(resolve_revisions(rows, knowledge_cutoff=date(1),
                         effective_date="2026-06-01T01:00:00.000001+08:00").hidden, {"a"})

    def test_snapshot_is_immutable_and_transports_agree(self):
        rows = chain(event("a"), event("b", 2, 8, "a"))
        snapshot = prepare_revisions(SimpleNamespace(**e) for e in rows)
        self.assertIs(prepare_revisions(snapshot), snapshot)
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        conn.row_factory = sqlite3.Row
        cols = list(rows[0])
        conn.execute("CREATE TABLE events (" + ", ".join(cols) + ")")
        conn.executemany("INSERT INTO events VALUES (" + ",".join("?" * len(cols)) + ")",
                         [tuple(r[c] for c in cols) for r in rows])
        self.assertEqual(resolve(conn.execute("SELECT * FROM events"), 3), resolve(snapshot, 3))
        rows[0]["status"] = "deleted"
        self.assertEqual(resolve(snapshot, 3).restored, {"a"})
        self.assertNotEqual(resolve(rows, 3), resolve(snapshot, 3))

    def test_deep_revisions_and_bounded_edge_growth(self):
        deep = chain(*(event(str(i), 0, 0, str(i-1) if i else None) for i in range(1600)))
        self.assertEqual(len(resolve(deep).hidden), 1599)
        wide = resolve(event(str(i), parent="root") for i in range(2000))
        self.assertEqual(len(wide.conflicts), 2000)
        self.assertLessEqual(sum(map(len, wide.conflicts.values())), 4000)
        self.assertTrue(all(k in wide.conflicts[p] for k, peers in wide.conflicts.items() for p in peers))

    def test_endpoints_are_half_open_even_for_non_versioned_rows(self):
        only = [event("temp", 0, 1, valid_to=date(3))]
        self.assertEqual(resolve(only, 0).hidden, {"temp"})
        self.assertFalse(resolve(only, 1).hidden)
        self.assertEqual(resolve(only, 3).hidden, {"temp"})
        self.assertEqual(resolve(only, 3, compare=True).historical, {"temp"})
        invalid = [event("bad", 0, 2, valid_to=date(1)),
                   event("zero", 0, 2, valid_to=date(2))]
        self.assertEqual(resolve(invalid, 4, compare=True).hidden, {"bad", "zero"})
        # A backdated correction's materialized end can legitimately precede
        # the date that was originally claimed. Keep what was known at K=4.
        late = chain(event("old", 0, 3), event("change", 5, 1, "old"))
        self.assertEqual(resolve(late, 4).restored, {"old"})
        self.assertEqual(resolve(late, 6, compare=True).historical, {"old"})

    def test_manual_expiry_is_distinct_from_a_replacement_date(self):
        rows = [event("a", status="superseded", valid_to=date(2)),
                event("b", 1, 5, "a")]
        self.assertEqual(resolve(rows, 1).restored, {"a"})
        self.assertEqual(resolve(rows, 3).hidden, {"a", "b"})
        self.assertEqual(resolve(rows, 6).hidden, {"a"})
        self.assertEqual(resolve(rows, 6).suppressed_previous, {"b"})

    def test_retracting_one_branch_does_not_reinstate_a_common_ancestor(self):
        rows = chain(event("old"), event("left", 1, 1, "old"), event("right", 1, 1, "old"),
                     event("cancel", 3, 4, "right", status="revoked"))
        self.assertEqual(set(resolve(rows, 3).conflicts), {"left", "right"})
        settled = resolve(rows, 4)
        self.assertEqual(settled.hidden, {"old", "right", "cancel"})
        self.assertFalse(settled.conflicts)
        self.assertEqual(resolve(rows, 4, compare=True).historical, {"old", "right"})

    def test_same_instant_links_are_causal_but_siblings_are_alternatives(self):
        rows = chain(event("z"), event("y", parent="z"), event("a", parent="y"),
                     event("b", parent="y"))
        plan = resolve(rows, 0)
        self.assertEqual(plan.hidden, {"z", "y"})
        self.assertEqual(plan.conflicts, {"a": ("b",), "b": ("a",)})
        self.assertEqual(resolve(rows, 0, compare=True).historical, {"z", "y"})

    def test_metadata_only_and_per_space_projection(self):
        class MetadataRow(dict):
            def get(self, key):
                if key in ("summary", "verbatim_quote", "vector_json", "previous_version"):
                    raise AssertionError("time projection must not load content")
                return super().get(key)
        a = chain(event("root"), event("one", 1, 3, "root"), event("two", 1, 3, "root"))
        b = chain(event("other", space="b"), event("three", 1, 2, "other", space="b"))
        left = resolve(a, 3)
        right = resolve(b, 3)
        together = resolve(map(MetadataRow, a+b), 3)
        self.assertEqual(together.hidden, left.hidden | right.hidden)
        self.assertEqual(together.conflicts, {**left.conflicts, **right.conflicts})
        self.assertFalse(together.suppressed_previous)
        with self.assertRaises(TypeError):
            together.conflicts["one"] = ()

    def test_missing_content_and_invalid_timestamps_do_not_broaden_visibility(self):
        bad = event("bad", parent="missing")
        bad["recorded_at"] = None
        rows = [bad, event("ok", parent="missing"), event("unknown", status="unknown")]
        result = resolve(rows)
        self.assertEqual(result.hidden, {"bad", "unknown"})
        self.assertEqual(result.suppressed_previous, {"ok"})
        self.assertFalse(result.conflicts)
        for t in (None, [], {}, "2026-02-30T08:20:01", "not-a-date"):
            plan = resolve_revisions(rows, knowledge_cutoff=date(3), effective_date=t)
            self.assertEqual(plan.hidden, {"bad", "unknown", "ok"})
            self.assertFalse(plan.historical | plan.restored)

    def test_later_writes_do_not_change_earlier_answers(self):
        rng = random.Random(44)
        raw = [event("0")]
        for i in range(1, 28):
            raw.append(event(str(i), i, rng.randrange(-3, 30), str(rng.randrange(i))))
        all_versions = prepare_revisions(chain(*raw))
        for k in range(1, len(raw)):
            before = prepare_revisions(chain(*raw[:k+1]))
            known_ids = set(map(str, range(k+1)))
            future_ids = set(map(str, range(k+1, len(raw))))
            for v in (0, k, k+1, 29):
                a = resolve(before, k, v, compare=True)
                b = resolve(all_versions, k, v, compare=True)
                self.assertEqual(a.hidden, b.hidden & known_ids)
                self.assertTrue(future_ids <= b.hidden)
                self.assertEqual(a.historical, b.historical)
                self.assertEqual(a.conflicts, b.conflicts)

    def test_generated_trees_match_direct_history_replay(self):
        # Independent event oracle: neither mutable status nor today's
        # materialized valid_to is an input to the expected state.
        rng = random.Random(812)
        for _ in range(50):
            raw = [event("0")]
            for i in range(1, 20):
                raw.append(event(str(i), i // 2, rng.randrange(-2, 15), str(rng.randrange(i))))
            shuffled = chain(*raw)
            rng.shuffle(shuffled)
            snapshot = prepare_revisions(shuffled)
            for k, v in ((rng.randrange(12), rng.randrange(-2, 15)) for _ in range(24)):
                valid = {e["memory_id"] for e in raw if
                         e["recorded_at"] <= date(k).isoformat() and
                         e["effective_at"] <= date(v).isoformat()}
                wanted = valid.copy()
                for current in valid:
                    while current != "0":
                        current = raw[int(current)]["supersedes_id"]
                        wanted.discard(current)
                plan = resolve(snapshot, k, v)
                self.assertEqual(wanted, {e["memory_id"] for e in raw} - plan.hidden)
                self.assertEqual(set(plan.conflicts), wanted if len(wanted) > 1 else set())
                compare = resolve(snapshot, k, v, compare=True)
                self.assertEqual(compare.historical, valid - wanted)
                self.assertEqual(compare.conflicts, plan.conflicts)


if __name__ == "__main__":
    unittest.main()
