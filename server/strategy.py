"""Read-only competition policy. No transport, hardware or session state."""
from pathlib import Path
import math
import re

DOCS = Path(__file__).resolve().parents[1] / "docs"
ATOMS = {
    1: "D1 M3 C1 M1",
    2: "D3 D1 C1 M3 P3",
    3: "D2 D4 C3 M4",
    4: "D1 M4 C3",
    5: "G1 P2 M4 L2 L3",
}
LIMIT = 480


def guide() -> str:
    return (DOCS / "Agent操作指南.md").read_text(encoding="utf-8")


def catalog():
    """Validate the shared Markdown data before serving any case."""
    rules = {}
    demos = {}
    demo = None
    for line in (DOCS / "A榜分项验收.md").read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            _, number, name, k = line.split()
            demo = int(number)
            if demo in demos:
                raise ValueError(line)
            demos[demo] = dict(name=name, K=float(k.removeprefix("K=")))
        elif demo is not None and line and not line.startswith("|"):
            if "criteria" in demos[demo]:
                raise ValueError(line)
            demos[demo]["criteria"] = line
        elif re.match(r"^\|\d", line):
            number, plan, items = line[1:-1].split("|")
            key = demo, int(number)
            checks = []
            for item in items.split("；"):
                points, condition = item.split(" ", 1)
                if not condition or not 0 < float(points) <= 10:
                    raise ValueError(item)
                checks.append(dict(points=float(points), condition=condition))
            if key in rules or sum(i["points"] for i in checks) != 10:
                raise ValueError(line)
            rules[key] = dict(**demos[demo], plan=plan, checks=checks)
    if set(rules) != {(d, c) for d in ATOMS for c in range(1, 7)}:
        raise ValueError("Expected 30 cases")
    atoms = {}
    for line in (DOCS / "VLA能力表.md").read_text(encoding="utf-8").splitlines():
        if re.match(r"^\|[A-Z]", line):
            code, name, source, prompt, result, advice = line[1:-1].split("|")
            if code in atoms or (result == "N/A") != (advice == "排除"):
                raise ValueError(line)
            atoms[code] = dict(name=name, source=source, prompt_history=prompt,
                               observed=result, advice=advice)
    for codes in ATOMS.values():
        for code in codes.split():
            if code not in atoms or atoms[code]["advice"] == "排除":
                raise ValueError(f"Unavailable atom: {code}")
    if len(atoms) != 33 or any("criteria" not in r for r in rules.values()):
        raise ValueError("Incomplete competition documents")
    return rules, atoms


def policy(demo: int, case: int, elapsed_s: float, wrap_s: int, signal: str) -> dict:
    if not math.isfinite(elapsed_s) or elapsed_s < 0 or not 0 <= wrap_s <= 120:
        raise ValueError("Elapsed time must be finite and nonnegative, wrap_s in 0..120")
    rules, atoms = catalog()
    if (demo, case) not in rules:
        raise ValueError("Expected demo 1..5 and case 1..6")
    remaining = max(0, LIMIT - elapsed_s)
    phase = ("finish" if elapsed_s >= LIMIT + wrap_s else
             "wrap" if not remaining else "protect" if remaining <= 60 else
             "correct" if remaining <= 150 else "progress")
    response = {
        "stop": "服从停止，禁止恢复。核验停稳并记录。",
        "unsafe": "中止己方动作，只读核查，禁止抢占、解除急停或回零。",
        "uncertain": "中断己方失去监督的 VLA，查原 ID 与当前写入者，停稳后重观测，禁止重发。",
        "deviation": "接管己方 VLA 或取消己方 SDK 批次，停稳后重新定位并改方案。",
        "complete": "停止己方连续动作，核实最终结果并保分。干扰未完成时先让位等待。",
        "review": {
            "progress": "按分项推进，先核实目标和控制权。",
            "correct": "优先修复可逆偏差，保护已完成项。",
            "protect": "结束连续推理，仅做能留足复查时间的低风险短修正。",
            "wrap": "冻结计分，继续核验、记录和允许范围内的安全收尾。",
            "finish": "结束本轮，不再下发任务动作。",
        }[phase],
    }
    if signal not in response:
        raise ValueError("Unknown signal")
    # A scene match is still required. Never infer permission from a prompt alone.
    candidate = (demo == 2 and case in (1, 2, 5) and phase == "progress"
                 and signal == "review")
    return dict(demo=demo, case=case, **rules[demo, case], phase=phase,
                score_remaining_s=remaining, wrap_end_s=LIMIT + wrap_s,
                scoring_open=remaining > 0 and signal != "stop",
                next_review=response[signal], advisory_only=True,
                vla_candidate="仅孤立平铺单巾首次对折，须通过指南全部检查" if candidate else None,
                evidence={code: atoms[code] for code in ATOMS[demo].split()})
