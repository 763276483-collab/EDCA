"""Offline checks for scaled, offset Skydive captures. All transports are fakes."""

import json
import unittest
from unittest.mock import Mock, patch

from core.desktop_assistant.skydive_model import SkydiveModelClient, SkydiveModelConfig
from core.desktop_assistant.skydive_planner import (
    build_planner_system_prompt, build_planner_user_prompt, validate_planned_step,
)
from core.desktop_assistant.skydive_policy import SkydivePolicyGate


# Original 2160 x 1440 physical pixels on a monitor left of the primary.
WINDOW = dict(left=-2400, top=80, right=-240, bottom=1520)


class TestSkydiveVisionCoordinates(unittest.TestCase):
    def test_planner_uses_original_window_and_uia_absolute_pixels(self):
        prompt = build_planner_system_prompt()
        self.assertIn("绝对物理像素", prompt)
        self.assertIn("left <= x < right", prompt)
        message = build_planner_user_prompt("移到目标", {"window_rect": WINDOW}, has_screenshot=True)
        self.assertIn("[-2400, 80, -240, 1520]", message)
        ctrl = dict(control_id="c1", rect=dict(left=-1950, top=90, right=-1850, bottom=120))
        step, err = validate_planned_step(
            dict(op="move_cursor", control_id="c1", x=0, y=0), [ctrl], WINDOW,
        )
        self.assertEqual(err, "ok")
        self.assertEqual((step["x"], step["y"]), (-1900, 105))
        ctrl["rect"]["left"] = 10
        ctrl["rect"]["right"] = 50
        self.assertIsNone(validate_planned_step(dict(op="click", control_id="c1"), [ctrl], WINDOW)[0])

    def test_markers_hold_exact_edge_pixels_without_authorizing_clicks(self):
        for x, y in [(-2400, 80), (-241, 1519), (-685, 98)]:
            with self.subTest(x=x, y=y):
                step, err = validate_planned_step(dict(op="click", x=x, y=y), [], WINDOW)
                self.assertEqual(err, "ok")
                ctrl = step["control"]
                box = ctrl["rect"]
                self.assertTrue(-2400 <= box["left"] < box["right"] <= -240)
                self.assertTrue(80 <= box["top"] < box["bottom"] <= 1520)
                self.assertEqual(x, (box["left"] + box["right"]) // 2)
                self.assertEqual(y, (box["top"] + box["bottom"]) // 2)
                self.assertEqual(ctrl["source"], "vision_candidate")
                self.assertEqual(SkydivePolicyGate().evaluate_control_action("click", ctrl)[0], "annotate_only")

    def test_raw_targets_and_scroll_reject_outside_and_malformed_coordinates(self):
        for op in ("move_cursor", "click", "click_and_type", "annotate", "scroll"):
            for x, y in [
                (-2401, 110), (-240, 110), (-800, 79), (-800, 1520), (40, 30),
                (float("nan"), 200), (-800, float("inf")), (float("-inf"), 200),
                (-240.9, 200), (-250, True), (10**400, 200),
            ]:
                with self.subTest(op=op, x=x, y=y):
                    step, _ = validate_planned_step(dict(op=op, x=x, y=y, text="示例"), [], WINDOW)
                    self.assertIsNone(step)
        step, err = validate_planned_step({"op": "scroll"}, [], WINDOW)
        self.assertEqual(err, "ok")
        self.assertEqual((step["x"], step["y"]), (-1320, 800))
        self.assertIsNone(step["control"])

    def test_both_vision_models_receive_same_bounds_and_filter_malformed_boxes(self):
        valid = dict(label="目标", role="button", rect=dict(left=-300, top=80, right=-240, bottom=110))
        invalid = [
            {"rect": dict(WINDOW, left=-2401)}, {"rect": dict(WINDOW, top=79)},
            {"rect": dict(WINDOW, right=-239)}, {"rect": dict(WINDOW, bottom=1521)},
            {"rect": dict(WINDOW, right=-2400)}, {"rect": dict(WINDOW, left=float("nan"))},
            {"rect": dict(WINDOW, bottom=float("inf"))}, {}, None,
        ]
        req = dict(target_hint="目标", capture=dict(rect=WINDOW, width=1080, height=720))
        results = invalid + [valid]
        fake_http = Mock(return_value={"choices": [{"message": {"content": json.dumps(results)}}]})
        secrets = Mock()
        secrets.get_key.return_value = ("", None)
        http_model = SkydiveModelClient(
            SkydiveModelConfig(provider="openai_compatible", base_url="http://127.0.0.1:1/v1", model="fake"),
            secret_store=secrets, http_requester=fake_http,
        )
        codex_model = SkydiveModelClient(SkydiveModelConfig(provider="codex"))
        fake_turn = Mock(return_value={"ok": True, "text": json.dumps({"candidates": results})})
        with patch.object(codex_model, "supports_vision", return_value=True), \
                patch.object(codex_model._codex_bridge, "run_turn", fake_turn), \
                patch("core.desktop_assistant.skydive_model.capture_to_png_bytes", return_value=b"fake"):
            for client in (http_model, codex_model):
                self.assertEqual(client.locate_vision_target(req), [valid])
                for bounds in (None, {}, dict(WINDOW, bottom=80), dict(WINDOW, left=float("inf"))):
                    self.assertEqual(client.locate_vision_target(dict(req, capture=dict(rect=bounds))), [])
        fake_turn.assert_called_once()
        fake_http.assert_called_once()
        prompt = fake_turn.call_args.args[0]
        self.assertEqual(fake_http.call_args.args[1]["messages"][1]["content"][0]["text"], prompt)
        self.assertIn("[-2400, 80, -240, 1520]", prompt)
        self.assertIn("absolute screen pixel", prompt)
        self.assertIn("exclusive right/bottom", prompt)


if __name__ == "__main__":
    unittest.main()
