"""Approval steps (#217): one reading of a chain link for the compiler, the API and the agent.

A chain link is `{approver, when}` from schema v3; a v2 link (still in releases stored before it)
is the approver itself, `{department, level}`. Each step is the user task
`<task>__appr_<key>` (a repeat gets `_<i>`), keyed by its approver."""

from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any

from zm_schema.blocks import is_block, sequences, tasks_in, watch_steps
from zm_schema.subflows import flat_stages

ALLOW_SELF_FROM = 3
"""The schema version from which an approval refuses its own submitter unless `allow_self`."""


def approver(link: Mapping[str, Any]) -> Mapping[str, Any]:
    """The link's approver: `{department, level}`, `{relative: "initiator", up}`, `{from_field}`,
    `{rule, output}` (#228), `{manager_of}`, `{department, level, region_from}` (issue 256) or
    `{role}` (issue 509)."""
    found = link.get("approver")
    return found if isinstance(found, Mapping) else link


def dept_level(link: Mapping[str, Any]) -> dict[str, Any] | None:
    """`{department, level}` of a fixed level approver; None for a relative, field, rule,
    manager, role (issue 509) or region one (issue 256: a region step's group is the case's,
    like a relative's)."""
    a = approver(link)
    if "department" not in a or "region_from" in a:
        return None
    return {"department": a["department"], "level": a["level"]}


def approver_levels(chain: Sequence[Mapping[str, Any]], i: int, levels: Iterable[int]) -> list[int]:
    """The levels of its department that may do the chain's fixed-level step `i`: its own and,
    with `or_above` (issue 502), those of `levels` above it. A level with a later step of its own
    in the chain is left out: whoever took both would be refused the second by separation of
    duties, and where nobody else has that level the case would stop there."""
    a = approver(chain[i])
    own = int(a["level"])
    if not a.get("or_above"):
        return [own]
    fixed = [n for x in chain[i + 1 :] if (n := dept_level(x))]
    later = {n["level"] for n in fixed if n["department"] == a["department"]}
    return [own, *sorted(n for n in levels if n > own and n not in later)]


def mode(link: Mapping[str, Any]) -> str:
    """The link's mode (issue 218): `one`, `all` or `at_least`; a link from before it is `one`."""
    return str(link.get("mode") or "one")


def needed(link: Mapping[str, Any]) -> int:
    """How many approvals end the link's step (issue 218): its `k`, every one of its `of`, or 1."""
    if mode(link) == "at_least":
        return int(link.get("k") or 1)
    return int(link.get("of") or 1) if mode(link) == "all" else 1


def task_sla(
    workflow: Mapping[str, Any], task: Mapping[str, Any], i: int | None = None
) -> Mapping[str, Any]:
    """The deadline settings of `task`'s own step, or of step `i` of its approval's chain: the
    step's own, else the approval's (issue 519), as `semantics.sla_at` reads them; {} for none."""
    at, sla = task.get("performer") or {}, task.get("sla")
    if i is not None:
        approval = task["approval"]
        link = approval["chain"][i]
        own = link.get("sla")
        at, sla = dept_level(link) or {}, approval.get("sla") if own is None else own
    sla = sla or {}
    if "department" not in at or not any(e.get("top_level_to") for e in sla.get("escalate") or []):
        return sla
    levels = {
        lv["n"]
        for d in workflow["org"]["departments"]
        if d["key"] == at["department"]
        for lv in d["levels"]
    }
    if at["level"] + 1 in levels:
        return sla
    escalate = [
        {**e, "to": e.get("top_level_to") or e["to"]} if e["to"] == "next_level" else e
        for e in sla["escalate"]
    ]
    return {**sla, "escalate": escalate}


def up_var(n: int) -> str:
    """The case variable holding the group `n` levels above the initiator, set at case start."""
    return f"initiator_up_{n}"


def manager_var(who: str, up: int) -> str:
    """Issue 256: the case variable holding the user id of `who`'s manager `up` levels up, set by
    the API when the case starts (`initiator`) or the user field `who` is submitted."""
    return f"{who}_manager_{up}"


def _key(a: Mapping[str, Any]) -> str:
    if "manager_of" in a:
        return f"mgr_{a['manager_of']}_{a.get('up', 1)}"
    if "region_from" in a:
        return f"{a['department']}_L{a['level']}_r_{a['region_from']}"
    if "department" in a:
        return f"{a['department']}_L{a['level']}"
    if "relative" in a:
        return f"up{a['up']}"
    if "rule" in a:
        return f"rule_{a['rule']}_{a['output']}"
    if "role" in a:  # issue 509
        return f"role_{a['role']}"
    return f"by_{a['from_field']}"


