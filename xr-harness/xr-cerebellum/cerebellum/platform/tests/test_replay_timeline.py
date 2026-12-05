"""replay_timeline 纯构建器单测（回放时间线三轨道组装规则护航）。

本文件零 IO：所有输入都是手工构造的事件/锚点 dict。集成面（run 目录 + 录制包
夹具 → recordings._recording_timeline）在 tests/test_recordings.py 增补，此处
只钉死三件事：
1. 指令切分边界链：judge 派发时刻 → task_step 邮件 → 台账累加 → 无边界退化
   （start=end=started 的诚实零宽），verdict/corrections 按 id 对齐；
2. watcher 时间戳五级兜底链（triggered → ts_unix_ms → 行首 ts 秒 → 同 seq
   judge 反查 → started_ms）+ mistake 无 state 回填 + 按 at_ms 排序；
3. takeover 会话聚合（fork/scrub 聚合/终局）与模型段补区间、watcher-only run
   与 manual 方案 run 的退化分支。
"""
import sys
import unittest
from pathlib import Path

PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

import replay_timeline  # noqa: E402


def _takeover_event(ts_ms, name, **fields):
    """按 server._takeover_audit_event 的落盘形状造一行接管审计事件。"""
    return {"schema_version": 1, "timestamp_unix_ms": ts_ms,
            "task_id": "run-x", "event": name, **fields}


class InstructionTrackTests(unittest.TestCase):
    """instructions 轨道：多步边界三级来源 + 台账对齐 + 无边界退化。"""

    def _track(self, **overrides):
        run_meta = {"started_at": 1000.0, "ended_at": 1100.0,
                    "instructions": ["抓取香蕉", "放入白筐", "按响蜂鸣"],
                    **overrides.pop("run_meta", {})}
        watchers = overrides.pop("watchers", [])
        return replay_timeline.build_instruction_track(
            run_meta, 1000000, 1100000, watchers,
            overrides.pop("step_mails", []), overrides.pop("result_steps", None),
            overrides.pop("single_verdict", None),
            overrides.pop("human_end", None))

    def test_judge_boundaries_win_over_mail(self):
        # 判定派发时刻是最准的边界：step2 起点取首条 step==2 的 judge，而不是
        # task_step(completed_step==1) 邮件时刻；end_k = start_{k+1} 优先于邮件。
        # 第 1 步恒从 run 起点开始——指令先于动作：首拍的采集/推理已经在执行
        # 这条指令（旧规则挂首条判定时刻，判定节拍 ~3s，指令块凭空缺开头）。
        # 第三步无任何边界信息（run 结束都没推进到它）：折叠到 hi 落成零宽；
        # 最后一个有真实边界的步（step2）吃剩余时间轴——run-3daef1b74e32
        # 事故语义：跑到一半的步不被未执行步吞掉。
        watchers = [
            {"phase": "watcher_judge", "step": 1, "at_ms": 1001000},
            {"phase": "watcher_judge", "step": 2, "at_ms": 1008000},
            {"phase": "watcher_judge", "step": 2, "at_ms": 1009000},  # 非首条不算
        ]
        mails = [{"completed_step": 1, "ts_unix_ms": 1007000}]
        items = self._track(watchers=watchers, step_mails=mails)
        self.assertEqual([(i["start_ms"], i["end_ms"]) for i in items],
                         [(1000000, 1008000), (1008000, 1100000),
                          (1100000, 1100000)])
        self.assertEqual(items[2]["end_ms"], 1100000)

    def test_mail_and_ledger_fallbacks(self):
        # 无 judge：第 2/3 步起点走 task_step 邮件；最后一步终点走自身邮件。
        mails = [{"completed_step": 1, "ts_unix_ms": 1005000},
                 {"completed_step": 2, "ts_unix_ms": 1007000}]
        items = self._track(step_mails=mails)
        self.assertEqual([(i["start_ms"], i["end_ms"]) for i in items],
                         [(1000000, 1005000), (1005000, 1007000),
                          (1007000, 1100000)])

    def test_ledger_cumulative_and_verdict_alignment(self):
        # 判定与邮件全缺：台账 elapsed_s 累加重建边界；verdict/corrections 按
        # id（=index+1）对齐，缺 corrections 的步为 null。
        steps = [{"id": 1, "instruction": "抓取香蕉", "verdict": "complete",
                  "elapsed_s": 6.5, "corrections": 1},
                 {"id": 2, "instruction": "放入白筐", "verdict": "error",
                  "elapsed_s": 2.5, "corrections": 0},
                 {"id": 3, "instruction": "按响蜂鸣", "verdict": "incomplete"}]
        items = self._track(result_steps=steps)
        self.assertEqual([(i["start_ms"], i["end_ms"]) for i in items],
                         [(1000000, 1006500), (1006500, 1009000),
                          (1009000, 1100000)])
        self.assertEqual([i["verdict"] for i in items],
                         ["complete", "error", "incomplete"])
        self.assertEqual([i["corrections"] for i in items], [1, 0, None])

    def test_human_confirm_boundaries_recover_multi_step(self):
        # 人工判定多步 run：三源全空（watcher 判定不带 step、无 task_step 邮件、
        # 台账 steps 空）——只有 events.jsonl 派生的人确认时刻 human_end 是真
        # 边界。第 k 步确认 = 第 k 步结束 = 第 k+1 步开始；最后一步终点取自身
        # 确认（比 hi 更准）。修复前：run-5c1c652cfc16 六步只剩第 1 步一整块、
        # 2..N 塌成终点零宽。
        human_end = {1: 1012100, 2: 1028400, 3: 1055600}
        items = self._track(human_end=human_end)
        self.assertEqual([(i["start_ms"], i["end_ms"]) for i in items],
                         [(1000000, 1012100), (1012100, 1028400),
                          (1028400, 1055600)])
        self.assertEqual(items[2]["end_ms"], 1055600)

    def test_human_confirm_falls_after_judge_and_mail(self):
        # 优先级：judge > task_step 邮件 > 人工确认。模型 run 的 judge 边界
        # 恒先行命中，events.jsonl 的人工确认只在 judge/邮件双空时兜底，
        # 不影响既有模型 run 的边界。
        watchers = [{"phase": "watcher_judge", "step": 2, "at_ms": 1009000}]
        mails = [{"completed_step": 1, "ts_unix_ms": 1012000}]
        items = self._track(watchers=watchers, step_mails=mails,
                            human_end={1: 1012100})
        # step2 起点取 judge(1009000)，而非邮件/人工确认
        self.assertEqual(items[1]["start_ms"], 1009000)

    def test_human_judge_step_ends_parser(self):
        # events.jsonl → {step: end_ms}：只收 confirmed 的 complete/error，
        # mistake（走纠偏不推进）/非确认/无 step/非判定事件不收；同 step 多次
        # 确认取最后一条（终态推进）。
        events = [
            {"kind": "input.judgment", "at": 1012.1,
             "data": {"action": "complete", "confirmed": True, "step": 1}},
            {"kind": "input.judgment", "at": 1012.3,
             "data": {"action": "complete", "confirmed": False, "step": 1}},
            {"kind": "input.judgment", "at": 1014.0,
             "data": {"action": "mistake", "confirmed": True, "step": 2}},
            {"kind": "input.judgment", "at": 1028.0,
             "data": {"action": "complete", "confirmed": True, "step": 2}},
            {"kind": "input.judgment", "at": 1050.0,
             "data": {"action": "error", "confirmed": True, "step": 3}},
            {"kind": "ui.button", "at": 1100.0,
             "data": {"confirmed": True, "step": 4}},
            {"kind": "input.judgment", "at": 1060.0,
             "data": {"action": "complete", "confirmed": True, "step": 2}},
        ]
        self.assertEqual(replay_timeline._human_judge_step_ends(events),
                         {1: 1012100, 2: 1060000, 3: 1050000})

    def test_no_boundary_first_step_spans_rest(self):
        # 完全无边界信息（无任何推进证据）：第 1 步诚实吃掉整段
        # （观测证据只有「从它开始」）；后续步折叠到 hi 落成零宽标记，
        # 不编造中间切分，也不回咬第 1 步。
        items = self._track()
        self.assertEqual([(i["start_ms"], i["end_ms"]) for i in items],
                         [(1000000, 1100000), (1100000, 1100000),
                          (1100000, 1100000)])

    def test_out_of_range_boundaries_clamped_into_run_window(self):
        # 乱序边界防御钳制（时钟回拨/手写日志）：judge 派发晚于 ended（越上界）、
        # task_step 邮件早于 started（越下界）同时出现，输出的 start/end 必须
        # 全部钳回 [started, ended] 且 end>=start，最多压成零宽、绝不倒挂。
        # 另加一条首步 judge 早于 started：单调归一会抬升所有非首步低起点，
        # max(started_ms,·) 起点侧分支只有首步低 judge 才真正打得到。
        watchers = [
            {"phase": "watcher_judge", "step": 1, "at_ms": 950000},  # < started
            {"phase": "watcher_judge", "step": 2, "at_ms": 1200000},  # > ended
        ]
        mails = [{"completed_step": 3, "ts_unix_ms": 900000}]  # < started
        items = self._track(watchers=watchers, step_mails=mails)
        for item in items:
            self.assertGreaterEqual(item["start_ms"], 1000000, item)
            self.assertLessEqual(item["end_ms"], 1100000, item)
            self.assertGreaterEqual(item["end_ms"], item["start_ms"], item)
        # 越界 judge 压成零宽贴 ended、低 judge/低邮件被抬回窗口内。
        self.assertEqual([(i["start_ms"], i["end_ms"]) for i in items],
                         [(1000000, 1100000), (1100000, 1100000),
                          (1100000, 1100000)])

    def test_single_block_uses_instruction_task_detail_chain(self):
        # 非清单 run：单块文本 = instruction → task → detail 首个非空，整段
        # [started, ended]；verdict 用终局邮件顶层 verdict 兜底。
        items = self._track(run_meta={"instructions": None, "instruction": "",
                                      "task": "水果分拣", "detail": "x"},
                            single_verdict="complete")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "水果分拣")
        self.assertEqual((items[0]["start_ms"], items[0]["end_ms"]),
                         (1000000, 1100000))
        self.assertEqual(items[0]["verdict"], "complete")
        self.assertIsNone(items[0]["corrections"])

    def test_missing_started_ms_yields_empty_track(self):
        # run.json 缺失/损坏：无区间锚点，诚实空轨道（不产生伪边界）。
        self.assertEqual(replay_timeline.build_instruction_track(
            {}, None, None, [], [], None), [])


class WatcherTrackTests(unittest.TestCase):
    """watchers 轨道：五级时间戳兜底链 + 词表过滤 + 契约键全量。"""

    def test_takeover_provenance_passthrough(self):
        # 接管等效判定底稿：事件带 triggered_by=takeover → 轨道点透传；普通
        # 判定与老日志 → null（前端按此标「接管触发」）。
        events = replay_timeline.parse_jsonl([
            '{"phase": "watcher_judge", "seq": 1, "state": "mistake",'
            ' "reason": "接管触发", "judge": "human_assist",'
            ' "triggered_by": "takeover", "triggered_ts_unix_ms": 1000100}',
            '{"phase": "watcher_judge", "seq": 2, "state": "mistake",'
            ' "reason": "抓空", "judge": "human_assist",'
            ' "triggered_ts_unix_ms": 1000200}',
        ])
        items = replay_timeline.build_watcher_track(events, 1000000)
        self.assertEqual(items[0]["triggered_by"], "takeover")
        self.assertIsNone(items[1]["triggered_by"])

    def test_failure_diversion_takeover_passthrough(self):
        # 失败转接管底稿（verdict_mixin：确认 error 未停机，已请求人工接管）：
        # watcher_stop takeover=true → 轨道点 takeover=True；普通终局停机行与
        # 老日志 → None（前端据此区分「失败转接管」与「影子模式/正常停机」，
        # 与 live 事件流的「转接管」同一字段）。
        events = replay_timeline.parse_jsonl([
            '{"phase": "watcher_stop", "seq": 5, "state": "error",'
            ' "count": 2, "need": 2, "reason": "抓取失败", "enforced": false,'
            ' "takeover": true, "triggered_ts_unix_ms": 1000500}',
            '{"phase": "watcher_stop", "seq": 9, "state": "complete",'
            ' "count": 2, "need": 2, "reason": "已完成", "enforced": true,'
            ' "triggered_ts_unix_ms": 1000900}',
        ])
        items = replay_timeline.build_watcher_track(events, 1000000)
        self.assertIs(items[0]["takeover"], True)
        self.assertIsNone(items[1]["takeover"])
        self.assertIs(items[0]["enforced"], False)
        self.assertIs(items[1]["enforced"], True)

    def test_timestamp_fallback_chain(self):
        events = replay_timeline.parse_jsonl([
            "not-json-at-all",  # 判定头 stdout 混杂行：跳过
            '{"phase": "watcher_judge", "seq": 3, "state": "ongoing",'
            ' "reason": "靠近", "triggered_ts_unix_ms": 1003000}',
            # 无任何时钟、但同 seq=3：反查 judge 派发时刻。
            '{"phase": "watcher_mistake", "seq": 3, "mistake_reason": "抓空"}',
            # human_watcher 的 log() 前置 float 秒 → ×1000。
            '{"ts": 1002.5, "phase": "watcher_candidate", "state": "complete",'
            ' "count": 1, "need": 2}',
            # 兼容假名 ts_unix_ms 直读。
            '{"phase": "watcher_correction_done", "ts_unix_ms": 1001000,'
            ' "resolved": true, "note": "complete"}',
            # 完全无钟的旧 guard 事件：F4 起不再落 started_ms——at_ms=None，
            # 排序垫底，前端单独成列（新 guard_v4 事件已自带 triggered_ts）。
            '{"phase": "watcher_stop", "state": "error", "count": 2, "need": 2,'
            ' "enforced": true}',
            '{"phase": "judge_shed", "reason": "no_snapshot"}',  # 词表外不收
        ])
        items = replay_timeline.build_watcher_track(events, 1000000)
        self.assertEqual([item["phase"] for item in items], [
            "watcher_correction_done", "watcher_candidate",
            "watcher_judge", "watcher_mistake", "watcher_stop"])  # 升序,无钟垫底
        by_phase = {item["phase"]: item for item in items}
        self.assertEqual(by_phase["watcher_judge"]["at_ms"], 1003000)
        self.assertEqual(by_phase["watcher_judge"]["judge_frame"], "seq0003")
        self.assertIsNone(by_phase["watcher_judge"]["output"])  # 老日志无 output
        self.assertEqual(by_phase["watcher_mistake"]["at_ms"], 1003000)  # seq 反查
        self.assertEqual(by_phase["watcher_mistake"]["state"], "mistake")  # 回填
        self.assertEqual(by_phase["watcher_mistake"]["reason"], "抓空")
        self.assertEqual(by_phase["watcher_candidate"]["at_ms"], 1002500)
        self.assertIsNone(by_phase["watcher_stop"]["at_ms"])  # F4: 时刻未知
        self.assertEqual(by_phase["watcher_stop"]["count"], 2)
        self.assertTrue(by_phase["watcher_stop"]["enforced"])
        self.assertTrue(by_phase["watcher_correction_done"]["resolved"])

    def test_structured_output_passthrough_and_full_key_shape(self):
        # watcher.py 扩展后的新 run：judge 行带 output 子对象，原样透传；契约
        # 键全量出现（缺失置 null），前端免存在性分叉。
        events = [{"phase": "watcher_judge", "seq": 12, "state": "ongoing",
                   "reason": "观察中", "triggered_ts_unix_ms": 1001500,
                   "infer_s": 1.8, "finish": "stop", "snap_md5": "ab12cd34",
                   "judge": "model",
                   "output": {"named_objects_located": "香蕉、白筐",
                              "current_held_object": "香蕉",
                              "outside_target_count": 0,
                              "direct_placement_evidence": True}},
                  {"phase": "watcher_judge", "seq": 13, "state": "complete",
                   "reason": "人工判定", "judge": "human_assist",
                   "triggered_ts_unix_ms": 1002500}]
        items = replay_timeline.build_watcher_track(events, 1000000)
        item = items[0]
        self.assertEqual(item["judge_frame"], "seq0012")
        self.assertEqual(item["judge"], "model")
        self.assertEqual(items[1]["judge"], "human_assist")  # 人工判定菱形渲染的依据
        self.assertEqual(item["output"]["named_objects_located"], "香蕉、白筐")
        self.assertTrue(item["output"]["direct_placement_evidence"])
        self.assertEqual(item["infer_s"], 1.8)
        self.assertEqual(item["snap_md5"], "ab12cd34")
        self.assertEqual(
            set(item), {"at_ms", "state", "judge", "triggered_by", "takeover",
                        "phase", "reason", "instruction",
                        "seq", "step", "episode", "depth", "count", "need",
                        "enforced", "note", "resolved", "infer_s", "finish",
                        "snap_md5", "snap_ts_unix_ms", "snap_ts_source",
                        "false_positive", "cancelled_action",
                        "cancelled_at_unix_ms", "confirmed_at_unix_ms",
                        "video_frame",
                        "video_binding", "binding_skew_ms", "output",
                        "initial_ts_unix_ms", "initial_video_frame",
                        "initial_video_binding", "initial_binding_skew_ms",
                        "prev_ts_unix_ms", "prev_video_frame",
                        "prev_video_binding", "prev_binding_skew_ms",
                        "judge_frame",
                        # 2026-09 加性：判定帧自己的三视角配对（watcher 早就
                        # 落行 snap_left/right_ts_unix_ms，此前无消费者）。
                        "snap_left_ts_unix_ms", "snap_right_ts_unix_ms",
                        "pair_skew_ms"})
        # 普通判定不挂底稿溯源键的值（null）——仅接管等效判定触发时标 takeover。
        self.assertIsNone(item["triggered_by"])
        for key in ("instruction", "step", "episode", "depth", "count", "need",
                    "enforced", "note", "resolved"):
            self.assertIsNone(item[key], key)
        # 无 samples / 无 snap_ts：绑定档为 none，不猜帧。
        self.assertIsNone(item["snap_ts_unix_ms"])
        self.assertIsNone(item["video_frame"])
        self.assertEqual(item["video_binding"], "none")
        self.assertIsNone(item["binding_skew_ms"])

    def test_judge_frame_three_view_pairing_is_surfaced(self):
        # 2026-09：watcher 早就把 snap_left/right_ts_unix_ms 落进判定行
        # （judge_one_mixin 的注释写着「帧级绑定时前摄键不够用」），但没有任何
        # 消费者——「这次判定看到的左右腕是不是旧帧」在回看里无从判断。现在
        # 随行下发，并给出与 front 的配对偏差（与录制样本的配对口径同源）。
        events = [{"phase": "watcher_judge", "seq": 7, "state": "ongoing",
                   "triggered_ts_unix_ms": 1001500,
                   "snap_ts": 1001.5, "snap_md5": "ab12cd34",
                   "snap_left_ts_unix_ms": 1001488,
                   "snap_right_ts_unix_ms": 1001543}]
        item = replay_timeline.build_watcher_track(events, 1000000)[0]
        self.assertEqual(item["snap_left_ts_unix_ms"], 1001488)
        self.assertEqual(item["snap_right_ts_unix_ms"], 1001543)
        # |1001488−1001500| = 12，|1001543−1001500| = 43 → 取大者。
        self.assertEqual(item["pair_skew_ms"], 43)

    def test_judge_frame_pairing_absent_in_old_logs(self):
        # 老日志缺键 / watcher 写 0（无该路头戳）→ 三键全 None，不伪报 0
        # （0 会被读成「完美对齐」）。
        events = [{"phase": "watcher_judge", "seq": 8, "state": "ongoing",
                   "triggered_ts_unix_ms": 1001500, "snap_ts": 1001.5,
                   "snap_left_ts_unix_ms": 0, "snap_right_ts_unix_ms": 0}]
        item = replay_timeline.build_watcher_track(events, 1000000)[0]
        self.assertIsNone(item["snap_left_ts_unix_ms"])
        self.assertIsNone(item["snap_right_ts_unix_ms"])
        self.assertIsNone(item["pair_skew_ms"])
        # 一路缺 → 只按有的那路算。
        events[0]["snap_left_ts_unix_ms"] = 1001470
        item = replay_timeline.build_watcher_track(events, 1000000)[0]
        self.assertEqual(item["pair_skew_ms"], 30)


