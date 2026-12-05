"""规则判定头（watcher_type=rules，2026-09 建制）watcher.py 侧单测。

建制事实锁：
- 规则票 = 本地逐拍合成的 ongoing 票（reason 固定、infer_s=0、模型字段
  为 None），与模型票同形状落同一条滑窗管道；归位触发的轮照走收集侧
  既有「触发替换」点换成 complete（home_judge 专项测试管替换语义，
  这里只锁「规则票本身长什么样 + 走哪条道」）；
- _judge_one 规则模式早返合成票：不调模型、不读记忆车道、不落 prompt；
- 规则方案默认判拍节奏 = 0.2s/拍内部采样源码锁（2026-09 v3：节奏不是
  用户/面板参数，保存的 Link 节奏默认在规则方案下静默剥离）；
- server.py 发射链回归锁：规则方案只发射档内 argv——vlm/thinking/
  记忆/纠错/model 系一律不下发；归位判断与判拍节奏照发。
"""

from __future__ import annotations

import re
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # cerebellum/platform
sys.path.insert(0, str(ROOT))

import watcher  # noqa: E402
from watcher.judge_rules_mixin import (  # noqa: E402
    RULES_VOTE_REASON_BOTH,
    RULES_VOTE_REASON_MOTION,
    rules_vote_reason,
)

SNAP = {
    "ts": 12.5, "ts_source": "live",
    "front": "aGVsbG8=",
    "left_ts_unix_ms": 111000, "right_ts_unix_ms": 222000,
}


def _fake_watcher(task_id="run-abc123", home=False, motion=False,
                  active_states=None):
    """_rules_vote/_judge_one 规则早返路径需要的最小 self 替身——只喂这些路
    实际读到的属性（args.task_id、start_time、_judged_text、_plan_view、
    _refresh_runtime_overrides 桩）。模型路径的槽位故意缺席：规则早返若退
    化（真进了模型路径）会立刻 AttributeError 暴露分叉。home/motion 为真
    时挂一个非 None monitor 替身（文案生效度只看在不在场，不驱状态机）。"""
    fake = types.SimpleNamespace(
        args=types.SimpleNamespace(task_id=task_id, watcher_scheme="rules"),
        start_time=1_000_000.0,
        _judged_text=lambda: "贴朝上",
        _plan_view=lambda: {"active": {"index": 0}},
        _refresh_runtime_overrides=lambda: None,
        _rules_mode=lambda: True,
    )
    fake._home_monitor = object() if home else None
    fake._motion_monitor = object() if motion else None
    fake.active_states = active_states
    fake._rules_toggle_actives = lambda: (
        watcher.Watcher._rules_toggle_actives(fake))
    # _judge_one 内部的早返调用是 self._rules_vote(...) ——绑上未绑定方法，
    # 等价由真实实例执行（规则票形状断言由此走真实现）。
    fake._rules_vote = lambda *a, **kw: watcher.Watcher._rules_vote(
        fake, *a, **kw)
    return fake


