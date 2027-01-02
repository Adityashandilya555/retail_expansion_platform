"""What a case hides from someone is hidden in every view of it, its files too (issue 804)."""

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import cases, field_history, files, lookups, releases, search, tasks, ui
from zm_api.errors import NotFound

from .test_files import FakeStorage
from .test_list_fields import release as built
from .test_tasks_unit import matrix_retail

ME, CASE, FILE = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
NOW = datetime(2027, 1, 2, tzinfo=UTC)
FLOW = "store_launch"
LEGAL, BD = {"legal": 1}, {"bd": 2}


def release(hides: bool) -> Any:
    """A release with two fields on the start form, which `hides` them below BD L2, and again on a
    step's form, in a section everybody sees."""
    doc = matrix_retail()
    rule = {"accept": ["pdf"], "max_mb": 5}
    doc["fields"]["plan"] = {"type": "document", "label": "Plan", "document": rule}
    column = {"key": "name", "label": "Name"}
    doc["lists"] = [{"key": "vendors", "label": "Vendors", "columns": [column]}]
    source = {"source": {"list": "vendors"}, "show": ["name"]}
    doc["fields"]["vendor"] = {"type": "lookup", "label": "Vendor", **source}
    section = {"key": "s", "title": "S", "rows": [[{"field": "plan"}], [{"field": "vendor"}]]}
    hidden = {"hidden_below_level": {"department": "bd", "level": 2}} if hides else {}
    doc["forms"]["start"]["sections"].append(section | hidden)
    doc["forms"]["bd_site_details"]["sections"].append(section)
    return built(workflow=doc)


HIDES, SHOWS = release(True), release(False)


class Rows(list[Any]):
    def all(self) -> list[Any]:
        return list(self)

    def mappings(self) -> "Rows":
        return Rows(vars(r) for r in self)

    def one_or_none(self) -> Any:
        return self[0] if self else None


class Db:
    """One case on the release `own`, with one file under `plan`."""

    def __init__(self, own: Any, **file: Any) -> None:
        self.own = own
        self.file = {"version": 1, "uploaded_by": uuid.uuid4(), "task_def_key": "start"} | file

    def connect(self) -> "Db":
        return self

    async def __aenter__(self) -> "Db":
        return self

    async def __aexit__(self, *_: object) -> None: ...

    async def execute(self, sql: Any, _params: Any = None) -> Rows:
        s = " ".join(str(sql).split())
        row = {"id": FILE, "field": "plan", "name": "plan.pdf", "case_id": CASE, **self.file}
        if "select version, forms from app.releases" in s:
            return Rows([SimpleNamespace(version=1, forms=self.own.forms)])
        if "left join app.releases r" in s:  # files.download
            start = self.own.forms[f"start:{FLOW}"]
            held = {"code": "MX-1", "flow_key": FLOW, "workflow": self.own.workflow}
            held |= {"key": "cases/MX-1/start/plan/x-plan.pdf", "start_form": start}
            return Rows([SimpleNamespace(**{"attached": False} | row | held)])
        if "left join app.users u on u.id = f.uploaded_by" in s:  # cases.case_files
            sent = {"size_bytes": 9, "content_type": "application/pdf", "uploaded_at": NOW}
            del row["case_id"], row["task_def_key"]
            return Rows([SimpleNamespace(**row, **sent, uploaded_by_name="Asha")])
        if s.startswith("select id, code, flow_key as flow"):
            case = {"id": CASE, "code": "MX-1", "flow": FLOW, "release_version": 1}
            return Rows([SimpleNamespace(**case, created_at=NOW)])
        if "from app.files" in s:  # search
            return Rows([SimpleNamespace(**row, at=NOW)])
        return Rows()


def said(value: Any) -> Callable[..., Any]:
    async def answer(*_: Any, **__: Any) -> Any:
        return value

    return answer


