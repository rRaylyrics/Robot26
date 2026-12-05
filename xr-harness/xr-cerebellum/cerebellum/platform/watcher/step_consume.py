#!/usr/bin/env python3
"""判定 drop 消费契约（2026-09-14 收敛，三 watcher + 人工辅助统一）。

背景：服务端人工判定链收敛为「锁内单写原子事务」后，confirmed drop 落到
磁盘时恒为最终形态——要么带 advance 台账（服务端已同步推进，watcher 只能
补事件/邮件，绝不二次推进），要么是明确不推进态（末步 / 纠偏 / stale /
pending_reason）。watcher 消费端不再承担「无台账就推进」的职责；历史上
那种兜底推进（run-0566bb90b5aa：两段写入被 50ms 轮询插缝 → 双推进）在
收敛后被排除，残留窗口仅来自跨端竞发（另一路点击/模型判定先行），统一
走对账分支。

本模块是纯函数层：把「消费 confirmed complete drop」的判定收敛为一张
决策表，watcher 各接入点只做 IO 与事件产出，不再各自演化分支逻辑。
"""


def classify_complete_consume(drop, plan_doc):
    """消费一份 confirmed complete drop 的分类。

    参数：
        drop: 判定 drop dict（swift read_dict 结果），应已满足 action/verdict
            为 complete 且 confirmed/stale 已分流仅留推进语义的调用场景。
        plan_doc: 最新 plan dict（instruction_plan.load 结果；None 表示缺失）。

    返回 (kind, detail) 之一：
        ("advance_from_ledger", ledger)
            台账在——服务端已同步推进，watcher 只补事件/邮件。
        ("terminal", {})
            无台账且权威步已是末步——转入终局（stop 语义交由调用方）。
        ("reconcile", ledger)
            无台账但权威步已推进（另一路判定/win 竞发先行）——补事件并打
            ledger_lost_recovered 标位，绝不推进。
        ("stale", {})
            权威步滞后于 drop.step（历史遗留/矛盾态）——幂等丢弃，不推进不终局。
        ("no_advance_alarm", {})
            无台账、权威步==drop.step 且非末步——收敛后不应出现；不推进，
            交由调用方打告警。
    """
    ledger = drop.get("advance")
    if isinstance(ledger, dict) and ledger.get("next_id") is not None:
        return ("advance_from_ledger", ledger)
    total = len(plan_doc.get("steps") or []) if isinstance(plan_doc, dict) else 0
    active = plan_doc.get("active") if isinstance(plan_doc, dict) else None
    drop_step = drop.get("step")
    if plan_doc is None or total == 0 or active is None:
        # plan 缺失：不推进（与历史「plan 缺失即终局」分流——终局语义属于
        # 调用方对此分类的响应；此处只给事实分类）。
        return ("no_advance_alarm", {"reason": "plan_missing"})
    if isinstance(active, int) and active >= total:
        return ("terminal", {"active": active, "total": total})
    if drop_step is not None and isinstance(active, int):
        try:
            drop_step_i = int(drop_step)
        except (TypeError, ValueError, OverflowError):
            drop_step_i = None
        if drop_step_i is not None and active > drop_step_i:
            # 权威步已越过本 drop 目标：服务端/另一路先行推进过——视为 ledger
            # 丢失的对账情形，合成一份最小台账补事件/邮件（绝不推进）。
            prev_steps = plan_doc.get("steps") or []
            completed = None
            for s in prev_steps:
                if isinstance(s, dict) and s.get("id") == drop_step_i:
                    completed = s
                    break
            nxt = None
            for s in prev_steps:
                if isinstance(s, dict) and s.get("id") == active:
                    nxt = s
                    break
            ledger = {
                "completed_id": drop_step_i,
                "completed_instruction": str((completed or {}).get("instruction") or ""),
                "completed_corrections": int((completed or {}).get("corrections") or 0),
                "next_id": active,
                "next_instruction": str((nxt or {}).get("instruction") or ""),
                "total": total,
            }
            return ("reconcile", ledger)
        if drop_step_i is not None and active < drop_step_i:
            return ("stale", {"active": active, "drop_step": drop_step_i})
    return ("no_advance_alarm", {"active": active, "drop_step": drop_step})


def ledger_to_events(ledger, *, seq=None, source=None, triggered_by=None,
                     ledger_lost=False):
    """台账 - 事件负载（watcher_step_advance 同形字段）。human_watcher 与
    AI/rules watcher 共享此构造，避免分叉演化。"""
    ev = {
        "phase": "watcher_step_advance",
        "completed_step": ledger.get("completed_id"),
        "step": ledger.get("next_id"),
        "total": ledger.get("total"),
        "instruction": ledger.get("next_instruction"),
    }
    if seq is not None:
        ev["seq"] = seq
    if source is not None:
        ev["source"] = source
    if triggered_by is not None:
        ev["triggered_by"] = triggered_by
    if ledger_lost:
        ev["ledger_lost_recovered"] = True
    return ev


def ledger_to_history_entry(ledger, *, reason, elapsed_s):
    """台账 - step_history 条目（_step_history 同形字段）。"""
    return {
        "id": ledger.get("completed_id"),
        "instruction": ledger.get("completed_instruction"),
        "verdict": "complete",
        "reason": reason,
        "elapsed_s": elapsed_s,
        "corrections": ledger.get("completed_corrections") or 0,
    }
