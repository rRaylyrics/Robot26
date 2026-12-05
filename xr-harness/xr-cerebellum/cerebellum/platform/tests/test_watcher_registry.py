import sys
import unittest
from pathlib import Path


PLATFORM_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLATFORM_DIR))

from watcher_registry import (  # noqa: E402
    WATCHER_BACKENDS,
    WATCHER_REGISTRY,
    WATCHER_SCHEME_ORDER,
    WATCHER_STATE_VOCAB,
    WATCHER_TYPES,
    resolve_watcher_judge,
    state_capability,
    validate_watcher_states,
    watcher_schemes_payload,
)
# saved_cadence_keys_to_drop 已随 settings 域下沉到 settings_store（Step 3/4 拆分）：
# 本用例组改指新模块，规则本身（显式旧 Hz 有值 → 摘掉保存的统一间隔默认）零变化。
import data_sources.settings_store as settings_store  # noqa: E402
from data_sources.settings_store import saved_cadence_keys_to_drop  # noqa: E402


# Contract §2.1 (docs/reference/WATCHER_CONTRACT.md): args every watcher must accept.
REQUIRED_ARGS = (
    "--task", "--stop-file", "--brain-url", "--brain-id", "--mail-outbox",
    "--instance-id", "--task-id", "--result-marker", "--vla-exit-file",
)
# Contract §4: mail-envelope metadata args every watcher must accept.
METADATA_ARGS = ("--watcher-scheme", "--group-id")


