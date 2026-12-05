import json

FIELD_HINT = """
Also return goal_unverified_conditions as a JSON list of *literal* actions/effects in CURRENT INSTRUCTION that current or matching-scope previous evidence has not proven. Do not infer earlier steps merely from the eventual target location. If any required piece is unfinished or still moving, report that instead. For sorting/pairing/scattered goals evaluate each target and relation; do not stamp whole mission complete from a single example/item. If every literal required effect is visibly/provably satisfied, use []. Keep it scoped to this instruction; never use future frame information or create event history.
"""

def add_goal_evidence(content, enabled=False):
    if not enabled:
        return content
    if not isinstance(content, list):
        raise TypeError("expect multi-modal content list")
    updated = list(content)
    for i in range(len(updated)-1, -1, -1):
        if isinstance(updated[i], dict) and updated[i].get("type") == "text":
            updated[i] = dict(updated[i])
            updated[i]["text"] = updated[i]["text"] + FIELD_HINT
            return updated
    raise ValueError("No content text for successful structured check")


def guarded_response_text(text, *, enabled=False):
    if not enabled:
        return text
    from watcher.core import parse_json
    result = parse_json(text)
    conditions = result.get("goal_unverified_conditions")
    if str(result.get("state", "")).lower() != "complete":
        return text
    if not isinstance(conditions, list) or not conditions:
        return text
    # A styled, proven self-report of missing goal pieces cannot be converted to
    # physical proof that anything wrong has happened. Only reject complete.
    result["state"] = "ongoing"
    result["reason"] = "未证成所需的动作/关系：" + "，".join(str(x)[:96] for x in conditions[:6])
    return json.dumps(result, ensure_ascii=False)
