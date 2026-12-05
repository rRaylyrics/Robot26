import json
from goal_response_consistency import guarded_response_text, add_goal_evidence


def apply(text, allowed=True):
    return json.loads(guarded_response_text(json.dumps(text), enabled=allowed))


def test_self_reported_missing_clause_keeps_ongoing():
    row = {"state":"complete", "goal_unverified_conditions":["all required chopsticks not folded"]}
    assert apply(row)["state"] == "ongoing"


def test_satisfied_all_conditions_can_still_complete():
    row = {"state":"complete", "goal_unverified_conditions":[]}
    assert apply(row)["state"] == "complete"


def test_disabled_keeps_original_state_and_reason_unchanged():
    row = {"state":"complete","goal_unverified_conditions":["never"]}
    assert apply(row, allowed=False)["state"] == "complete"


def test_prompt_does_not_modify_data_images_or_root_semantics():
    content=[{"type":"text","text":"place shoes on shelf"}]
    converted=add_goal_evidence(content, enabled=True)
    assert content[0]["text"] == "place shoes on shelf"
    assert "goal_unverified_conditions" in converted[0]["text"]


def test_missing_field_is_legacy_not_fabricated_proof():
    row={"state":"complete"}
    assert apply(row)["state"] == "complete"