class RegistryIntegrityTests(unittest.TestCase):
    # 求解器入口 vs 遗留标识（2026-09 拆分）：runner_entrypoint 是真正被拉起的
    # 文件/包入口，缺失即注册表指向不存在的进程；runner 仅作历史源码标识保留，
    # 源码锁测试仍按它定位。两者都在注册表里显式声明，不许只有一个。
    def test_runners_exist(self):
        for scheme_id, entry in WATCHER_REGISTRY.items():
            if entry.get("mode") in ("external", "passive"):
                self.assertIsNone(entry["runner"])
                self.assertIsNone(entry["runner_entrypoint"])
                continue
            entrypoint = PLATFORM_DIR / entry["runner_entrypoint"]
            self.assertTrue(entrypoint.is_file(),
                            f"{scheme_id}: missing entrypoint {entrypoint}")
            self.assertTrue((PLATFORM_DIR / entry["runner"]).exists(),
                            f"{scheme_id}: legacy runner id {entry['runner']} has no source")

    def test_entry_shape(self):
        for scheme_id, entry in WATCHER_REGISTRY.items():
            self.assertEqual(entry["id"], scheme_id)
            for key in ("label", "description", "mode", "runner", "wire",
                        "surface", "verdicts", "parameters", "capabilities"):
                self.assertIn(key, entry, f"{scheme_id} missing {key}")
            self.assertIn(entry["wire"]["watcher_type"], WATCHER_TYPES)
            self.assertIn(entry["mode"], ("automatic", "manual", "external", "passive"))

    def test_listed_schemes_match_order(self):
        listed = tuple(
            entry["id"] for entry in WATCHER_REGISTRY.values() if entry.get("listed", True)
        )
        self.assertEqual(WATCHER_SCHEME_ORDER, listed)
        self.assertEqual(WATCHER_SCHEME_ORDER,
                         ("link", "human", "rules"))

    def test_wire_facets_are_stable(self):
        # Additive external modes: existing vlm/human/rules facets unchanged.
        self.assertEqual(WATCHER_TYPES, ("vlm", "human", "rules", "agent", "none"))
        # Guard V4/Shadow 已整链移除：判定进程只剩常驻 Kimi VLM。
        # agent/none 是 run 模式，不是可显式选择的 VLM backend。
        self.assertEqual(WATCHER_BACKENDS, ("kimi",))

    def test_schemes_payload_lists_products_only(self):
        payload = watcher_schemes_payload()
        ids = [s["id"] for s in payload["schemes"]]
        self.assertEqual(ids, ["link", "human", "rules"])
        # Additive API/MCP discovery for run-scoped external modes; WebUI
        # continues to render only `schemes`.
        self.assertEqual([item["id"] for item in payload["run_modes"]],
                         ["agent", "none"])

    def test_rules_entry_surface_and_facets(self):
        # 规则判定头建制事实锁：同一 watcher.py runner、规则 wire 类型、Link
        # 同款泳道画面、全三态（2026-10：完成票=归位规则、失败票=无运动判
        # 失败规则、纠错态=人工辅助点击/后续规则槽位）、无模型系能力。
        entry = WATCHER_REGISTRY["rules"]
        # 2026-09 拆分：runner 由单文件改为 watcher 包（实现按关注点拆分），
        # 拉起入口显式钉在 runner_entrypoint（argv 表在 watcher/main.py）。
        self.assertEqual(entry["runner"], "watcher")
        self.assertEqual(entry["runner_entrypoint"], "watcher/__main__.py")
        self.assertEqual(entry["wire"]["watcher_type"], "rules")
        self.assertEqual(entry["surface"], "link-lanes")
        self.assertEqual(entry["supported_states"],
                         ["complete", "mistake", "error"])
        self.assertEqual(entry["verdicts"], ["complete", "error"])
        self.assertFalse(entry["capabilities"]["progress"])
        self.assertFalse(entry["capabilities"]["human_verdict"])
        self.assertFalse(entry["capabilities"]["memory"])
        self.assertTrue(entry["capabilities"]["early_stop"])
        # 滑窗连判防抖与停机权是规则头的参数；任务预设/thinking/采样节奏不是
        # （2026-09 v3：判定间隔属探针实现细节，内部固定 0.2s，收回面板参数）。
        for key in ("enforce_stop", "link_confirm_n",
                    "link_confirm_window", "watcher_states",
                    "motion_judge", "motion_judge_timeout_s"):
            self.assertIn(key, entry["parameters"], f"rules missing param {key}")
        for key in ("task_type", "thinking_judge", "mid_term_s",
                    "judge_interval_s"):
            self.assertNotIn(key, entry["parameters"])

    def test_rules_lanes_and_backend_normalization(self):
        # 规则头记忆车道恒关（中期/长期是模型概念），backend 归一 kimi。
        # 2026-10 起 watcher 进程内车道整链退役（resolve_lanes/memory_attachable
        # 对照面已随死代码删除）：中期唯一来源 = Monitor 邮件，长期 = 通讯桥/
        # Monitor tier=long 邮件；泳道模型只剩 judge lane。
        self.assertEqual(WATCHER_REGISTRY["rules"]["lanes"], {"judge": "builtin"})
        scheme_id, wtype, backend, _, _ = resolve_watcher_judge(
            {"watcher_scheme": "rules"})
        self.assertEqual((scheme_id, wtype, backend), ("rules", "rules", "kimi"))
        # 规则头未声明后端时也回 kimi（与人工同纪律）。
        _, wtype2, backend2, _, _ = resolve_watcher_judge(
            {"watcher_type": "rules", "watcher_backend": "kimi"})
        self.assertEqual((wtype2, backend2), ("rules", "kimi"))

    def test_rules_state_capability(self):
        # 规则判定头上限 = 注册表声明（2026-10 起全三态：完成票=归位规则、
        # 失败票=无运动判失败规则、纠错态=人工辅助点击）。
        self.assertEqual(state_capability("rules", "kimi"),
                         ["complete", "mistake", "error"])
        states, err = validate_watcher_states(["complete"], state_capability("rules", "kimi"))
        self.assertEqual((states, err), (["complete"], None))
        states, err = validate_watcher_states(
            ["error"], state_capability("rules", "kimi"))
        self.assertEqual((states, err), (["error"], None))
        # 词表外（ongoing 恒定中间态）依旧出上限。
        states, err = validate_watcher_states(
            ["ongoing"], state_capability("rules", "kimi"))
        self.assertIsNone(states)
        self.assertIn("ongoing", err)

    def test_runners_accept_contract_args(self):
        # 契约 argv 的声明点：人工头仍是单文件；watcher 包的 argv 表在
        # watcher/main.py（拆分后那是唯一读 argv 的地方）。
        sources = {
            "watcher": ("watcher/main.py",),
            "human_watcher.py": ("human_watcher.py",),
        }
        for scheme_id, entry in WATCHER_REGISTRY.items():
            if entry.get("mode") in ("external", "passive"):
                continue
            source = "".join((PLATFORM_DIR / name).read_text(encoding="utf-8")
                             for name in sources.get(entry["runner"], [entry["runner_entrypoint"]]))
            for flag in REQUIRED_ARGS + METADATA_ARGS:
                self.assertIn(flag, source,
                              f"{scheme_id} ({entry['runner']}) rejects {flag}")


