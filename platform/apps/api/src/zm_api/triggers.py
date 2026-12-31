"""What each stage of a flow waits for, in words, and on a running case what is already met (issue
549): the flow map's arrows, the case page's "waits for" and `explain_flow` all read it from here.

Whether a trigger is met is `zm_compiler`'s `trigger_state`, from the marks the engine holds. Step
names are no secret: whoever may see a case already reads every open and submitted step by name.
"""

from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel

from zm_compiler.compile import trigger_marks, trigger_state
from zm_schema import flat_stages
from zm_schema.blocks import stage_steps, steps_in
from zm_schema.models import after_any, after_key, after_keys, after_needs, after_step, enough_words


class TriggerOut(BaseModel):
    """One thing a stage waits for before it starts."""

    needs: str
    """What it needs, the map's arrow: "Sign LOI approved", or of a whole stage "completed"; of
    several of which some are enough, "any of 3"."""
    waits_for: str
    """What is waited for: "Sign LOI in Legal", "Legal", "any of (Legal, Finance)"."""
    full: str
    """Both, for a reader who doesn't see the arrow: "Sign LOI in Legal approved"; as `needs` with
    `any`."""
    stages: list[str] = []
    """The stage it is in; for a sub-flow its last ones, all of them needed. Empty with `any`."""
    any: "list[TriggerOut]" = []
    """Several of which some are enough (issue 547): each of them."""
    state: Literal["met", "open", "failed"] | None = None
    """On a running case; `failed`: it can't be met any more. Null elsewhere."""


def _places(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """What an `after` can name: the flow's stages, its sub-flows' and the sub-flow uses."""
    subs = workflow.get("subflows") or {}
    uses = {e["key"]: subs.get(e["use"]) or {} for e in flow["stages"] if "use" in e}
    return {s["key"]: s for s in flat_stages(workflow, flow)} | uses


def entries(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> dict[str, list[Any]]:
    """Each stage's `after`; a sub-flow's first stages follow what its use follows (S3-54)."""
    uses = {e["key"]: e for e in flow["stages"] if "use" in e}
    return {
        s["key"]: s.get("after") or (uses[s["via"]].get("after") if s["via"] else None) or []
        for s in flat_stages(workflow, flow)
    }


def _said(entry: Any, places: Mapping[str, Mapping[str, Any]], version: Any) -> tuple[str, str]:
    """A single trigger as (what, what must have become of it): ("Sign LOI", "approved")."""
    key = after_key(entry)
    stage = places.get(key, {})
    name = str(stage.get("name", key))
    late = after_needs(entry, version) == "ended"
    if not after_step(entry):
        return name, "over, however it ends" if late else "completed"
    step = next((t for t in steps_in(stage_steps(stage)) if t.get("id") == entry["step"]), {})
    verb = "approved" if step.get("approval") else "done"
    if (chosen := entry.get("outcome")) is not None:
        labels = {o["id"]: o["label"] for o in step.get("outcomes") or []}
        verb = f'answered "{labels.get(chosen, chosen)}"'
    return str(step.get("name", entry["step"])), verb + (f", or {name} over" if late else "")


def _outs(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    after: Sequence[Any],
    held: Mapping[str, Any] | None,
    own: Mapping[str, bool] | None = None,
) -> list[TriggerOut]:
    """The entries of one `after`. `own`: for a step's, as `trigger_state` takes it."""
    places, version = _places(workflow, flow), workflow.get("schema_version")
    flat = flat_stages(workflow, flow)

    def ends(key: str) -> list[str]:
        """The stage itself, or a sub-flow use's last stages."""
        inner = [s for s in flat if s["via"] == key]
        followed = {k for s in inner for k in after_keys(s.get("after") or [])}
        return [s["key"] for s in inner if s["key"] not in followed] or [key]

    def out(entry: Any) -> TriggerOut:
        state = None if held is None else trigger_state(entry, held, version, own)
        if (some := after_any(entry)) is not None:
            of = [out(x) for x in some[0]]
            enough = enough_words(some[1])
            named = f"{enough} ({', '.join(t.waits_for for t in of)})"
            count = f"{enough} {len(of)}"
            return TriggerOut(needs=count, waits_for=named, full=count, any=of, state=state)
        what, verb = _said(entry, places, version)
        key = after_key(entry)
        needs, name = verb, what
        if after_step(entry):
            needs = f"{what} {verb}"
            name = f"{what} in {places.get(key, {}).get('name', key)}"
        full = f"{name} {verb}"
        return TriggerOut(needs=needs, waits_for=name, full=full, stages=ends(key), state=state)

    return [out(e) for e in after]


def of_flow(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], held: Mapping[str, Any] | None = None
) -> dict[str, list[TriggerOut]]:
    """Each stage's triggers, by stage key. `held`: a running case's `marks`."""
    return {k: _outs(workflow, flow, a, held) for k, a in entries(workflow, flow).items()}


def of_step(
    workflow: Mapping[str, Any],
    flow: Mapping[str, Any],
    step: Mapping[str, Any],
    held: Mapping[str, Any],
    own: Mapping[str, bool],
) -> list[TriggerOut]:
    """The triggers of a step that waits at its gate (issue 548). `held`: the marks of the case's
    main instance; `own`: which steps of its own stage are over (`own_over`)."""
    return _outs(workflow, flow, step.get("after") or [], held, own)


def marks(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> set[str]:
    """The variables of a case's main instance that `of_flow` reads."""
    version = workflow.get("schema_version")
    found = entries(workflow, flow).values()
    return {n for after in found for e in after for n in trigger_marks(e, version)}


CONDITION = TriggerOut(
    needs="its condition",
    waits_for="its condition to be met",
    full="its condition met",
    state="open",
)
"""What a stage waits for once its triggers are met and its `run_if` doesn't hold (issue 483)."""


def sentence(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], name: str, after: Sequence[Any]
) -> str:
    """When the stage `name` starts: "B1 starts when A1 and A2 are approved."."""
    places, version = _places(workflow, flow), workflow.get("schema_version")
    parts: list[str] = []
    same: dict[str, list[str]] = {}  # what must have become of them: those
    for entry in after:
        if (some := after_any(entry)) is not None:
            of = [" is ".join(_said(x, places, version)) for x in some[0]]
            parts.append(f"{enough_words(some[1])} ({', '.join(of)})")
        else:
            what, verb = _said(entry, places, version)
            same.setdefault(verb, []).append(what)
    alone = [
        f"{' and '.join(whats)} {'are' if len(whats) > 1 else 'is'} {verb}"
        for verb, whats in same.items()
    ]
    return f"{name} starts when {' and '.join([*alone, *parts])}."


def unless(after: Sequence[Any]) -> str:
    """The start of what happens when a trigger can't be met."""
    if len(after) > 2 or any(after_any(e) is not None for e in after):
        return "If that can't happen"
    return "If either can't be" if len(after) == 2 else "If it can't be"
