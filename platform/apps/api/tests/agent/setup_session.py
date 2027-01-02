"""One client set up by the guided session (issue 229), a batch or a few for each round, as the
agent's own calls. The eval cases 64 to 66 and `test_setup_session` use it, from whichever round
they start."""

from typing import Any

from zm_schema.session import QUESTIONS

Doc = dict[str, Any]
Op = tuple[str, Doc]
PART = {q.id: (q.part, q.ask) for q in QUESTIONS}


def answers(**given: str | tuple[str, str]) -> Op:
    """A `set_brief` op: each question's id with the owner's words, or `(state, words)`."""
    items = []
    for id_, said in given.items():
        part, ask = PART.get(id_, ("tasks", f"What about {id_}?"))
        state, words = ("answered", said) if isinstance(said, str) else said
        item = {"id": id_, "part": part, "ask": ask, "state": state, "answer": words}
        items.append({**item, "people": None})
    return "set_brief", {"items": items}


def batch(label: str, *ops: Op) -> Op:
    return "apply_batch", {"label": label, "ops": [{"tool": t, "args": a} for t, a in ops]}


def field(key: str, type_: str, label: str, required: bool = True) -> Op:
    empty: Doc = {
        "template_rows": [],
        "seed_from": "",
        "default_from": None,
        "formula": "",
        "help": "",
        "unit": "",
        "on_conflict": "refuse",
    }
    none = ("validate", "visible_if", "required_if", "lookup", "options_from", "pick_from")
    args = {"key": key, "type": type_, "label": label, "required": required, "options": []}
    return "add_field", {**args, **empty, **dict.fromkeys(none)}


def form(key: str, *fields: str) -> Op:
    rows = [[{"field": f, "span": 12}] for f in fields]
    section = {"key": "details", "title": "Details", "rows": rows}
    open_to_all = {"hidden_below_level": None, "visible_to": None}
    return "arrange_form", {"form": key, "sections": [{**section, **open_to_all}]}


def who(department: str, level: int = 1) -> Doc:
    return {"department": department, "level": level, "or_above": False}


def stage(key: str, name: str, department: str, after: list[Any], step: Doc) -> list[Op]:
    """A stage of one step. `add_stage` takes whole stages; `set_after` one step of another."""
    whole = [a for a in after if isinstance(a, str)]
    args = {"key": key, "name": name, "department": department, "after": whole, "icon": "flag"}
    ops: list[Op] = [("add_stage", {"flow": "main", **args, "tasks": [step]})]
    if whole != after:
        ops.append(("set_after", {"flow": "main", "stage": key, "after": after}))
    return ops


def step(id_: str, name: str, performer: Doc, form_: str | None = None) -> Doc:
    return {"id": id_, "name": name, "performer": performer, "form": form_, "show": []}


