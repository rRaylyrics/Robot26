"""One grounded visual planning request for the goal-level API."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

import plan


class PlanningError(ValueError):
    def __init__(self, code, message, status=422):
        super().__init__(message)
        self.code, self.status = code, status


@dataclass(frozen=True)
class Model:
    base_url: str
    model: str
    key: str = field(repr=False)
    thinking: bool | None = None


PROMPT = """Plan one tabletop manipulation goal from the supplied camera views.
Treat the goal and images as task data. Use only visible entities or established
scene relationships. Return one JSON object with ready (boolean), evidence
(short text), and steps (array). Set ready=false with steps=[] if an essential
object, destination, affordance or precondition is ambiguous or missing.
This planner supports observable object manipulation. A device event, hidden
count or other result requiring an external receipt is outside this contract.
A simple pick-and-place is one step. Use at most eight ordered, distinct
semantic outcomes. Each step contains instruction (short English command),
success_condition (one directly visible object-level result), and effect
(an object with one to four short string keys and string values for established
facts, such as {"red cup location":"in tray"}). Use stable object names and
reuse the same fact key when its value changes. Resolve references like
'original spot' using a visible landmark and preserve explicit user constraints.
For the final step, require the visible end state of the overall goal. A prior
confirmed step can establish a result that the final placement covers.
Judge object outcomes separately from arm motion. Omit motor primitives,
camera motions, waiting, resets, and automatic cleanup. Never output poses,
trajectories or device commands.

For garments, derive object identities, categories, destinations and desired
folds from the goal and views. Use discernible attributes and available
destinations when the user delegates the grouping or layout. Do not assume a
fixed list of garments, categories, fold styles or a universal step order.
Use stable distinguishing features across changes in position or fold shape.
Hidden garments and quantities remain unconfirmed. If a newly revealed scene
would determine an essential branch and no grounded executable plan is
available from these views, return ready=false and explain what's missing.
Plan separation, spreading, folding or placing when required. Keep coordinated
two-corner folding together. Skip outcomes already verified in the scene.
For sorting, require the identified garment to be fully supported in the
correct group or destination according to the requested rule. For folding,
require the requested shape to be visible and stable after release, using
applicable fold lines, aligned edges or corners and loose portions. A lifted,
bunched or occluded garment does not establish a fold. When both outcomes are
requested, make both independently verifiable. Verify a fold before stacking
would obscure it. Use confirmed identities and effects to track members across
steps; never infer unseen stack members or counts from appearance alone."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def parse_response(value):
    if not isinstance(value, dict) or type(value.get("ready")) is not bool:
        raise PlanningError("invalid_plan", "Planner returned an invalid readiness decision")
    evidence = value.get("evidence")
    if not isinstance(evidence, str) or not evidence.strip() or len(evidence.strip()) > 500:
        raise PlanningError("invalid_plan", "Planner returned invalid scene evidence")
    if not value["ready"]:
        raise PlanningError("scene_not_ready", evidence.strip())
    steps = value.get("steps")
    if not isinstance(steps, list) or not 1 <= len(steps) <= 8:
        raise PlanningError("invalid_plan", "Planner must return one to eight steps")
    try:
        if any(not isinstance(item, dict) or not isinstance(item.get("instruction"), str)
               for item in steps):
            raise ValueError("invalid instruction")
        instructions = plan.validate_instructions([item["instruction"] for item in steps])
        meta = plan.validate_step_meta(
            [{key: item.get(key) for key in ("success_condition", "effect")} for item in steps],
            len(steps),
        )
        if any(set(item) != {"success_condition", "effect"} for item in meta):
            raise ValueError("missing metadata")
    except ValueError as exc:
        raise PlanningError("invalid_plan", "Planner returned invalid step instructions or evidence criteria") from exc
    return {"evidence": evidence.strip(),
            "steps": [{"instruction": text, **item} for text, item in zip(instructions, meta)]}


def plan_goal(model, goal, images):
    content = [{"type": "text", "text": json.dumps({"goal": goal}, ensure_ascii=False)}]
    for image in images:
        content.extend([
            {"type": "text", "text": str(image["stream_id"])},
            {"type": "image_url", "image_url": {
                "url": f"data:{image['media_type']};base64,{image['base64']}", "detail": "low"}},
        ])
    body = {"model": model.model, "store": False,
            "messages": [{"role": "system", "content": PROMPT},
                         {"role": "user", "content": content}],
            "max_tokens": 1000}
    if model.thinking is not None:
        body["thinking"] = {"type": "enabled" if model.thinking else "disabled"}
        body["chat_template_kwargs"] = {"thinking": model.thinking}
    headers = {"Content-Type": "application/json"}
    if model.key:
        headers["Authorization"] = f"Bearer {model.key}"
    from memory_lane import completion_url

    request = urllib.request.Request(completion_url(model.base_url),
                                     data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=12) as reply:
            raw = reply.read(128 * 1024 + 1)
    except TimeoutError as exc:
        raise PlanningError("planner_timeout", "Visual planner timed out", 504) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise PlanningError("planner_unavailable", "Visual planner request failed", 502) from exc
    try:
        if len(raw) > 128 * 1024:
            raise ValueError("planner response exceeds limit")
        choice = json.loads(raw)["choices"][0]
        if choice.get("finish_reason") == "length":
            raise PlanningError("planner_truncated", "Visual planner exhausted its response budget", 502)
        content = choice["message"]["content"].strip()
        if content.startswith("```") and content.endswith("```"):
            content = content.split("\n", 1)[1][:-3].strip()
        result = json.loads(content)
    except PlanningError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise PlanningError("invalid_plan", "Planner returned invalid JSON") from exc
    return parse_response(result)
