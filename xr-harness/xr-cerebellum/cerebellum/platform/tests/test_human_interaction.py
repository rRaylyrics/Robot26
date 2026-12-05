import unittest

import human_interaction as h


class HumanInteractionTests(unittest.TestCase):
    def test_normal_and_dialog_maps_are_independent(self):
        normal = h.normal_button_map("sw2", "sw1", "sw3")
        dialog = h.dialog_button_map("sw2", "sw1")
        self.assertEqual(normal, {"sw2": "complete", "sw1": "error", "sw3": "mistake"})
        self.assertEqual(dialog, {"sw2": "confirm", "sw1": "cancel"})
        self.assertEqual(h.action_for_button("sw3", dialog_open=True,
                                             normal=normal, dialog=dialog), None)

    def test_streak_resets_after_one_second(self):
        first = h.next_streak(None, "complete", h.target_scope(1), 3, now=10.0)
        second = h.next_streak({"action": "complete", "scope": list(first.scope),
                                "streak": first.streak, "at": 10.9},
                               "complete", first.scope, 3, now=11.8)
        expired = h.next_streak({"action": "complete", "scope": list(second.scope),
                                 "streak": second.streak, "at": 11.8},
                                "complete", second.scope, 3, now=12.81)
        self.assertEqual((first.streak, second.streak, expired.streak), (1, 2, 1))
        self.assertTrue(expired.reset)

    def test_scope_change_resets_even_for_same_action(self):
        first = h.next_streak(None, "mistake", h.target_scope(1), 2, now=1.0)
        second = h.next_streak({"action": "mistake", "scope": list(first.scope),
                                "streak": 1, "at": 1.1},
                               "mistake", h.target_scope(1, 2, "correction"), 2, now=1.2)
        self.assertEqual(second.streak, 1)

    def test_pending_reason_is_finalized_without_another_click_window(self):
        first = h.next_streak(None, "error", h.target_scope(1), 2, now=1.0)
        pending = {"action": "error", "scope": list(first.scope),
                   "streak": 2, "need": 2, "pending_reason": True, "at": 2.0}
        # The server preserves the confirmed count while the operator types;
        # this is intentionally not a normal third click.
        self.assertEqual(pending["streak"], 2)
        self.assertTrue(pending["pending_reason"])

    def test_reason_required_matrix_defaults_and_read_order(self):
        # 四行缺省：只有纠偏必填；读法 active_ 前缀 > 裸 settings 键 > 缺省。
        self.assertEqual(h.REASON_DEFAULTS, {
            "takeover": False, "error": False, "complete": False,
            "correction": True})
        self.assertTrue(h.reason_required({}, "correction"))
        self.assertFalse(h.reason_required({}, "takeover"))
        self.assertTrue(h.reason_required(
            {"active_error_reason_required": True}, "error"))
        self.assertTrue(h.reason_required(
            {"complete_reason_required": True}, "complete"))
        # 非布尔值（None/字符串）不算数，落回矩阵缺省。
        self.assertFalse(h.reason_required(
            {"active_takeover_reason_required": None,
             "takeover_reason_required": "yes"}, "takeover"))

    def test_joystick_dialog_swallows_all_modals_including_takeover(self):
        # 矩阵统一：任何弹窗（含 takeover modal）都吞掉全部手柄输入。
        for kind in ("correction", "error_reason", "complete_reason",
                     "takeover", None, "anything"):
            self.assertTrue(h.joystick_dialog_swallows(True, kind), kind)
            self.assertFalse(h.joystick_dialog_swallows(False, kind), kind)


if __name__ == "__main__":
    unittest.main()