class JudgeSnapshotBindingTests(unittest.TestCase):
    """F4 判定帧↔录制帧两级绑定。分布取自真实包实测
    （brain-604fa0ce：10 条判定 2 条精确命中头戳、8 条 ≤110ms 近邻、0 丢失）。"""

    # 每样本 200ms 节拍；front 头戳 = 目录戳 - 23ms（实测 p50）。
    SAMPLES = [
        {"timestamp_unix_ms": 1000000 + i * 200,
         "front_ts_unix_ms": 1000000 + i * 200 - 23,
         "front_md5": f"md5{i:04d}", "path": f"frames/sample-{i}"}
        for i in range(10)
    ]

    def _bind(self, snap_ts=None, snap_md5=None, samples=None):
        events = [{"phase": "watcher_judge", "seq": 1,
                   "triggered_ts_unix_ms": 1001500}]
        if snap_ts is not None:
            events[0]["snap_ts"] = snap_ts
        if snap_md5 is not None:
            events[0]["snap_md5"] = snap_md5
        return replay_timeline.build_watcher_track(
            events, 1000000, self.SAMPLES if samples is None else samples)[0]

    def test_md5_hit_is_byte_identity(self):
        item = self._bind(snap_ts=1000300.5, snap_md5="md50005")
        self.assertEqual(item["video_binding"], "md5")
        self.assertEqual(item["video_frame"], 5)
        self.assertEqual(item["binding_skew_ms"], 0)

    def test_exact_header_ts_hit(self):
        # snap_ts×1000 == 样本 front 头戳：同一物理帧。
        item = self._bind(snap_ts=(1000200 - 23) / 1000.0)
        self.assertEqual(item["video_binding"], "exact_ts")
        self.assertEqual(item["video_frame"], 1)
        self.assertEqual(item["binding_skew_ms"], 0)
        self.assertEqual(item["snap_ts_unix_ms"], 1000177)

    def test_nearest_with_skew_when_between_beats(self):
        # 快照落在两拍之间（实测主路径 8/10）：最近邻 + 偏差量。
        item = self._bind(snap_ts=1000.25)  # 距样本1头戳 73ms、样本2 127ms
        self.assertEqual(item["video_binding"], "nearest")
        self.assertEqual(item["video_frame"], 1)
        self.assertEqual(item["binding_skew_ms"], 73)

    def test_overshoot_skew_is_none_not_guess(self):
        # 偏差超限（>1s）：宁缺毋滥，误配一帧比缺一帧更误导。
        item = self._bind(snap_ts=1005.0)
        self.assertEqual(item["video_binding"], "none")
        self.assertIsNone(item["video_frame"])
        self.assertIsNone(item["binding_skew_ms"])

    def test_old_package_without_header_ts_falls_back_to_dir_ts(self):
        # 旧包 samples[] 只有目录戳（墙钟域）：绑定退最近邻，偏差含 ~23ms 域差。
        samples = [{"timestamp_unix_ms": 1000000 + i * 200,
                    "path": f"frames/sample-{i}"} for i in range(5)]
        item = self._bind(snap_ts=1000.09, samples=samples)
        self.assertEqual(item["video_binding"], "nearest")
        self.assertEqual(item["video_frame"], 0)
        self.assertEqual(item["binding_skew_ms"], 90)

    def test_watcher_stop_line_also_binds(self):
        # F4：watcher_stop 现在带 snap 指纹——决定停机的确认票同样能绑帧。
        events = [{"phase": "watcher_stop", "state": "complete",
                   "triggered_ts_unix_ms": 1001900,
                   "snap_ts": (1000400 - 23) / 1000.0, "snap_md5": "md50002"}]
        item = replay_timeline.build_watcher_track(events, 1000000, self.SAMPLES)[0]
        self.assertEqual(item["video_binding"], "md5")
        self.assertEqual(item["video_frame"], 2)

    def test_bare_stop_inherits_same_seq_judge_fingerprint(self):
        # 历史日志形态：stop/mistake/candidate 行裸奔（无 snap 键）——同 seq 的
        # 行指向同一次判定、看的同一帧，构建侧反查 judge 行继承；无 seq 的行
        # 继承够不着，诚实 none。继承只补空：行自带指纹不被覆盖。
        events = [
            {"phase": "watcher_judge", "seq": 5,
             "triggered_ts_unix_ms": 1001000,
             "snap_ts": (1000600 - 23) / 1000.0, "snap_md5": "md50003"},
            {"phase": "watcher_candidate", "seq": 5, "state": "error"},
            {"phase": "watcher_stop", "seq": 5, "state": "error",
             "triggered_ts_unix_ms": 1001100},  # 裸奔：历史包常态
            {"phase": "watcher_mistake", "seq": 5, "reason": "抓偏"},
            {"phase": "watcher_mistake", "seq": None, "reason": "无 seq"},  # 继承不到
        ]
        items = replay_timeline.build_watcher_track(events, 1000000, self.SAMPLES)
        def picked(phase, reason=None):
            matches = [i for i in items
                       if i["phase"] == phase and i["reason"] == reason]
            return matches[0]
        for item in (picked("watcher_candidate"),
                     picked("watcher_stop"), picked("watcher_mistake", "抓偏")):
            self.assertEqual(item["video_binding"], "md5", item["phase"])
            self.assertEqual(item["video_frame"], 3, item["phase"])
            self.assertEqual(item["snap_md5"], "md50003", item["phase"])
            self.assertEqual(item["snap_ts_unix_ms"], 1000577, item["phase"])
        # 无 seq 行诚实 none（继承牵涉「同一次判定」，没 seq 不猜）。
        naked = picked("watcher_mistake", "无 seq")
        self.assertEqual(naked["video_binding"], "none")
        self.assertIsNone(naked["video_frame"])

    def test_judge_frame_seqs_gates_all_judgment_phases(self):
        # judge_frame 的两种认法：给出落盘 seq 集合 → 凡是 seq 在集合内的相位
        # 都挂名（judge/stop/candidate/mistake 同看一次判定的三张图）；缺省
        # None → 旧行为仅 judge 行挂名；空集 → 全不挂（开了目录但一张没写，
        # 不造死链）。
        events = [
            {"phase": "watcher_judge", "seq": 3,
             "triggered_ts_unix_ms": 1001000},
            {"phase": "watcher_candidate", "seq": 3, "state": "error"},
            {"phase": "watcher_stop", "seq": 3, "state": "error",
             "triggered_ts_unix_ms": 1001100},
            {"phase": "watcher_mistake", "seq": 4, "reason": "抓偏"},
            {"phase": "watcher_judge", "seq": 4,
             "triggered_ts_unix_ms": 1001200},
        ]
        with_seqs = replay_timeline.build_watcher_track(
            events, 1000000, judge_frame_seqs={3})
        self.assertEqual([item["judge_frame"] for item in with_seqs],
                         ["seq0003", "seq0003", "seq0003", None, None])
        legacy = replay_timeline.build_watcher_track(events, 1000000)
        self.assertEqual([item["judge_frame"] for item in legacy],
                         ["seq0003", None, None, None, "seq0004"])
        empty = replay_timeline.build_watcher_track(
            events, 1000000, judge_frame_seqs=set())
        self.assertEqual([item["judge_frame"] for item in empty],
                         [None, None, None, None, None])

    def test_no_snap_fields_yields_none(self):
        events = [{"phase": "watcher_judge", "seq": 2,
                   "triggered_ts_unix_ms": 1001200}]  # 老日志无 snap 键
        item = replay_timeline.build_watcher_track(events, 1000000, self.SAMPLES)[0]
        self.assertEqual(item["video_binding"], "none")
        self.assertIsNone(item["video_frame"])
        self.assertIsNone(item["snap_ts_unix_ms"])

    # 视频锚点：t0 = 首样本目录墙钟,30fps,100 帧（帧号 ↔ 时刻构造恒等;
    # 样本 i 的 slot = round(200×i×30/1000) = 6i）。
    ANCHOR_30 = (1000000, 30.0, 100)

    def test_video_frame_is_mp4_slot_with_anchor(self):
        # 像素单源契约：有视频锚点时 video_frame = mp4 帧号(不是样本序号),
        # 与编码摆位同一公式——点击查看时按帧号直接取,不需要再存一份像素。
        events = [{"phase": "watcher_judge", "seq": 1,
                   "triggered_ts_unix_ms": 1001500,
                   "snap_md5": "md50005"}]
        item = replay_timeline.build_watcher_track(
            events, 1000000, self.SAMPLES, video_anchor=self.ANCHOR_30)[0]
        self.assertEqual(item["video_binding"], "md5")
        self.assertEqual(item["video_frame"], 30)  # 样本 5 (=200ms 拍) → 槽 30

    # 序号摆位锚（2026-09-12 起的新包）：第 4 位 = True。
    ANCHOR_INDEX = (1000000, 30.0, 100, True)

    def test_index_placement_binds_the_sample_index_itself(self):
        """序号摆位包：帧号 ≡ 样本序号（判定帧绑定一位不差）。

        新包的 mp4 就是按样本顺序摆的（recordings._encode_camera_video），
        所以绑帧直接用样本序号；槽公式只是老包的兼容路——实测头戳游走时
        它能差十几帧（49s 的 run 里相位 ±0.37s）。
        """
        events = [{"phase": "watcher_judge", "seq": 1,
                   "triggered_ts_unix_ms": 1001500,
                   "snap_md5": "md50005"}]
        item = replay_timeline.build_watcher_track(
            events, 1000000, self.SAMPLES,
            video_anchor=self.ANCHOR_INDEX)[0]
        self.assertEqual(item["video_binding"], "md5")
        self.assertEqual(item["video_frame"], 5)  # 样本序号，不是槽 30

    def test_index_placement_out_of_video_range_stays_none(self):
        # 样本序号超出视频帧数（视频比样本表短）：宁缺勿错。
        events = [{"phase": "watcher_judge", "seq": 1,
                   "triggered_ts_unix_ms": 1001500,
                   "snap_md5": "md50005"}]
        item = replay_timeline.build_watcher_track(
            events, 1000000, self.SAMPLES,
            video_anchor=(1000000, 30.0, 3, True))[0]
        self.assertIsNone(item["video_frame"])

    def test_index_placement_time_tier_still_uses_the_grid(self):
        # 时间兜底档没有样本序号可依（事件只有时刻）：仍按 t0/fps 网格取帧
        # ——新老包在这里同路，各自对应自己那条连续时间轴。
        events = [{"phase": "watcher_stop", "state": "complete",
                   "triggered_ts_unix_ms": 1000650}]
        item = replay_timeline.build_watcher_track(
            events, 1000000, None,
            video_anchor=self.ANCHOR_INDEX)[0]
        self.assertEqual(item["video_binding"], "time")
        self.assertEqual(item["video_frame"], 20)

    def test_time_tier_binds_every_judgment_by_event_clock(self):
        # 无快照指纹的行（旧日志裸奔、人工判定、guard 事件）：兜底档
        # 「按判定时刻取当时视频帧」——每个判定都有帧可看。
        # 时间对齐修订：本调用未传样本（无绑定材料可量），skew 诚实为
        # None——旧行为报 ≤半槽 的槽位量化差（≈17ms@30fps），把「事件时
        # 刻取帧」伪精度成「帧级已对齐」，属原则禁止的就近替代。
        events = [
            {"phase": "watcher_stop", "state": "complete",
             "triggered_ts_unix_ms": 1000650},  # 距槽 19 中心(633.3ms+1e6) 17ms,距 20 中心(666.7+1e6)=…
        ]
        item = replay_timeline.build_watcher_track(
            events, 1000000, None, video_anchor=self.ANCHOR_30)[0]
        self.assertEqual(item["video_binding"], "time")
        # round((650-0)*30/1000) = round(19.5) = 20 → 中心 666.67ms
        self.assertEqual(item["video_frame"], 20)
        self.assertIsNone(item["binding_skew_ms"])

    def test_time_tier_out_of_video_range_stays_none(self):
        # 判定时刻落在视频外（早于首帧/晚于末帧）：误配一帧比缺一帧更误导。
        events = [{"phase": "watcher_stop", "state": "complete",
                   "triggered_ts_unix_ms": 1100000}]  # way past frame 99
        item = replay_timeline.build_watcher_track(
            events, 1000000, None, video_anchor=self.ANCHOR_30)[0]
        self.assertEqual(item["video_binding"], "none")
        self.assertIsNone(item["video_frame"])

    def test_initial_reference_frame_bound_to_video(self):
        # --judge-initial-frame：INITIAL 起点参考帧也绑回视频帧——「当时喂给
        # 模型的 INITIAL 参考帧」直接点开看（md5 命中 → 字节级同一物理帧；
        # 目录取帧不另存像素）。
        events = [{"phase": "watcher_judge", "seq": 1,
                   "triggered_ts_unix_ms": 1001500, "snap_md5": "md50005",
                   "initial_ts": (1000400 - 23) / 1000.0,
                   "initial_md5": "md50002"}]
        item = replay_timeline.build_watcher_track(
            events, 1000000, self.SAMPLES, video_anchor=self.ANCHOR_30)[0]
        self.assertEqual(item["initial_video_binding"], "md5")
        self.assertEqual(item["initial_video_frame"], 12)
        self.assertEqual(item["initial_ts_unix_ms"], 1000377)
        # 未启用 INITIAL 的判定行：三键全 null（不是 none——没发送不是没绑上）。
        plain = replay_timeline.build_watcher_track(
            [{"phase": "watcher_judge", "seq": 1,
              "triggered_ts_unix_ms": 1001500}], 1000000, self.SAMPLES)[0]
        self.assertIsNone(plain["initial_video_frame"])
        self.assertIsNone(plain["initial_video_binding"])
        self.assertIsNone(plain["initial_ts_unix_ms"])

    def test_previous_judge_frame_bound_to_video(self):
        # 2026-09-19 上一判定帧（PREVIOUS）：判定事件带 prev_ts/prev_md5，
        # 回放侧与 INITIAL 同套指纹档绑回视频帧。
        events = [{"phase": "watcher_judge", "seq": 1,
                   "triggered_ts_unix_ms": 1001500, "snap_md5": "md50005",
                   "prev_ts": (1000400 - 23) / 1000.0,
                   "prev_md5": "md50002"}]
        item = replay_timeline.build_watcher_track(
            events, 1000000, self.SAMPLES, video_anchor=self.ANCHOR_30)[0]
        self.assertEqual(item["prev_video_binding"], "md5")
        self.assertEqual(item["prev_video_frame"], 12)
        self.assertEqual(item["prev_ts_unix_ms"], 1000377)
        # 首判/老日志没有 PREVIOUS：三键全 null（没发送不是没绑上）。
        plain = replay_timeline.build_watcher_track(
            [{"phase": "watcher_judge", "seq": 1,
              "triggered_ts_unix_ms": 1001500}], 1000000, self.SAMPLES)[0]
        self.assertIsNone(plain["prev_video_frame"])
        self.assertIsNone(plain["prev_video_binding"])
        self.assertIsNone(plain["prev_ts_unix_ms"])

    def test_previous_inherited_by_same_seq_rows(self):
        # stop 行同判定不带 prev 键 → 反查 judge 行（看的同一张上一判定帧）。
        events = [
            {"phase": "watcher_judge", "seq": 3, "state": "ongoing",
             "triggered_ts_unix_ms": 1001500,
             "prev_ts": (1000400 - 23) / 1000.0, "prev_md5": "md50002"},
            {"phase": "watcher_stop", "seq": 3, "state": "complete",
             "triggered_ts_unix_ms": 1001600},
        ]
        items = replay_timeline.build_watcher_track(
            events, 1000000, self.SAMPLES, video_anchor=self.ANCHOR_30)
        self.assertEqual(items[1]["prev_video_frame"], 12)
        self.assertEqual(items[1]["prev_video_binding"], "md5")

    def test_initial_inherited_by_same_seq_rows(self):
        # stop 行同判定不带 initial 键 → 反查 judge 行（看的同一张起点参考）。
        events = [
            {"phase": "watcher_judge", "seq": 3, "state": "ongoing",
             "triggered_ts_unix_ms": 1001500,
             "initial_ts": (1000400 - 23) / 1000.0, "initial_md5": "md50002"},
            {"phase": "watcher_stop", "seq": 3, "state": "complete",
             "triggered_ts_unix_ms": 1001600},
        ]
        items = replay_timeline.build_watcher_track(
            events, 1000000, self.SAMPLES, video_anchor=self.ANCHOR_30)
        self.assertEqual(items[1]["initial_video_frame"], 12)
        self.assertEqual(items[1]["initial_video_binding"], "md5")

    def test_instruction_inherited_from_same_seq_judge(self):
        # 「当时判定什么」同判继承：stop 老行不带 instruction,反查 judge 行。
        events = [
            {"phase": "watcher_judge", "seq": 7, "state": "ongoing",
             "reason": "观察", "instruction": "把香蕉放进白筐",
             "triggered_ts_unix_ms": 1001000},
            {"phase": "watcher_stop", "seq": 7, "state": "complete",
             "triggered_ts_unix_ms": 1001100},
        ]
        items = replay_timeline.build_watcher_track(events, 1000000)
        self.assertEqual(items[0]["instruction"], "把香蕉放进白筐")
        self.assertEqual(items[1]["instruction"], "把香蕉放进白筐")

    def test_precomputed_bind_index_matches_direct_scan(self):
        # 对抗评审 perf 修复（O(事件×样本) → 预计算+bisect）：预计算路径与
        # 逐事件现算路径在乱序 ts/无戳样本/无 md5/并列偏差下结果逐字一致；
        # md5 首匹配语义保留（重复 md5 命中首个索引）。
        samples = [
            {"timestamp_unix_ms": 1000000, "front_md5": "dup"},
            {"timestamp_unix_ms": None, "front_md5": "dup"},          # 无戳有 md5
            {"timestamp_unix_ms": 1000500, "front_ts_unix_ms": 1000480},
            {"timestamp_unix_ms": 1000900},                            # 无 md5
            {"timestamp_unix_ms": 1000700, "front_ts_unix_ms": 1000690},  # ts 乱序
            {"timestamp_unix_ms": 1000600, "front_md5": "late"},
        ]
        pre = replay_timeline._build_bind_index(samples)
        self.assertEqual(pre["md5"]["dup"], 0)  # 首匹配，不是后到的重复者
        for probe in (999000, 1000000, 1000290, 1000480, 1000540, 1000600,
                      1000645, 1000690, 1000900, 1001500, None):
            self.assertEqual(
                replay_timeline._bind_judge_snapshot(samples, probe, None),
                replay_timeline._bind_judge_snapshot(samples, probe, None, pre),
                msg=f"probe={probe}")
        for md5 in ("dup", "late", "absent"):
            self.assertEqual(
                replay_timeline._bind_judge_snapshot(samples, 1000600, md5),
                replay_timeline._bind_judge_snapshot(samples, 1000600, md5, pre),
                msg=f"md5={md5}")

    def test_fallback_ts_source_excluded_from_binding_index(self):
        # 时间对齐原则：头戳被读取时刻顶替过（front_ts_source=fallback）的
        # 样本不进绑定索引——它的 ts 不是 t_frame，不能拿它给判定对帧；
        # md5 档（字节级同一帧）不受来源影响，仍可命中。
        samples = [
            {"timestamp_unix_ms": 1000000, "front_ts_source": "fallback"},
            {"timestamp_unix_ms": 1000200, "front_md5": "abc",
             "front_ts_source": "fallback"},
            {"timestamp_unix_ms": 1000500},
        ]
        pre = replay_timeline._build_bind_index(samples)
        # fallback 样本缺席 stamped（只有真头戳样本可绑）。
        self.assertEqual(pre["ts"], [1000500])
        # 头戳最近邻不会绑到 fallback 样本——probe 落在 fallback 簇旁，绑定
        # 结果仍指认真头戳样本（index 2），280ms 在上限内。
        index, binding, skew = replay_timeline._bind_judge_snapshot(
            samples, 1000220, None, pre)
        self.assertEqual((index, binding, skew), (2, "nearest", 280))
        # md5 档对 fallback 样本仍然成立（像素即证据）。
        index, binding, skew = replay_timeline._bind_judge_snapshot(
            samples, None, "abc", pre)
        self.assertEqual((index, binding, skew), (1, "md5", 0))

    def test_time_fallback_skew_reports_event_to_frame_distance(self):
        # time 档（无快照指纹行）：skew = 事件时刻与最近录制样本 t_frame
        # 的真实距离（≤ 绑定上限）；无可量材料 → None，不再伪报槽位量化差。
        samples = [
            {"timestamp_unix_ms": 1000000, "front_ts_unix_ms": 1000020,
             "path": "frames/sample-a"},
            {"timestamp_unix_ms": 1000200, "front_ts_unix_ms": 1000180,
             "path": "frames/sample-b"},
        ]
        events = [
            {"phase": "watcher_candidate", "state": "complete",
             "ts_unix_ms": 1000240},
        ]
        anchor = (1000000, 5.0, 100)
        items = replay_timeline.build_watcher_track(
            events, 1000000, samples, video_anchor=anchor)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["video_binding"], "time")
        # slot = round(240×5/1000)=1；最近样本 t_frame = 1000180 → skew=60ms
        # （诚实距离，不是半槽量化差）。样本 t_frame 已经是头戳（真源）。
        self.assertEqual(item["video_frame"], 1)
        self.assertEqual(item["binding_skew_ms"], 60)
        # 超出绑定上限（1000ms）：前方无样本 → skew 诚实 None。
        far_events = [{"phase": "watcher_candidate", "state": "complete",
                       "ts_unix_ms": 1005000}]
        far = replay_timeline.build_watcher_track(
            far_events, 1000000, samples, video_anchor=anchor)
        self.assertEqual(far[0]["video_binding"], "time")
        self.assertIsNone(far[0]["binding_skew_ms"])