def step_ids(task_id: str, chain: Iterable[Mapping[str, Any]]) -> list[str]:
    """The approval steps of `task_id`, in chain order, named as the compiler names them."""
    ids: list[str] = []
    for i, link in enumerate(chain):
        aid = f"{task_id}__appr_{_key(approver(link))}"
        ids.append(aid if aid not in ids else f"{aid}_{i}")
    return ids


END = "_end"
"""The waiting point before a flow's end (`points`); no stage key starts with an underscore."""


def _links(stage: Mapping[str, Any]) -> Iterator[tuple[str, Mapping[str, Any]]]:
    """Each approval step of a raw stage, with its chain link. Not those of its clean-up, which
    runs only as the case closes."""
    for t in [*tasks_in(stage.get("tasks")), *watch_steps(stage)]:
        chain = (t.get("approval") or {}).get("chain") or []
        yield from zip(step_ids(t["id"], chain), chain, strict=True)


def needed_by(stages: Iterable[Mapping[str, Any]]) -> dict[str, list[str]]:
    """Stage key → the approval steps of the raw `stages` that name it (issue 844)."""
    out: dict[str, list[str]] = {}
    for stage in stages:
        for aid, link in _links(stage):
            for k in link.get("needed_by") or []:
                out.setdefault(k, []).append(aid)
    return out


def points(workflow: Mapping[str, Any], flow: Mapping[str, Any]) -> dict[str, list[str]]:
    """Where a case of the raw `flow` waits for an approval a release added after it passed the step
    (issue 844), each with the approval steps it waits for: before each stage that needs one, and
    `END`, before the flow ends, for all of them. The compiler puts a waiting point there."""
    stages = flat_stages(workflow, flow)
    every = [aid for s in stages for aid, _ in _links(s)]
    return needed_by(stages) | ({END: every} if every else {})


def step_forms(task: Mapping[str, Any]) -> list[tuple[str, str]]:
    """Each form filled in on a raw task, with the step it is filled in on: the task's own, then
    those of its approval steps (issue 505)."""
    chain = (task.get("approval") or {}).get("chain") or []
    steps = [(task["id"], task), *zip(step_ids(task["id"], chain), chain, strict=True)]
    return [(at, step["form"]) for at, step in steps if step.get("form")]


def forms_of(task: Mapping[str, Any]) -> list[str]:
    """The forms filled in on a raw task and its approval steps (`Task.forms`)."""
    chain = (task.get("approval") or {}).get("chain") or []
    return [x["form"] for x in (task, *chain) if x.get("form")]


def _label(workflow: Mapping[str, Any], field: str) -> str:
    """A field's label, or its key when the label holds an expression, which the BPMN would run."""
    label = workflow["fields"][field]["label"]
    return field if any(e in label for e in ("${", "#{")) else label


def step_name(workflow: Mapping[str, Any], task_name: str, link: Mapping[str, Any]) -> str:
    """The approval step's name, its own (issue 505) or e.g. "Licences: Legal L2 approval (2 of 3)":
    the task name the compiler writes into the BPMN and the preview shows in an inbox."""
    a = approver(link)
    if link.get("name"):
        name = str(link["name"])
    elif "relative" in a:
        up = "one level" if a["up"] == 1 else f"{a['up']} levels"
        name = f"{task_name}: approval {up} above the initiator"
    elif "from_field" in a:
        name = f"{task_name}: approval by {_label(workflow, a['from_field'])}"
    elif "manager_of" in a:
        who = a["manager_of"]
        who = "the initiator" if who == "initiator" else _label(workflow, who)
        boss = "manager" if a.get("up", 1) == 1 else "manager's manager"
        name = f"{task_name}: approval by the {boss} of {who}"
    elif "rule" in a:
        name = f"{task_name}: approval by {workflow['rules'][a['rule']]['name']}"
    elif "role" in a:  # issue 509
        name = f"{task_name}: {role_name(workflow, a['role'])} approval"
    else:
        dept = next(d for d in workflow["org"]["departments"] if d["key"] == a["department"])
        name = f"{task_name}: {dept['name']} L{a['level']} approval"
        name += " (by region)" if "region_from" in a else ""
    if mode(link) == "all":
        name += f" (all {link['of']})"
    elif mode(link) == "at_least":
        name += f" ({link['k']} of {link['of']})"
    return name