CENTRAL: Op = batch(
    "Central object",
    answers(
        central_name="A Site (Sites), coded ST-0001",
        central_start="Site name, city and CA code; the site name names it",
        central_unique="The CA code",
    ),
    (
        "update_flow",
        {"flow": "main", "name": "Store opening", "case_label": "Site",
         "case_label_plural": "Sites", "icon": "store", "case_code": "ST-{seq:4}"},
    ),
    ("update_field", {k: v for k, v in field("title", "text", "Site name")[1].items()
                      if k != "type"}),
    field("city", "text", "City"),
    field("ca_code", "text", "CA code"),
    form("start", "title", "city", "ca_code"),
    ("set_unique", {"flow": "main", "rules": [{"key": "ca_code", "fields": ["ca_code"]}]}),
)  # fmt: skip
PEOPLE: Op = batch(
    "The people",
    answers(
        associated_objects=("later", "The contractor is a case of its own, in a later release"),
        roles_named=("not_needed", "Levels are enough"),
        org_departments="Legal (Executive, Head) and Projects (Engineer, Head)",
        org_starters="Legal Executives",
        org_people=("default", "Later: the admin adds them on People"),
    ),
    ("add_department", {"key": "legal", "name": "Legal", "levels": ["Executive", "Head"]}),
    ("add_department", {"key": "projects", "name": "Projects", "levels": ["Engineer", "Head"]}),
    ("set_flow_start", {"flow": "main", "performers": [who("legal")], "form": "start"}),
    ("set_performer", {"task_id": "do_work", "performer": who("legal")}),
    ("update_stage", {"flow": "main", "stage": "work", "department": "legal"}),
    ("remove_department", {"key": "admin"}),
)
A = {"stage": "legal", "step": "a1"}
WAY: Op = batch(
    "The way through",
    answers(
        way_normal="Legal checks the title and signs; Projects surveys once the title is approved,"
        " and fits out once Legal is over",
        pages_home=("default", "The usual figures"),
        survey_waits=("later", "If A1 is ever skipped, ask the Projects Head whether B1 starts"),
    ),
    (
        "add_stage",
        {
            "flow": "main", "key": "legal", "name": "Legal", "department": "legal",
            "after": [], "icon": "scale",
            "tasks": [step("a1", "Title check", who("legal"), "title_check"),
                      step("a2", "Sign the agreement", who("legal"))],
        },
    ),
    field("title_result", "textarea", "Title check result"),
    form("title_check", "title_result"),
    *stage("survey", "Site survey", "projects", [A],
           step("b1", "Site survey", who("projects"))),
    *stage("fit_out", "Fit-out", "projects", ["legal", "survey"],
           step("b2", "Fit-out", who("projects"))),
    ("remove_stage", {"flow": "main", "stage": "work"}),
)  # fmt: skip
LEGAL: Op = batch(
    "Legal's steps",
    answers(tasks_legal="As the table, and the Legal Head approves the title check within 3 days"),
    (
        "set_approval_chain",
        {
            "task_id": "a1",
            "chain": [{"department": "legal", "level": 2, "mode": "one", "of": 1, "k": 1,
                       "approver": None, "when": None}],
            "send_back_to": [], "allow_reject": True, "reject_reasons": [],
            "on_reject": "close_case",
        },
    ),
    ("set_sla", {"task_id": "a1", "on": "task", "sla": {"due": "P3D"}}),
)  # fmt: skip
PROJECTS: Op = batch(
    "Projects' steps", answers(tasks_projects=("default", "Yes, as the table has them"))
)
APPROVALS: Op = batch(
    "Approvals",
    answers(
        approvals_who=("default", "No others"),
        approvals_when=("default", "Always"),
    ),
)
EXCEPTIONS: Op = batch(
    "When it doesn't go to plan",
    answers(
        approvals_reject="The case closes",
        roles_oversee="The Legal Head may withdraw a site, with a reason",
        roles_repair=("default", "Nobody of ours"),
        deadlines_late=("default", "Only the person who has it sees it is late"),
        deadlines_told=("default", "The usual notifications"),
        deadlines_more_time=("default", "Whoever may reassign the step"),
    ),
    (
        "set_flow_controls",
        {"flow": "main", "withdraw": {"who": [who("legal", 2)], "reason_required": True},
         "hold": None, "close": None},
    ),
)  # fmt: skip
SCREENS: Op = batch(
    "Screens",
    answers(
        pages_statuses=("default", "None"),
        pages_departments=("default", "The list, the case page and a page per department"),
    ),
    ("add_department_page", {"key": "legal"}),
    ("add_department_page", {"key": "projects"}),
)
ROUNDS: list[tuple[str, Op]] = [
    ("people", CENTRAL),
    ("people", PEOPLE),
    ("way", WAY),
    ("steps", LEGAL),
    ("steps", PROJECTS),
    ("steps", APPROVALS),
    ("exceptions", EXCEPTIONS),
    ("screens", SCREENS),
]
"""Each batch with the round that is open when it is saved."""
