"""One client set up by the guided session (issue 229), a batch for each part, as the agent's own
calls. The eval cases 64 to 66 and `test_setup_session` use it, from whichever part they start."""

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
ASSOCIATED: Op = batch(
    "Associated objects",
    answers(
        associated_objects=("later", "The contractor is a case of its own, in a later release")
    ),
)
ORGANISATION: Op = batch(
    "Organisation",
    answers(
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
TASKS: Op = batch(
    "Tasks",
    answers(
        tasks_legal="A1 Title check, then A2 Sign the agreement",
        tasks_projects="B1 Site survey once A1 is approved, B2 Fit-out once Legal is over",
        step_a1="Starts with the case. A reject closes it. 3 days",
        step_a2=("default", "After A1; no deadline"),
        step_b1=("default", "Once A1 is approved; if it is skipped it starts when Legal ends"),
        step_b2=("default", "Once Legal and the survey are over"),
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
APPROVALS: Op = batch(
    "Approvals",
    answers(
        approvals_who="The Legal Head approves the title check",
        approvals_when=("default", "Always"),
        approvals_reject="The case closes",
        approvals_exceptions=("default", "Nothing else"),
    ),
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
)  # fmt: skip
ROLES: Op = batch(
    "Roles",
    answers(
        roles_named=("not_needed", "Levels are enough"),
        roles_oversee="The Legal Head may withdraw a site, with a reason",
    ),
    (
        "set_flow_controls",
        {"flow": "main", "withdraw": {"who": [who("legal", 2)], "reason_required": True},
         "hold": None, "close": None},
    ),
)  # fmt: skip
DEADLINES: Op = batch(
    "Deadlines",
    answers(
        deadlines_late=("default", "Only the person who has it sees it is late"),
        deadlines_more_time=("default", "Whoever may reassign the step, with a reason"),
        deadlines_told=("default", "The usual notifications"),
    ),
    ("set_sla", {"task_id": "a1", "on": "task", "sla": {"due": "P3D"}}),
)
PAGES: Op = batch(
    "Pages",
    answers(
        pages_departments=("default", "The list, the case page and a page per department"),
        pages_home=("default", "The usual figures"),
    ),
    ("add_department_page", {"key": "legal"}),
    ("add_department_page", {"key": "projects"}),
)
PARTS: dict[str, Op] = {
    "central_object": CENTRAL,
    "associated_objects": ASSOCIATED,
    "organisation": ORGANISATION,
    "tasks": TASKS,
    "approvals": APPROVALS,
    "roles": ROLES,
    "deadlines": DEADLINES,
    "pages": PAGES,
}