def role_name(workflow: Mapping[str, Any], key: str) -> str:
    """A role's name in `org.roles`, or its key when it has none there."""
    roles = (workflow.get("org") or {}).get("roles") or []
    return next((str(r["name"]) for r in roles if r["key"] == key), key)


def allows_self(approval: Mapping[str, Any], schema_version: int | None) -> bool:
    """Whether whoever submitted the task may approve it too: an approval of a release before v3
    always could (a running case isn't refused halfway)."""
    if (schema_version or 1) < ALLOW_SELF_FROM:
        return True
    return bool(approval.get("allow_self", False))


REJECT_CASE_FROM = 8
"""The schema version whose approvals reject the case unless they say otherwise (issue 552)."""


def on_reject(approval: Mapping[str, Any], schema_version: int | None) -> Any:
    """What a reject of a raw `approval` does: one left out closed the case before v8."""
    default = "reject_case" if (schema_version or 1) >= REJECT_CASE_FROM else "close_case"
    return approval.get("on_reject") or default


def start_department(flow: Mapping[str, Any]) -> str | None:
    """The one department the flow's level starters belong to; None when there's none or more."""
    found = {
        p["department"] for p in flow.get("start", {}).get("performers", []) if "department" in p
    }
    return found.pop() if len(found) == 1 else None


def _tasks_maybe(
    items: Iterable[Any] | None, maybe: bool = False
) -> Iterator[tuple[dict[str, Any], bool]]:
    """(task, maybe) for every task of `items`, in order, those in blocks included; `maybe`: it
    is inside a decision's branch or otherwise, so it may not run."""
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if is_block(item):
            inner = maybe or "branches" in item or "for_each" in item  # none, or no items
            for seq in sequences(item):
                yield from _tasks_maybe(seq, inner)
        else:
            yield item, maybe


def relative_ups(
    workflow: Mapping[str, Any], flow: Mapping[str, Any], *, sure: bool = False
) -> list[int]:
    """Every `up` a relative approver of the flow's tasks names (sub-flows included), sorted;
    `sure`: only those of steps that will certainly run, so a case that has nobody to send them
    to is refused at start. A step is sure when it has no `when`, its task has no `skip_if`, and
    nothing in its stage can jump past it: no `route`, and no outcome going forward (`@end`, or a
    later task; `@reject`, `@close` and a send-back end or repeat the case, they skip nothing), and
    it is not inside a decision block's branch (#215), which may not run."""
    ups: set[int] = set()
    for stage in flat_stages(workflow, flow):
        # a watch's step (issue 249) runs only if its rule ever holds, a cleanup step (issue 247)
        # only if the case closes: maybe
        later = [*watch_steps(stage), *(stage.get("cleanup") or [])]
        found = [*_tasks_maybe(stage.get("tasks")), *((t, True) for t in later)]
        where = {t["id"]: i for i, (t, _) in enumerate(found) if "id" in t}
        jumps = any(
            t.get("route")
            or any(
                o.get("to") == "@end" or where.get(o.get("to"), -1) > i
                for o in t.get("outcomes", [])
            )
            for i, (t, _) in enumerate(found)
        )
        for t, maybe in found:
            unsure = jumps or maybe or bool(t.get("skip_if"))
            for link in (t.get("approval") or {}).get("chain", []):
                a = approver(link)
                if "relative" in a and not (sure and (unsure or link.get("when"))):
                    ups.add(int(a["up"]))
    return sorted(ups)


def top_group(department: Mapping[str, Any]) -> str:
    """The department's highest level, as a group: where a relative step nobody is above goes."""
    return f"{department['key']}__L{max(lv['n'] for lv in department['levels'])}"


def initiator_ups(
    department: Mapping[str, Any], groups: Iterable[str], ups: Iterable[int]
) -> dict[str, str]:
    """`initiator_up_<n>` → the group n levels above the initiator's (highest) level in
    `department` (a `Department` as JSON). ValueError, in words, when there's no such level."""
    key, levels = department["key"], {lv["n"]: lv["name"] for lv in department["levels"]}
    mine = [int(g.rsplit("__L", 1)[1]) for g in groups if g.startswith(f"{key}__L")]
    mine = [n for n in mine if n in levels]
    out: dict[str, str] = {}
    for up in ups:
        if not mine:
            raise ValueError(f"you have no level in {department['name']}")
        n = max(mine)
        if n + up not in levels:
            raise ValueError(f"no level above {levels[n]}" + (f" by {up}" if up > 1 else ""))
        out[up_var(up)] = f"{key}__L{n + up}"
    return out
