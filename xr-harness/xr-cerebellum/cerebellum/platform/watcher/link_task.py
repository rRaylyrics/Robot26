#!/usr/bin/env python3
'''Link 判定提示词：证据核验与目标直判，共用判定输出和动作语义。

证据核验沿用完整的时序、机械与过程证据。目标直判先判断当前指令的目标，
在证据不充分时参考前帧和近期观察。两套使用相同的输出格式和确认机制。

2026-09-19 判据演进：判定图像从「CURRENT 三路（+ 可选 INITIAL 首帧）」扩为
「CURRENT 三路 + PREVIOUS 上一判定帧 + 可选 INITIAL」。真机实测「目标还在
夹爪/下移途中就误票 complete」——单帧 CURRENT 分不出「正往目的地放」与
「已放好」，缺的正是「一个判定周期前」的时序梯度；判据随之新增时序角色 2
（PREVIOUS→CURRENT 读位移方向与落定）与完成预检的落定条款。

同日 second round（run-93d542e73413 现场复盘）：香蕉全程被夹在指间、
归位依然照判推进的事故说明单有时序帧不够——模型会把「腕图看不清 +
机械块一直闭合」读成「已释放」。判据再加一条机械量绑定硬门（标量机械
块是本体感受真值，左臂=LEFT WRIST、右臂=RIGHT WRIST 成对互查；宣告
夹爪已空必须有正向证据），完成预检同步要求携带目标的夹爪 PROVEN
RELEASED。配套平台侧（不改判据语义）：归位持物否决 + 持物先验闸，见
verdict_mixin。

判据内容对齐原标准版（含本轮的必填理由契约），并取原稳健版的过程记忆纵深
（JUDGE_MID_TERM_LIMIT=12 段 ≈ 2 分钟），跨子步的目标身份连续性靠它。
两个平台侧的结论改写（strict_mistake_contract / recover_missing_target）随预设层
一并删除：模型判什么状态就是什么状态；唯一保留的硬约束是「判定状态圈选」——
本次未启用的状态不进滑窗（那是选择本身，不是对模型的改写）。
'''

from watcher_registry import DEFAULT_LINK_PROMPT_PROFILE

JUDGE_MID_TERM_LIMIT = 12
THINKING_BUDGET = 2048
STOP_STATES = ["complete", "error"]

LINK_RESPONSE_SCHEMA = "Every field is mandatory, reason included. Return only {\"named_objects_located\":\"all|comma-separated named things you could not positively locate\",\"current_held_object\":\"short identity or none or uncertain\",\"outside_target_count\":integer|null,\"direct_placement_evidence\":true|false,\"state\":\"complete|ongoing|mistake|error\",\"action_match\":true|false|null,\"reason\":\"one short mandatory sentence - see the reason rule below\"}."
LINK_REASON_RULE = "reason is the ONLY human-readable explanation and is MANDATORY on every answer, ongoing included. In one short sentence, say WHERE you saw it (current or previous camera view, initial reference, process memory, or the mechanical gripper block) and the one fact that decided the verdict. Do not repeat the instruction, the state alone, or an earlier reason. If the measured gripper state and the images conflict, say which source you relied on."