class StateCapabilityTests(unittest.TestCase):
    """判定状态能力上限（supported_states）与 /run 圈选校验（watcher_states）。"""

    def test_entries_declare_supported_states(self):
        for scheme_id, entry in WATCHER_REGISTRY.items():
            states = entry.get("supported_states")
            self.assertIsInstance(states, list, f"{scheme_id}: missing supported_states")
            if scheme_id != "none":
                self.assertTrue(states, f"{scheme_id}: empty supported_states")
            else:
                self.assertEqual(states, [], "passive mode has no verdict states")
            self.assertTrue(set(states) <= set(WATCHER_STATE_VOCAB))

    def test_capability_comes_from_the_registry_only(self):
        # 2026-09 取消 watcher_tasks 预设层后，能力上限只有一个来源：注册表
        # 方案的 supported_states（没有第二层预设收窄）。
        self.assertEqual(state_capability("human", "kimi"),
                         ["complete", "mistake", "error"])
        self.assertEqual(state_capability("vlm", "kimi"),
                         ["complete", "mistake", "error"])
        self.assertEqual(state_capability("rules", "kimi"),
                         ["complete", "mistake", "error"])
        self.assertEqual(state_capability("agent", "none"),
                         ["complete", "mistake", "error"])
        self.assertEqual(state_capability("none", "none"), [])

    def test_validate_watcher_states(self):
        full = ["complete", "mistake", "error"]
        self.assertEqual(validate_watcher_states(None, full), (None, None))
        states, err = validate_watcher_states(["error", "complete", "error"], full)
        self.assertEqual(states, ["error", "complete"])
        self.assertIsNone(err)
        for bad in ([], ["ongoing"], "complete", ["complete", 1]):
            states, err = validate_watcher_states(bad, full)
            self.assertIsNone(states)
            self.assertIsNotNone(err, msg=repr(bad))
        # 能力之外的状态被拒并点名。
        states, err = validate_watcher_states(["mistake"], ["complete", "error"])
        self.assertIsNone(states)
        self.assertIn("mistake", err)