class Viewer:
    """One person's answers: every place that could show them the field."""

    def __init__(self, mp: pytest.MonkeyPatch) -> None:
        self.mp = mp
        self.opened: list[str] = []
        case = SimpleNamespace(id=CASE, code="MX-1", flow=FLOW, release_version=1)
        mp.setattr(tasks, "_cases_by_code", said({"MX-1": case}))
        mp.setattr(cases, "visible", said(True))
        mp.setattr(cases, "_latest_values", said({}))
        mp.setattr(search, "_mine", said(None))
        mp.setattr(lookups, "_latest", said({CASE: {"vendor": {"id": "V1"}}}))
        mp.setattr(lookups, "list_rows", said([]))

    def ctx(
        self, levels: dict[str, int], own: Any, live: Any, steps: dict[str, Any], **file: Any
    ) -> Any:
        async def open_task(_ctx: Any, _uid: Any, task_id: str) -> Any:
            self.opened.append(task_id)
            if task_id not in steps:
                raise NotFound("No such task")
            return steps[task_id]

        self.opened = []
        self.mp.setattr(tasks, "_workflows", said({1: own.workflow}))
        self.mp.setattr(releases, "active_release", said(live))
        self.mp.setattr(tasks, "person", said(tasks.Person(ME, levels)))
        self.mp.setattr(tasks, "open_task", open_task)
        return SimpleNamespace(db=Db(own, **file), storage=FakeStorage().client())

    def places(
        self,
        levels: dict[str, int],
        own: Any = HIDES,
        live: Any = HIDES,
        steps: dict[str, Any] | None = None,
        task: str | None = None,
    ) -> set[str]:
        ctx = self.ctx(levels, own, live, steps or {})

        async def shows(answer: Any) -> bool:
            try:
                return bool(await answer)
            except NotFound:
                return False

        async def ask() -> dict[str, bool]:
            start = own.forms[f"start:{FLOW}"]
            hidden = await field_history.hidden_for(ctx.db, FLOW, start, own.workflow, levels)
            return {
                "history": "plan" not in hidden,
                "search": bool((await search.search(ctx, ME, "plan", 5)).documents),
                "documents": await shows(cases.case_files(ctx, ME, "MX-1")),
                "slot": await shows(cases.case_files(ctx, ME, "MX-1", "plan", task)),
                "download": await shows(files.download(ctx, ME, FILE, True, task)),
                "record": await shows(lookups.current(ctx, ME, "vendor", "V1", "MX-1")),
            }

        return {place for place, yes in asyncio.run(ask()).items() if yes}


EVERYWHERE = {"history", "search", "documents", "slot", "download", "record"}


@pytest.fixture
def viewer(monkeypatch: pytest.MonkeyPatch) -> Viewer:
    return Viewer(monkeypatch)


@pytest.mark.parametrize(
    ("own", "live"), [(HIDES, HIDES), (HIDES, SHOWS), (SHOWS, HIDES)], ids=["both", "own", "live"]
)
def test_what_either_release_hides_no_view_of_the_case_shows(
    viewer: Viewer, own: Any, live: Any
) -> None:
    assert viewer.places(LEGAL, own, live) == set()


@pytest.mark.parametrize("live", [HIDES, SHOWS])
@pytest.mark.parametrize("own", [HIDES, SHOWS])
def test_who_may_see_it_sees_it_everywhere_and_the_engine_isnt_asked(
    viewer: Viewer, own: Any, live: Any
) -> None:
    assert viewer.places(BD, own, live, task="t1") == EVERYWHERE and viewer.opened == []


def test_what_no_release_hides_everybody_sees(viewer: Viewer) -> None:
    assert viewer.places(LEGAL, SHOWS, SHOWS) == EVERYWHERE and viewer.opened == []


def step(
    fills: bool = True, shows: bool = False, code: str = "MX-1", hidden: tuple[str, ...] = ()
) -> Any:
    schema = {"properties": {"plan": {}} if fills else {}, "x-zm-show": ["plan"] if shows else []}
    return SimpleNamespace(
        form={"schema": schema},
        hidden=frozenset(hidden),
        form_key="bd_site_details",
        release=HIDES,
        case=SimpleNamespace(code=code),
    )


@pytest.mark.parametrize("held", [step(), step(fills=False, shows=True)], ids=["fills", "reads"])
def test_a_step_they_may_open_opens_what_it_shows(viewer: Viewer, held: Any) -> None:
    assert viewer.places(LEGAL, steps={"t1": held}, task="t1") == {"slot", "download"}
    assert viewer.opened == ["t1", "t1"]  # once for each of the two


@pytest.mark.parametrize(
    "steps",
    [
        {"t1": step(fills=False)},
        {"t1": step(code="MX-9")},
        {"t1": step(hidden=("plan",))},
        {},
    ],
    ids=["shows it not", "another case's", "a release hides it on every form", "not theirs"],
)
def test_any_other_step_opens_nothing(viewer: Viewer, steps: dict[str, Any]) -> None:
    assert viewer.places(LEGAL, steps=steps, task="t1") == set()


def test_a_hidden_file_is_answered_as_an_unknown_one(viewer: Viewer) -> None:
    ctx = viewer.ctx(LEGAL, HIDES, HIDES, {})
    with pytest.raises(NotFound, match="^No such file$"):
        asyncio.run(files.download(ctx, ME, FILE, True, "guessed"))


def test_their_own_unsent_upload_and_a_comments_attachment_open(viewer: Viewer) -> None:
    for file in (
        {"version": None, "uploaded_by": ME},
        {"version": None, "task_def_key": files.COMMENT, "attached": True},
    ):
        ctx = viewer.ctx(LEGAL, HIDES, HIDES, {}, **file)
        assert asyncio.run(files.download(ctx, ME, FILE, True))


def test_the_checklist_has_no_slot_for_a_hidden_document() -> None:
    def slots(levels: dict[str, int]) -> set[str]:
        [flow] = [f for f in ui.visible_ui("Acme", HIDES, levels).flows if f.key == FLOW]
        return {f.key for f in flow.document_fields}

    assert "plan" in slots(BD) and "plan" not in slots(LEGAL)