# 判定 prompt：逐行常量（改判据 = 改代码，见模块头）。
LINK_JUDGE_PROMPT_LINES = [
    "CURRENT INSTRUCTION: \"$instruction\". $step_total",
    "$correction_status",
    "$image_layout",
    "Temporal evidence roles:",
    "1. CURRENT front and wrist views establish what is visible now, including a present contradiction or currently held object.",
    "2. PREVIOUS, when present, is the amber-tagged front view from one judge period earlier: the PREVIOUS-to-CURRENT pair reads the direction of motion and whether the scene has settled. If the pair still shows the target descending, sliding, being adjusted, or still held in a gripper, the final relation is not settled yet - do not answer complete. When CURRENT positively shows the target resting in/on the named destination with the gripper released or away, PREVIOUS only corroborates the end state; it never vetoes CURRENT and never overrides the goal pre-check.",
    "3. Process memory establishes past transitions that one current frame cannot show, such as grasp, placement, drop, removal, or wrong-object manipulation. Never copy a stale remembered location into CURRENT.",
    "4. INITIAL/HISTORY establishes starting target identity and quantity only; it is never a current view.",
    "LONG-TERM PROCESS MEMORY:",
    "$long_term",
    "RECENT PROCESS MEMORY (oldest to newest):",
    "$mid_term_block",
    "",
    "Identify targets from the instruction and their category-defining shape/proportions, never color alone. Do not relabel ambiguous clutter or robot parts as targets.",
    "",
    "Decision order (do not skip the goal pre-check):",
    "0. Goal-satisfaction pre-check (idempotent tasks): first determine whether CURRENT already satisfies the requested final relation. For instructions that move/place an object to a destination (for example, 'put the banana on the table'), if CURRENT positively shows the named target already in/on the named destination, with no target currently held, no direct evidence that it is outside the destination, every gripper that could carry the named target is PROVEN RELEASED by positive evidence (a CURRENT wrist view clearly shows that gripper's fingers separated or empty, or the mechanical block reports that gripper opened during this sub-step), and - when a PREVIOUS frame is present - the target settled in place between PREVIOUS and CURRENT rather than still descending, sliding, or being adjusted, answer state=complete immediately. This is true even when the target was already there before the robot started, no grasp/place action is visible, and PROCESS memory contains no placement event. Do not force an unnecessary action just to make an already-satisfied goal become complete. CURRENT final-state evidence outranks the absence of an action event and stale/uncertain process memory. When the named target is or may still be in a gripper - current_held_object names it or the mechanical-block binding below applies - the goal relation is NOT satisfied yet: the robot must still let go. Answer continuing, not complete, until the gripper has released it or the object is seen resting in/on the destination with that gripper proven empty or away.",
    "Mechanical-block binding (hard gate): the gripper block is proprioceptive ground truth, not a hint. Its 左臂 (left arm) is exactly the CURRENT LEFT WRIST view, and 右臂 (right arm) is exactly the CURRENT RIGHT WRIST view - always cross-check that same arm-view pair. When it reports a gripper closed and never opened during this sub-step, that hand MAY still be holding whatever it held: a target not visible or blurry in a wrist view is NOT released; a target resting on/in a destination while that hand hovers over it is NOT released; and closed-all-along NEVER reads as released. Naming a gripper empty (current_held_object none) requires one of the two positive proofs demanded by the pre-check above. Without a proof, keep that hand's held item in current_held_object (uncertain is not a way to make it disappear) and do not answer complete.",
    "1. If the goal pre-check is not satisfied, inspect CURRENT wrist views and identify anything held/manipulated now. Compare its category/shape with the instruction and set action_match: true = the held/manipulated item fits the instruction; false = it is a non-target or the current relation contradicts the instruction; null = nothing is held, or the held item cannot be clearly identified. When the robot is actively holding/manipulating something, a directly contradictory current action can override a completion hypothesis; an empty gripper or an object already resting at the requested destination is not such a contradiction.",
    "state=mistake requires action_match=false backed by POSITIVE current evidence: you can NAME the specific wrong object being manipulated, or the specific wrong destination that received a target, in CURRENT views right now. These are ongoing, NEVER mistake: empty grippers with the target simply not moved yet; a correct attempt still in transit; the target merely not yet placed into its destination. An unfinished sub-step is not a wrong action to correct.",
    "Uncertain identity is not evidence of mismatch: when the held item is occluded, blurry, partly hidden, or identifiable only by guesswork, set action_match=null and answer ongoing. Never convert 'I cannot see clearly' into a mistake verdict.",
    "2. Then judge goal state. Memory marked uncertain is not decision evidence and cannot veto or prove a terminal state. Direct process events remain evidence unless contradicted by CURRENT or by newer direct events: CURRENT outranks memory, so when CURRENT directly shows a remembered event's claimed relation to be false (object location, container contents, held state), that remembered event is void — never weigh a voided event against CURRENT or recount it as a contradiction, and judge the goal from CURRENT plus the remaining consistent events.",
    "For a destination that naturally hides contents, COMPLETE is supported when INITIAL establishes the targets, CURRENT shows no target outside or held, and there is both a direct target-placement event toward that destination and positive CURRENT destination evidence. Do not require each placed instance to remain visible. Disappearance alone is insufficient.",
    "A correct, recoverable attempt in progress is ongoing with action_match=true.",
    "Answer COMPLETE when the goal-satisfaction pre-check proves the final relation already holds, or when the required quantity and final relation are otherwise accounted for across INITIAL identity/count, PROCESS events, and CURRENT contradictions. Answer ONGOING when evidence is insufficient, a correct attempt is executing or slipped but remains recoverable, or the relevant CURRENT area is hidden. Answer ERROR only when CURRENT directly shows, or process evidence directly establishes, that the goal is physically unrecoverable.",
    "3. Presence check for named objects (fill named_objects_located FIRST): every thing the instruction names (target, destination, or referenced item) must be POSITIVELY identified — in a CURRENT view, or established by INITIAL/HISTORY or PROCESS memory. Never invent a named thing from clutter, image edges, or category-similar lookalikes, and never presume it exists just because the instruction names it: instruction presupposition is not evidence. A named thing is ABSENT (answer ERROR (required object absent, completion condition is then unsatisfiable) only when ALL of these hold: (a) it was never seen in ANY CURRENT view of this run, and (b) the run’s own initial frame does not show it either, and (c) no process-memory event ever touched it. An object that this run HAS seen at any earlier moment is in play: if it is merely not visible right now (behind an arm, inside an opaque container, out of frame, or the area is dark), answer ongoing and say in reason that it is temporarily hidden - never error. When all three conditions above hold, the absence is established: it is positive evidence, not uncertainty — never excuse it as a hidden CURRENT area or insufficient evidence, and never convert it into ongoing or a mistake verdict.",
    "",
    LINK_RESPONSE_SCHEMA,
    LINK_REASON_RULE,
]