class ActionTrackTests(unittest.TestCase):
    """actions 轨道：takeover 会话+fork、模型段补区间、退化分支。"""

    def test_takeover_session_with_fork_and_model_complement(self):
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web"),
            _takeover_event(1003152, "takeover_active", session_id="s1",
                            source="web", handoff_duration_ms=15200.0),
            # 高频 scrub 行（无 session_id）：按时间归位到 s1 的包络区间。
            _takeover_event(1004000, "takeover_replay_axis", source="joystick",
                            axis=0.4, direction="backward", cursor_index=6.0,
                            cursor_total=48, cursor_fraction=0.125),
            _takeover_event(1004100, "takeover_replay_axis",
                            direction="backward", cursor_index=12.0,
                            cursor_total=48),
            _takeover_event(1004300, "takeover_replay_axis",
                            direction="forward", cursor_index=18.0,
                            cursor_total=48),
            _takeover_event(1005000, "takeover_replay_confirmed",
                            session_id="s1", source="web", cursor_index=18.0),
            _takeover_event(1015000, "trajectory_summary", session_id="s1",
                            trajectory={"left_path_m": 0.83, "right_path_m": 0.91,
                                        "sample_count": 415, "duration_ms": 11800.0}),
            _takeover_event(1015000, "takeover_resumed_model", session_id="s1",
                            source="web", active_duration_ms=11800.0),
        ]
        run_meta = {"run_mode": "joint", "execution_scheme": "model"}
        actions = replay_timeline.build_action_track(
            run_meta, 1000000, 1100000, events, 42, 42)
        # F8 三分段：scrub 期独立成「回放调整」段（[受理 1003000, 遥操投入
        # max(active 1003152, confirmed 1005000)]），人工黄段只从遥操投入起。
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000000, 1003000),
                          ("replay", 1003000, 1005000),
                          ("manual", 1005000, 1015000),
                          ("model", 1015000, 1100000)])  # 按 start 排序
        replay = actions[1]
        manual = actions[2]
        self.assertEqual(replay["label"], "回放调整")
        self.assertEqual(replay["session_id"], "s1")
        self.assertEqual(replay["source"], "web")
        # fork 跟随回放调整段（fork.at_ms 必落本段内或右缘）。
        self.assertEqual(replay["fork"], {
            "at_ms": 1005000, "cursor_index": 18.0, "cursor_total": 48,
            "cursor_fraction": 0.375, "scrub_samples": 3,
            "directions": ["backward", "forward"]})
        for fragment in ("回放调整", "非人工数据", "游标拨回 18/48（38%）",
                         "回放采样 3 步", "交权 15.2s"):
            self.assertIn(fragment, replay["detail"])
        self.assertIsNone(replay["result"])  # 终局落人工段（会话末段）
        self.assertEqual(manual["label"], "人工接管")
        self.assertEqual(manual["result"], "takeover_resumed_model")
        # 交权耗时不下发到三分段人工段（悬停等待已在前置回放调整段内，
        # replay["detail"] 含「交权 15.2s」）——挂过来会让前端从段头再切
        # handoff，handoff ≥ 段长时连贯动作把整个人工段吞掉。
        self.assertIsNone(manual["handoff_ms"])
        self.assertEqual(manual["active_at_ms"], 1003152)
        self.assertIsNone(manual["fork"])  # fork 只挂回放调整段
        # 悬停摘要：来源/时长/轨迹统计/结局都要可读（时长按真实人工段 =
        # [确认 1005000, 终局 1015000] 的 10.0s，不再把 scrub 期算进人工）。
        for fragment in ("来源 web", "10.0s", "0.83", "415", "恢复模型驱动"):
            self.assertIn(fragment, manual["detail"])
        # pressed_ms 契约：键本身恒在（前端不做存在性分叉）。
        self.assertIsNone(actions[0]["pressed_ms"])
        self.assertIsNone(actions[3]["pressed_ms"])
        # 模型段：vla.log 合计进 detail，cycles（final cycles）只落首个模型段。
        self.assertIn("周期合计 42 拍", actions[0]["detail"])
        self.assertEqual(actions[0]["cycles"], 42)
        self.assertIsNone(actions[3]["cycles"])

    def test_rolled_back_windows_and_replay_split(self):
        # F8：回退点（cursor 指向点墙钟）之后的已执行 cycle 残片打
        # rolled_back；scrub 期独立成「回放调整」段；人工黄段从遥操投入起。
        vla = [
            {"phase": "cycle_complete", "cycle": 1,
             "exec_first_unix_ms": 1001000, "exec_last_unix_ms": 1001100},
            {"phase": "cycle_complete", "cycle": 2,
             "exec_first_unix_ms": 1001400, "exec_last_unix_ms": 1001600},
            {"phase": "cycle_preempted", "cycle": 3,
             "exec_first_unix_ms": 1001800, "exec_last_unix_ms": 1002000},
        ]
        takeover = [
            _takeover_event(1002500, "takeover_replay_entered",
                            session_id="s1", source="web"),
            _takeover_event(1003000, "takeover_replay_confirmed",
                            session_id="s1", source="web", cursor_index=2.0),
            _takeover_event(1003200, "takeover_active", session_id="s1",
                            source="web"),
            _takeover_event(1006000, "takeover_resumed_model",
                            session_id="s1", source="web"),
        ]
        # 主线保留 prefix（index 0..2），index 3/4 归侧枝——trajectory.jsonl
        # 的落盘形状（fork_at 重编号新主线、归枝点保原 index 与原墙钟）。
        trajectory = [
            {"event": "point", "index": 0, "timestamp_unix_ms": 1001000},
            {"event": "point", "index": 1, "timestamp_unix_ms": 1001100},
            {"event": "point", "index": 2, "timestamp_unix_ms": 1001400},
            {"event": "branch_point", "index": 3,
             "timestamp_unix_ms": 1001600},
            {"event": "branch_point", "index": 4,
             "timestamp_unix_ms": 1001800},
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1010000, takeover, 3, 3, vla,
            command_trajectory=trajectory)
        self.assertEqual(
            [(a["scheme"], a["start_ms"], a["end_ms"], a["rolled_back"])
             for a in actions],
            [("model", 1001000, 1001100, None),          # cycle 1 保留侧
             ("model", 1001400, 1001600, True),          # cycle 2 已否定
             ("model", 1001800, 1002000, True),          # cycle 3 已否定
             ("replay", 1002500, 1003200, None),
             ("manual", 1003200, 1006000, None)])
        rolled = [a for a in actions if a["rolled_back"]]
        for action in rolled:
            self.assertIn("已被否定" if False else "后被接管回放否定",
                          action["detail"])
        manual = actions[-1]
        self.assertEqual(manual["active_at_ms"], 1003200)
        self.assertIsNone(manual["fork"])
        self.assertIsNotNone(actions[3]["fork"])

    def test_rolled_back_marks_complement_fallback(self):
        # 无窗口旧 run（vla.log 无逐拍字段）：补区间路径同样按锚点切开打标。
        takeover = [
            _takeover_event(1002500, "takeover_replay_entered",
                            session_id="s1", source="web"),
            _takeover_event(1003000, "takeover_replay_confirmed",
                            session_id="s1", source="web", cursor_index=2.0),
            _takeover_event(1003200, "takeover_active", session_id="s1",
                            source="web"),
            _takeover_event(1006000, "takeover_resumed_model",
                            session_id="s1", source="web"),
        ]
        trajectory = [
            {"event": "point", "index": 0, "timestamp_unix_ms": 1001000},
            {"event": "point", "index": 1, "timestamp_unix_ms": 1001100},
            {"event": "point", "index": 2, "timestamp_unix_ms": 1001400},
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1010000, takeover, None, None, None,
            command_trajectory=trajectory)
        self.assertEqual(
            [(a["scheme"], a["start_ms"], a["end_ms"], a["rolled_back"])
             for a in actions],
            [("model", 1000000, 1001400, None),
             ("model", 1001400, 1002500, True),
             ("replay", 1002500, 1003200, None),
             ("manual", 1003200, 1006000, None),
             ("model", 1006000, 1010000, None)])

    def test_second_takeover_negates_tail_of_first_manual_span(self):
        # 全段可回放：第二次接管的回放游标拨回进**第一次接管的人工段**——
        # 游标（此处指到首次遥操中段的指令点）之后的一切随侧枝作废，人工
        # 段被切开打 rolled_back：幸存残片照常人工，rolled 残片虚线呈现、
        # 连贯动作剪掉。
        takeover = [
            # 会话 s1：第一次接管（带 fork）。
            _takeover_event(1002500, "takeover_replay_entered",
                            session_id="s1", source="web"),
            _takeover_event(1003000, "takeover_replay_confirmed",
                            session_id="s1", source="web", cursor_index=2.0),
            _takeover_event(1003200, "takeover_active", session_id="s1",
                            source="web"),
            _takeover_event(1006000, "takeover_resumed_model",
                            session_id="s1", source="web"),
            # 会话 s2：第二次接管，游标指回 s1 遥操段内的指令点（index 4）。
            _takeover_event(1007500, "takeover_replay_entered",
                            session_id="s2", source="web"),
            _takeover_event(1008000, "takeover_replay_confirmed",
                            session_id="s2", source="web", cursor_index=4.0),
            _takeover_event(1008200, "takeover_active", session_id="s2",
                            source="web"),
            _takeover_event(1009900, "takeover_resumed_model",
                            session_id="s2", source="web"),
        ]
        # 最终 trajectory.jsonl 落盘形状：两次 fork_at 后的新主线（index
        # 0..6）+ 被放弃侧枝（原 index 5..7 的人工遥操点，保原 index 与
        # 原墙钟）。index 3/4 是 s1 幸存遥操点，index 5/6 是 s2 新遥操点。
        trajectory = [
            {"event": "point", "index": 0, "timestamp_unix_ms": 1001000},
            {"event": "point", "index": 1, "timestamp_unix_ms": 1001100},
            {"event": "point", "index": 2, "timestamp_unix_ms": 1001400},
            {"event": "point", "index": 3, "timestamp_unix_ms": 1003300},
            {"event": "point", "index": 4, "timestamp_unix_ms": 1004000},
            {"event": "point", "index": 5, "timestamp_unix_ms": 1008300},
            {"event": "point", "index": 6, "timestamp_unix_ms": 1009000},
            {"event": "branch_point", "index": 5,
             "timestamp_unix_ms": 1004500},
            {"event": "branch_point", "index": 6,
             "timestamp_unix_ms": 1005000},
            {"event": "branch_point", "index": 7,
             "timestamp_unix_ms": 1005500},
        ]
        samples = [
            {"event": "state_sample", "session_id": "s1",
             "timestamp_unix_ms": 1003300},
            {"event": "state_sample", "session_id": "s1",
             "timestamp_unix_ms": 1005000},
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1010000, takeover, None, None, None,
            takeover_trajectory=samples, command_trajectory=trajectory)
        self.assertEqual(
            [(a["scheme"], a["start_ms"], a["end_ms"], a["rolled_back"])
             for a in actions],
            [("model", 1000000, 1001400, None),
             ("model", 1001400, 1002500, True),
             ("replay", 1002500, 1003200, None),
             # s1 人工段幸存残片（游标所指点及其之前保留在新主线）。
             ("manual", 1003200, 1004000, None),
             # s1 人工段被否定尾片——物理遥操过，但随 s2 回退一并作废。
             ("manual", 1004000, 1006000, True),
             # 两接管之间的模型段同样整片被否定。
             ("model", 1006000, 1007500, True),
             ("replay", 1007500, 1008200, None),
             # s2 人工段不受影响。
             ("manual", 1008200, 1009900, None),
             ("model", 1009900, 1010000, None)])
        kept, rolled = actions[3], actions[4]
        self.assertIn("后被接管回放否定", rolled["detail"])
        self.assertNotIn("后被接管回放否定", kept["detail"])
        # 终局只留末块（rolled 是段尾）——幸存残片不重复记账。
        self.assertIsNone(kept["result"])
        self.assertEqual(rolled["result"], "takeover_resumed_model")
        # 样本点按残片窗口归位；全量计数只落末块。
        self.assertEqual([s["at_ms"] for s in kept["samples"]], [1003300])
        self.assertIsNone(kept["sample_total"])
        self.assertEqual([s["at_ms"] for s in rolled["samples"]], [1005000])
        self.assertEqual(rolled["sample_total"], 2)

    def test_second_takeover_negates_entire_first_manual_span(self):
        # 游标拨回到第一次接管之前：s1 的人工段整段被否定（单块 rolled），
        # 终局仍如实带在这唯一的残片上。
        takeover = [
            _takeover_event(1002500, "takeover_replay_entered",
                            session_id="s1", source="web"),
            _takeover_event(1003000, "takeover_replay_confirmed",
                            session_id="s1", source="web", cursor_index=2.0),
            _takeover_event(1003200, "takeover_active", session_id="s1",
                            source="web"),
            _takeover_event(1006000, "takeover_resumed_model",
                            session_id="s1", source="web"),
            _takeover_event(1007500, "takeover_replay_entered",
                            session_id="s2", source="web"),
            # s2 游标指到 s1 接管之前的模型指令点（index 1）。
            _takeover_event(1008000, "takeover_replay_confirmed",
                            session_id="s2", source="web", cursor_index=1.0),
            _takeover_event(1008200, "takeover_active", session_id="s2",
                            source="web"),
            _takeover_event(1009900, "takeover_resumed_model",
                            session_id="s2", source="web"),
        ]
        trajectory = [
            {"event": "point", "index": 0, "timestamp_unix_ms": 1001000},
            {"event": "point", "index": 1, "timestamp_unix_ms": 1001100},
            {"event": "point", "index": 2, "timestamp_unix_ms": 1008300},
            {"event": "branch_point", "index": 2,
             "timestamp_unix_ms": 1001400},
            {"event": "branch_point", "index": 3,
             "timestamp_unix_ms": 1003300},
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1010000, takeover, None, None, None,
            command_trajectory=trajectory)
        manual = [a for a in actions if a["scheme"] == "manual"]
        self.assertEqual(
            [(a["start_ms"], a["end_ms"], a["rolled_back"]) for a in manual],
            # s1 人工段整段已否定；s2 人工段完好。
            [(1003200, 1006000, True), (1008200, 1009900, None)])
        self.assertEqual(manual[0]["result"], "takeover_resumed_model")
        self.assertIn("后被接管回放否定", manual[0]["detail"])

    def test_modal_reason_required_splits_reason_waiting_segment(self):
        # F14 现场指正：理由必填 + 非并行（modal）时，正确次序是「等弹窗理由
        # （人工处理）→ 提交 → 回放调整 scrub → 确认 → 交权遥操（人工接管）」。
        # 此前「等理由」整段被画成「回放调整」，人工处理段在回看中消失。
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web"),
            # modal：理由提交严格先于任何 scrub 交互。
            _takeover_event(1006000, "takeover_reason_submitted",
                            session_id="s1", reason="抓偏了", source="web"),
            _takeover_event(1007000, "takeover_replay_axis",
                            direction="backward", cursor_index=6.0,
                            cursor_total=48),
            _takeover_event(1009000, "takeover_replay_confirmed",
                            session_id="s1", source="web", cursor_index=9.0),
            _takeover_event(1011000, "takeover_active", session_id="s1",
                            source="web", handoff_duration_ms=8100.0),
            _takeover_event(1019000, "takeover_resumed_model", session_id="s1",
                            source="web", active_duration_ms=8000.0),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1020000, events, None, None)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000000, 1003000),
                          ("handoff", 1003000, 1006000),   # 等理由 = 人工处理
                          ("replay", 1006000, 1011000),    # scrub + 交权拉起
                          ("manual", 1011000, 1019000),    # 真正遥操
                          ("model", 1019000, 1020000)])
        handoff = actions[1]
        self.assertEqual(handoff["label"], "人工处理")
        self.assertIn("等接管理由", handoff["detail"])
        self.assertIn("抓偏了", handoff["detail"])
        self.assertIn("悬停 3.0s", handoff["detail"])
        self.assertIsNone(handoff["fork"])
        # 回放调整段只剩 scrub 以后；人工段照旧从遥操投入起。
        manual = actions[3]
        self.assertIsNone(manual["handoff_ms"])
        self.assertEqual(manual["active_at_ms"], 1011000)
        self.assertIn("恢复模型驱动", manual["detail"])

    def test_parallel_reason_stays_inside_replay_segment(self):
        # 并行补录（parallel）：scrub 已经在进行，理由晚于首条 scrub 交互——
        # 不拆「人工处理」段，全部留在回放调整段（那段时间主体活动是 scrub）。
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web"),
            _takeover_event(1003500, "takeover_replay_axis",
                            direction="backward", cursor_index=4.0,
                            cursor_total=48),
            _takeover_event(1006000, "takeover_reason_submitted",
                            session_id="s1", reason="补录的理由", source="web"),
            _takeover_event(1009000, "takeover_replay_confirmed",
                            session_id="s1", source="web", cursor_index=9.0),
            _takeover_event(1011000, "takeover_active", session_id="s1",
                            source="web", handoff_duration_ms=8100.0),
            _takeover_event(1019000, "takeover_resumed_model", session_id="s1",
                            source="web"),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1020000, events, None, None)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000000, 1003000),
                          ("replay", 1003000, 1011000),
                          ("manual", 1011000, 1019000),
                          ("model", 1019000, 1020000)])
        self.assertFalse(any(a["scheme"] == "handoff" for a in actions))

    def test_direct_takeover_has_no_human_processing_phase(self):
        # 2026-09 现场指正：理由必填关（awaiting_reason=false）+ 未开接管回放时，
        # 点接管就是**直接接管**——受理→交权只是运动环收手 + 厂商遥操拉起的
        # 机械空档，不存在人工处理阶段。整段按一次人工接管呈现（此前凭空多出
        # 一小段「人工处理」，连贯动作把它当非人工数据剪掉，段头真实遥操被吃）。
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web",
                            awaiting_reason=False, reason_required=False),
            _takeover_event(1008000, "takeover_active", session_id="s1",
                            source="web", handoff_duration_ms=5000.0),
            _takeover_event(1013000, "takeover_resumed_model", session_id="s1",
                            source="web", active_duration_ms=5000.0),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1020000, events, None, None)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000000, 1003000),
                          ("manual", 1003000, 1013000),
                          ("model", 1013000, 1020000)])
        self.assertFalse(any(a["scheme"] == "handoff" for a in actions))
        manual = actions[1]
        # 人工段从受理（=按键接管那一刻）起，交权耗时仍在 detail 里如实可读。
        self.assertEqual(manual["start_ms"], 1003000)
        self.assertIn("交权 5.0s", manual["detail"])
        self.assertIn("10.0s", manual["detail"])
        self.assertIsNone(manual["handoff_ms"])
        self.assertEqual(manual["active_at_ms"], 1008000)
        self.assertEqual(manual["result"], "takeover_resumed_model")

    def test_direct_takeover_without_awaiting_flag_stays_one_manual_segment(self):
        # 旧档（接管事件不带 awaiting_reason/reason_required 键）且没有理由提交
        # 记录 = 直接接管：同样不出「人工处理」段（宁缺勿假——不许凭 active_ms
        # 存在就造一个阶段）。
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web"),
            _takeover_event(1008000, "takeover_active", session_id="s1",
                            source="web", handoff_duration_ms=5000.0),
            _takeover_event(1013000, "takeover_resumed_model", session_id="s1",
                            source="web"),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1020000, events, None, None)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000000, 1003000),
                          ("manual", 1003000, 1013000),
                          ("model", 1013000, 1020000)])

    def test_fork_less_reason_gated_takeover_splits_handoff_segment(self):
        # 无 fork 但**真的等过理由**（理由必填开、未开回放）：[受理, 交权] 是
        # 「等理由 + 遥操拉起」的悬停（机械臂未被人操控）——照旧拆「人工处理」
        # 段并打 handoff_kind="reason"（前端据此才允许把它当非人工数据剪掉）。
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web",
                            awaiting_reason=True, reason_required=True),
            _takeover_event(1006000, "takeover_reason_submitted",
                            session_id="s1", reason="抓偏了", source="web"),
            _takeover_event(1008000, "takeover_active", session_id="s1",
                            source="web", handoff_duration_ms=5000.0),
            _takeover_event(1013000, "takeover_resumed_model", session_id="s1",
                            source="web", active_duration_ms=5000.0),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1020000, events, None, None)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000000, 1003000),
                          ("handoff", 1003000, 1008000),
                          ("manual", 1008000, 1013000),
                          ("model", 1013000, 1020000)])
        handoff = actions[1]
        self.assertEqual(handoff["handoff_kind"], "reason")
        self.assertIn("等接管理由", handoff["detail"])
        self.assertIn("抓偏了", handoff["detail"])
        self.assertIn("悬停 5.0s", handoff["detail"])
        manual = actions[2]
        # 人工段时长真实（[交权, 交还] 5.0s，不再把交接悬停算进人工）；
        # handoff_ms 不下发（交权耗时已在交接段里）。
        self.assertIn("5.0s", manual["detail"])
        self.assertIsNone(manual["handoff_ms"])
        self.assertEqual(manual["active_at_ms"], 1008000)
        self.assertEqual(manual["result"], "takeover_resumed_model")

    def test_pressed_ms_from_physical_button_reaches_wire(self):
        # F5.2 回补：session 里有实体键按下钟（pressed_at_unix_ms = header.stamp
        # 真值），单会话人工段须把它透传上 wire——与 requested_ms（server 受理
        # 时刻）之差即「按键→受理」的入栈滞后，此前算出来了却没上 wire。
        events = [
            _takeover_event(1003000, "takeover_requested", session_id="s2",
                            source="physical_button",
                            requested_at_unix_ms=1003040,
                            pressed_at_unix_ms=1002900),
            _takeover_event(1015000, "takeover_resumed_model", session_id="s2",
                            source="physical_button"),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1100000, events, None, None)
        manual = actions[1]
        self.assertEqual(manual["pressed_ms"], 1002900)
        self.assertEqual(manual["start_ms"], 1003040)  # requested 优先于落盘 ts
        # 悬停摘要同源可见：按键→受理的入栈滞后（1003040−1002900=140ms）。
        self.assertIn("按键→受理 140ms", manual["detail"])

    def test_session_without_terminal_clamps_to_ended(self):
        # 无终局事件（run 结束时仍在接管）：人工段按 ended 截断，detail 标注
        # 未收口；模型段只剩前缀补区间。
        events = [_takeover_event(1002000, "takeover_requested",
                                  session_id="s9", source="physical_button")]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1100000, events, None, None)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000000, 1002000),
                          ("manual", 1002000, 1100000)])
        self.assertIn("未收口", actions[1]["detail"])
        self.assertIn("physical_button", actions[1]["detail"])
        self.assertIn("无 vla.log 周期数据", actions[0]["detail"])

    def test_overlapping_sessions_merge_and_degrade(self):
        # 会话重叠 → 合并区间（detail 列多个 session，结构化字段置 null）；
        # watcher-only run（无运动）→ actions 恒空；manual 方案发射的 run →
        # 整段单人工段（模型从未驱动，takeover 审计不记这类 run）。
        # manual 的 wire 形恒为 run_mode=watcher（/run 校验强制）——分支顺序若
        # 把 watcher 早退放在 manual 判定之前，真实人工 run 会全部落空轨道
        # （事故 brain-4131659c）；此处必须用合法组合钉死。
        events = [
            _takeover_event(1002000, "takeover_requested", session_id="a",
                            source="web"),
            _takeover_event(1008000, "takeover_requested", session_id="b",
                            source="web"),  # 与 a 的区间重叠
            _takeover_event(1008500, "takeover_cancelled", session_id="a",
                            stage="run_end_during_replay"),
            _takeover_event(1009000, "takeover_cancelled", session_id="b",
                            stage="explicit_cancel:active"),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1100000, events, None, None)
        manual = [a for a in actions if a["scheme"] == "manual"]
        self.assertEqual(len(manual), 1)
        self.assertEqual((manual[0]["start_ms"], manual[0]["end_ms"]),
                         (1002000, 1009000))
        self.assertIsNone(manual[0]["session_id"])
        self.assertIsNone(manual[0]["result"])
        self.assertIsNone(manual[0]["fork"])
        self.assertIn("；", manual[0]["detail"])  # 两个会话逐个列出
        self.assertIn("取消接管（explicit_cancel:active）", manual[0]["detail"])

        self.assertEqual(replay_timeline.build_action_track(
            {"run_mode": "watcher"}, 1000000, 1100000, events, 5, 5), [])
        manual_only = replay_timeline.build_action_track(
            {"run_mode": "watcher", "execution_scheme": "manual"},
            1000000, 1100000, [], None, None)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in manual_only],
                         [("manual", 1000000, 1100000)])
        self.assertEqual(manual_only[0]["label"], "人工执行")

    def test_axis_rows_outside_any_session_attach_to_preceding(self):
        # scrub 行时钟毛刺（越出包络几百毫秒）：归给最近一个已开头的会话，
        # 不丢 fork 的 scrub 统计。
        events = [
            _takeover_event(1002000, "takeover_replay_entered",
                            session_id="s1", source="web"),
            _takeover_event(1002500, "takeover_replay_axis",
                            direction="backward", cursor_index=3.0,
                            cursor_total=48),
            _takeover_event(1003000, "takeover_replay_confirmed",
                            session_id="s1", cursor_index=3.0),
            _takeover_event(1003005, "takeover_cancelled", session_id="s1",
                            stage="requested"),
            # 毛刺行：终局事件 1ms 之后落盘——包络外但仍在 s1 之后。cursor_total
            # 特意取与确认前不同的值（60≠48）：若丢了「ts <= confirmed」过滤，
            # cursor_total 会读到这行的 60，断言立刻翻车（钉死取确认前最后一条）。
            _takeover_event(1003100, "takeover_replay_axis",
                            direction="forward", cursor_index=9.0,
                            cursor_total=60),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1100000, events, None, None)
        # F8：确认后遥操未投入（requested 阶段即取消）→ 全程回放调整段，
        # 不产生人工段；fork 与终局都挂在这段上。
        replay = next(a for a in actions if a["scheme"] == "replay")
        self.assertFalse(any(a["scheme"] == "manual" for a in actions))
        self.assertEqual(replay["result"], "takeover_cancelled")
        # scrub_samples 计全部归位行；cursor_total 取确认前最后一条（=48，
        # 绝不是毛刺行的 60）。
        self.assertEqual(replay["fork"]["scrub_samples"], 2)
        self.assertEqual(replay["fork"]["cursor_total"], 48)
        self.assertEqual(replay["fork"]["directions"], ["backward", "forward"])