class ResolverTests(unittest.TestCase):
    def _resolve(self, req, default="kimi", explicit_keys=None):
        req = dict(req)
        result = resolve_watcher_judge(req, backend_default=default, explicit_keys=explicit_keys)
        return result[0], result[1], result[2], req

    def test_default_is_link_kimi(self):
        # Omitting the field preserves the existing default exactly.
        self.assertEqual(self._resolve({})[:3], ("link", "vlm", "kimi"))

    def test_agent_and_none_resolve_without_a_vlm_backend(self):
        self.assertEqual(self._resolve({"watcher_scheme": "agent"})[:3],
                         ("agent", "agent", "none"))
        self.assertEqual(self._resolve({"watcher_scheme": "none"})[:3],
                         ("none", "none", "none"))
        # Legacy wire type without scheme is additive too.
        self.assertEqual(self._resolve({"watcher_type": "agent"})[:3],
                         ("agent", "agent", "none"))
        self.assertEqual(self._resolve({"watcher_type": "none"})[:3],
                         ("none", "none", "none"))

    def test_external_scheme_ignores_saved_kimi_backend(self):
        # settings 铺底常带 watcher_backend=kimi；agent/none 是 run 模式，
        # 不应因此被判为矛盾请求。
        self.assertEqual(
            self._resolve({"watcher_scheme": "agent",
                           "watcher_backend": "kimi"})[:3],
            ("agent", "agent", "none"))
        self.assertEqual(
            self._resolve({"watcher_scheme": "none",
                           "watcher_backend": "kimi"})[:3],
            ("none", "none", "none"))

    def test_external_scheme_overrides_inherited_legacy_type(self):
        # Saved watcher_type=vlm merges into req; only an explicit contradicting
        # type is a 400.
        result = resolve_watcher_judge(
            {"watcher_scheme": "agent", "watcher_type": "vlm"},
            explicit_keys={"watcher_scheme"})
        self.assertEqual(result[:3], ("agent", "agent", "none"))
        with self.assertRaises(ValueError):
            resolve_watcher_judge(
                {"watcher_scheme": "agent", "watcher_type": "vlm"},
                explicit_keys={"watcher_scheme", "watcher_type"})
        # Flat legacy caller: explicit type=agent wins over a saved scheme.
        result = resolve_watcher_judge(
            {"watcher_scheme": "link", "watcher_type": "agent"},
            explicit_keys={"watcher_type"})
        self.assertEqual(result[:3], ("agent", "agent", "none"))

    def test_stale_guard_default_falls_back_to_kimi(self):
        # 旧部署 env / 直接调用参数里残留的 Guard 默认：归一到 kimi 起跑（显式请求
        # 的 Guard backend/scheme 仍在白名单/注册表处 400，见下方用例）。
        self.assertEqual(
            self._resolve({}, default="guard_shadow")[:3], ("link", "vlm", "kimi")
        )
        self.assertEqual(
            self._resolve({"watcher_scheme": "link"}, default="guard_v4")[:3],
            ("link", "vlm", "kimi"),
        )

    def test_legacy_type_human(self):
        self.assertEqual(self._resolve({"watcher_type": "human"})[:3], ("human", "human", "kimi"))

    def test_human_ignores_backend(self):
        self.assertEqual(
            self._resolve({"watcher_type": "human", "watcher_backend": "kimi"})[:3],
            ("human", "human", "kimi"),
        )

    def test_guard_values_rejected_when_explicit(self):
        # Guard V4/Shadow 已整链移除：显式发旧的 backend / scheme 一律教学报错，
        # 不静默降级（settings 幽灵值由 settings_store 启动加载链清扫）。
        with self.assertRaises(ValueError):
            self._resolve({"watcher_backend": "guard_v4"})
        with self.assertRaises(ValueError):
            self._resolve({"watcher_backend": "guard_shadow"})
        with self.assertRaises(ValueError):
            self._resolve({"watcher_scheme": "guard_v4"})
        with self.assertRaises(ValueError):
            self._resolve({"watcher_scheme": "guard_shadow"})
        with self.assertRaises(ValueError):
            self._resolve({"watcher_scheme": "link", "watcher_backend": "guard_v4"})
        with self.assertRaises(ValueError):
            self._resolve({"watcher_type": "human", "watcher_backend": "guard_v4"})

    def test_scheme_type_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            self._resolve({"watcher_scheme": "human", "watcher_type": "vlm"})

    def test_unknown_values_rejected(self):
        with self.assertRaises(ValueError):
            self._resolve({"watcher_backend": "bogus"})
        with self.assertRaises(ValueError):
            self._resolve({"watcher_scheme": "bogus"})
        with self.assertRaises(ValueError):
            self._resolve({"watcher_type": "bogus"})

    def test_known_scheme_params_promoted(self):
        _, _, _, req = self._resolve({
            "watcher_scheme": "link",
            "watcher_params": {"judge_interval_s": 2.0, "future_flag": True},
        })
        self.assertEqual(req["judge_interval_s"], 2.0)
        self.assertNotIn("future_flag", req)

    def test_toplevel_field_wins_over_params(self):
        _, _, _, req = self._resolve({
            "watcher_scheme": "link",
            "judge_interval_s": 1.0,
            "watcher_params": {"judge_interval_s": 2.0},
        })
        self.assertEqual(req["judge_interval_s"], 1.0)

    def test_legacy_hz_params_migrate_to_interval_seconds(self):
        # watcher_params 里旧 Hz 键换算为秒间隔（1/Hz）；显式秒键优先；params
        # 本身旧 Hz 键原样保留作为 metadata。
        _, _, _, req = self._resolve({
            "watcher_scheme": "link",
            "watcher_params": {"judge_hz": 0.5},
        })
        self.assertAlmostEqual(req["judge_interval_s"], 2.0)
        # input_hz/input_interval_s 已随 Guard 移除——任何 scheme 都不拥有它们，
        # params 里的旧键原样留作 metadata，不换算不提升。
        _, _, _, req2 = self._resolve({
            "watcher_scheme": "link",
            "watcher_params": {"input_hz": 2.0, "input_interval_s": 0.1},
        })
        self.assertNotIn("input_interval_s", req2)

    def test_toplevel_legacy_hz_wins_over_params(self):
        # 显式顶层旧 judge_hz 优先于 params（换算或原生）的间隔值——迁移前同规则，
        # 不得把 params.judge_hz 换算出的 judge_interval_s 顶进 req。
        _, _, _, req = self._resolve({
            "watcher_scheme": "link",
            "judge_hz": 1.0,
            "watcher_params": {"judge_hz": 0.5},
        })
        self.assertNotIn("judge_interval_s", req)
        self.assertEqual(req["judge_hz"], 1.0)

    def test_params_legacy_hz_invalid_rejected(self):
        # params 里给了旧 Hz 键但非法（非数字/非正/出带/NaN）→ 干净 ValueError，
        # 不再静默吞掉后按默认间隔起跑。
        for bad in (0, -1, "fast", 30, float("nan")):
            with self.assertRaises(ValueError):
                self._resolve({"watcher_scheme": "link", "watcher_params": {"judge_hz": bad}})

    def test_params_legacy_hz_empty_means_absent(self):
        # None/"" 与 /run 同约定：视同未发，不报错也不换算。
        _, _, _, req = self._resolve({
            "watcher_scheme": "link",
            "watcher_params": {"judge_hz": None},
        })
        self.assertNotIn("judge_interval_s", req)

    def test_params_legacy_hz_wrong_scheme_ignored(self):
        # judge_hz 不归人工 scheme 所有：原样留作 metadata，不换算不报错。
        _, _, _, req = self._resolve({
            "watcher_scheme": "human",
            "watcher_params": {"judge_hz": 30},
        })
        self.assertNotIn("judge_interval_s", req)

    def test_correction_params_promoted_for_link_only(self):
        # 纠错参数（§4.2）是 Link 私有：params 信封提升进 req（server 再译成
        # watcher.py argv）；guard/人工不提升（留在 params metadata）。
        _, _, _, req = self._resolve({
            "watcher_scheme": "link",
            "watcher_params": {"correction": True, "mistake_confirm_n": 3,
                               "correction_cycles": 8, "max_corrections_per_step": 2},
        })
        self.assertEqual(req["correction"], True)
        self.assertEqual(req["mistake_confirm_n"], 3)
        self.assertEqual(req["correction_cycles"], 8)
        self.assertEqual(req["max_corrections_per_step"], 2)
        _, _, _, req = self._resolve({
            "watcher_scheme": "human", "watcher_params": {"correction": True},
        })
        self.assertNotIn("correction", req)
        self.assertNotIn("mistake_confirm_n", req)

    def test_params_must_be_object(self):
        with self.assertRaises(ValueError):
            self._resolve({"watcher_params": "x"})

    def test_confirm_n_promoted_for_every_judge_head(self):
        # 连判防抖（confirm_n）是 Link / 人工两种判定头统一拥有的主判定
        # 参数（人工 = 连续 N 次同向点击才确认，防误触）：params 信封里的值照常提升
        # 进 req。takeover_confirmations 已整链移除，任何判定头都不再提升它。
        _, _, _, req = self._resolve({
            "watcher_scheme": "link", "watcher_params": {"confirm_n": 3},
        })
        self.assertEqual(req["confirm_n"], 3)
        _, _, _, req = self._resolve({
            "watcher_scheme": "human", "watcher_params": {"confirm_n": 3},
        })
        self.assertEqual(req["confirm_n"], 3)

    def test_settings_filled_interval_does_not_block_params(self):
        # 保存的 judge_interval_s 默认在 /run 合并后已进入 req——
        # 那是平台默认，不是调用方显式发的键（explicit_keys = 原始请求键）。
        # params 信封里的显式节奏（旧 Hz 换算或原生秒）必须顶掉它。
        _, _, _, req = self._resolve(
            {"watcher_scheme": "link", "judge_interval_s": 2.0,
             "watcher_params": {"judge_hz": 5}},
            explicit_keys={"watcher_scheme", "watcher_params"},
        )
        self.assertAlmostEqual(req["judge_interval_s"], 0.2)
        _, _, _, req = self._resolve(
            {"watcher_scheme": "link", "judge_interval_s": 2.0,
             "watcher_params": {"judge_interval_s": 0.2}},
            explicit_keys={"watcher_scheme", "watcher_params"},
        )
        self.assertAlmostEqual(req["judge_interval_s"], 0.2)

    def test_explicit_keys_default_keeps_req_key_block(self):
        # 直接调用（不传 explicit_keys）沿用旧约定：req 里已有的键（无论谁填的）
        # 阻止 params 顶替——server 之外的调用方语义不变。
        _, _, _, req = self._resolve(
            {"watcher_scheme": "link", "judge_interval_s": 2.0,
             "watcher_params": {"judge_interval_s": 0.2}},
        )
        self.assertEqual(req["judge_interval_s"], 2.0)

    def test_null_toplevel_legacy_hz_does_not_block_params(self):
        # 顶层旧 Hz 键值为 null/"" = 未发（/run 同一约定），不得因此丢掉 params
        # 信封里显式且合法的间隔值。
        _, _, _, req = self._resolve(
            {"watcher_scheme": "link", "judge_hz": None,
             "watcher_params": {"judge_interval_s": 2.0}},
        )
        self.assertEqual(req["judge_interval_s"], 2.0)

    def test_null_toplevel_modern_key_does_not_block_params(self):
        # 对称面：顶层统一键为 null 同样 = 未发，params（换算或原生）的值照常提升。
        _, _, _, req = self._resolve(
            {"watcher_scheme": "link", "judge_interval_s": None,
             "watcher_params": {"judge_hz": 2}},
        )
        self.assertAlmostEqual(req["judge_interval_s"], 0.5)

    def test_params_null_values_mean_absent_not_wipe(self):
        # params 里 None/"" = 未发：不得当值提升去抹掉保存的平台默认（否则
        # enforce_stop:null 会让影子任务悄悄拿到真实停机权、节奏 null 会静默
        # 跌回 env 链）。
        _, _, _, req = self._resolve(
            {"watcher_scheme": "link", "judge_interval_s": 2.0, "enforce_stop": False,
             "vlm_base_url": "http://ops-saved-vlm:8000",
             "watcher_params": {"judge_interval_s": None, "enforce_stop": None,
                                "vlm_base_url": ""}},
            explicit_keys={"watcher_scheme", "watcher_params"},
        )
        self.assertEqual(req["judge_interval_s"], 2.0)
        self.assertIs(req["enforce_stop"], False)
        self.assertEqual(req["vlm_base_url"], "http://ops-saved-vlm:8000")

    def test_params_null_modern_sibling_allows_legacy_conversion(self):
        # 姊妹统一键为 null 不压制旧 Hz 换算（对应顶层 if/elif 的 null 走 elif）；
        # 换算结果照常顶掉 settings 填充的默认值。
        _, _, _, req = self._resolve(
            {"watcher_scheme": "link", "judge_interval_s": 2.0,
             "watcher_params": {"judge_hz": 5, "judge_interval_s": None}},
            explicit_keys={"watcher_scheme", "watcher_params"},
        )
        self.assertAlmostEqual(req["judge_interval_s"], 0.2)