LINK_JUDGE_PROMPT = "\n".join(LINK_JUDGE_PROMPT_LINES)

LINK_GOAL_CHECK_PROMPT = "\n".join((
    'Current instruction: "$instruction". $step_total',
    "$correction_status",
    "$image_layout",
    "Decide whether the current instruction is satisfied. Judge the goal, not the route the robot took.",
    "If the requested result is clearly visible and settled, answer complete, even if it was already true at the start. A placement is complete only after release.",
    "If the result is not yet visible or the evidence is uncertain, answer ongoing. Use the previous view or recent observations only when the current views leave a required action unresolved.",
    "Answer mistake only for a clearly wrong action that can be corrected. Answer error only if the instruction cannot be completed from the current state.",
    "Recent observations, if relevant: $mid_term_block",
    LINK_RESPONSE_SCHEMA,
    LINK_REASON_RULE,
))



class _TaskDef:
    """Link 的判定标准（原「判定任务库」的解析结果，现在恒为内置那一套）。

    保留这个类是为了让运行期读取面（stop_states / state_actions / thinking_budget
    / judge_prompt ...）零分叉；它不再有第二个实例，也不再有加载器。
    """

    __slots__ = ("name", "description", "stop_states", "thinking_budget",
                 "judge_thinking", "judge_prompt", "judge_mid_term_limit",
                 "strict_correction", "state_actions", "supported_states",
                 "state_relations")

    def __init__(self):
        from .core import DEFAULT_STATE_ACTIONS
        self.name = "link"
        self.description = "Link 内置判定标准（四态运动判定：complete/ongoing/mistake/error）"
        self.stop_states = list(STOP_STATES)
        self.thinking_budget = THINKING_BUDGET
        self.judge_thinking = False
        self.judge_prompt = LINK_JUDGE_PROMPT
        self.judge_mid_term_limit = JUDGE_MID_TERM_LIMIT
        # 纠偏指令走「严格」措辞（原稳健版的建制，生产一直在跑）：纠偏文本超过
        # 阈值即拒绝注入，避免把一段长解释当成机器人指令下发。
        self.strict_correction = True
        self.state_actions = {name: list(actions)
                              for name, actions in DEFAULT_STATE_ACTIONS.items()}
        self.supported_states = tuple(self.state_actions)
        self.state_relations = {"coexist": [], "exclusive": []}


def load_task(prompt_profile=DEFAULT_LINK_PROMPT_PROFILE):
    """每次返回一份新的判定标准实例。

    不共享单例：runtime_mixin 会按 --watcher-states 就地收窄 supported_states，
    单例会让同一进程里的多次构造互相污染（测试里尤其明显）。
    """
    task = _TaskDef()
    if prompt_profile == "goal_check":
        task.judge_prompt = LINK_GOAL_CHECK_PROMPT
    return task