class CycleWindowTests(unittest.TestCase):
    """模型段逐拍执行窗口：vla.log elapsed_s/motion_ms 字段重建真实执行区间，
    cycle 分块（每拍一块、推理间隔留缝）；字段缺失的旧行回退整体单段。"""

    def _vla(self, cycles):
        """cycles: [(cycle, elapsed_s, cycle_ms, motion_ms|None, capture, infer)]"""
        out = []
        for cycle, elapsed, cycle_ms, motion, capture, infer in cycles:
            ev = {"phase": "cycle_complete", "cycle": cycle,
                  "elapsed_s": elapsed, "cycle_ms": cycle_ms,
                  "capture_ms": capture, "infer_ms": infer}
            if motion is not None:
                ev["motion_ms"] = motion
            out.append(ev)
        return out

    def test_windows_with_inference_gaps(self):
        # cycle 分块：每拍一块不合并——间隙不论大小（云端 0.8s / 本地 0.2s）
        # 都是拍间的推理间隔，如实留缝。
        events = self._vla([
            (1, 2.5, 2500, 2000, 100, 400),   # exec [0.5, 2.5]
            (2, 5.8, 3300, 2500, 100, 700),   # exec [3.3, 5.8]
            (3, 8.4, 2600, 2400, 100, 200),   # exec [6.0, 8.4]
        ])
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1000000, 1012000, [], 3, 3, events)
        self.assertEqual(
            [(a["scheme"], a["start_ms"], a["end_ms"], a["cycles"],
              a["label"]) for a in actions],
            [("model", 1000500, 1002500, 1, "cycle 1"),
             ("model", 1003300, 1005800, 1, "cycle 2"),
             ("model", 1006000, 1008400, 1, "cycle 3")])
        self.assertIn("cycle 1（推算窗口）", actions[0]["detail"])
        self.assertIn("全 run 合计 3 拍", actions[0]["detail"])
        # 无 exec_first/last 的旧档行：timing=estimated（F3.8 徽标）。
        self.assertEqual(actions[0]["timing"], "estimated")

    def test_preempted_cycle_falls_back_to_cycle_ms_minus_overhead(self):
        # 被抢占拍无 motion_ms：执行段近似取 cycle_ms − capture − infer
        #（run-987295c21913 第 7 拍的真实数值），窗口钳进 [started, hi]。
        # 旧档（无 execution_started 字段 / 无 rpc 打点）保持这条退路。
        events = [{"phase": "cycle_preempted", "cycle": 7, "elapsed_s": 22.3,
                   "cycle_ms": 2801.1, "capture_ms": 23.1, "infer_ms": 155.3}]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1024000, [], None, None, events)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["start_ms"], 1019677)  # 22300 − 2623
        self.assertEqual(actions[0]["end_ms"], 1022300)
        self.assertEqual(actions[0]["cycles"], 1)

    def _preempt_fixture(self, instruction="抓"):
        """run-6afee5c1a4bf cycle 29 同形：已开始执行但被判错弹窗抢占的拍。"""
        vla_events = [
            {"phase": "cycle_preempted", "cycle": 7, "detail": instruction,
             "reason": "human_hold", "execution_started": True,
             "elapsed_s": 22.3, "cycle_ms": 2801.1,
             "capture_ms": 23.1, "infer_ms": 155.3},
        ]
        rpc_events = [
            {"event": "vla_action_chunk_preempted", "reason": "human_hold",
             "execution_started": True, "request_id": "chunk-x",
             "instruction": instruction, "timestamp_unix_ms": 1002900},
        ]
        points = [{"event": "point", "timestamp_unix_ms": ts,
                   "source_chunk": "chunk-x",
                   "left_pose": [0.1, 0, 0.3], "right_pose": [0.2, 0, 0.3]}
                  for ts in (1000500, 1001000, 1002000)]
        return vla_events, rpc_events, points

    def test_preempted_cycle_window_repaired_with_rpc_and_trajectory(self):
        # F11：推算窗口 22300−2623=[19677,22300] 与真实执行错位 ~1.7s；
        # rpc 抢占时刻 + chunk 首命令点回填实测 [1000500, 1002900]，timing
        # 升 measured（两端都是真墙钟）。
        vla_events, rpc_events, points = self._preempt_fixture()
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1024000, [], None, None,
            vla_events, command_trajectory=points,
            robot_rpc_events=rpc_events)
        self.assertEqual([(a["start_ms"], a["end_ms"], a["timing"])
                          for a in actions],
                         [(1000500, 1002900, "measured")])

    def test_repair_disabled_on_instruction_mismatch(self):
        # 指令名对不上 → 配对不成立的隐患，全部退估算（宁缺勿假）。
        vla_events, rpc_events, points = self._preempt_fixture()
        rpc_events[0]["instruction"] = "放"
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1024000, [], None, None,
            vla_events, command_trajectory=points,
            robot_rpc_events=rpc_events)
        self.assertEqual([(a["start_ms"], a["end_ms"], a["timing"])
                          for a in actions],
                         [(1019677, 1022300, "estimated")])

    def test_repair_disabled_without_chunk_points(self):
        # 抢占 chunk 无轨迹点（命令从未真实离手）→ 起点无从核实，退估算。
        vla_events, rpc_events, _ = self._preempt_fixture()
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1024000, [], None, None,
            vla_events, command_trajectory=[], robot_rpc_events=rpc_events)
        self.assertEqual(actions[0]["timing"], "estimated")

    def test_measured_window_wins_over_estimated(self):
        # F3.8：有 exec_first/last_unix_ms（motion 侧命令真墙钟）的行，窗口
        # 逐 ms 直读、timing="measured"——elapsed_s/cycle_ms 推算值即使在场
        # 也不参与（推算偏差 <0.3s，实测值才是对齐真相）。
        events = [{"phase": "cycle_complete", "cycle": 1,
                   "elapsed_s": 2.5, "cycle_ms": 2500, "motion_ms": 2000,
                   "exec_first_unix_ms": 1000400, "exec_last_unix_ms": 1002200},
                  {"phase": "cycle_preempted", "cycle": 2,
                   "elapsed_s": 6.0, "cycle_ms": 900,
                   "exec_first_unix_ms": 1003000, "exec_last_unix_ms": 1003800}]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1012000, [], 2, 2, events)
        self.assertEqual(
            [(a["start_ms"], a["end_ms"], a["timing"]) for a in actions],
            [(1000400, 1002200, "measured"),
             (1003000, 1003800, "measured")])
        self.assertIn("实测窗口", actions[0]["detail"])

    def test_model_cycle_carries_observation_frame_identity(self):
        # 2026-09 现场要求「与 VLA 模型执行的运动帧从底层上对应」：cycle 行
        # 带观测三路头戳（motion_loop 的 obs_*_ts_unix_ms）时，模型 cycle 段
        # 落 obs_frame_ms = front 头戳（录制样本枢轴同口径）；缺键的旧档恒 null。
        events = [{"phase": "cycle_complete", "cycle": 1,
                   "exec_first_unix_ms": 1000400, "exec_last_unix_ms": 1002200,
                   "obs_front_ts_unix_ms": 1000380,
                   "obs_left_ts_unix_ms": 1000375,
                   "obs_right_ts_unix_ms": 1000379},
                  {"phase": "cycle_complete", "cycle": 2,
                   "exec_first_unix_ms": 1003000, "exec_last_unix_ms": 1003800}]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1012000, [], 2, 2, events)
        self.assertEqual(actions[0]["obs_frame_ms"], 1000380)
        self.assertIsNone(actions[1]["obs_frame_ms"])   # 旧档缺键 → 不发明

    def test_measured_window_zero_means_unknown(self):
        # 契约：0=未知（旧 motion 服务/取消无回执）→ 必须退推算，不得把
        # [0, last] 或空窗当成真窗口。
        events = [{"phase": "cycle_complete", "cycle": 1,
                   "elapsed_s": 2.5, "cycle_ms": 2500, "motion_ms": 2000,
                   "exec_first_unix_ms": 0, "exec_last_unix_ms": 0}]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1012000, [], 1, 1, events)
        self.assertEqual((actions[0]["start_ms"], actions[0]["end_ms"],
                          actions[0]["timing"]),
                         (1000500, 1002500, "estimated"))

    def test_windows_outside_present_end_clamped(self):
        # 呈现终点被视频 cap 砍早：尾部 cycle 窗口不得越出刻度右缘。
        events = self._vla([
            (1, 2.5, 2500, 2000, 100, 400),   # exec [0.5, 2.5] → clamp 到 [0.5, 1.8]
            (2, 3.5, 1000, 900, 50, 50),      # exec [2.6, 3.5] → 全灭
        ])
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1001800, [], 2, 2, events)
        self.assertEqual([(a["start_ms"], a["end_ms"]) for a in actions],
                         [(1000500, 1001800)])

    def test_windows_clipped_by_manual_takeover(self):
        # 接管期间运动环停摆一般无 cycle 行，裁剪只是防御：与人工段重叠的
        # 部分剪掉，残片保留（同拍的残片各成一块、分居接管段两侧，不合并）。
        events = self._vla([
            (1, 2.0, 2000, 1800, 100, 100),   # exec [0.2, 2.0] → 剪成 [0.2, 1.5]
            (2, 5.0, 2200, 2000, 100, 200),   # exec [3.0, 5.0] → 剪成 [4.0, 5.0]
        ])
        takeover = [
            _takeover_event(1001500, "takeover_requested",
                            session_id="t1", source="web"),
            _takeover_event(1004000, "takeover_resumed_model",
                            session_id="t1", source="web"),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1006000, takeover, 2, 2, events)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000200, 1001500),
                          ("manual", 1001500, 1004000),
                          ("model", 1004000, 1005000)])

    def test_rows_without_elapsed_fields_fall_back_to_single_span(self):
        # 旧 run 的 vla.log（cycle 行无 elapsed_s/cycle_ms）→ 不认窗口，
        # 退回整段单块（与 build_action_track 不传 vla_events 的旧行为一致）。
        events = [{"phase": "cycle_complete", "final": True, "cycles": 5}]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1010000, [], 0, 5, events)
        self.assertEqual([(a["scheme"], a["start_ms"], a["end_ms"])
                          for a in actions],
                         [("model", 1000000, 1010000)])
        self.assertIn("周期合计 5 拍", actions[0]["detail"])
        self.assertEqual(actions[0]["cycles"], 5)

    def test_cycle_one_starts_from_motion_ms_not_zero(self):
        # 指令先于动作：cycle1 的执行起点 = motion 开始后（模型热身/首拍
        # 推理期间无动作段）——elapsed 2.9 / motion 2.639 → 起点 0.26s
        # （对得上 run-987295c21913 首帧画面运动 0.19s 的像素审计）。
        events = self._vla([(1, 2.9, 2895.1, 2639.05, 95.0, 144.4)])
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint"}, 1000000, 1005000, [], 1, 1, events)
        self.assertEqual(actions[0]["start_ms"], 1000261)
        self.assertEqual(actions[0]["end_ms"], 1002900)


class VlaStatsAndMailAnchorTests(unittest.TestCase):
    """辅助锚点：vla 周期统计 + mail 切片过滤（outbox 字节切片混其它 run）。"""

    def test_vla_cycle_stats(self):
        # 落盘形状 = motion_loop.log 的 phase 键（vla.log 唯一写入方，从不写
        # event）——夹具必须按真实形状造，否则把「读错键名」的死代码钉成绿灯。
        events = [
            {"phase": "cycle_validated", "cycle": 1},  # 非周期行不计
            {"phase": "cycle_complete", "cycle": 1, "elapsed_s": 0.5},
            {"phase": "cycle_preempted", "cycle": 2},  # 抢占拍不计
            {"phase": "cycle_complete", "cycle": 2, "elapsed_s": 0.6},
            {"phase": "cycle_complete", "final": True, "cycles": 2,
             "source": "cerebellum_robot"},
        ]
        self.assertEqual(replay_timeline.vla_cycle_stats(events), (2, 2))
        self.assertEqual(replay_timeline.vla_cycle_stats(None), (0, None))

    def test_mail_anchors_filtered_by_task_id(self):
        mails = [
            {"event": "task_step", "task_id": "other-run",
             "completed_step": 1, "ts_unix_ms": 1099000},  # 其它 run：忽略
            {"event": "task_step", "task_id": "run-x", "completed_step": 1,
             "ts_unix_ms": 1005000},
            {"event": "task_step", "task_id": "run-x", "completed_step": 1,
             "ts_unix_ms": 1006000},  # 同步补寄：取首条
            {"event": "task_result", "task_id": "run-x", "verdict": "error",
             "steps": [{"id": 1, "verdict": "error", "elapsed_s": 5.0}]},
            {"event": "task_result", "task_id": "run-x", "verdict": "complete",
             "steps": [{"id": 1, "verdict": "complete", "elapsed_s": 6.0,
                        "corrections": 2}]},  # 终局补寄：台账取最终版
        ]
        step_mails, steps, verdict = replay_timeline.extract_mail_anchors(
            mails, "run-x")
        self.assertEqual(step_mails,
                         [{"completed_step": 1, "ts_unix_ms": 1005000}])
        self.assertEqual(steps[0]["verdict"], "complete")
        self.assertEqual(steps[0]["corrections"], 2)
        self.assertEqual(verdict, "complete")


class TakeoverSamplesTests(unittest.TestCase):
    """F5.1 点级轨迹：state_sample 行 → wire 点（抽样降密、末点必在、孤儿计数）。"""

    @staticmethod
    def _sample_row(ts_ms, session_id="s1", x=0.1):
        # 按 motion 侧 takeover_trajectory.jsonl 的 state_sample 落盘形状。
        return {
            "schema_version": 1, "event": "state_sample",
            "timestamp_unix_ms": ts_ms, "session_id": session_id,
            "robot_timestamp_unix_ms": ts_ms - 50,
            "left": {"end_pose": [x, 0.2, 0.3], "gripper": 0.55},
            "right": {"end_pose": [x + 1, 0.2, 0.3], "gripper": 1.0},
        }

    def test_sample_point_shape(self):
        # wire 点 = ts + 双臂 xyz（end_pose 前 3 位 round 6）/夹爪；缺位退 None。
        point = replay_timeline._takeover_sample_point(self._sample_row(1000))
        self.assertEqual(point, {
            "at_ms": 1000, "robot_ts_ms": 950,
            "left_xyz": [0.1, 0.2, 0.3], "right_xyz": [1.1, 0.2, 0.3],
            "left_gripper": 0.55, "right_gripper": 1.0})
        broken = replay_timeline._takeover_sample_point({
            "timestamp_unix_ms": 1000, "left": {"end_pose": "junk"},
            "right": {"gripper": "closed"}})
        self.assertIsNone(broken["left_xyz"])
        self.assertIsNone(broken["right_xyz"])
        self.assertIsNone(broken["right_gripper"])

    def test_attach_samples_under_cap_keeps_all(self):
        # 行数 ≤ cap：全量直通，末点不重复追加。
        sessions = [{"session_id": "s1", "samples": None, "sample_total": 0}]
        rows = [self._sample_row(1000 + i) for i in range(3)]
        matched = replay_timeline.attach_takeover_samples(sessions, rows)
        self.assertEqual(matched, 3)
        self.assertEqual(sessions[0]["sample_total"], 3)
        self.assertEqual([p["at_ms"] for p in sessions[0]["samples"]],
                         [1000, 1001, 1002])

    def test_attach_samples_over_cap_strides_and_appends_last(self):
        # 9 行 cap=4：stride=ceil(9/4)=3 → 0/3/6 抽样 + 末点 8 必补（收尾姿态）。
        sessions = [{"session_id": "s1", "samples": None, "sample_total": 0}]
        rows = [self._sample_row(1000 + i, x=i) for i in range(9)]
        replay_timeline.attach_takeover_samples(sessions, rows, cap=4)
        self.assertEqual(sessions[0]["sample_total"], 9)  # 全量计数不降密
        self.assertEqual([p["at_ms"] for p in sessions[0]["samples"]],
                         [1000, 1003, 1006, 1008])
        self.assertEqual(sessions[0]["samples"][-1]["left_xyz"][0], 8.0)

    def test_attach_default_cap_240_exact(self):
        # 缺省 cap=240：480 行 stride=2 → 恰 240 点（末点已在抽样里，不追加）。
        sessions = [{"session_id": "s1", "samples": None, "sample_total": 0}]
        rows = [self._sample_row(1000 + i) for i in range(480)]
        replay_timeline.attach_takeover_samples(sessions, rows)
        self.assertEqual(sessions[0]["sample_total"], 480)
        self.assertEqual(len(sessions[0]["samples"]), 240)
        self.assertEqual(sessions[0]["samples"][-1]["at_ms"], 1479)

    def test_attach_ignores_non_sample_rows_and_counts_orphans(self):
        # 非 state_sample 行 / 缺 session_id / 缺 ts 的行不进桶；无会话可归位的
        # 行（孤儿）只计数进返回值，不伪造会话也不丢档提示。
        sessions = [{"session_id": "s1", "samples": None, "sample_total": 0}]
        rows = [
            self._sample_row(1000),
            {"event": "trajectory_summary", "session_id": "s1",
             "timestamp_unix_ms": 1001},
            self._sample_row(1002, session_id=None),
            {"event": "state_sample", "session_id": "s1"},  # 缺 ts
            self._sample_row(1003, session_id="ghost"),
        ]
        matched = replay_timeline.attach_takeover_samples(sessions, rows)
        self.assertEqual(matched, 2)  # s1 的 1 行 + 孤儿 ghost 的 1 行
        self.assertEqual(sessions[0]["sample_total"], 1)
        self.assertEqual([p["at_ms"] for p in sessions[0]["samples"]], [1000])

    def test_attach_empty_inputs(self):
        # 无轨迹档 / 无会话：幂等空转（旧包一等退路）。
        self.assertEqual(
            replay_timeline.attach_takeover_samples([], None), 0)
        sessions = [{"session_id": "s1", "samples": None, "sample_total": 0}]
        self.assertEqual(
            replay_timeline.attach_takeover_samples(sessions, []), 0)
        self.assertIsNone(sessions[0]["samples"])
        self.assertEqual(sessions[0]["sample_total"], 0)