class RulesVoteShapeTests(unittest.TestCase):
    """watcher.Watcher._rules_vote 的形状/常量锁（用替身实例调未绑定方法）。"""

    def test_rules_vote_shape(self):
        result = watcher.Watcher._rules_vote(
            _fake_watcher(), seq=7, snap=dict(SNAP), triggered_at=1_000_003.25)
        self.assertEqual(result["seq"], 7)
        self.assertEqual(result["state"], "ongoing")
        self.assertEqual(result["states"], ["ongoing"])
        self.assertEqual(result["reason"], watcher.RULES_VOTE_REASON)
        self.assertEqual(result["judge_id"], "run-abc123:link-watcher:0007")
        self.assertEqual(result["infer_s"], 0.0)
        self.assertEqual(result["triggered_ts_unix_ms"], 1_000_003_250)
        # 模型字段恒 None：规则票没有任何模型产物（initial 对照帧不参与）。
        self.assertIsNone(result["initial_ts"])
        self.assertIsNone(result["initial_md5"])
        self.assertIsNone(result["action_match"])
        # 快照指纹照常携带（判定点画面绑定不因无模型而缺席）。
        self.assertEqual(result["snap_ts"], 12.5)
        self.assertEqual(result["snap_ts_source"], "live")
        self.assertTrue(result["snap_md5"])
        self.assertEqual(result["snap_left_ts_unix_ms"], 111000)
        self.assertEqual(result["snap_right_ts_unix_ms"], 222000)
        # plan 派发章照常（换步丢弃语义对规则与 Link 一对一对齐）。
        self.assertIsNotNone(result["step"])
        self.assertEqual(result["target_instruction"], "贴朝上")

    def test_rules_vote_reason_is_home_pending(self):
        # 文案锁：规则票的进行中理由必须含「归位未触发」——泳道面板据此一句
        # 说清为什么还在进行中；改文案要先想排查上的后果。
        self.assertIn("归位未触发", watcher.RULES_VOTE_REASON)

    def test_rules_vote_reason_follows_active_rule_slot(self):
        # F9 文案归位（2026-09-19）：合成票的进行中理由按生效规则槽位措辞——
        # motion-only 与人工辅助+rules run 不再被「归位未触发」误述。
        motion_only = watcher.Watcher._rules_vote(
            _fake_watcher(motion=True), seq=1, snap=dict(SNAP), triggered_at=1.0)
        self.assertEqual(motion_only["reason"], RULES_VOTE_REASON_MOTION)
        self.assertIn("无运动超时未触发", motion_only["reason"])
        both = watcher.Watcher._rules_vote(
            _fake_watcher(home=True, motion=True), seq=1, snap=dict(SNAP),
            triggered_at=1.0)
        self.assertEqual(both["reason"], RULES_VOTE_REASON_BOTH)
        home_only = watcher.Watcher._rules_vote(
            _fake_watcher(home=True), seq=1, snap=dict(SNAP), triggered_at=1.0)
        self.assertEqual(home_only["reason"], watcher.RULES_VOTE_REASON)

    def test_rules_vote_reason_gated_by_state_selection(self):
        # 生效度与两条 tick 弃权门同一口径：motion 开着但 error 未圈 →
        # 该规则不生效，回落 home 默认句（发车门禁已防此组合，裸启动兜底）；
        # home 开着但 complete 未圈且 motion 生效 → motion 句。
        fake = _fake_watcher(motion=True, active_states=("complete",))
        result = watcher.Watcher._rules_vote(
            fake, seq=1, snap=dict(SNAP), triggered_at=1.0)
        self.assertEqual(result["reason"], watcher.RULES_VOTE_REASON)
        fake = _fake_watcher(home=True, motion=True, active_states=("error",))
        result = watcher.Watcher._rules_vote(
            fake, seq=1, snap=dict(SNAP), triggered_at=1.0)
        self.assertEqual(result["reason"], RULES_VOTE_REASON_MOTION)

    def test_rules_vote_reason_function_matrix(self):
        # 取值函数四种组合直通（home 默认句 = 对外兼容锚 RULES_VOTE_REASON）。
        self.assertIs(rules_vote_reason(True, True), RULES_VOTE_REASON_BOTH)
        self.assertIs(rules_vote_reason(False, True), RULES_VOTE_REASON_MOTION)
        self.assertIs(rules_vote_reason(True, False), watcher.RULES_VOTE_REASON)
        self.assertIs(rules_vote_reason(False, False), watcher.RULES_VOTE_REASON)

    def test_rules_default_cadence_one_second(self):
        # 2026-09 v3 建制：节奏不是用户参数——内部固定高频采样 0.2s/拍
        # （「进入归位区 + 连续停留达到判定时长即触发」咬在判定时长内）。
        self.assertAlmostEqual(watcher.RULES_JUDGE_INTERVAL_S, 0.2)

    def test_rules_mode_flag(self):
        self.assertTrue(watcher.Watcher._rules_mode(_fake_watcher()))
        link_fake = _fake_watcher()
        link_fake.args = types.SimpleNamespace(task_id="t", watcher_scheme="link")
        self.assertFalse(watcher.Watcher._rules_mode(link_fake))
        # 老启动器不带 scheme 元数据：缺省按非规则模式（旧行为不变）。
        legacy = _fake_watcher()
        legacy.args = types.SimpleNamespace(task_id="t")
        self.assertFalse(watcher.Watcher._rules_mode(legacy))

    def test_judge_one_early_returns_rules_vote(self):
        """规则模式下 _judge_one 不调模型：替身喂足模型路径必须读的槽位，
        规则早返成立则这些槽丝毫不会被摸（否则 AttributeError 暴露分叉）。"""
        result = watcher.Watcher._judge_one(
            _fake_watcher(), seq=3, snap=dict(SNAP), triggered_at=100.0)
        self.assertEqual(result["seq"], 3)
        self.assertEqual(result["state"], "ongoing")
        self.assertEqual(result["reason"], watcher.RULES_VOTE_REASON)
        self.assertEqual(result["infer_s"], 0.0)