class SavedCadenceDropTests(unittest.TestCase):
    # server /run 合并前的摘键规则：显式旧 Hz（有值）> 保存的统一间隔默认。
    def test_valued_legacy_key_drops_saved_interval(self):
        # input_hz/input_interval_s 一族已随 Guard 移除，只剩 judge 一族。
        self.assertEqual(saved_cadence_keys_to_drop({"judge_hz": 5}), {"judge_interval_s"})
        self.assertEqual(saved_cadence_keys_to_drop({"input_hz": 20}), set())

    def test_null_or_absent_legacy_key_keeps_saved_interval(self):
        # 键存在但值是 null/"" = 未发（/run 同一约定）——保存的间隔默认照常生效，
        # 不能只看键存在就摘掉（否则 judge_hz:null 会静默跌回 env 链默认）。
        self.assertEqual(saved_cadence_keys_to_drop({"judge_hz": None}), set())
        self.assertEqual(saved_cadence_keys_to_drop({"judge_hz": ""}), set())
        self.assertEqual(saved_cadence_keys_to_drop({}), set())

    def test_explicit_modern_key_needs_no_drop(self):
        # 请求自带统一键时 update(req) 本身就赢，无需摘默认。
        self.assertEqual(
            saved_cadence_keys_to_drop({"judge_hz": 5, "judge_interval_s": 3}), set()
        )