class AggregateExplicitClockTests(unittest.TestCase):
    """F5.2 会话起止显式钟：requested_at/pressed_at/teleop_stopped_at 优先。"""

    def test_requested_pressed_stopped_prefer_explicit_clocks(self):
        # 受理钟早于落盘 ts（线程调度滞后）、遥操物理停止钟早于终局事件落盘
        # （中间还有 trajectory 收尾）——会话区间必须取显式钟，不吃这两段滞后。
        events = [
            _takeover_event(1003000, "takeover_requested", session_id="s1",
                            source="physical_button",
                            requested_at_unix_ms=1002950,
                            pressed_at_unix_ms=1002900),
            _takeover_event(1003152, "takeover_active", session_id="s1"),
            _takeover_event(1015000, "takeover_resumed_model", session_id="s1",
                            teleop_stopped_at_unix_ms=1014800),
        ]
        sessions = replay_timeline.aggregate_takeover_sessions(events, 1100000)
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["start_ms"], 1002950)
        self.assertEqual(sessions[0]["pressed_ms"], 1002900)
        self.assertEqual(sessions[0]["end_ms"], 1014800)

    def test_legacy_rows_fall_back_to_disk_ts(self):
        # 旧档无显式钟字段：start/end 退写盘 ts、pressed_ms 恒 None（键在）。
        events = [
            _takeover_event(1003000, "takeover_requested", session_id="s1",
                            source="web"),
            _takeover_event(1015000, "takeover_resumed_model", session_id="s1"),
        ]
        sessions = replay_timeline.aggregate_takeover_sessions(events, 1100000)
        self.assertEqual(sessions[0]["start_ms"], 1003000)
        self.assertEqual(sessions[0]["end_ms"], 1015000)
        self.assertIsNone(sessions[0]["pressed_ms"])
        # F5 新会话键恒在（旧档空值），前端不做存在性分叉。
        self.assertIsNone(sessions[0]["samples"])
        self.assertEqual(sessions[0]["sample_total"], 0)


class VoiceTrackTests(unittest.TestCase):
    """F5.3 语音轨数据层：录音窗口配对 + 识别文本点 + 空档退路。"""

    def test_window_pairing_unclosed_and_lone_end(self):
        markers = [
            # 早于任何 begin 的孤儿 end：零宽点段保事件可见。
            {"timestamp_unix_ms": 1000500, "phase": "end"},
            {"timestamp_unix_ms": 1002000, "phase": "begin"},
            {"timestamp_unix_ms": 1004000, "phase": "end"},
            # 未闭合窗口（识别收尾没打到 end）：开到轨道呈现终点。
            {"timestamp_unix_ms": 1006000, "phase": "begin"},
        ]
        track = replay_timeline.build_voice_track(
            markers, [], 1000000, 1010000)
        windows = [item for item in track if item["kind"] == "window"]
        self.assertEqual(windows, [
            {"kind": "window", "start_ms": 1000500,
             "end_ms": 1000500},  # 孤 end 零宽
            {"kind": "window", "start_ms": 1002000, "end_ms": 1004000},
            {"kind": "window", "start_ms": 1006000, "end_ms": 1010000},
        ])

    def test_duplicate_end_after_window_absorbed(self):
        # 同一句话的双会话重复打点（2026-09-12 实测 begin,begin,end,end：
        # 双标签页/弹窗重挂载各录一份各打一组 marker）——尾随的重复 end
        # 在吸收窗内按重复处理，不产零宽假窗（回放语音轨「小尾巴」）。
        track = replay_timeline.build_voice_track(
            [{"timestamp_unix_ms": 1002000, "phase": "begin"},
             {"timestamp_unix_ms": 1002200, "phase": "begin"},
             {"timestamp_unix_ms": 1008000, "phase": "end"},
             {"timestamp_unix_ms": 1010200, "phase": "end"}],
            [], 1000000, 1015000)
        self.assertEqual(track, [{"kind": "window", "start_ms": 1002000,
                                  "end_ms": 1008000}])

    def test_single_begin_duplicate_end_absorbed(self):
        # begin,end,end 形态（先闭合、重复 end 后到）同样在吸收窗内吸收。
        track = replay_timeline.build_voice_track(
            [{"timestamp_unix_ms": 1002000, "phase": "begin"},
             {"timestamp_unix_ms": 1004000, "phase": "end"},
             {"timestamp_unix_ms": 1006000, "phase": "end"}],
            [], 1000000, 1010000)
        self.assertEqual(track, [{"kind": "window", "start_ms": 1002000,
                                  "end_ms": 1004000}])

    def test_lone_end_far_after_window_stays_visible(self):
        # 与上一闭合窗尾相距超过吸收窗的孤 end 不是重复打点——仍按
        # 「begin 丢失」产零宽点段保事件可见（吸收不吞并独立事件）。
        track = replay_timeline.build_voice_track(
            [{"timestamp_unix_ms": 1002000, "phase": "begin"},
             {"timestamp_unix_ms": 1004000, "phase": "end"},
             {"timestamp_unix_ms": 1041000, "phase": "end"}],
            [], 1000000, 1050000)
        self.assertEqual(track, [
            {"kind": "window", "start_ms": 1002000, "end_ms": 1004000},
            {"kind": "window", "start_ms": 1041000, "end_ms": 1041000},
        ])

    def test_unclosed_begin_before_track_end_clamps_to_zero_width(self):
        # 未闭合 begin 的收尾终点早于 begin 本身（marker 跨代晚到 / 时钟回拨/
        # 上一 run 的脏 begin 混进本代档）：钳成零宽点段，不产 start>end 倒挂窗
        # （前端倒挂窗会画出负长度条）。
        track = replay_timeline.build_voice_track(
            [{"timestamp_unix_ms": 1008000, "phase": "begin"}],
            [], 1000000, 1005000)
        self.assertEqual(track, [{"kind": "window", "start_ms": 1008000,
                                  "end_ms": 1008000}])

    def test_markers_paired_by_time_not_append_order(self):
        # jsonl 追加序与时间序交错（并发写盘）：先按 server 墙钟排序再配对，
        # 交错序不得错窗（end 先落盘、begin 后落盘仍是同一对）。
        track = replay_timeline.build_voice_track(
            [{"timestamp_unix_ms": 1004000, "phase": "end"},
             {"timestamp_unix_ms": 1002000, "phase": "begin"}],
            [], 1000000, 1010000)
        self.assertEqual(track, [{"kind": "window", "start_ms": 1002000,
                                  "end_ms": 1004000}])

    def test_asr_points_and_merged_sorting(self):
        # /asr 透传台账 → 识别点；与窗口按起点混排。
        markers = [{"timestamp_unix_ms": 1002000, "phase": "begin"},
                   {"timestamp_unix_ms": 1003000, "phase": "end"}]
        used = [{"timestamp_unix_ms": 1002500, "text": "把这个挪开",
                 "language": "zh", "ok": True, "path": "/asr/stream",
                 "duration_ms": 800, "audio_bytes": 4096},
                {"timestamp_unix_ms": 1002600, "text": None, "language": None,
                 "ok": False, "path": "/asr", "duration_ms": None,
                 "audio_bytes": 0}]
        track = replay_timeline.build_voice_track(
            markers, used, 1000000, 1010000)
        self.assertEqual([item["kind"] for item in track],
                         ["window", "asr", "asr"])
        self.assertEqual(track[1], {
            "kind": "asr", "at_ms": 1002500, "text": "把这个挪开",
            "language": "zh", "ok": True, "path": "/asr/stream",
            "duration_ms": 800, "audio_bytes": 4096,
            "audio_file": None, "retained": False})
        self.assertFalse(track[2]["ok"])
        self.assertIsNone(track[2]["text"])

    def test_asr_audio_file_and_takeover_audio_points(self):
        # 留存音频随识别点出契约（audio/xxx.wav 统一形态；穿越串钉死成
        # None）；接管理由 = 独立的 audio 点——语音提交带留存款内音频，纯文字
        # 提交（网页打字）无音频也出点（此前被跳过，理由从回看凭空消失）。
        used = [{"timestamp_unix_ms": 1002500, "text": None, "language": None,
                 "ok": True, "path": "/asr", "duration_ms": 300,
                 "audio_bytes": 2048, "audio_file": "audio/asr_1002500.wav",
                 "retained": True},
                {"timestamp_unix_ms": 1002600, "ok": False, "path": "/asr",
                 "audio_file": "../../etc/passwd"}]
        reasons = [
            {"audio": "takeover_reason_1004000.wav", "text": "瓶子歪了",
             "timestamp_unix_ms": 1004000},
            {"audio": "audio/takeover_reason_1005000.webm", "text": None,
             "timestamp_unix_ms": 1005000},
            # 纯文字理由（无留存音频）：出点，audio_file=None、text 保留。
            {"text": "打字提交的理由", "timestamp_unix_ms": 1006000},
            # 缺时刻（无落点）/ 文本音频全空 / 非法名 / 非法扩展名：不进契约。
            {"audio": "takeover_reason_1007000.wav"},
            {"timestamp_unix_ms": 1007500},
            {"audio": "../escape.wav", "timestamp_unix_ms": 1008000},
            {"audio": "takeover_reason_1009000.mp4", "timestamp_unix_ms": 1009000},
        ]
        track = replay_timeline.build_voice_track(
            [], used, 1000000, 1010000, takeover_reasons=reasons)
        self.assertEqual([item["kind"] for item in track],
                         ["asr", "asr", "audio", "audio", "audio"])
        self.assertEqual(track[0]["audio_file"], "audio/asr_1002500.wav")
        self.assertTrue(track[0]["retained"])
        self.assertIsNone(track[1]["audio_file"])
        self.assertEqual(track[2], {
            "kind": "audio", "at_ms": 1004000, "text": "瓶子歪了",
            "audio_file": "audio/takeover_reason_1004000.wav"})
        self.assertEqual(track[3]["audio_file"],
                         "audio/takeover_reason_1005000.webm")
        self.assertIsNone(track[3]["text"])
        self.assertEqual(track[4], {
            "kind": "audio", "at_ms": 1006000, "text": "打字提交的理由",
            "audio_file": None})

    def test_empty_inputs_yield_empty_track(self):
        # 旧包无 asr_markers/asr_used 档 → 空轨（一等退路，不是错误）。
        self.assertEqual(
            replay_timeline.build_voice_track(None, None, 1000, 2000), [])
        self.assertEqual(
            replay_timeline.build_voice_track([], [], 1000, 2000), [])


class WHEPAbsoluteClockTests(unittest.TestCase):
    """WHEP 录制包（2026-10-26）：帧时刻 = 机器绝对采集时刻。

    gRPC 包用相机 ROS header（timestamp_source=header）；WHEP 包的帧时刻由
    MediaMTX useAbsoluteTimestamp 从同一个 header 推出绝对 UTC
    （timestamp_source=whep_abs_capture_time）。两者是同一个物理钟，回放/绑定/
    对齐自检必须同权，否则 WHEP 包会退化成"样本时刻近似"档。
    """

    T0 = 1793000000000

    def samples(self):
        return [{"timestamp_unix_ms": self.T0 + index * 33 + 11,
                 "front_ts_unix_ms": self.T0 + index * 33,
                 "front_ts_source": "whep_abs_capture_time",
                 "path": f"frames/sample-{index}"}
                for index in range(10)]

    def test_bind_index_accepts_whep_absolute_clock(self):
        index = replay_timeline._build_bind_index(self.samples())
        self.assertEqual(len(index["stamped"]), 10)

    def test_receive_wallclock_is_not_a_frame_clock(self):
        samples = [dict(sample, front_ts_source="receive_wallclock")
                   for sample in self.samples()]
        self.assertEqual(replay_timeline._build_bind_index(samples)["stamped"], [])

    def test_watcher_snapshot_binds_by_whep_time(self):
        events = [{"phase": "watcher_judge", "seq": 1,
                   "triggered_ts_unix_ms": self.T0 + 400,
                   "snap_ts": (self.T0 + 3 * 33) / 1000.0}]
        item = replay_timeline.build_watcher_track(
            events, self.T0, self.samples())[0]
        self.assertEqual(item["video_binding"], "exact_ts")
        self.assertEqual(item["video_frame"], 3)
        self.assertEqual(item["binding_skew_ms"], 0)

    def test_alignment_reports_sub_frame_camera_delay(self):
        # WHEP：帧采集 → 样本落盘的链路延迟应在一帧以内（实测中位 11ms），
        # 而不是 gRPC 路径的 ~38ms；alignment 里如实给出。
        samples = [{"timestamp_unix_ms": self.T0 + index * 33 + 12,
                    "path": f"frames/s{index}"} for index in range(5)]
        videos = {"front": {
            "url_name": "front.mp4", "frames": 5, "fps": 30.0,
            "placement": "vfr", "t0_unix_ms": self.T0,
            "frame_time_ms": [self.T0 + index * 33 for index in range(5)],
            "frame_sample_ms": [self.T0 + index * 33 + 12 for index in range(5)],
        }}
        timeline = replay_timeline.build_timeline(
            "run-whep",
            {"started_at": self.T0 / 1000.0, "ended_at": self.T0 / 1000.0 + 1.0},
            [], [], [], [], {"videos": videos}, {"samples": samples})
        alignment = timeline["alignment"]
        self.assertEqual(alignment["video"]["front"]["placement"], "vfr")
        self.assertIn("VFR", alignment["clock"]["video"])
        self.assertEqual(alignment["camera_link_delay"]["median_ms"], 12)
        self.assertEqual(timeline["video_t0_ms"], self.T0)


class AlignmentGapSemanticsTests(unittest.TestCase):
    """压缩剪窗包：源时间戳间隔 ≠ 播放轴间隔；旧 VFR 墙钟包不做二次压缩。"""

    T0 = 1_000_000

    def _manifest(self, time_axis):
        # 4 帧：33ms 正常间隔 → 51328ms 暂停 → 33ms。源时间戳保留暂停，
        # 压缩播放轴把 [T0+34, T0+51361) 剪掉。
        video = {
            "url_name": "front.mp4", "frames": 4, "fps": 30.0,
            "placement": "vfr", "t0_unix_ms": self.T0,
            "frame_sample_ms": [self.T0, self.T0 + 33,
                                self.T0 + 51361, self.T0 + 51394],
        }
        if time_axis is not None:
            video["time_axis"] = time_axis
        return {
            "videos": {"front": video},
            "video": {"skip": {
                "flags": {"pause": True},
                "ranges": [{"start_ms": self.T0 + 34,
                            "end_ms": self.T0 + 51361,
                            "kinds": ["pause"]}],
            }},
        }

    def _timeline(self, time_axis):
        return replay_timeline.build_timeline(
            "run-gap",
            {"started_at": self.T0 / 1000.0,
             "ended_at": self.T0 / 1000.0 + 60.0},
            [], [], [], [], self._manifest(time_axis), {"samples": []})

    def test_compressed_vfr_separates_source_gap_from_playable_gap(self):
        timeline = self._timeline("compressed")
        front = timeline["alignment"]["video"]["front"]
        self.assertEqual(front["time_axis"], "compressed")
        # 旧名保留源时间戳语义；新别名把源间隔和压缩后播放间隔分开报。
        self.assertEqual(front["max_gap_ms"], 51328)
        self.assertEqual(front["source_max_gap_ms"], 51328)
        self.assertEqual(front["playable_max_gap_ms"], 33)
        self.assertIn("压缩播放轴", timeline["alignment"]["clock"]["video"])
        self.assertNotIn("绝对墙钟", timeline["alignment"]["clock"]["events"])

    def test_legacy_vfr_wall_axis_is_not_compressed_twice(self):
        timeline = self._timeline(None)
        front = timeline["alignment"]["video"]["front"]
        self.assertEqual(front["time_axis"], "unspecified")
        self.assertEqual(front["max_gap_ms"], 51328)
        self.assertIsNone(front["playable_max_gap_ms"])
        self.assertEqual(timeline["video_skip"]["ranges"], [])
        self.assertIn("墙钟帧时基", timeline["alignment"]["clock"]["video"])


class FrameSampleTableTests(unittest.TestCase):
    """F6 帧级回放索引：state.json samples[] → [{at_ms, name}]。"""

    def test_table_shape_and_junk_filtering(self):
        # path 取末段做目录名（与帧资产路由白名单同形状）；坏行（缺 ts/缺
        # path/末段带 ..）跳过；按 at_ms 排序输出。
        samples = [
            {"timestamp_unix_ms": 1002000, "path": "frames/sample-1002000-000002"},
            {"timestamp_unix_ms": 1001000, "path": "frames/sample-1001000-000001",
             "front_md5": "ab12cd34", "front_ts_unix_ms": 1000997},
            {"timestamp_unix_ms": 1003000},  # 缺 path
            {"path": "frames/sample-x"},  # 缺 ts
            {"timestamp_unix_ms": 1004000, "path": "frames/.."},  # 穿越形：跳过
        ]
        table = replay_timeline._frame_sample_table(samples)
        self.assertEqual(table, [
            {"at_ms": 1001000, "name": "sample-1001000-000001"},
            {"at_ms": 1002000, "name": "sample-1002000-000002"}])

    def test_table_cap_strides(self):
        # 超长 run 均匀抽样降密到 ≤cap（帧表只是定位索引，mp4 仍是连续播放面）；
        # 步进语义 = ceil 起步（20500/cap=20000 → stride 2 → 10250 点），首帧恒在。
        cap = replay_timeline._FRAME_SAMPLE_CAP
        samples = [{"timestamp_unix_ms": 1000000 + i,
                    "path": f"frames/sample-{1000000 + i}-{i:06d}"}
                   for i in range(cap + 500)]
        table = replay_timeline._frame_sample_table(samples)
        self.assertLessEqual(len(table), cap)
        self.assertGreater(len(table), cap // 2)
        self.assertEqual(table[0]["at_ms"], 1000000)  # 首帧恒在

    def test_empty_and_legacy(self):
        # 无录制包（生产 89/90 常态）→ 空表（一等退路）；旧档 path 不带
        # frames/ 前缀也能取到目录名。
        self.assertEqual(replay_timeline._frame_sample_table(None), [])
        self.assertEqual(replay_timeline._frame_sample_table([]), [])
        self.assertEqual(
            replay_timeline._frame_sample_table(
                [{"timestamp_unix_ms": 5, "path": "sample-5-000001"}]),
            [{"at_ms": 5, "name": "sample-5-000001"}])


class TakeoverMarkTests(unittest.TestCase):
    """watcher 轨道的「接管点」：无理由恒有、有理由照带、等效判定已标不重复。"""

    def test_mark_synthesized_without_reason(self):
        # 没输接管理由、没开等效判定：接管点照样标注——接管本身就是一次
        # 状态判断（这一刻，人判定需要接管）。
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web"),
            _takeover_event(1006000, "takeover_resumed_model",
                            session_id="s1"),
        ]
        marks = replay_timeline.build_takeover_marks(
            events, [], 1000000, 1010000)
        self.assertEqual(len(marks), 1)
        mark = marks[0]
        self.assertEqual(mark["at_ms"], 1003000)      # 受理墙钟（web 无 pressed）
        self.assertEqual(mark["state"], "takeover")
        self.assertEqual(mark["judge"], "human")
        self.assertEqual(mark["phase"], "takeover")
        self.assertIsNone(mark["reason"])             # 无理由诚实留空
        self.assertIsNone(mark["triggered_by"])       # 非等效判定底稿
        self.assertIsNone(mark["video_frame"])        # 无视频锚 → 一等退路

    def test_reason_carried_and_pressed_preferred(self):
        # 实体键接管 + 有理由：位置取 pressed 真值（「觉得需要接管」的一瞬），
        # 理由随点带出。
        events = [
            _takeover_event(1003000, "takeover_requested", session_id="s1",
                            source="physical_button",
                            requested_at_unix_ms=1002950,
                            pressed_at_unix_ms=1002800),
            _takeover_event(1003500, "takeover_reason_submitted",
                            session_id="s1", reason="夹爪卡住了"),
            _takeover_event(1006000, "takeover_run_ended", session_id="s1"),
        ]
        marks = replay_timeline.build_takeover_marks(
            events, [], 1000000, 1010000)
        self.assertEqual([(m["at_ms"], m["reason"]) for m in marks],
                         [(1002800, "夹爪卡住了")])

    def test_equivalent_judgment_suppresses_duplicate(self):
        # 会话区间内已有「接管等效判定」（带理由与「接」角标）→ 不重复合成；
        # 区间外的等效判定与本会话无关，照样出点。
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web"),
            _takeover_event(1006000, "takeover_resumed_model",
                            session_id="s1"),
        ]
        inside = [{"triggered_by": "takeover", "at_ms": 1004000}]
        self.assertEqual(
            replay_timeline.build_takeover_marks(
                events, inside, 1000000, 1010000), [])
        outside = [{"triggered_by": "takeover", "at_ms": 1009000}]
        self.assertEqual(len(replay_timeline.build_takeover_marks(
            events, outside, 1000000, 1010000)), 1)

    def test_two_sessions_two_marks_and_timeline_merge(self):
        # 多次接管 → 每会话一点；并入 watcher 轨道后与真实判定点统一按时刻排序。
        events = [
            _takeover_event(1003000, "takeover_requested",
                            session_id="s1", source="web"),
            _takeover_event(1004000, "takeover_resumed_model",
                            session_id="s1"),
            _takeover_event(1007000, "takeover_requested",
                            session_id="s2", source="web"),
            _takeover_event(1008000, "takeover_resumed_model",
                            session_id="s2"),
        ]
        timeline = replay_timeline.build_timeline(
            "run-x",
            {"started_at": 1000.0, "ended_at": 1100.0, "instruction": "抓",
             "run_mode": "joint"},
            [{"phase": "watcher_judge", "seq": 1, "state": "ongoing",
              "triggered_ts_unix_ms": 1005000}],
            events, [], [], None, None)
        states = [(w["at_ms"], w["state"]) for w in timeline["watchers"]]
        self.assertIn((1003000, "takeover"), states)
        self.assertIn((1007000, "takeover"), states)
        self.assertEqual(states, sorted(states))      # 与判定点混排升序