class RulesMainAndArgvTests(unittest.TestCase):
    """main()/server 发射链源码锁——直接跑 main 会进入网络主循环，锁关键
    分叉点在源码中的存在与门控关系（与家规 LaunchArgvRegressionTests 同款）。"""

    def test_rules_mode_skips_vlm_errors_in_main(self):
        # 拆分后锚点随实现走：规则分叉点在判定车道模块，CLI 分叉点在 main.py。
        rules_text = (ROOT / "watcher" / "judge_rules_mixin.py").read_text(encoding="utf-8")
        # 规则方案豁免「判定模型接入缺失」argparse error（rules_mode 分叉点）。
        self.assertIn("rules_mode", rules_text)
        self.assertIn('== "rules"', rules_text)
        main_text = (ROOT / "watcher" / "main.py").read_text(encoding="utf-8")
        self.assertIn('args.judge_interval_s = RULES_JUDGE_INTERVAL_S', main_text)

    def test_rules_argv_regression_in_server_launcher(self):
        """发射链回归锁（规则头档外键随规则方案不发射；归位判断、
        判定节奏、滑窗确认、停机权与 Link 完全同管道发射）。argv 打包区
        2026-11 起下沉到 launch/providers/watcher/automatic.py，锚点随之走。"""
        text = (ROOT / "launch" / "providers" / "watcher" /
                "automatic.py").read_text(encoding="utf-8")
        self.assertIn('rules_head = watcher_type == "rules"', text)
        # --watcher-scheme 无论 scheme 必带（runner 自家身份元数据）。
        self.assertIn('"--watcher-scheme", watcher_scheme or "link"', text)
        # 模型系 argv 全部挂 rules_head 门控（逐条锁原位）。记忆节奏/记忆端点
        # 键已随进程内车道退役（2026-10）：观察节奏走 monitor_params、长期周期
        # 走 monitor_cmd、memory_vlm_* 不再下发 watcher——锚点相应退役。
        for anchor in (
            'if ctx.judge_initial_frame is not None and not rules_head:',
            'if ctx.frames_on and not rules_head:',
            'if ctx.long_memory_bridge and not rules_head:',
        ):
            self.assertIn(anchor, text, f"argv 门控锚点缺失：{anchor}")
        # vlm 三件套 + judge thinking 在外层 ``if not rules_head:`` 打包块内：
        # 块头必须排在发射行之前，且之间没有跳出同一块的直接上级（同列缩进的
        # 顶层 if/for 一旦插入说明打包区重构了）。2026-10 车道退役后思考轴
        # 只剩 judge（thinking_judge 恒双极显式）。
        block_head = text.index("if not rules_head:\n        if ctx.vlm_base_url:")
        for emission in ('watcher_cmd += ["--vlm-base-url", ctx.vlm_base_url]',
                         'watcher_cmd += ["--vlm-model", ctx.vlm_model]',
                         'watcher_cmd += ["--vlm-api-key", ctx.vlm_api_key]',
                         'watcher_cmd += ["--thinking"]',
                         'watcher_cmd += ["--thinking-judge" if ctx.thinking_judge'):
            idx = text.index(emission)
            self.assertGreater(idx, block_head,
                               f"{emission} 必须在 not rules_head 打包块之后")
        # prompt/frame 落盘目录：规则头没有模型 prompt 可落，不下发。
        self.assertIn('if not rules_head:\n        watcher_cmd += ["--judge-prompt-dir"',
                      text)
        # 与 Link 同管道发射的档内 argv（对规则一样发）。
        for emission in ('watcher_cmd += ["--judge-interval-s"',
                         'watcher_cmd += ["--confirm-n", str(int(ctx.eff_link_confirm_n))]',
                         'watcher_cmd += ["--confirm-window", str(int(ctx.eff_link_confirm_window))]',
                         'watcher_cmd += ["--home-judge",',
                         '"--home-judge-tolerance-deg"',
                         'f"--home-judge-settle-s={float(ctx.home_judge_settle_s):g}"',
                         # 无运动判失败（2026-10）：开关 + 等号形式判定时长。
                         '"--motion-judge",',
                         'f"--motion-judge-timeout-s={float(ctx.motion_judge_timeout_s):g}"',
                         'watcher_cmd += ["--enforce-stop" if ctx.enforce_stop else "--no-enforce-stop"]'):
            self.assertIn(emission, text, f"档内 argv 发射缺失：{emission}")
        # 归位判断 argv 无条件发射（禁止它被 rules_head 门控误收编）——
        # 锚定发射块头上一行条件语句只由 home_judge_enabled 决定。
        self.assertIn('if ctx.home_judge_enabled:', text)
        hj_idx = text.index('watcher_cmd += ["--home-judge",')
        hj_gate = text[text.rindex("if ", 0, hj_idx):hj_idx]
        self.assertNotIn('rules_head', hj_gate)
        # 无运动判失败 argv 同理只由 motion_judge_enabled 决定（不被 rules_head
        # 门控收编——开关显式开着的规则 run 必须拿到 flag）。
        self.assertIn('if ctx.motion_judge_enabled:', text)
        mj_idx = text.index('"--motion-judge",')
        mj_gate = text[text.rindex("if ", 0, mj_idx):mj_idx]
        self.assertNotIn('rules_head', mj_gate)
        # env 旁路修复（F3）：未启用同样显式下发 --no-motion-judge——请求是
        # 唯一事实源，watcher 侧开关不读 env。
        self.assertIn('watcher_cmd += ["--no-motion-judge"]', text)


if __name__ == "__main__":
    unittest.main()