class LaneResolutionTests(unittest.TestCase):
    # 泳道模型（contract §4.1，2026-10 车道退役后）：watcher 只剩 judge lane；
    # 进程内 mid/long 总结车道、外挂记忆（memory_attachable/resolve_lanes）已
    # 随死代码整链删除。观察/压缩归独立 Monitor 进程（memory_lane.py 单机模式），
    # 长期开关 = long_memory_bridge / long_memory_builtin（run_request 解析）。

    def test_lanes_metadata_is_judge_only(self):
        for scheme_id, entry in WATCHER_REGISTRY.items():
            if entry.get("mode") in ("external", "passive"):
                self.assertEqual(entry["lanes"], {},
                                 f"{scheme_id}: no in-process judge lane")
                continue
            self.assertEqual(entry["lanes"], {"judge": "builtin"},
                             f"{scheme_id}: lanes metadata must be judge-only")

    def test_dead_lane_helpers_are_gone(self):
        # resolve_lanes / memory_attachable / MEMORY_RUNNERS 已删除：模块不再
        # 导出它们（老调用面在编译/导入期即暴露，避免幽灵对照面）。
        import watcher_registry
        for name in ("resolve_lanes", "memory_attachable", "MEMORY_RUNNERS"):
            self.assertFalse(hasattr(watcher_registry, name))


if __name__ == "__main__":
    unittest.main()