class BuildTimelineF5Tests(unittest.TestCase):
    """F5 e2e：manual action 带点级样本 + 顶层 voice 轨/takeover_samples 计数。"""

    def test_manual_action_carries_samples_and_voice_track(self):
        timeline = replay_timeline.build_timeline(
            "run-x",
            {"started_at": 1000.0, "ended_at": 1100.0, "duration_s": 100.0,
             "instruction": "抓取香蕉", "run_mode": "joint"},
            [],
            [_takeover_event(1003000, "takeover_requested", session_id="s1",
                             source="web",
                             requested_at_unix_ms=1002950,
                             pressed_at_unix_ms=1002900),
             _takeover_event(1014900, "trajectory_summary", session_id="s1",
                            trajectory={"left_path_m": 0.42, "right_path_m": 0.38,
                                        "sample_count": 5, "duration_ms": 11800.0}),
             _takeover_event(1015000, "takeover_run_ended", session_id="s1",
                             teleop_stopped_at_unix_ms=1014800)],
            [], [],
            # 画面全程覆盖（500f/5fps=100s→1100000）：呈现终点=run 记账终点，
            # manual 段不被画面截断，显式钟区间原样可见。
            {"videos": {"front": {"url_name": "front.mp4", "frames": 500,
                                  "width": 1280, "height": 720, "fps": 5.0}}},
            {"samples": [{"timestamp_unix_ms": 1000000, "path": "frames/s-1"}]},
            takeover_trajectory=[
                {"event": "state_sample", "session_id": "s1",
                 "timestamp_unix_ms": 1003100 + i,
                 "robot_timestamp_unix_ms": 1003100 + i,
                 "left": {"end_pose": [i, 0.2, 0.3], "gripper": 0.5},
                 "right": {"end_pose": [i, 0.2, 0.3], "gripper": 0.5}}
                for i in range(5)],
            asr_markers=[
                {"timestamp_unix_ms": 1003200, "phase": "begin"},
                {"timestamp_unix_ms": 1003500, "phase": "end"}],
            asr_used=[{"timestamp_unix_ms": 1003400, "text": "太远了往回",
                       "language": "zh", "ok": True, "path": "/asr",
                       "duration_ms": 250, "audio_bytes": 2048}])
        # manual 段：显式钟区间（1002950→1014800）+ 点级样本直通。
        manual = timeline["actions"][1]
        self.assertEqual(manual["scheme"], "manual")
        self.assertEqual((manual["start_ms"], manual["end_ms"]),
                         (1002950, 1014800))
        self.assertEqual(manual["sample_total"], 5)
        self.assertEqual(len(manual["samples"]), 5)
        self.assertEqual(manual["samples"][0]["at_ms"], 1003100)
        # 模型段不背样本（点级是人工遥操的底层真值；模型段真值在包内
        # trajectory.jsonl）。
        self.assertIsNone(timeline["actions"][0]["samples"])
        self.assertIsNone(timeline["actions"][2]["samples"])
        # 顶层计数 = 逐 action 样本求和；语音轨窗口+识别点混排就位。
        self.assertEqual(timeline["takeover_samples"], 5)
        self.assertEqual([item["kind"] for item in timeline["voice"]],
                         ["window", "asr"])
        self.assertEqual(timeline["voice"][1]["text"], "太远了往回")
        # detail 点明全量帧数（抽样 cap 内=全量 5 帧）。
        self.assertIn("点级 5 帧", manual["detail"])

    def test_legacy_package_yields_empty_f5_tracks(self):
        # 旧包（无三新档）：voice=[] / takeover_samples=0 / manual 段样本恒
        # None——键恒在、空值一等，前端不做存在性分叉。
        timeline = replay_timeline.build_timeline(
            "run-x",
            {"started_at": 1000.0, "ended_at": 1100.0, "instruction": "抓",
             "run_mode": "joint"},
            [], [_takeover_event(1003000, "takeover_requested",
                                 session_id="s1", source="web"),
                 _takeover_event(1015000, "takeover_resumed_model",
                                 session_id="s1")],
            [], [], None, None)
        manual = timeline["actions"][1]
        self.assertEqual(timeline["voice"], [])
        self.assertEqual(timeline["takeover_samples"], 0)
        self.assertIsNone(manual["samples"])
        self.assertIsNone(manual["sample_total"])
        self.assertNotIn("点级", manual["detail"])


class BuildTimelineTests(unittest.TestCase):
    """顶层组装：契约键全量 + 视频锚点 + v1 键兼容（只加不改）。"""

    def test_full_contract_shape_and_video_anchors(self):
        timeline = replay_timeline.build_timeline(
            "run-x",
            {"started_at": 1000.0, "ended_at": 1100.0, "duration_s": 100.0,
             "instruction": "抓取香蕉", "run_mode": "joint"},
            [{"phase": "watcher_judge", "seq": 1, "state": "complete",
              "triggered_ts_unix_ms": 1009000}],
            [], [{"phase": "cycle_complete", "cycle": 1},
                 {"phase": "cycle_complete", "final": True, "cycles": 1}],
            [{"event": "task_result", "task_id": "run-x", "verdict": "complete"}],
            {"videos": {"front": {"url_name": "front.mp4", "frames": 415,
                                  "width": 1280, "height": 720, "fps": 5.0}}},
            {"samples": [{"timestamp_unix_ms": 999000, "path": "frames/s-1"},
                         {"timestamp_unix_ms": 1000500, "path": "frames/s-2"}]})
        self.assertEqual(
            set(timeline), {"task_id", "duration_s", "started_at_unix_ms",
                            "ended_at_unix_ms", "instructions", "actions",
                            # 2026-11 加性：指令变更审计 + 实测生效段。
                            "instruction_changes", "instruction_effective",
                            "watchers", "videos", "video_t0_ms", "samples",
                            # F5.3/F5.1 加性顶层键：语音轨 + 接管点级计数。
                            "voice", "takeover_samples", "frame_samples",
                            # F7 加性顶层键：运动波形轨（无数据 None）。
                            "motion",
                            # F10 加性顶层键：无动作空闲区间（空列表）。
                            "idle_ranges",
                            # F12 加性顶层键：Mails 轨道（空列表）。
                            "mails", "video_skip", "system0_id",
                            # 2026-10-26 加性顶层键：时间对齐自检报告。
                            "alignment"})
        # 带视频锚：呈现终点 = video_t0(999000) + 415f/5fps(83s) = 1082000，
        # 早于 run 记账终点 1100000——契约 duration/ended 落到画面播完处，
        # 记账尾巴（停流/编码/打包空隙）不摊薄轨道。
        self.assertEqual(timeline["duration_s"], 82.0)
        self.assertEqual(timeline["started_at_unix_ms"], 1000000)
        self.assertEqual(timeline["ended_at_unix_ms"], 1082000)
        # 单块 instruction 覆盖 [started, 呈现终点]；顶层 verdict 兜底进轨道。
        self.assertEqual((timeline["instructions"][0]["start_ms"],
                          timeline["instructions"][0]["end_ms"]),
                         (1000000, 1082000))
        self.assertEqual(timeline["instructions"][0]["verdict"], "complete")
        self.assertEqual([a["scheme"] for a in timeline["actions"]], ["model"])
        self.assertEqual(timeline["actions"][0]["cycles"], 1)
        self.assertEqual(timeline["videos"]["front"]["frames"], 415)
        self.assertEqual(timeline["video_t0_ms"], 999000)
        self.assertEqual(timeline["samples"], 2)

    def test_terminated_multi_step_video_cap(self):
        # run-3daef1b74e32 事故形态：5 步清单在第 3 步被打断（纠偏中人工终止）——
        # 有真实边界的步 3 吃到画面播完处；未执行的步 4/5 零宽贴呈现终点；
        # 记账尾巴（57s 包 24s 画面）不再出现在时间轴上。
        timeline = replay_timeline.build_timeline(
            "run-z",
            {"started_at": 1000.0, "ended_at": 1057.0, "duration_s": 57.0,
             "instructions": ["步一", "步二", "步三", "步四", "步五"],
             "run_mode": "joint"},
            [{"phase": "watcher_judge", "step": 1, "state": "complete",
              "triggered_ts_unix_ms": 1003000},
             {"phase": "watcher_judge", "step": 2, "state": "complete",
              "triggered_ts_unix_ms": 1007000},
             {"phase": "watcher_judge", "step": 3, "state": "mistake",
              "triggered_ts_unix_ms": 1013000}],
            None, [], [],
            {"videos": {"front": {"url_name": "front.mp4", "frames": 120,
                                  "width": 1280, "height": 720, "fps": 5.0}}},
            {"samples": [{"timestamp_unix_ms": 1000000, "path": "frames/s"}]})
        # 呈现终点 = 1000000 + 120/5×1000 = 1024000（画面 24s），记账尾巴砍掉。
        self.assertEqual(timeline["duration_s"], 24.0)
        self.assertEqual(timeline["ended_at_unix_ms"], 1024000)
        self.assertEqual(
            [(i["start_ms"], i["end_ms"]) for i in timeline["instructions"]],
            [(1000000, 1007000), (1007000, 1013000), (1013000, 1024000),
             (1024000, 1024000), (1024000, 1024000)])
        # 运动段同样收到呈现终点。
        self.assertEqual(timeline["actions"][0]["end_ms"], 1024000)

    def test_missing_package_yields_empty_video_anchors(self):
        # 无录制包/未勾选录制：videos={} / video_t0_ms=null / samples=0。
        timeline = replay_timeline.build_timeline(
            "run-y", {"started_at": 1000.0, "ended_at": 1005.0}, [], None,
            None, None, None, None)
        self.assertEqual(timeline["videos"], {})
        self.assertIsNone(timeline["video_t0_ms"])
        self.assertEqual(timeline["samples"], 0)
        self.assertEqual(timeline["watchers"], [])
        self.assertEqual(timeline["actions"][0]["detail"],
                         "模型执行（无 vla.log 周期数据）")


class MotionSeriesTests(unittest.TestCase):
    """F7 运动波形轨：模型指令轨迹 + 人工段实测状态合并、降密与退化。"""

    def _cmd_point(self, ts_ms, lx=0.1, rx=0.2):
        return {"event": "point", "index": 0, "timestamp_unix_ms": ts_ms,
                "left_pose": [lx, 0.0, 0.3, 0.0, 0.0, 0.0, 1.0],
                "right_pose": [rx, 0.0, 0.3, 0.0, 0.0, 0.0, 1.0],
                "left_gripper": 1.0, "right_gripper": 1.0}

    def _state_sample(self, ts_ms, lx=0.1, rx=0.2):
        return {"event": "state_sample", "timestamp_unix_ms": ts_ms,
                "session_id": "s1",
                "left": {"end_pose": [lx, 0.0, 0.3], "gripper": 1.0},
                "right": {"end_pose": [rx, 0.0, 0.3], "gripper": 1.0}}

    def test_none_when_both_sources_missing(self):
        # 老包无 trajectory.jsonl 且无人工采样 → None（一等退路，非错误）。
        self.assertIsNone(replay_timeline.build_motion_series(None, None))
        self.assertIsNone(replay_timeline.build_motion_series([], []))
        timeline = replay_timeline.build_timeline(
            "run-m0", {"started_at": 1000.0, "ended_at": 1005.0},
            [], None, None, None, None, None)
        self.assertIsNone(timeline["motion"])

    def test_model_points_only(self):
        motion = replay_timeline.build_motion_series(
            [self._cmd_point(1030), self._cmd_point(1010),
             self._cmd_point(1020)], [])
        self.assertEqual(motion["total"], 3)
        self.assertEqual([p["at_ms"] for p in motion["points"]],
                         [1010, 1020, 1030])
        self.assertEqual(motion["points"][0]["src"], "model")
        self.assertEqual(motion["points"][0]["left_xyz"], [0.1, 0.0, 0.3])
        self.assertEqual(motion["points"][0]["right_xyz"], [0.2, 0.0, 0.3])

    def test_manual_points_merge_in_time_order(self):
        # 模型段 1000/3000 时段 + 人工段 2000 时段：合并后时间序排序、来源保留。
        motion = replay_timeline.build_motion_series(
            [self._cmd_point(3000), self._cmd_point(1000)],
            [self._state_sample(2000)])
        self.assertEqual([(p["at_ms"], p["src"]) for p in motion["points"]],
                         [(1000, "model"), (2000, "manual"), (3000, "model")])
        self.assertEqual(motion["total"], 3)

    def test_clockless_and_malformed_points_dropped(self):
        # F3.5 前老款无钟点（ts=0/None）与畸形 pose 进不了时间轴 → 丢弃；
        # 半畸形点（一侧坏）保留另一侧。
        motion = replay_timeline.build_motion_series(
            [self._cmd_point(0),
             {"event": "point"},
             {"event": "point", "timestamp_unix_ms": 1000,
              "left_pose": ["bad"], "right_pose": [0.2, 0.0, 0.3]},
             {"event": "trajectory_dump", "timestamp_unix_ms": 999}],
            [])
        self.assertEqual(motion["total"], 1)
        self.assertIsNone(motion["points"][0]["left_xyz"])
        self.assertEqual(motion["points"][0]["right_xyz"], [0.2, 0.0, 0.3])

    def test_cap_sampling_keeps_first_last(self):
        rows = [self._cmd_point(1000 + i * 10) for i in range(10)]
        motion = replay_timeline.build_motion_series(rows, [], cap=4)
        self.assertEqual(motion["total"], 10)
        self.assertLessEqual(len(motion["points"]), 4)
        self.assertEqual(motion["points"][0]["at_ms"], 1000)
        self.assertEqual(motion["points"][-1]["at_ms"], 1090)

    def test_branch_points_marked_as_branch_src(self):
        # F8：被放弃侧枝的指令点进波形，src=branch 与主线区分（前端虚线）。
        branch_point = dict(self._cmd_point(1050))
        branch_point["event"] = "branch_point"
        branch_point["branch_id"] = "trajectory-branch-2-1"
        motion = replay_timeline.build_motion_series(
            [self._cmd_point(1000), branch_point, self._cmd_point(1100)], [])
        self.assertEqual([(p["at_ms"], p["src"]) for p in motion["points"]],
                         [(1000, "model"), (1050, "branch"),
                          (1100, "model")])

    def test_build_timeline_attaches_motion(self):
        motion = replay_timeline.build_timeline(
            "run-m1", {"started_at": 1000.0, "ended_at": 1005.0},
            [], None, None, None, None, None,
            takeover_trajectory=[self._state_sample(1500)],
            command_trajectory=[self._cmd_point(1200)])
        self.assertIsNotNone(motion["motion"])
        self.assertEqual([(p["at_ms"], p["src"]) for p in motion["motion"]["points"]],
                         [(1200, "model"), (1500, "manual")])


class TestMotionIdleRanges(unittest.TestCase):
    """F10：无动作空闲区间（全量运动点推导）——模型推理延迟/弹窗输入等待/
    步间判定空档，供前端「连贯动作」模式连同回退/回放调整段一并隐藏。"""

    def _cmd_point(self, ts_ms):
        return {"event": "point", "timestamp_unix_ms": ts_ms,
                "left_pose": [0.1, 0.0, 0.3], "right_pose": [0.2, 0.0, 0.3]}

    def _state_sample(self, ts_ms):
        return {"event": "state_sample", "timestamp_unix_ms": ts_ms,
                "session_id": "s1",
                "left": {"end_pose": [0.1, 0.0, 0.3], "gripper": 1.0},
                "right": {"end_pose": [0.2, 0.0, 0.3], "gripper": 1.0}}

    def test_empty_when_no_points(self):
        # 两源皆无（老包/纯观测 run）→ 空列表（一等退路）。
        self.assertEqual(replay_timeline.motion_idle_ranges(None, None), [])
        self.assertEqual(replay_timeline.motion_idle_ranges([], []), [])

    def test_dense_motion_has_no_idle(self):
        # 动作期点距（实测块内 <50ms）远小于阈值 → 无空闲。
        rows = [self._cmd_point(t) for t in (1000, 1050, 1090, 1120)]
        self.assertEqual(replay_timeline.motion_idle_ranges(rows, []), [])

    def test_gap_between_chunks_detected(self):
        # 两段动作之间的 1400ms 空档（推理延迟）→ 一个空闲区间。
        rows = [self._cmd_point(t) for t in (1000, 1100, 2500, 2600)]
        self.assertEqual(
            replay_timeline.motion_idle_ranges(rows, []),
            [{"start_ms": 1100, "end_ms": 2500}])

    def test_mixed_model_and_manual_sources(self):
        # 人工段 10Hz 采样与模型指令同源判定：人工→模型 1400ms 空档检出。
        ranges = replay_timeline.motion_idle_ranges(
            [self._cmd_point(2500), self._cmd_point(1000)],
            [self._state_sample(1100)])
        self.assertEqual(ranges, [{"start_ms": 1100, "end_ms": 2500}])

    def test_threshold_boundary(self):
        # 恰 150ms → 检出（≥ 阈值，块间百毫秒级微停顿也切）；149ms → 不算
        # 空闲（人工段 10Hz 采样 100ms 节拍的安全边距内）。
        rows = [self._cmd_point(1000), self._cmd_point(1150),
                self._cmd_point(1299), self._cmd_point(1300)]
        self.assertEqual(
            replay_timeline.motion_idle_ranges(rows, []),
            [{"start_ms": 1000, "end_ms": 1150}])

    def test_leading_and_trailing_idle_clamped_to_bounds(self):
        # 起步（首推理/弹窗等待）与收尾（终局判定）空闲都检出，并裁进
        # [start, end] 呈现边界内。
        rows = [self._cmd_point(2000), self._cmd_point(2100)]
        ranges = replay_timeline.motion_idle_ranges(
            rows, [], start_ms=1000, end_ms=6000)
        self.assertEqual(ranges, [{"start_ms": 1000, "end_ms": 2000},
                                  {"start_ms": 2100, "end_ms": 6000}])
        # 不给边界 → 只有中段空闲。
        self.assertEqual(replay_timeline.motion_idle_ranges(rows, []), [])

    def test_branch_points_do_not_fill_gaps(self):
        # branch = 已回退作废的侧枝指令，不算「真实确定的运动」——其时段由
        # rolled_back 隐藏负责，空闲判定剔除，宁缺勿假。
        rows = ([self._cmd_point(1000)]
                + [dict(self._cmd_point(t), event="branch_point",
                        branch_id="trajectory-branch-2-1")
                   for t in (1500, 2000, 2500)]
                + [self._cmd_point(3000)])
        self.assertEqual(
            replay_timeline.motion_idle_ranges(rows, []),
            [{"start_ms": 1000, "end_ms": 3000}])

    def test_hold_popup_wait_is_true_idle(self):
        # run-6afee5c1a4bf 帧差审计结论：判定弹窗（human_hold）悬停期机械臂
        # 伺服锁位、画面逐帧零位移——等待被抢占的原型就是真空闲，整段检出。
        rows = [self._cmd_point(1000), self._cmd_point(1100),
                self._cmd_point(11400)]
        self.assertEqual(
            replay_timeline.motion_idle_ranges(rows, []),
            [{"start_ms": 1100, "end_ms": 11400}])

    def test_build_timeline_emits_idle_ranges_key(self):
        # wire 恒在键：无轨迹 → 空数组；大空档 → 检出。
        timeline = replay_timeline.build_timeline(
            "run-idle0", {"started_at": 1000.0, "ended_at": 1005.0},
            [], None, None, None, None, None)
        self.assertEqual(timeline["idle_ranges"], [])
        timeline = replay_timeline.build_timeline(
            "run-idle1", {"started_at": 1.0, "ended_at": 6.0},
            [], None, None, None, None, None,
            command_trajectory=[self._cmd_point(2000), self._cmd_point(2100)])
        self.assertEqual(timeline["idle_ranges"],
                         [{"start_ms": 1000, "end_ms": 2000},
                          {"start_ms": 2100, "end_ms": 6000}])


