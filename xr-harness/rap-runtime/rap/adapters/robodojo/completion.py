"""Describe the registered native completion rules without evaluating them."""
import json


def parameter_value(value):
    if callable(value):
        # Native rules resolve labels against live state; Describe must not run them.
        return {"dynamic": True, "resolver": value.__name__}
    return value.tolist()


def condition(check, operator="or"):
    if isinstance(check, tuple):
        name, parameters = check
        return {"predicate": name, "parameters": json.loads(json.dumps(parameters, default=parameter_value))}
    other = "and" if operator == "or" else "or"
    return {operator: [condition(item, other) for item in check]}


def completion_contract(reward):
    # Capture at reset: RewardManager consumes completed stages during execution.
    return {
        "counted_conditions": [{"condition": condition(checks, "and"), "required_count": int(count)}
                               for checks, count, _ in reward.query_list[0]],
        "count_semantics": "Each registered query counts reward checks where its condition is true; transition predicates count the named transition. Success requires exactly required_count; exceeding it fails the episode. A required_count of zero forbids the condition. These are rules, not live counts.",
        "success_stages": [condition(stage, "and") for stage in reward.check_list[0]],
        "final_success_stages": [condition(stage, "and") for stage in reward.final_check_list[0]],
        "success_semantics": "Official run_reward checks determine success, including any trigger/query checks. Stages run in order; all conditions in each stage must pass. Process score alone is not task completion.",
        "home_semantics": "all_robot_back_to_origin requires BOTH target arms (left and right) at their episode-initial native EEF poses, even if only one arm manipulated objects. Position tolerance is per axis in metres; rotation tolerance is in degrees, as declared in predicate parameters. This is not a zero-joint or grasp-center TCP check. Reserve return-home budget before manipulation. Success can end the episode during return-home once tolerance is met; do not retry motion after done.",
        "score_semantics": "Official RewardManager gates the 100-point tier on run_reward success. Partial points do not prove completion; where return-home is required, stacking alone cannot unlock 100. Verify the official success flag after returning both arms.",
    }