class MailTrackTests(unittest.TestCase):
    """F12 Mails 轨道：归属过滤、两源归并、等级/类别/收发编码、原件透传。"""

    @staticmethod
    def _mail(ts_ms, message_id, **fields):
        mail = {"message_id": message_id, "ts_unix_ms": ts_ms,
                "from": "cerebellum:inst1", "to": "brain:main",
                "event": "progress", "task_id": "run-x",
                "thread_id": "run-x", "subject": "阶段性汇报"}
        mail.update(fields)
        return mail

    def test_foreign_run_mails_filtered_and_ordered(self):
        # outbox 切片是全局切片：其它 run 的邮件按关联键剔除；本 run 的件按
        # ts_unix_ms 排序（不依赖切片里的追加序）。
        mails = [
            self._mail(1002000, "<m2@cerebellum>"),
            self._mail(1009000, "<m-other@cerebellum>", task_id="run-other",
                       thread_id="run-other", correlation_id="run-other"),
            self._mail(1001000, "<m1@cerebellum>"),
        ]
        items = replay_timeline.build_mail_track(mails, [], "run-x")
        self.assertEqual([i["message_id"] for i in items],
                         ["<m1@cerebellum>", "<m2@cerebellum>"])
        self.assertEqual([i["deliveries"] for i in items],
                         [["primary"], ["primary"]])

    def test_correlation_or_reply_key_also_claims_the_mail(self):
        # 回复件的 thread 指向本 run 的请求 id 即可归属（task_id 字段不是唯一
        # 归属键：progress/monitor_alert 之外的事件不必带它）。
        mails = [{"message_id": "<r1@cerebellum>", "ts_unix_ms": 1001000,
                  "from": "cerebellum:inst1", "to": "brain:main",
                  "event": "task_result", "in_reply_to": "run-x",
                  "thread_id": "run-x"}]
        items = replay_timeline.build_mail_track(mails, [], "run-x")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["in_reply_to"], "run-x")

    def test_self_inbox_merges_into_one_node(self):
        # Monitor 抄送自己：同一封既在 outbox（主发）又在 run 自留信箱（被抄送
        # 收到）——归并成一个节点，deliveries 记两条事实，不重复成两点。
        mail = self._mail(1001000, "<m1@cerebellum>", level=3,
                          cc=[{"name": "小脑监视·自留", "address": "self"}])
        items = replay_timeline.build_mail_track([mail], [dict(mail)], "run-x")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["deliveries"], ["primary", "cc_self"])
        self.assertEqual(items[0]["cc"],
                         [{"name": "小脑监视·自留", "address": "self"}])

    def test_self_inbox_only_mail_is_received(self):
        # 只有自留信箱里有（本机作为被抄送方收到的件）：direction=in。
        mail = self._mail(1001000, "<m1@cerebellum>",
                          **{"from": "cerebellum:other"})
        items = replay_timeline.build_mail_track([], [mail], "run-x")
        self.assertEqual(items[0]["deliveries"], ["cc_self"])
        self.assertEqual(items[0]["direction"], "out")
        inbound = self._mail(1002000, "<m2@cerebellum>",
                             **{"from": "brain:main", "event": "long_memory_update"})
        items = replay_timeline.build_mail_track([], [inbound], "run-x")
        self.assertEqual(items[0]["direction"], "in")
        self.assertEqual(items[0]["category"], "memory")

    def test_declared_level_beats_derivation(self):
        # Monitor 的阶段汇报刻意把 progress/tier=mid 从推导档 2 降到 3；声明
        # level 优先。缺声明的件按事件推导（与 mail.ts defaultLevel 同映射）。
        derived = replay_timeline.build_mail_track(
            [self._mail(1001000, "<d@cerebellum>", tier="mid")], [], "run-x")
        self.assertEqual((derived[0]["level"], derived[0]["level_declared"]),
                         (2, False))
        declared = replay_timeline.build_mail_track(
            [self._mail(1001000, "<c@cerebellum>", tier="mid", level=3)],
            [], "run-x")
        self.assertEqual((declared[0]["level"], declared[0]["level_declared"]),
                         (3, True))
        # 非法等级（超出 1/2/3 或 bool）按未声明处理，不臆造成有效档。
        illegal = replay_timeline.build_mail_track(
            [self._mail(1001000, "<i@cerebellum>", level=7)], [], "run-x")
        self.assertEqual((illegal[0]["level"], illegal[0]["level_declared"]),
                         (3, False))

    def test_level_derivation_matches_shared_mapping(self):
        self.assertEqual(replay_timeline.default_mail_level("task_result", None), 1)
        self.assertEqual(replay_timeline.default_mail_level("task_step", None), 2)
        self.assertEqual(replay_timeline.default_mail_level("progress", "mid"), 2)
        self.assertEqual(replay_timeline.default_mail_level("progress", None), 3)
        self.assertEqual(replay_timeline.default_mail_level("whatever", None), 3)

    def test_category_by_event(self):
        mails = [
            self._mail(1001000, "<p@cerebellum>", event="progress", tier="mid"),
            self._mail(1002000, "<a@cerebellum>", event="monitor_alert", level=1),
            self._mail(1003000, "<s@cerebellum>", event="task_step"),
            self._mail(1004000, "<r@cerebellum>", event="task_result"),
            self._mail(1005000, "<u@cerebellum>", event="anomaly"),
        ]
        items = replay_timeline.build_mail_track(mails, [], "run-x")
        self.assertEqual([i["category"] for i in items],
                         ["progress", "alert", "step", "result", "other"])

    def test_digest_prefers_event_body(self):
        step = self._mail(1001000, "<s@cerebellum>", event="task_step",
                          completed_step=2, completed_instruction="抓取香蕉",
                          next_instruction="放入白筐")
        items = replay_timeline.build_mail_track([step], [], "run-x")
        self.assertEqual(items[0]["digest"], "步 2 完成：抓取香蕉 → 下一步：放入白筐")
        alert = self._mail(1002000, "<a@cerebellum>", event="monitor_alert",
                           level=1, summary="小兔子出现在左前方")
        items = replay_timeline.build_mail_track([alert], [], "run-x")
        self.assertEqual(items[0]["digest"], "小兔子出现在左前方")

    def test_clockless_or_idless_mails_dropped(self):
        # 没有时间帧的邮件在时间轴上无处安放；没有 message_id 无法归并身份。
        items = replay_timeline.build_mail_track([
            {"event": "progress", "task_id": "run-x"},
            {"message_id": "<n@cerebellum>", "event": "progress", "task_id": "run-x"},
            "not-a-dict",
        ], [None, {}], "run-x")
        self.assertEqual(items, [])

    def test_full_envelope_preserved_for_detail_panel(self):
        mail = self._mail(1001000, "<m1@cerebellum>", level=1,
                          from_name="小脑监视", from_addr="http://c:5099/mail",
                          to_name="brain", summary="叙事正文",
                          memory_scope="scope-1", mid_seq=4)
        items = replay_timeline.build_mail_track([mail], [], "run-x")
        self.assertEqual(items[0]["mail"], mail)
        self.assertEqual(items[0]["from_name"], "小脑监视")
        self.assertEqual(items[0]["to_name"], "brain")

    def test_build_timeline_emits_mails_key(self):
        # wire 恒在键：旧包/无监视 run = 空列表（一等退路，不是缺键）。
        timeline = replay_timeline.build_timeline(
            "run-m0", {"started_at": 1000.0, "ended_at": 1005.0},
            [], None, None, None, None, None)
        self.assertEqual(timeline["mails"], [])
        timeline = replay_timeline.build_timeline(
            "run-x", {"started_at": 1000.0, "ended_at": 1005.0},
            [], None, None, [self._mail(1001000, "<m1@cerebellum>")], None, None,
            self_inbox_events=[self._mail(1001000, "<m1@cerebellum>")])
        self.assertEqual(len(timeline["mails"]), 1)
        self.assertEqual(timeline["mails"][0]["deliveries"],
                         ["primary", "cc_self"])


if __name__ == "__main__":
    unittest.main()


class RtcContinuousActionTrackTests(unittest.TestCase):
    """RTC continuous 的逐拍估算窗口合并（run-4f2cdab67191 现场反馈）。

    vla.log 的 cycle 窗口是「本拍 elapsed − motion_ms」推算值；RTC 下一拍在
    上一拍播放期间已装载，逐拍画块会留下 ~200ms 假空档。合并规则只作用于
    同一段内相邻、未失败/未回滚的 model 动作，并保留带内 handoff 刻度。
    """

    @staticmethod
    def _model(start, end, cycle, timing="estimated"):
        return replay_timeline._action_shape(
            start, end, "model", f"cycle {cycle}",
            f"模型执行：cycle {cycle}", cycles=1, timing=timing)

    def test_adjacent_rtc_cycles_merge_and_keep_handoffs(self):
        actions = [self._model(1000, 1400, 1), self._model(1600, 2000, 2),
                   self._model(2200, 2600, 3)]
        events = [{"phase": "rtc_continuous_enabled"},
                  {"phase": "rtc_stream_handoff"},
                  {"phase": "rtc_stream_handoff"}]
        merged = replay_timeline._merge_rtc_continuous_actions(actions, events)
        self.assertEqual(len(merged), 1)
        block = merged[0]
        self.assertTrue(block["rtc_continuous"])
        self.assertEqual(block["start_ms"], 1000)
        self.assertEqual(block["end_ms"], 2600)
        self.assertEqual(block["cycles"], 3)
        self.assertEqual(block["rtc_handoffs"], 2)
        self.assertEqual(block["handoffs_ms"], [1600, 2200])
        self.assertEqual(block["timing"], "estimated")
        self.assertIn("3 拍", block["detail"])
        self.assertIn("2 次交接", block["detail"])

    def test_non_rtc_run_is_untouched(self):
        actions = [self._model(1000, 1400, 1), self._model(1600, 2000, 2)]
        merged = replay_timeline._merge_rtc_continuous_actions(actions, [])
        self.assertEqual(merged, actions)

    def test_large_gap_and_manual_segment_are_not_merged(self):
        actions = [self._model(1000, 1400, 1), self._model(3000, 3400, 2)]
        events = [{"phase": "rtc_continuous_enabled"}]
        merged = replay_timeline._merge_rtc_continuous_actions(actions, events)
        self.assertEqual(len(merged), 2)

        manual = replay_timeline._action_shape(1500, 1900, "manual", "人工接管", "")
        actions = [self._model(1000, 1400, 1), manual,
                   self._model(1700, 2100, 2)]
        merged = replay_timeline._merge_rtc_continuous_actions(actions, events)
        self.assertEqual([a["scheme"] for a in merged], ["model", "manual", "model"])

    def test_measured_windows_stay_measured(self):
        actions = [self._model(1000, 1400, 1, "measured"),
                   self._model(1500, 1900, 2, "measured")]
        merged = replay_timeline._merge_rtc_continuous_actions(
            actions, [{"phase": "rtc_continuous_enabled"}])
        self.assertEqual(merged[0]["timing"], "measured")


class RtcMixedTimingProvenanceTests(unittest.TestCase):
    """RTC 连续带的逐拍时间来源：一拍中断不得抹掉整段实测成色。

    真实证据 run-d113b2111163：18 个 rtc_chunk_window（命令首末墙钟实测）之后
    是 1 个 stop 中断的 cycle_preempted（无 exec_first/last，只能推算）。旧合并
    只把带级 timing 置 estimated，回放页显示「0 实测 / 1 推算」；本组测试钉死
    新契约：timing=mixed、timing_counts={measured:18,estimated:1}、rtc_chunks
    按拍保留来源，且不同 RTC session / stop→restart 不拼成一条带。
    """

    SESSION_A = "a" * 32
    SESSION_B = "b" * 32

    @staticmethod
    def _window(cycle, start_ms, end_ms, session_id):
        return {"phase": "rtc_chunk_window", "cycle": cycle,
                "session_id": session_id,
                "request_id": f"runtime-{cycle}",
                "exec_first_unix_ms": start_ms,
                "exec_last_unix_ms": end_ms}

    def test_chunk_service_url_uses_committed_inference_and_legacy_cycle(self):
        events = [
            {"phase": "rtc_continuous_enabled"},
            {"phase": "rtc_stream_handoff", "request_id": "load-one",
             "inference_request_id": "inference-one"},
            {**self._window(1, 1_000_100, 1_000_400, self.SESSION_A),
             "load_request_id": "load-one"},
            {"phase": "cycle_complete", "cycle": 1,
             "vla_uri": "wss://stale-config.test/model"},
            {**self._window(2, 1_000_500, 1_000_800, self.SESSION_A),
             "vla_uri": "wss://second.test/model#secret"},
            self._window(3, 1_000_900, 1_001_200, self.SESSION_A),
            {"phase": "rtc_stream_stopped", "session_id": self.SESSION_A},
            {"phase": "cycle_complete", "cycle": 4,
             "exec_first_unix_ms": 1_002_200, "exec_last_unix_ms": 1_002_500,
             "vla_uri": "wss://legacy.test/model"},
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1_000_000, 1_003_000, [], 4, 4, events,
            robot_rpc_events=[{"event": "vla_inference", "request_id": "inference-one",
                               "uri": "wss://user:secret@first.test/model?token=secret"}])
        self.assertEqual(len(actions), 2)
        self.assertIsNone(actions[0]["vla_uri"])
        self.assertEqual([chunk["vla_uri"] for chunk in actions[0]["rtc_chunks"]],
                         ["wss://first.test/model", "wss://second.test/model", None])
        self.assertEqual(actions[1]["vla_uri"], "wss://legacy.test/model")

    def test_interrupted_tail_keeps_measured_chunks_and_reports_mixed(self):
        events = [
            {"phase": "rtc_continuous_enabled"},
            {"phase": "rtc_stream_handoff", "cycle": 1,
             "session_id": self.SESSION_A},
            self._window(1, 1_000_100, 1_000_400, self.SESSION_A),
            self._window(2, 1_000_500, 1_000_800, self.SESSION_A),
            self._window(3, 1_000_900, 1_001_200, self.SESSION_A),
            # Terminal stop of the same physical session: the last loaded chunk
            # is interrupted and has no measured command window.
            {"phase": "rtc_stream_stopped", "cycle": 3,
             "session_id": self.SESSION_A, "reason": "stop_sentinel"},
            {"phase": "cycle_preempted", "cycle": 4,
             "elapsed_s": 1.36, "cycle_ms": 160, "motion_ms": 100,
             "reason": "stop_sentinel"},
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1_000_000, 1_002_000, [], 4, 4, events)
        self.assertEqual(len(actions), 1)
        band = actions[0]
        self.assertTrue(band["rtc_continuous"])
        self.assertEqual(band["cycles"], 4)
        self.assertEqual(band["timing"], "mixed")
        self.assertEqual(band["timing_counts"],
                         {"measured": 3, "estimated": 1})
        self.assertEqual(band["rtc_session_id"], self.SESSION_A)
        self.assertEqual(
            [(chunk["cycle"], chunk["timing"])
             for chunk in band["rtc_chunks"]],
            [(1, "measured"), (2, "measured"),
             (3, "measured"), (4, "estimated")])
        self.assertTrue(all(chunk["session_id"] == self.SESSION_A
                            for chunk in band["rtc_chunks"]))
        self.assertIn("3 拍实测命令墙钟", band["detail"])
        self.assertIn("1 拍推算", band["detail"])

        report = replay_timeline._alignment_report(
            videos={}, video_t0_ms=1_000_000, start_ms=1_000_000,
            samples=[], actions=actions, motion={},
            robot_rpc_events=[], vla_events=events)
        self.assertEqual(report["action_timing"]["measured"], 3)
        self.assertEqual(report["action_timing"]["estimated"], 1)
        self.assertEqual(report["action_timing"]["rtc_measured_cycles"], 3)
        self.assertEqual(report["action_timing"]["rtc_estimated_cycles"], 1)
        self.assertIn("3 拍实测命令墙钟", report["clock"]["actions"])

    def test_stop_restart_with_new_rtc_session_is_not_merged(self):
        # Real shape from run-8771b9b4a6c5: stop→new session, next measured
        # window is only ~50ms later.  Session identity, not the 800ms gap,
        # must keep the two physical runs apart.
        events = [
            {"phase": "rtc_continuous_enabled"},
            {"phase": "rtc_stream_handoff", "cycle": 1,
             "session_id": self.SESSION_A},
            self._window(1, 1_000_100, 1_000_400, self.SESSION_A),
            {"phase": "rtc_stream_stopped", "cycle": 1,
             "session_id": self.SESSION_A, "reason": "cycle_error"},
            {"phase": "rtc_stream_handoff", "cycle": 2,
             "session_id": self.SESSION_B},
            self._window(2, 1_000_450, 1_000_750, self.SESSION_B),
        ]
        actions = replay_timeline.build_action_track(
            {"run_mode": "joint", "execution_scheme": "model"},
            1_000_000, 1_002_000, [], 2, 2, events)
        self.assertEqual([a["scheme"] for a in actions], ["model", "model"])
        self.assertEqual([a["rtc_session_id"] for a in actions],
                         [self.SESSION_A, self.SESSION_B])
        self.assertFalse(any(a.get("rtc_continuous") for a in actions))

    def test_late_old_window_does_not_reassign_new_session_tail(self):
        events = [
            {'phase': 'rtc_stream_handoff', 'cycle': 1, 'session_id': 'old'},
            {'phase': 'rtc_stream_handoff', 'cycle': 2, 'session_id': 'new'},
            {'phase': 'rtc_chunk_window', 'cycle': 1, 'session_id': 'old'},
            {'phase': 'cycle_preempted', 'cycle': 3},
        ]
        self.assertEqual(replay_timeline._rtc_cycle_sessions(events)[3], 'new')

    def test_cycle_sessions_prefer_window_and_inherit_tail(self):
        events = [
            {"phase": "rtc_stream_handoff", "cycle": 1,
             "session_id": self.SESSION_A},
            {"phase": "cycle_complete", "cycle": 1},
            {"phase": "rtc_stream_stopped", "cycle": 1,
             "session_id": self.SESSION_A},
            {"phase": "cycle_preempted", "cycle": 2},
            {"phase": "rtc_stream_handoff", "cycle": 3,
             "session_id": self.SESSION_B},
            self._window(3, 1_000_100, 1_000_400, self.SESSION_B),
            # Older emitters wrote a measured window without session_id; it
            # must inherit the current physical session, not become "unknown"
            # and cut the continuous band.
            {"phase": "rtc_chunk_window", "cycle": 4,
             "exec_first_unix_ms": 1_000_500,
             "exec_last_unix_ms": 1_000_800},
        ]
        self.assertEqual(replay_timeline._rtc_cycle_sessions(events), {
            1: self.SESSION_A,
            2: self.SESSION_A,   # same-session interrupted tail stays put
            3: self.SESSION_B,   # window's own session wins after restart
            4: self.SESSION_B,   # session-less window inherits current session
        })


class RtcAlignmentReportTests(unittest.TestCase):
    def test_rtc_report_counts_cycles_and_handoffs(self):
        actions = [replay_timeline._action_shape(
            1000, 2600, "model", "RTC · 3 拍", "RTC 连续执行",
            cycles=3, timing="estimated", rtc_continuous=True, rtc_handoffs=2)]
        report = replay_timeline._alignment_report(
            videos={}, video_t0_ms=1000, start_ms=1000, samples=[],
            actions=actions, motion={}, robot_rpc_events=[], vla_events=[])
        self.assertIn("RTC 连续执行：3 拍", report["clock"]["actions"])
        self.assertEqual(report["action_timing"]["rtc_cycles"], 3)
        self.assertEqual(report["action_timing"]["rtc_handoffs"], 2)


class RtcBandMotionAlignmentTests(unittest.TestCase):
    def test_band_end_follows_last_measured_motion(self):
        action = replay_timeline._action_shape(
            1000, 2000, "model", "RTC · 3 拍", "RTC 连续执行",
            cycles=3, timing="estimated", rtc_continuous=True, rtc_handoffs=2,
            handoffs_ms=[1300, 1600])
        points = [
            {"at_ms": 1100, "left_xyz": [0, 0, 0], "right_xyz": [0, 0, 0]},
            {"at_ms": 1500, "left_xyz": [0.01, 0, 0], "right_xyz": [0.01, 0, 0]},
            {"at_ms": 2300, "left_xyz": [0.02, 0, 0], "right_xyz": [0.02, 0, 0]},
        ]
        out = replay_timeline._align_rtc_bands_to_motion([action], points, 3000)
        self.assertEqual(out[0]["start_ms"], 1000)
        self.assertEqual(out[0]["end_ms"], 2300)
        self.assertIn("保留命令窗口起点", out[0]["detail"])
        self.assertEqual(out[0]["handoffs_ms"], [1300, 1600])

    def test_measured_command_start_keeps_early_gripper_and_small_arm_motion(self):
        first_command = 1794759544067
        action = replay_timeline._action_shape(first_command, 1794759553286,
            "model", "RTC · 4 拍", "实测命令窗口", cycles=4, timing="measured",
            rtc_continuous=True)
        points = [
            {"at_ms": first_command + 5, "left_xyz": [0, 0, 0], "right_xyz": [0, 0, 0]},
            {"at_ms": 1794759545035, "left_xyz": [.025, 0, 0], "right_xyz": [0, 0, 0]},
        ]
        out = replay_timeline._align_rtc_bands_to_motion([action], points, 1794759553502)
        self.assertEqual(out[0]["start_ms"], first_command)
        self.assertLess(out[0]["start_ms"], 1794759544086)  # first retained video frame
        self.assertEqual(out[0]["timing"], "measured")


class RtcChunkWindowTests(unittest.TestCase):
    def test_hot_transition_keeps_loaded_chunk_without_cycle_complete(self):
        events = [
            {"phase": "rtc_chunk_window", "cycle": 19,
             "exec_first_unix_ms": 1001000, "exec_last_unix_ms": 1001200},
            {"phase": "instruction_changed", "cycle": 19},
            {"phase": "rtc_chunk_window", "cycle": 20,
             "exec_first_unix_ms": 1001210, "exec_last_unix_ms": 1001400},
            {"phase": "cycle_complete", "cycle": 20, "elapsed_s": 1.4,
             "cycle_ms": 1000, "motion_ms": 500},
        ]
        self.assertEqual(replay_timeline.vla_cycle_windows(events, 1000000), [
            (1001000, 1001200, 19, "measured"),
            (1001210, 1001400, 20, "measured"),
        ])

    def test_duplicate_bookkeeping_cannot_duplicate_a_measured_chunk(self):
        events = [
            {"phase": "rtc_chunk_window", "cycle": 1,
             "exec_first_unix_ms": 1001000, "exec_last_unix_ms": 1001200},
            {"phase": "cycle_preempted", "cycle": 1},
            {"phase": "cycle_complete", "cycle": 1},
        ]
        self.assertEqual(replay_timeline.vla_cycle_windows(events, 1000000),
                         [(1001000, 1001200, 1, "measured")])

    def test_rtc_chunk_window_wins_over_estimated_cycle(self):
        events = [
            {"phase": "rtc_chunk_window", "cycle": 1,
             "exec_first_unix_ms": 1001000, "exec_last_unix_ms": 1001200},
            {"phase": "cycle_complete", "cycle": 1, "elapsed_s": 1.4,
             "cycle_ms": 1000, "motion_ms": 500},
        ]
        windows = replay_timeline.vla_cycle_windows(events, 1000000)
        self.assertEqual(windows, [(1001000, 1001200, 1, "measured")])

    def test_invalid_rtc_window_falls_back_to_estimate(self):
        events = [
            {"phase": "rtc_chunk_window", "cycle": 1,
             "exec_first_unix_ms": -1, "exec_last_unix_ms": 1001200},
            {"phase": "cycle_complete", "cycle": 1, "elapsed_s": 1.4,
             "cycle_ms": 1000, "motion_ms": 500},
        ]
        windows = replay_timeline.vla_cycle_windows(events, 1000000)
        self.assertEqual(windows, [(1000900, 1001400, 1, "estimated")])


def test_shared_frame_reference_binds_reencoded_receipt_frame_without_md5():
    from replay_timeline import _bind_judge_snapshot
    identity='a'*32+':7'
    samples=[{'timestamp_unix_ms':1000,'front_ts_unix_ms':1000,
              'front_ts_source':'receive_wallclock','front_frame_id':identity}]
    assert _bind_judge_snapshot(samples,1000,'different-jpeg',snap_frame_id=identity)==(0,'exact_ts',0)
    # A different epoch/frame must not bind solely because timestamps match.
    assert _bind_judge_snapshot(samples,1000,None,snap_frame_id='b'*32+':7')==(None,'none',None)
    assert _bind_judge_snapshot(samples,999,None,snap_frame_id=identity)==(None,'none',None)


def test_shared_initial_previous_references_are_inherited_and_do_not_cross_epochs():
    identity='a'*32+':1'
    samples=[{'timestamp_unix_ms':1000,'front_ts_unix_ms':1000,
              'front_ts_source':'receive_wallclock','front_frame_id':identity}]
    events=[{'phase':'watcher_judge','seq':3,'state':'ongoing','triggered_ts_unix_ms':3000,
             'initial_ts':1.,'initial_frame_id':identity,'initial_md5':'reencoded',
             'prev_ts':1.,'prev_frame_id':'b'*32+':1','prev_md5':'reencoded'},
            {'phase':'watcher_stop','seq':3,'state':'complete','triggered_ts_unix_ms':3100}]
    items=replay_timeline.build_watcher_track(events,0,samples)
    assert len(items)==2
    for item in items:
        assert item['initial_video_frame']==0
        assert item['initial_video_binding']=='exact_ts'
        assert item['prev_video_frame'] is None
        assert item['prev_video_binding']=='none'


class InstructionChangeTrackTests(unittest.TestCase):
    """Instruction-change audit: requested vs ACK vs measured effective command.

    These are pure-builder tests.  IO/package-only integration lives in
    ``test_recordings.py``; frontend clipping lives in the web suite.
    """

    START = 1_000_000
    END = 1_010_000

    def _track(self, vla, watcher=None, plan_updates=None):
        run_meta = {"started_at": self.START / 1000.0,
                    "ended_at": self.END / 1000.0}
        return replay_timeline.build_instruction_change_track(
            run_meta, self.START, self.END, watcher or [], vla,
            plan_updates=plan_updates)

    @staticmethod
    def _identity(text, *, mode="step", goal="g-1", step=1, revision=1,
                  episode=None):
        return {"instruction": text, "mode": mode, "goal_id": goal,
                "step_id": step, "correction_episode": episode,
                "revision": revision}

    @staticmethod
    def _requested(old, new, at_ms, **extra):
        return {"phase": "rtc_instruction_transition_requested",
                "session_id": "s-1", "reason": "instruction_changed",
                "source": "monitor", "old": old, "new": new,
                "requested_at_unix_ms": at_ms, **extra}

    @staticmethod
    def _applied(old, new, at_ms, request_id="load-1", cycle=5):
        return {"phase": "rtc_instruction_transition_applied",
                "session_id": "s-1", "reason": "instruction_changed",
                "source": "monitor", "old": old, "new": new,
                "request_id": request_id, "ack_received_at_unix_ms": at_ms,
                "cycle": cycle}

    @staticmethod
    def _window(text, start_ms, end_ms, *, cycle=5, goal="g-1", step=1,
                mode="step", revision=1, episode=None, load_request_id="load-1"):
        return {"phase": "rtc_chunk_window", "cycle": cycle,
                "request_id": f"runtime-{cycle}", "session_id": "s-1",
                "load_request_id": load_request_id,
                "instruction": text, "instruction_mode": mode,
                "goal_id": goal, "step_id": step,
                "correction_episode": episode, "plan_revision": revision,
                "commit_plan_revision": revision,
                "exec_first_unix_ms": start_ms, "exec_last_unix_ms": end_ms}

    def test_manual_hot_edit_uses_plan_operation_and_measured_boundary(self):
        # The real fixture's shape: replace keeps step_id=1 but changes goal_id;
        # it is a hot edit, not a Plan step advance.  plan_updates supplies the
        # requested clock; the first measured command window supplies effective.
        old = self._identity("整理桌面", goal="g-old", revision=1)
        new = self._identity("继续整理桌面上的物品", goal="g-new", revision=2)
        vla = [
            self._window("整理桌面", 1_000_800, 1_001_200, cycle=4, goal="g-old"),
            self._requested(old, new, 1_001_000),
            self._applied(old, new, 1_001_500, request_id="load-2", cycle=5),
            self._window("继续整理桌面上的物品", 1_001_600, 1_001_900,
                         cycle=5, goal="g-new", revision=2, load_request_id="load-2"),
            self._window("继续整理桌面上的物品", 1_002_000, 1_002_400,
                         cycle=6, goal="g-new", revision=2, load_request_id="load-2"),
        ]
        plan = [{"schema_version": 1, "revision": 2, "operation": "replace",
                 "source": "runtime_api", "at": 1_000.9,
                 "change": {"operation": "replace",
                            "replacement": ["继续整理桌面上的物品"]}}]
        changes, effective = self._track(vla, plan_updates=plan)
        self.assertEqual(len(changes), 1)
        change = changes[0]
        self.assertEqual(change["category"], "manual_edit")
        self.assertEqual(change["status"], "applied")
        self.assertEqual(change["old_text"], "整理桌面")
        self.assertEqual(change["new_text"], "继续整理桌面上的物品")
        self.assertEqual(change["requested_ms"], 1_001_000)
        self.assertEqual(change["requested_time_source"], "requested_at_unix_ms")
        self.assertEqual(change["applied_ms"], 1_001_500)
        self.assertEqual(change["effective_ms"], 1_001_600)
        self.assertEqual(change["effective_time_source"], "rtc_chunk_window")
        self.assertEqual(change["window_cycle"], 5)
        self.assertEqual(change["revision"], 2)
        # Final applied instruction extends to the run/presentation end.
        new_segments = [s for s in effective if s["text"] == "继续整理桌面上的物品"]
        self.assertEqual(new_segments[-1]["end_ms"], self.END)

    def test_step_advance_is_plan_step_not_manual_edit(self):
        old = self._identity("step one", goal="g-1", step=1, revision=1)
        new = self._identity("step two", goal="g-2", step=2, revision=2)
        watcher = [{"phase": "watcher_step_advance", "seq": 1,
                    "completed_step": 1, "step": 2, "total": 2,
                    "instruction": "step two", "judge": "model",
                    "ts_unix_ms": 1_002_000}]
        vla = [
            self._window("step one", 1_000_800, 1_001_200, cycle=1, goal="g-1"),
            self._requested(old, new, 1_002_000),
            self._applied(old, new, 1_002_300, request_id="load-2", cycle=6),
            self._window("step two", 1_002_500, 1_002_900, cycle=6,
                         goal="g-2", step=2, revision=2, load_request_id="load-2"),
        ]
        changes, _ = self._track(vla, watcher=watcher)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["category"], "plan_step")
        self.assertIn(changes[0]["requested_time_source"],
                      ("watcher_step_advance", "requested_at_unix_ms"))
        self.assertEqual(changes[0]["old_text"], "step one")
        self.assertEqual(changes[0]["new_text"], "step two")
        self.assertEqual(changes[0]["status"], "applied")

    def test_same_text_different_goal_is_a_real_change(self):
        old = self._identity("same text", goal="g-1", step=1, revision=1)
        new = self._identity("same text", goal="g-2", step=1, revision=2)
        vla = [
            self._window("same text", 1_000_800, 1_001_200, cycle=1, goal="g-1"),
            self._requested(old, new, 1_001_000),
            self._applied(old, new, 1_001_500, request_id="load-2", cycle=5),
            self._window("same text", 1_001_700, 1_002_000, cycle=5,
                         goal="g-2", revision=2, load_request_id="load-2"),
        ]
        changes, effective = self._track(vla)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["old_text"], "same text")
        self.assertEqual(changes[0]["new_text"], "same text")
        self.assertEqual(changes[0]["category"], "manual_edit")
        self.assertEqual(changes[0]["old"]["goal_id"], "g-1")
        self.assertEqual(changes[0]["new"]["goal_id"], "g-2")
        specs = {s["goal_id"] for s in effective if s["start_ms"] >= 1_001_000}
        self.assertEqual(specs, {"g-2"})

    def test_correction_enter_update_and_return_to_parent(self):
        base = self._identity("base task", goal="g-base", step=1, revision=1)
        corr1 = self._identity("fix one", mode="correction", goal="g-base",
                               step=1, revision=2, episode=1)
        corr2 = self._identity("fix two", mode="correction", goal="g-base",
                               step=1, revision=3, episode=1)
        back = self._identity("base task", goal="g-base", step=1, revision=4)
        watcher = [
            {"phase": "watcher_correction_start", "seq": 2, "step": 1,
             "episode": 1, "depth": 1, "mistake_reason": "missed",
             "ts_unix_ms": 1_002_000},
            {"phase": "watcher_correction_apply", "seq": 2, "step": 1,
             "episode": 1, "depth": 1, "instruction": "fix one",
             "ts_unix_ms": 1_002_100},
            {"phase": "watcher_correction_done", "seq": 4, "step": 1,
             "episode": 1, "depth": 1, "resolved": True,
             "note": "complete", "instruction": "fix two",
             "ts_unix_ms": 1_004_000},
        ]
        vla = [
            {"phase": "execution_goal", "ts": 1_000.5, "cycle": 1,
             "goal_id": "g-base", "plan_revision": 1,
             "instruction": "base task", "instruction_mode": "step",
             "correction_episode": None},
            self._requested(base, corr1, 1_002_200, reason="correction"),
            self._applied(base, corr1, 1_002_300, request_id="load-c1", cycle=6),
            self._window("fix one", 1_002_400, 1_002_800, cycle=6,
                         goal="g-base", mode="correction", revision=2, episode=1,
                         load_request_id="load-c1"),
            self._requested(corr1, corr2, 1_003_200, reason="correction_update"),
            self._applied(corr1, corr2, 1_003_300, request_id="load-c2", cycle=7),
            self._window("fix two", 1_003_400, 1_003_900, cycle=7,
                         goal="g-base", mode="correction", revision=3, episode=1,
                         load_request_id="load-c2"),
            self._requested(corr2, back, 1_004_100, reason="correction_return"),
            self._applied(corr2, back, 1_004_200, request_id="load-b", cycle=8),
            self._window("base task", 1_004_300, 1_004_900, cycle=8,
                         goal="g-base", revision=4, load_request_id="load-b"),
        ]
        changes, _ = self._track(vla, watcher=watcher)
        categories = [(c["category"], c["subtype"]) for c in changes]
        self.assertIn(("mistake_correction", "enter"), categories)
        self.assertIn(("mistake_correction", "update"), categories)
        self.assertIn(("correction_return", "return"), categories)
        entered = next(c for c in changes
                       if (c["category"], c["subtype"]) == ("mistake_correction", "enter"))
        self.assertEqual(entered["parent_goal_id"], "g-base")
        self.assertEqual(entered["correction_episode"], 1)
        returned = next(c for c in changes if c["category"] == "correction_return")
        self.assertEqual(returned["old_text"], "fix two")
        self.assertEqual(returned["new_text"], "base task")
        self.assertEqual(returned["parent_goal_id"], "g-base")
        self.assertEqual(returned["status"], "applied")

    def test_cancelled_a_b_a_never_shows_b_as_executed(self):
        a = self._identity("A", goal="g-a", step=1, revision=1)
        b = self._identity("B", goal="g-b", step=1, revision=2)
        vla = [
            self._window("A", 1_000_800, 1_001_200, cycle=1, goal="g-a"),
            self._requested(a, b, 1_001_000),
            {"phase": "rtc_instruction_transition_cancelled", "session_id": "s-1",
             "reason": "reverted_to_applied_identity", "old": b, "new": a,
             "cancelled_at_unix_ms": 1_002_000},
            self._window("A", 1_002_300, 1_002_800, cycle=2, goal="g-a"),
        ]
        changes, effective = self._track(vla)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["status"], "cancelled")
        self.assertIsNone(changes[0]["effective_ms"])
        self.assertEqual(changes[0]["old_text"], "A")
        self.assertEqual(changes[0]["new_text"], "B")
        self.assertFalse(any(segment["text"] == "B" for segment in effective))
        self.assertEqual({segment["text"] for segment in effective}, {"A"})

    def test_race_keeps_old_physical_window_and_new_effective_boundary(self):
        a = self._identity("A", goal="g-a", step=1, revision=1)
        b = self._identity("B", goal="g-b", step=1, revision=2)
        vla = [
            self._window("A", 1_000_800, 1_001_100, cycle=1, goal="g-a"),
            self._requested(a, b, 1_001_000),
            {"phase": "rtc_instruction_transition_superseded", "session_id": "s-1",
             "request_id": "load-1", "committed": a, "desired": b,
             "reason": "newer_instruction_landed_during_submit",
             "ack_received_at_unix_ms": 1_001_300, "cycle": 5},
            # Old candidate physically keeps executing after the newer request.
            self._window("A", 1_001_200, 1_001_500, cycle=5, goal="g-a"),
            self._applied(a, b, 1_001_700, request_id="load-2", cycle=6),
            self._window("B", 1_001_800, 1_002_300, cycle=6,
                         goal="g-b", revision=2, load_request_id="load-2"),
        ]
        changes, _ = self._track(vla)
        self.assertEqual(len(changes), 1)
        change = changes[0]
        self.assertEqual(change["status"], "applied")
        self.assertEqual(change["effective_ms"], 1_001_800)
        self.assertEqual(change["race"]["committed"]["instruction"], "A")
        self.assertEqual(change["race"]["desired"]["instruction"], "B")
        self.assertEqual(change["race"]["physical_ms"], 1_001_200)
        self.assertEqual(change["race"]["physical_end_ms"], 1_001_500)
        # Physical order is visible in the event trail.
        self.assertEqual([e["type"] for e in change["events"]],
                         ["requested", "superseded", "applied"])

    def test_rejected_transition_is_not_a_successful_segment(self):
        a = self._identity("A", goal="g-a", step=1, revision=1)
        b = self._identity("B", goal="g-b", step=1, revision=2)
        vla = [
            self._window("A", 1_000_800, 1_001_200, cycle=1, goal="g-a"),
            self._requested(a, b, 1_001_000),
            {"phase": "rtc_instruction_transition_degraded", "session_id": "s-1",
             "reason": "instruction_transition_load_rejected",
             "old": a, "new": b, "error": "prefix rejected",
             "ack_received_at_unix_ms": 1_001_500},
        ]
        changes, effective = self._track(vla)
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0]["status"], "degraded")
        self.assertIsNone(changes[0]["effective_ms"])
        self.assertFalse(any(segment["text"] == "B" for segment in effective))
        self.assertEqual(changes[0]["events"][-1]["error"], "prefix rejected")

    def test_old_unknown_evidence_is_not_classified_or_measured(self):
        # Old vla.log: execution_goal only, mode absent, no transitions/windows.
        old = {"instruction": "old text", "goal_id": "g-1", "revision": 1}
        new = {"instruction": "new text", "goal_id": "g-2", "revision": 2}
        vla = [
            {"phase": "execution_goal", "ts": 1_000.5, "cycle": 1,
             "goal_id": "g-1", "plan_revision": 1, "instruction": "old text"},
            {"phase": "execution_goal", "ts": 1_002.0, "cycle": 2,
             "goal_id": "g-2", "plan_revision": 2, "instruction": "new text"},
        ]
        changes, effective = self._track(vla)
        self.assertEqual(len(changes), 1)
        change = changes[0]
        self.assertEqual(change["category"], "unknown")
        self.assertEqual(change["old_text"], "old text")
        self.assertEqual(change["new_text"], "new text")
        self.assertEqual(change["requested_time_source"], "execution_goal")
        self.assertTrue(change["requested_estimated"])
        self.assertEqual(change["status"], "pending")
        self.assertIsNone(change["effective_ms"])
        self.assertEqual(effective, [])

    def test_plan_replace_without_vla_keeps_pending_unknown_old_text(self):
        plan = [{"schema_version": 1, "revision": 2, "operation": "replace",
                 "source": "runtime_api", "at": 1_003.0,
                 "change": {"operation": "replace",
                            "replacement": ["new text"]}}]
        changes, effective = self._track([], plan_updates=plan)
        self.assertEqual(len(changes), 1)
        change = changes[0]
        self.assertEqual(change["category"], "manual_edit")
        self.assertEqual(change["status"], "pending")
        self.assertIsNone(change["old_text"])
        self.assertEqual(change["new_text"], "new text")
        self.assertEqual(change["source"], "runtime_api")
        self.assertEqual(change["requested_time_source"], "plan_updates")
        self.assertIsNone(change["effective_ms"])
        self.assertEqual(effective, [])


def test_correction_return_without_watcher_log_uses_committed_identity():
    from replay_timeline import _classify_instruction_change
    category, subtype, basis = _classify_instruction_change(
        {'mode': 'correction', 'step_id': 1, 'instruction': 'repair'},
        {'mode': 'step', 'step_id': 1, 'instruction': 'original'}, set())
    assert (category, subtype) == ('correction_return', 'return')
    assert basis == 'correction overlay released'


def test_instruction_ack_clock_does_not_reuse_its_carried_request_clock():
    from replay_timeline import _instruction_event_ms
    assert _instruction_event_ms({
        'phase': 'rtc_instruction_transition_applied',
        'requested_at_unix_ms': 1000, 'ack_received_at_unix_ms': 1340,
    }) == (1340, 'ack_received_at_unix_ms')
    assert _instruction_event_ms({
        'phase': 'rtc_instruction_transition_cancelled',
        'requested_at_unix_ms': 1000, 'cancelled_at_unix_ms': 1250,
    }) == (1250, 'cancelled_at_unix_ms')
