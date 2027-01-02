"""Migration decisions and moving running cases (#66), without a stack.

The decisions' rules (`zm_api.versioning`: a type change within a compatible group waits for the
owner, a required field binds new sites unless the owner decides otherwise), publish's and
preview's use of them, the requirement a moved case is held to (`tasks.binding`) and the impact
check (`zm_api.migration`) against a fake Operaton. `test_migration.py` runs it all on the stack.
"""

import asyncio
import copy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from zm_api import migration, publish, tasks, versioning
from zm_api.errors import UnprocessableContent
from zm_api.operaton import Json
from zm_api.releases import ReleaseRow

from .test_draft import live
from .test_publish_unit import matrix_retail

V1 = [live(matrix_retail())["fields"]]


def retyped(field: str, to: str) -> dict[str, Any]:
    doc = matrix_retail()
    doc["fields"][field]["type"] = to
    return doc


# --- the rules ---------------------------------------------------------------------------------


def test_a_compatible_type_change_is_no_error_but_waits_for_the_owner() -> None:
    doc = retyped("carpet_area", "currency")  # a number stays a number
    assert versioning.errors(V1, doc) == []  # the agent may make it in the draft
    [error] = versioning.pending(V1, doc, {})
    assert error.path == "fields.carpet_area.type"
    assert "changes from number to currency" in error.message
    keep = {
        ("carpet_area", "type"): {
            "choice": "keep_values",
            "detail": {"from": "number", "to": "currency"},
        }
    }
    assert versioning.pending(V1, doc, keep) == []
    # the decision confirms that one change: retyped again, it asks again
    assert len(versioning.pending(V1, retyped("carpet_area", "percent"), keep)) == 1


def test_text_and_textarea_are_compatible_select_and_text_are_not() -> None:
    assert versioning.errors(V1, retyped("site_name", "textarea")) == []
    assert versioning.compatible("textarea", "text")
    assert not versioning.compatible("select", "text")  # a stored option id isn't the text
    assert [e.path for e in versioning.errors(V1, retyped("store_model", "text"))] == [
        "fields.store_model.type"
    ]


def test_needed_lists_type_changes_and_newly_required_fields() -> None:
    doc = retyped("carpet_area", "currency")
    doc["fields"]["dd_notes"]["required"] = True
    doc["fields"]["gst_no"] = {"type": "text", "label": "GST no.", "required": True}
    doc["fields"]["site_name"]["required"] = True  # required already: nothing to decide
    assert versioning.needed(V1, doc) == [
        versioning.Needed("carpet_area", "type", "number", "currency"),
        versioning.Needed("dd_notes", "required"),
        versioning.Needed("gst_no", "required"),
    ]
    assert versioning.needed([], doc) == []  # v1 binds every site it starts


def test_stamp_follows_the_required_decision() -> None:
    doc = matrix_retail()
    doc["fields"]["dd_notes"]["required"] = True
    doc["fields"]["cr_details"]["required"] = True
    running = {("cr_details", "required"): {"choice": "running_cases", "detail": {}}}
    versioning.stamp(V1, doc, 2, running)
    assert doc["fields"]["dd_notes"]["required_from_version"] == 2  # the default: new sites
    assert "required_from_version" not in doc["fields"]["cr_details"]  # every site


def test_publish_refuses_an_unconfirmed_type_change_preview_shows_it() -> None:
    doc = retyped("carpet_area", "currency")
    with pytest.raises(UnprocessableContent) as e:
        publish._compile("pilot-local", doc, V1, {})
    assert [x.path for x in e.value.errors or []] == ["fields.carpet_area.type"]
    publish._compile("pilot-local", doc, V1, None)  # preview doesn't wait for the owner
    keep = {
        ("carpet_area", "type"): {
            "choice": "keep_values",
            "detail": {"from": "number", "to": "currency"},
        }
    }
    publish._compile("pilot-local", doc, V1, keep)


# --- what binds a moved case -------------------------------------------------------------------


FORM = {
    "schema": {"properties": {"a": {}, "b": {}, "c": {}}, "required": ["a", "b", "c"]},
    "layout": [],
}
FIELDS = {"a": {}, "b": {"required_from_version": 2}, "c": {"required_from_version": 3}}


def test_a_field_required_from_a_later_release_is_optional_for_an_older_case() -> None:
    assert tasks.binding(FORM, FIELDS, 1)["schema"]["required"] == ["a"]
    assert tasks.binding(FORM, FIELDS, 2)["schema"]["required"] == ["a", "b"]
    assert tasks.binding(FORM, FIELDS, 3)["schema"]["required"] == ["a", "b", "c"]
    assert tasks.binding(FORM, FIELDS, None)["schema"]["required"] == ["a", "b", "c"]
    assert FORM["schema"]["required"] == ["a", "b", "c"]  # the release's own form is untouched


# --- the impact check against a fake Operaton --------------------------------------------------


MAIN, STAGE = "zm_pilot_local__store_launch", "zm_pilot_local__store_launch__legal"


def tree(*children: dict[str, Any]) -> dict[str, Any]:
    return {
        "activityId": "root",
        "childActivityInstances": list(children),
        "childTransitionInstances": [],
    }


def act(activity: str, kind: str, name: str, *children: dict[str, Any]) -> dict[str, Any]:
    return {
        "activityId": activity,
        "activityType": kind,
        "activityName": name,
        "childActivityInstances": list(children),
        "childTransitionInstances": [],
    }


class FakeOperaton:
    """Two releases (deployments d1, d2) of the main process and the legal stage; case MX-1's
    main instance p1 is in the legal stage, whose instance s1 has the DD checklist open."""

    def __init__(self, *, v2_stage: bool = True, v2_task: bool = True) -> None:
        self.v2_stage, self.v2_task = v2_stage, v2_task
        self.generated: list[tuple[str, str]] = []

    async def definitions_in(self, deployment_id: str) -> list[dict[str, Any]]:
        n = deployment_id[-1]
        keys = [MAIN] + ([STAGE] if n == "1" or self.v2_stage else [])
        return [{"id": f"{k}:{n}", "key": k} for k in keys]

    async def generate_migration(self, source: str, target: str) -> dict[str, Any]:
        self.generated.append((source, target))
        ids = (
            ["call_legal"]
            if source.startswith(MAIN + ":")
            else (["legal_dd"] if self.v2_task else [])
        )
        return {
            "sourceProcessDefinitionId": source,
            "targetProcessDefinitionId": target,
            "instructions": [{"sourceActivityIds": [a], "targetActivityIds": [a]} for a in ids],
        }

    async def validate_migration(self, plan: dict[str, Any]) -> dict[str, Any]:
        return {"instructionReports": [], "variableReports": {}}

    async def find_instances(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return (
            [{"id": "s1", "definitionId": f"{STAGE}:1"}]
            if query["superProcessInstance"] == "p1"
            else []
        )

    async def activity_instances(self, instance: str) -> dict[str, Any]:
        if instance == "p1":
            return tree(act("call_legal", "callActivity", "Legal"))
        return tree(act("legal_dd", "userTask", "Fill DD checklist"))


def release(version: int, doc: dict[str, Any] | None = None) -> ReleaseRow:
    return ReleaseRow(
        version=version,
        deployment_id=f"d{version}",
        workflow=doc or live(matrix_retail()),
        forms={},
        ui={},
        routing_vars={},
        process_keys={"store_launch": MAIN},
        blocks_used={},
        sha256="",
        published_by=None,
        published_at=None,  # type: ignore[arg-type]
        active=version == 2,
    )


CASE = migration._Case(
    id=None,  # type: ignore[arg-type]
    code="MX-1",
    flow="store_launch",
    release_version=1,
    started_version=1,
    process_instance_id="p1",
)


def assess(
    operaton: FakeOperaton,
    new: ReleaseRow | None = None,
    has: set[str] | None = None,
    runs: str = f"{MAIN}:1",
    old_doc: dict[str, Any] | None = None,
    counts: dict[str, int] | None = None,
) -> migration.Running:
    """MX-1 assessed for a move from v1, its main instance p1 running definition `runs`."""

    async def run() -> migration.Running:
        old, target = release(1, old_doc), new or release(2)
        plans = await migration.Plans.between(operaton, old, target)  # type: ignore[arg-type]
        return await migration._assess(
            operaton,  # type: ignore[arg-type]
            plans,
            old,
            target,
            CASE,
            {"id": "p1", "definitionId": runs},
            has or set(),
            asyncio.Semaphore(2),
            counts,
        )

    return asyncio.run(run())


def test_a_case_whose_stage_and_step_are_in_the_new_release_moves_cleanly() -> None:
    operaton = FakeOperaton()
    found = assess(operaton)
    assert found.moves and found.problems == []
    assert (found.stages, found.open_steps) == (["Legal - Due diligence"], ["Fill DD checklist"])
    assert found.instances == {"p1": MAIN, "s1": STAGE}
    assert sorted(operaton.generated) == [(f"{MAIN}:1", f"{MAIN}:2"), (f"{STAGE}:1", f"{STAGE}:2")]


class ParkedOperaton(FakeOperaton):
    """#261: MX-1 finished BD; Legal's start is a job not run yet, so the main instance waits at
    a transition instance before `call_legal` and no stage instance exists."""

    async def find_instances(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        return []

    async def activity_instances(self, instance: str) -> dict[str, Any]:
        parked = {
            "activityId": "call_legal",
            "activityType": "callActivity",
            "activityName": "Legal",
        }
        return {**tree(), "childTransitionInstances": [parked]}


def test_a_case_parked_before_a_stage_moves_with_its_main_process() -> None:
    operaton = ParkedOperaton()
    found = assess(operaton)
    assert found.moves and found.problems == []
    assert (found.stages, found.open_steps) == (["Legal - Due diligence"], [])
    assert found.instances == {"p1": MAIN}


class RuleParkedOperaton(FakeOperaton):
    """Issue 261 (261b): MX-1's legal stage waits at its rule step's job, a transition instance
    before the `businessRuleTask`, with no task open. `kept`: v2 still has the rule step."""

    def __init__(self, *, kept: bool) -> None:
        super().__init__()
        self.kept = kept

    async def generate_migration(self, source: str, target: str) -> dict[str, Any]:
        plan = await super().generate_migration(source, target)
        if source.startswith(STAGE + ":") and self.kept:
            plan["instructions"].append(
                {"sourceActivityIds": ["legal_rule"], "targetActivityIds": ["legal_rule"]}
            )
        return plan

    async def activity_instances(self, instance: str) -> dict[str, Any]:
        if instance == "p1":
            return await super().activity_instances(instance)
        rule = {"activityId": "legal_rule", "activityType": "businessRuleTask"}
        return {
            **tree(),
            "childTransitionInstances": [{**rule, "activityName": "Pick the approver"}],
        }


def test_a_case_parked_at_a_rule_step_moves_or_is_listed() -> None:
    found = assess(RuleParkedOperaton(kept=True))
    assert found.moves and found.problems == []
    assert found.instances == {"p1": MAIN, "s1": STAGE}
    gone = assess(RuleParkedOperaton(kept=False))
    assert not gone.moves and gone.problems == ["Pick the approver isn't in v2"]
    # issue 434: it clears once the site is past that step
    assert gone.blocked == "later"
    assert gone.blocks == [("later", "moves once it is past Pick the approver")]


def test_a_removed_step_or_stage_stops_the_case() -> None:
    assert assess(FakeOperaton(v2_task=False)).problems == ["Fill DD checklist isn't in v2"]
    stage = "Stage Legal - Due diligence isn't in v2"
    gone = assess(FakeOperaton(v2_stage=False))
    assert gone.problems == [stage]
    assert gone.blocks == [("later", "moves once it is past Legal - Due diligence")]


def test_a_case_whose_main_process_moved_already_isnt_offered_again() -> None:
    """Its stage still runs v1, but its main process runs v2: a move not recorded yet. Offering
    it would hand Operaton an instance the v1 → v2 plan doesn't start from."""
    found = assess(FakeOperaton(), runs=f"{MAIN}:2")
    assert not found.moves
    assert found.problems == [
        "It doesn't run on v1 any more; look again once the running move finished"
    ]
    assert found.blocked == "later"


def test_a_field_required_of_running_sites_is_a_note() -> None:
    doc = live(matrix_retail())
    doc["fields"]["dd_notes"]["required"] = True  # unstamped: the owner chose "running sites too"
    doc["fields"]["cr_details"] = {
        **doc["fields"]["cr_details"],
        "required": True,
        "required_from_version": 2,
    }
    found = assess(FakeOperaton(), release(2, doc))
    assert found.moves
    assert found.notes == [
        f"{doc['fields']['dd_notes']['label']} is now required: it is asked on its next form"
    ]
    assert assess(FakeOperaton(), release(2, doc), {"dd_notes"}).notes == []


def test_activities_walks_the_whole_tree() -> None:
    t = tree(act("a", "subProcess", "A", act("b", "userTask", "B")), act("c", "userTask", "C"))
    t["childTransitionInstances"] = [{"activityId": "d"}]
    assert [a["activityId"] for a in migration.activities(t)] == ["a", "b", "c", "d"]


def test_a_batch_is_finished_when_operaton_removed_it_or_it_is_stuck() -> None:
    class Batches(SimpleNamespace):
        async def batch_statistics(self, batch_id: str) -> dict[str, Any] | None:
            return self.stats

        async def historic_batch(self, batch_id: str) -> dict[str, Any]:
            return {"endTime": "2026-12-03T10:00:00.000+0000"}

    batch = migration.Batch("b1", MAIN, total=3)
    done = asyncio.run(migration._poll(Batches(stats=None), batch))  # type: ignore[arg-type]
    assert (done.finished, done.completed) == (True, 3)
    stats = {"remainingJobs": 1, "completedJobs": 2, "failedJobs": 1}
    stuck = asyncio.run(migration._poll(Batches(stats=stats), batch))  # type: ignore[arg-type]
    assert (stuck.finished, stuck.failed) == (True, 1)
    stats = {"remainingJobs": 2, "completedJobs": 1, "failedJobs": 1}
    assert not asyncio.run(migration._poll(Batches(stats=stats), batch)).finished  # type: ignore[arg-type]


SUB = "zm_pilot_local__sub__kyc"
INNER = "zm_pilot_local__sub__kyc__aml"
SUB_DOC = {
    "flows": [
        {
            "key": "store_launch",
            "name": "Store launch",
            "stages": [{"use": "kyc", "key": "kyc_step"}],
        }
    ],
    "subflows": {
        "kyc": {"name": "KYC", "stages": [{"key": "aml", "name": "AML screen", "tasks": []}]}
    },
}


class SubflowOperaton(FakeOperaton):
    """MX-1's main instance p1 is in the use `kyc_step`, whose sub-flow instance k1 is in `aml`,
    whose stage instance s1 has the AML screen open."""

    async def definitions_in(self, deployment_id: str) -> list[dict[str, Any]]:
        n = deployment_id[-1]
        return [{"id": f"{k}:{n}", "key": k} for k in (MAIN, SUB, INNER)]

    async def generate_migration(self, source: str, target: str) -> dict[str, Any]:
        ids = {MAIN: "call_kyc_step", SUB: "call_aml", INNER: "kyc_aml"}[source.rsplit(":", 1)[0]]
        return {"instructions": [{"sourceActivityIds": [ids], "targetActivityIds": [ids]}]}

    async def find_instances(self, query: dict[str, Any]) -> list[dict[str, Any]]:
        found = {
            "p1": [{"id": "k1", "definitionId": f"{SUB}:1"}],
            "k1": [{"id": "s1", "definitionId": f"{INNER}:1"}],
        }
        return found.get(query["superProcessInstance"], [])

    async def activity_instances(self, instance: str) -> dict[str, Any]:
        return {
            "p1": tree(act("call_kyc_step", "callActivity", "KYC")),
            "k1": tree(act("call_aml", "callActivity", "AML screen")),
            "s1": tree(act("kyc_aml", "userTask", "Screen")),
        }[instance]


def test_impact_lists_a_case_inside_a_subflow() -> None:
    found = assess(SubflowOperaton(), release(2, SUB_DOC), old_doc=SUB_DOC)
    assert found.moves and found.problems == []
    assert (found.stages, found.open_steps) == (["AML screen"], ["Screen"])
    assert found.instances == {"p1": MAIN, "k1": SUB, "s1": INNER}


def test_a_removed_inner_stage_names_the_stage() -> None:
    class Gone(SubflowOperaton):
        async def definitions_in(self, deployment_id: str) -> list[dict[str, Any]]:
            n = deployment_id[-1]
            return [
                {"id": f"{k}:{n}", "key": k} for k in (MAIN, SUB, INNER)[: 3 if n == "1" else 2]
            ]

    found = assess(Gone(), release(2, SUB_DOC), old_doc=SUB_DOC)
    assert found.problems == ["Stage AML screen isn't in v2"]


# --- parallel groups renamed in schema v4 (issue 215) -----------------------------------------

NSO = f"{MAIN}__nso"


def v3_of(doc: dict[str, Any]) -> dict[str, Any]:
    """The release as schema v3 stored it: each parallel block back to a `parallel` group."""
    old = copy.deepcopy(doc)
    old["schema_version"] = 3
    for stage in old["flows"][0]["stages"]:
        stage["tasks"] = [
            {"parallel": [lane[0] for lane in t["lanes"]]} if "lanes" in t else t
            for t in stage.get("tasks", [])
        ]
    return old


class LanesOperaton(FakeOperaton):
    """The nso stage: a case with one lane done waits at the join of its parallel group."""

    async def definitions_in(self, deployment_id: str) -> list[dict[str, Any]]:
        n = deployment_id[-1]
        return [{"id": f"{k}:{n}", "key": k} for k in (MAIN, STAGE, NSO)]

    async def generate_migration(self, source: str, target: str) -> dict[str, Any]:
        # as Operaton does: equal ids only, gateways and events that differ are not mapped
        self.generated.append((source, target))
        ids = {MAIN: ["call_nso"], NSO: ["nso_signoff", "nso_project_signoff"]}.get(
            source.split(":")[0], []
        )
        return {
            "sourceProcessDefinitionId": source,
            "targetProcessDefinitionId": target,
            "instructions": [{"sourceActivityIds": [a], "targetActivityIds": [a]} for a in ids],
        }


def test_a_v3_parallel_groups_gateways_map_to_the_v4_blocks() -> None:
    new = release(2)
    old = release(1, v3_of(new.workflow))
    nso = next(s for s in new.workflow["flows"][0]["stages"] if s["key"] == "nso")
    group = next(i for i, t in enumerate(nso["tasks"]) if "lanes" in t)
    block = nso["tasks"][group]["key"]
    assert block == "nso_signoff_lanes"
    assert migration.parallel_renames(old, new) == {
        NSO: {f"split{group}": f"{block}__split", f"join{group}": f"{block}__join"}
    }

    async def plan() -> migration.Plan | None:
        plans = await migration.Plans.between(LanesOperaton(), old, new)  # type: ignore[arg-type]
        return await plans.of(NSO)

    found = asyncio.run(plan())
    assert found is not None
    assert {f"split{group}", f"join{group}", "nso_signoff"} <= found.mapped
    assert {"sourceActivityIds": [f"join{group}"], "targetActivityIds": [f"{block}__join"]} in (
        found.body["instructions"]
    )


def test_no_renames_between_releases_of_one_shape_or_when_the_counts_differ() -> None:
    new = release(2)
    assert migration.parallel_renames(release(1), new) == {}  # v4 to v4: ids are equal
    old = release(1, v3_of(new.workflow))
    nso = next(s for s in old.workflow["flows"][0]["stages"] if s["key"] == "nso")
    nso["tasks"].append({"parallel": [nso["tasks"][0], nso["tasks"][0]]})  # one group more
    assert migration.parallel_renames(old, new) == {}


def test_a_case_at_an_unmapped_join_is_told_to_wait_for_its_other_lane() -> None:
    class AtJoin(LanesOperaton):
        async def find_instances(self, query: dict[str, Any]) -> list[dict[str, Any]]:
            return [{"id": "s1", "definitionId": f"{NSO}:1"}]

        async def activity_instances(self, instance: str) -> dict[str, Any]:
            if instance == "p1":
                return tree(act("call_nso", "callActivity", "NSO"))
            return tree(act("join2", "parallelGateway", "join2"))

    found = assess(AtJoin())  # v4 to v4: nothing renamed, so the join has no instruction
    assert found.problems == [
        "A step is waiting for its other lane; move it once that lane finishes"
    ]
    assert found.blocks == [("later", "moves once its other lane finishes")]
    old_doc = v3_of(release(2).workflow)
    assert assess(AtJoin(), old_doc=old_doc).problems == []  # renamed: it moves


@pytest.mark.parametrize("point, then", [("_end", "finishes"), ("nso", "moves")])
def test_only_a_release_that_waits_itself_lets_a_case_past_an_approval(
    point: str, then: str
) -> None:
    """Issue 844: one published before there were waits has none either, and may well ask for it."""

    class AtHold(LanesOperaton):
        async def find_instances(self, query: dict[str, Any]) -> list[dict[str, Any]]:
            return []

        async def activity_instances(self, instance: str) -> dict[str, Any]:
            return tree(act(f"hold_{point}", "intermediateConditionalCatch", "Approval"))

    found = assess(AtHold(), replace(release(2), waits=True))
    assert found.held_at == [("p1", point, f"{MAIN}:1")]
    [(kind, says)] = found.blocks
    assert kind == "later" and says.startswith(f"{then} once it is let on")
    older = assess(AtHold(), replace(release(2), waits=False))
    assert older.held_at == [] and older.problems == ["Approval isn't in v2"]


def test_a_rule_approver_falls_back_to_its_tables_default_row() -> None:
    """#228: what a moved case's approval goes to when no rule step looked the table up."""
    import json
    from pathlib import Path

    path = Path(__file__).parents[3] / "packages/schema/tests/valid/rule_tables.json"
    wf = json.loads(path.read_text())
    assert migration._rule_approvers(wf, wf["flows"][0]) == {
        "approver_matrix__level": ("Capex approver matrix", "finance__L2, the default row")
    }
    table = wf["rules"]["approver_matrix"]
    table["rows"].pop()  # issue 498: no default row, so whoever the table asks
    table["ask"] = {"department": "finance", "level": 3}
    assert migration._rule_approvers(wf, wf["flows"][0]) == {
        "approver_matrix__level": ("Capex approver matrix", "finance__L3, who it asks")
    }
    table["ask"] |= {"level": 1, "or_above": True}  # every level it asks, as the compiler's
    assert migration._rule_approvers(wf, wf["flows"][0]) == {
        "approver_matrix__level": (
            "Capex approver matrix",
            "finance__L1 or finance__L2 or finance__L3, who it asks",
        )
    }
    assert migration._rule_approvers(wf, None) == {}


class RuleOperaton(FakeOperaton):
    """The rule step's variable, held by stage instance s1 only (as the engine sets it)."""

    def __init__(self, held_by: str | None) -> None:
        super().__init__()
        self.held_by = held_by

    async def variable(self, instance: str, name: str) -> Any:
        return "finance__L3" if instance == self.held_by and name == "rent__level" else None


@pytest.mark.parametrize(("held_by", "noted"), [("s1", False), ("p1", False), (None, True)])
def test_the_default_row_note_looks_in_the_stage_instances_too(
    held_by: str | None, noted: bool
) -> None:
    doc = live(matrix_retail())
    doc["rules"] = {
        "rent": {
            "name": "Rent approver",
            "inputs": [],
            "outputs": [{"key": "level", "type": "group"}],
            "hit": "first",
            "rows": [{"when": [], "then": {"level": "bd__L2"}}],
        }
    }
    task = doc["flows"][0]["stages"][0]["tasks"][0]
    task["approval"] = {"chain": [{"approver": {"rule": "rent", "output": "level"}}]}
    found = assess(RuleOperaton(held_by), new=release(2, doc))
    note = "No step looked up Rent approver for it: approvals it picks go to bd__L2"
    assert any(n.startswith(note) for n in found.notes) is noted


def test_a_new_for_each_gets_its_count_on_the_move_and_says_so() -> None:
    """Issue 218: only a form filling the field sends `<field>_count`; a case past that form
    gets it from its value on the move, or the block would run no item."""
    doc = live(matrix_retail())
    stage = next(st for st in doc["flows"][0]["stages"] if "tasks" in st)
    stage["tasks"] = [{"key": "each", "for_each": "site_name", "steps": stage["tasks"][:1]}]
    found = assess(FakeOperaton(), new=release(2, doc), counts={"site_name_count": 3})
    assert found.counts == {"site_name_count": 3}
    assert any("once per item" in n and "3 now" in n for n in found.notes), found.notes


class GroupsOperaton(FakeOperaton):
    """What each instance holds of `owner_groups`."""

    def __init__(self, held: dict[str, str]) -> None:
        super().__init__()
        self.held = held

    async def variable(self, instance: str, name: str) -> Any:
        return (
            self.held.get(instance) if name in ("owner_groups", "zm_by__bd_review_draft") else None
        )


THEN, NOW = ",finance__L3,", ",bd__L1,"


@pytest.mark.parametrize(
    ("held", "now", "counts", "saved"),
    [
        # saved when the owner was filled: a later change of department doesn't change it
        ({"p1": THEN, "s1": THEN}, NOW, THEN, {"p1", "s1"}),
        # filled in the running stage, whose value the case has only when it ends
        ({"s1": THEN}, NOW, THEN, {"s1"}),
        ({"p1": ",legal__L1,", "s1": THEN}, NOW, THEN, {"p1", "s1"}),
        ({}, NOW, NOW, set()),  # nothing saved: from their memberships now
        ({"p1": THEN}, None, None, set()),  # the owner was cleared since
    ],
)
def test_a_move_keeps_the_groups_a_person_had_when_they_were_picked(
    held: dict[str, str], now: str | None, counts: str | None, saved: set[str]
) -> None:
    doc = live(matrix_retail())
    doc["fields"]["owner"] = {"type": "user", "label": "Owner"}
    doc["rules"] = {"who": {"name": "Who", "inputs": ["owner"], "outputs": [], "rows": []}}
    start = "start:store_launch"

    def kept(old: ReleaseRow) -> tuple[Any, set[str]]:
        values, names = asyncio.run(
            migration._keep_groups(
                GroupsOperaton(held),  # type: ignore[arg-type]
                old,
                release(2, doc),
                "store_launch",
                ["p1", "s1"],
                {"owner_groups": now},
            )
        )
        return values["owner_groups"], {i for i, n in names.items() if n == {"owner_groups"}}

    old = replace(release(1, doc), routing_vars={start: ["owner_groups"]})
    assert kept(old) == (counts, saved)
    # the old release doesn't send them: what an instance still holds may be someone else's
    assert kept(release(1, doc)) == (now, set())


@pytest.mark.parametrize(
    ("held", "counts"),
    [
        ({"p1": THEN}, THEN),
        ({"s1": THEN}, THEN),
        ({}, None),  # its deadline ended it since: not whoever submitted it before
    ],
)
def test_a_move_keeps_that_nobody_did_a_step(held: dict[str, str], counts: str | None) -> None:
    """Issue 493 (Greptile on #663): nothing is written over what the old release kept."""
    doc, var = live(matrix_retail()), "zm_by__bd_review_draft"
    rule = {"person": {"did": "bd_review_draft"}, "is": {"level": 1}}
    doc["flows"][0]["stages"][1]["run_if"] = rule

    def kept(old: ReleaseRow) -> tuple[Any, set[str]]:
        values, names = asyncio.run(
            migration._keep_groups(
                GroupsOperaton(held),  # type: ignore[arg-type]
                old,
                release(2, doc),
                "store_launch",
                ["p1", "s1"],
                {var: NOW},
            )
        )
        return values[var], {i for i, n in names.items() if n == {var}}

    old = replace(release(1, doc), routing_vars={"start:store_launch": [var]})
    assert kept(old) == (counts, {"p1", "s1"})
    assert kept(release(1, doc)) == (NOW, set())  # it never kept it: from the last submission


def test_a_move_keeps_a_limit_no_rule_of_the_old_release_read() -> None:
    """Issue 494: the case holds every limit its release had, in no routing name of a step."""

    class Limits(FakeOperaton):
        async def variable(self, instance: str, name: str) -> Any:
            return 100 if (instance, name) == ("p1", "zm_limit__cfo_above") else None

    doc = live(matrix_retail())
    doc["limits"] = {k: {"label": k, "value": 200} for k in ("cfo_above", "visits")}
    now = {"zm_limit__cfo_above": 200, "zm_limit__visits": 200}
    old, new = release(1, doc), release(2, doc)
    counts, saved = asyncio.run(
        migration._keep_groups(Limits(), old, new, "store_launch", ["p1", "s1"], now)  # type: ignore[arg-type]
    )
    assert counts == {"zm_limit__cfo_above": 100, "zm_limit__visits": 200}
    assert saved == {"p1": {"zm_limit__cfo_above"}, "s1": set()}


def test_a_plain_step_named_like_an_ask_keeps_its_place() -> None:
    assert migration._position([{"id": "a"}, {"id": "legal__ask"}], "legal__ask") == 1


class DoneOperaton(FakeOperaton):
    """MX-1 finished the stages in `done` (their `m_<stage>`)."""

    def __init__(self, done: set[str], status: str = "open") -> None:
        super().__init__()
        self.done, self.status = done, status

    async def variable(self, instance: str, name: str) -> Any:
        if instance == "p1" and name == "case_status":
            return self.status
        return "done" if instance == "p1" and name.removeprefix("m_") in self.done else None


def test_a_move_that_drops_or_adds_a_done_stages_cleanup_says_so() -> None:
    """Issue 247: a finished stage's cleanup moves only if the new release keeps it; cleanup
    new in the target doesn't apply to a stage finished before the move."""
    who = {"department": "bd", "level": 1}
    old, new = live(matrix_retail()), live(matrix_retail())
    first, second = (s for s in old["flows"][0]["stages"][:2])
    first["cleanup"] = [{"id": "refund", "name": "Refund deposit", "performer": who}]
    new["flows"][0]["stages"][1]["cleanup"] = [{"id": "undo", "name": "Undo", "performer": who}]
    found = assess(DoneOperaton({first["key"], second["key"]}), release(2, new), old_doc=old)
    assert found.moves
    assert [n for n in found.notes if "cleanup" in n] == [
        f"{first['name']} is done: its cleanup won't run if the case closes",
        f"{second['name']} was done before the move: its new cleanup won't run for it",
    ]
    # not finished yet: the new release's cleanup applies once it is
    found = assess(DoneOperaton(set()), release(2, new), old_doc=old)
    assert [n for n in found.notes if "cleanup" in n] == []
    assert migration.cleanup_changes(old["flows"][0], old["flows"][0]) == {}
    # issue 525: one that names what it undoes comes with what the case did already
    step = second["tasks"][0]["id"]
    new["flows"][0]["stages"][1]["cleanup"][0]["undoes"] = step
    found = assess(DoneOperaton({first["key"], second["key"]}), release(2, new), old_doc=old)
    assert [n for n in found.notes if "cleanup" in n] == [
        f"{first['name']} is done: its cleanup won't run if the case closes"
    ]
    # and is registered already where the new release's runs whole
    old["flows"][0]["stages"][1]["cleanup"] = new["flows"][0]["stages"][1]["cleanup"]
    first.pop("cleanup")
    new["flows"][0]["stages"][1]["cleanup"] = [{"id": "undo", "name": "Undo", "performer": who}]
    found = assess(DoneOperaton(set()), release(2, new), old_doc=old)
    assert [n for n in found.notes if "cleanup" in n] == [
        f"{second['name']} isn't done: its cleanup will run if the case closes before it is,"
        " and twice after"
    ]


def test_a_closing_case_isnt_moved() -> None:
    """Issue 247: a case running its cleanup has a compensation under way; it ends soon."""
    who = {"department": "bd", "level": 1}
    old = live(matrix_retail())
    old["flows"][0]["stages"][0]["cleanup"] = [{"id": "refund", "name": "Refund", "performer": who}]
    found = assess(DoneOperaton(set(), "closing:legal"), release(2, old), old_doc=old)
    assert not found.moves
    assert "It is closing; it ends once its cleanup is done" in found.problems
    assert found.blocked == "finishes"  # issue 434: it runs to its end on v1
    assert assess(DoneOperaton(set()), release(2, old), old_doc=old).moves


# --- issue 410: a move to a release whose stage waits for a step -----------------------------

MS = {"stage": "legal", "step": "sign_loi", "outcome": "signed"}


def flow(fitout_after: list[Any]) -> dict[str, Any]:
    legal_tasks = [{"id": "sign_loi", "name": "Sign LOI"}, {"id": "register", "name": "Register"}]
    return {
        "schema_version": 9,
        "flows": [
            {
                "key": "f",
                "stages": [
                    {"key": "legal", "name": "Legal", "tasks": legal_tasks},
                    {"key": "design", "name": "Design", "tasks": []},
                    {"key": "fitout", "name": "Fit-out", "after": fitout_after, "tasks": []},
                ],
            }
        ],
    }


def at_ids(*ids: str) -> dict[str, Any]:
    return {"childActivityInstances": [{"activityId": i} for i in ids]}


@pytest.mark.parametrize(
    ("at", "marks", "opens"),
    [
        (("call_legal", "call_design"), {}, ["fitout"]),  # mid-Legal: no token at the gate
        (("call_legal", "after_fitout"), {}, []),  # already waiting at it
        (("call_fitout",), {}, []),  # Fit-out runs
        ((), {"fitout": "done"}, []),  # past it
    ],
)
def test_a_move_opens_only_a_gate_the_case_has_no_token_at_or_past(
    at: tuple[str, ...], marks: dict[str, Any], opens: list[str]
) -> None:
    old, new = flow(["design", "legal"]), flow(["design", MS])
    assert migration.to_open(old, new, "f", at_ids(*at), marks) == opens


def test_a_gate_both_releases_have_is_left_to_the_move() -> None:
    both = flow(["design", MS])
    assert migration.to_open(both, both, "f", at_ids("call_legal"), {}) == []


def test_the_preview_names_the_stages_it_opens_and_what_they_wait_for() -> None:
    new = flow(["design", MS])
    waiting = migration.Gates(["fitout"], {}, {"fitout": ["design", MS]})
    assert migration.gate_notes(new, "f", waiting) == [
        "Fit-out opens on the move: it starts once Design, Legal's Sign LOI (signed) are done"
    ]
    ready = migration.Gates(["fitout"], {"zm_ok_sign_loi__signed": "true"}, {"fitout": []})
    assert migration.gate_notes(new, "f", ready) == ["Fit-out opens on the move: it starts at once"]


class History:
    """A case's Legal run: `acts` its user tasks, `outcome` Sign LOI's button."""

    def __init__(
        self, acts: list[dict[str, Any]], outcome: str | None = "signed", approval: str = "approve"
    ) -> None:
        self.acts, self.outcome, self.approval = acts, outcome, approval

    async def history_instances(self, code):  # noqa: ANN001, ANN201
        return [
            {"id": "main", "processDefinitionKey": "k"},
            {"id": "lg", "processDefinitionKey": "k__legal"},
        ]  # noqa: E501

    async def history_activities(self, instance_id, kind):  # noqa: ANN001, ANN201
        return self.acts if instance_id == "lg" else []

    async def history_variables(self, ids, names):  # noqa: ANN001, ANN201
        said = {"sign_loi_outcome": self.outcome, "sign_loi__appr_1_outcome": self.approval}
        return [{"name": n, "value": said[n]} for n in names]


DONE = {"activityId": "sign_loi", "endTime": "t", "canceled": False}


@pytest.mark.parametrize(
    ("acts", "outcome", "earned"),
    [
        ([DONE], "signed", True),
        ([DONE], "hold", False),  # the milestone names another outcome
        ([{**DONE, "canceled": True}], "signed", False),  # skipped or cancelled
        ([DONE, {"activityId": "sign_loi", "endTime": None}], "signed", False),  # sent back
        ([DONE, {"activityId": "sign_loi__appr_1", "endTime": None}], "signed", False),
        ([], "signed", False),
    ],
)
def test_a_milestone_passed_before_the_move_is_marked(
    acts: list[dict[str, Any]], outcome: str, earned: bool
) -> None:
    found = asyncio.run(migration.passed(History(acts, outcome), "T-1", "k", [MS]))  # type: ignore[arg-type]
    assert found == ({"zm_ok_sign_loi__signed": "true"} if earned else {})


@pytest.mark.parametrize(("approval", "earned"), [("approve", True), ("reject", False)])
def test_a_milestone_needs_its_chain_to_have_approved(approval: str, earned: bool) -> None:
    """Audit of issue 410: as #409's marker, only the step's way on past its chain earns it; a
    rejected chain ended the stage, its steps all done, and earns none."""
    chain = [DONE, {"activityId": "sign_loi__appr_1", "endTime": "t", "canceled": False}]
    found = asyncio.run(migration.passed(History(chain, "signed", approval), "T-1", "k", [MS]))  # type: ignore[arg-type]
    assert found == ({"zm_ok_sign_loi__signed": "true"} if earned else {})


BUTTONS = [{"id": "paid", "label": "Paid"}, {"id": "no", "label": "No", "to": "@close"}]
BIG = {"field": "rent", "op": "gt", "value": 100}


@pytest.mark.parametrize(
    ("step", "said", "earned"),
    [
        ({}, {}, True),
        ({"outcomes": BUTTONS}, {"outcome": "paid"}, True),
        ({"outcomes": BUTTONS}, {"outcome": "no"}, False),
        ({"outcomes": BUTTONS[1:]}, {"outcome": "no"}, False),  # its one button, no gateway
        # a route decides before the button's own way does (issue 496), or before a plain step's
        ({"route": [{"when": BIG, "to": "x"}]}, {"rent": 200}, False),
        ({"route": [{"when": BIG, "to": "x"}]}, {"rent": 50}, True),
        ({"route": [{"when": BIG, "to": "x"}]}, {}, True),
        (
            {"outcomes": BUTTONS, "route": [{"when": BIG, "to": "x", "outcome": "paid"}]},
            {"outcome": "paid", "rent": 200},
            False,
        ),
        (
            {"outcomes": BUTTONS, "route": [{"when": BIG, "to": "x", "outcome": "no"}]},
            {"outcome": "paid", "rent": 200},
            True,
        ),
        # a list's count and total, under the names the engine holds them in
        (
            {"route": [{"when": {"count": "shops", "op": "gt", "value": 2}, "to": "x"}]},
            {"shops_count": 3},
            False,
        ),
        (
            {"route": [{"when": {"all": [{"sum": "shops", "op": "gt", "value": 9}]}, "to": "x"}]},
            {"shops_sum": 5},
            True,
        ),
    ],
)
def test_a_step_that_jumped_elsewhere_has_nothing_to_undo(
    step: dict[str, Any], said: dict[str, Any], earned: bool
) -> None:
    """Issue 525: a compiled mark sits on the step's normal way on, so a moved case gets one only
    if its button or route led there."""
    held = {("sign_loi_outcome" if k == "outcome" else k): v for k, v in said.items()}
    assert was_done(step, [ran("sign_loi", 1, 2)], [(2, k, v) for k, v in held.items()]) is earned


def clock(minute: int) -> str:
    return f"2026-10-26T10:{minute:02}:00.000+0000"


def ran(key: str, start: int, end: int | None, scope: str = "lg", **more: Any) -> dict[str, Any]:
    return {
        "activityId": key,
        "startTime": clock(start),
        "endTime": clock(end) if end is not None else None,
        "canceled": False,
        "parentActivityInstanceId": scope,
        **more,
    }


def was_done(
    step: dict[str, Any],
    acts: list[dict[str, Any]],
    updates: list[tuple[int, str, Any]] = [],  # noqa: B006
    bodies: list[dict[str, Any]] = [],  # noqa: B006
    root: str = "main",
) -> bool:
    old = {
        "fields": {
            "rent": {"type": "currency"},
            "shops": {"type": "line_items"},
            "expiry": {"type": "date"},
        },
        "org": {"departments": []},
        "flows": [
            {"key": "f", "stages": [{"key": "legal", "tasks": [{"id": "sign_loi", **step}]}]}
        ],
    }

    class Run:
        async def history_instances(self, code):  # noqa: ANN001, ANN201
            key = "zm_c__f__legal"
            return [{"id": "lg", "processDefinitionKey": key, "rootProcessInstanceId": root}]

        async def history_activities(self, instance_id, kind):  # noqa: ANN001, ANN201
            return {"userTask": acts, "multiInstanceBody": bodies}[kind]

        async def history_detail(self, instance_id):  # noqa: ANN001, ANN201
            return [{"time": clock(m), "variableName": k, "value": v} for m, k, v in updates]

    want = {("legal", "sign_loi")}
    found = asyncio.run(
        migration.ever_done(Run(), "T-1", "zm_c__f", "main", want, old)  # type: ignore[arg-type]
    )
    return found == want


def test_a_route_on_todays_date_is_read_on_the_day_the_step_was_done() -> None:
    """Greptile on #654: done on 26 October in India, before an expiry since passed."""
    expired = {"field": "expiry", "op": "before", "value": "today"}
    step = {"route": [{"when": expired, "to": "x"}]}
    for expiry, on in (("2026-10-26", True), ("2026-10-25", False)):
        assert was_done(step, [ran("sign_loi", 1, 2)], [(1, "expiry", expiry)]) is on


def test_a_route_on_today_goes_by_the_old_releases_timezone() -> None:
    late = datetime(2026, 10, 26, 20, tzinfo=UTC)  # already the 27th in India
    step = {"id": "a", "route": [{"when": {"field": "expiry", "op": "before", "value": "today"},
                                  "to": "x"}]}  # fmt: skip
    old = {"fields": {"expiry": {"type": "date"}}, "org": {"departments": []}}
    values = {"expiry": "2026-10-26"}
    assert migration._onward(step, values, old, late) is False
    old["org"]["calendar"] = {"timezone": "America/New_York"}  # type: ignore[index]
    assert migration._onward(step, values, old, late) is True


SAID, CHAIN = "sign_loi_outcome", "sign_loi__appr_1"
TWICE = [ran("sign_loi", 1, 2), ran("sign_loi", 5, 6)]


@pytest.mark.parametrize(
    ("acts", "updates", "earned"),
    [
        # the gap: done, sent back, then left by a button that leads elsewhere
        (TWICE, [(2, SAID, "paid"), (6, SAID, "no")], True),
        (TWICE, [(2, SAID, "no"), (6, SAID, "paid")], True),
        (TWICE, [(2, SAID, "no"), (6, SAID, "no")], False),
        # done, sent back, and open again as the case moves, or taken away there
        ([ran("sign_loi", 1, 2), ran("sign_loi", 5, None)], [(2, SAID, "paid")], True),
        ([ran("sign_loi", 1, 2), ran("sign_loi", 5, 6, canceled=True)], [(2, SAID, "paid")], True),
        ([ran("sign_loi", 1, 2, canceled=True)], [(2, SAID, "paid")], False),
        ([ran("sign_loi", 1, None)], [], False),
    ],
)
def test_a_step_done_once_is_undone_whatever_came_after(
    acts: list[dict[str, Any]], updates: list[tuple[int, str, Any]], earned: bool
) -> None:
    assert was_done({"outcomes": BUTTONS}, acts, updates) is earned
    assert was_done({"outcomes": BUTTONS}, acts, updates, root="before a reopen") is False


def test_a_route_is_read_by_the_values_of_each_time() -> None:
    step = {"route": [{"when": BIG, "to": "x"}]}
    assert was_done(step, TWICE, [(1, "rent", 50), (6, "rent", 200)])
    assert was_done(step, TWICE[:1], [(1, "rent", 200), (4, "rent", 50)]) is False


@pytest.mark.parametrize(
    ("acts", "answers", "earned"),
    [
        ([ran(CHAIN, 2, 3)], [(3, "approve")], True),
        ([ran(CHAIN, 2, 3)], [(3, "send_back")], False),  # its approver never passed it
        ([ran(CHAIN, 2, None)], [], False),
        # passed, sent back by a later step, and not passed again
        ([ran(CHAIN, 2, 3), ran(CHAIN, 6, 7)], [(3, "approve"), (7, "reject")], True),
        ([ran(CHAIN, 2, 3), ran(CHAIN, 6, None)], [(3, "approve")], True),
        ([ran(CHAIN, 2, 3), ran(CHAIN, 6, 7)], [(3, "send_back"), (7, "approve")], True),
    ],
)
def test_a_step_with_approvals_is_done_once_they_all_passed(
    acts: list[dict[str, Any]], answers: list[tuple[int, str]], earned: bool
) -> None:
    done = TWICE if len(acts) > 1 else TWICE[:1]
    updates = [(m, f"{CHAIN}_outcome", said) for m, said in answers]
    assert was_done({}, [*done, *acts], updates) is earned


@pytest.mark.parametrize("cut", [False, True])
def test_one_of_several_approvers_is_enough_only_if_the_step_ended(cut: bool) -> None:
    """Issue 218: the engine cancels who is left once enough approved; so does a repair before."""
    acts = [ran("sign_loi", 1, 2), ran(CHAIN, 2, 3, "b"), ran(CHAIN, 2, 4, "b", canceled=True)]
    body = {"id": "b", "parentActivityInstanceId": "lg", "canceled": cut}
    assert was_done({}, acts, [(3, f"{CHAIN}_outcome", "approve")], [body]) is not cut


def test_any_item_of_a_for_each_is_enough() -> None:
    """Each item's approval is its own: the second's no takes nothing from the first."""
    acts = [ran("sign_loi", 1, 2, "i1"), ran("sign_loi", 1, 3, "i2")]
    acts += [ran(CHAIN, 2, 5, "i1"), ran(CHAIN, 3, 6, "i2")]
    said = f"{CHAIN}_outcome"
    assert was_done({}, acts, [(5, said, "approve"), (6, said, "reject")])
    assert was_done({}, acts, [(5, said, "reject"), (6, said, "reject")]) is False


class Entered:
    """A case in Legal: `said` the updates of `m_bd` on its main instance, `calls` its stage runs,
    `visits` what its BD run did, and `sets` and `starts` what the move told the engine."""

    def __init__(self, said: list[tuple[int, str]], calls: list[Json], visits: list[Json]) -> None:
        self.said, self.calls, self.visits = said, calls, visits
        self.sets: dict[str, Any] = {}
        self.starts: list[str] = []
        self.again: str | None = None

    async def history_instances(self, code: str) -> list[Json]:
        main = {"id": "main", "processDefinitionKey": "zm_c__f", "rootProcessInstanceId": "main"}
        bd = {"id": "bd", "processDefinitionKey": "zm_c__f__bd", "rootProcessInstanceId": "main"}
        return [main | {"restartedProcessInstanceId": self.again}, *([bd] if self.visits else [])]

    async def history_activities(self, instance: str, kind: str = "callActivity") -> list[Json]:
        if instance == "bd":
            return self.visits if kind == "userTask" else []
        # no side step (issue 507) ran in it, so it has no user tasks
        none: dict[str, list[Json]] = {"userTask": [], "multiInstanceBody": []}
        starts = [{"activityId": x} for x in self.starts]
        return (none | {"callActivity": self.calls, "task": starts})[kind]

    async def history_detail(self, instance: str) -> list[Json]:
        if instance == "main":  # the engine can't be asked for one variable's
            other = {"time": clock(0), "variableName": "stage", "value": "Legal"}
            said = [{"time": clock(m), "variableName": "m_bd", "value": v} for m, v in self.said]
            return [other, *said]
        return [{"time": clock(9), "variableName": "visit_outcome", "value": "no"}]

    async def set_variables(self, instance: str, values: dict[str, Any]) -> None:
        self.sets |= values

    async def modify(self, instance: str, starts: list[Json], note: str) -> None:
        self.starts += [x["activityId"] for x in starts]


MARKS = {"zm_did_visit": "true", "zm_did__bd": "true"}
AGAIN = [ran("call_bd", 8, 10)]


@pytest.mark.parametrize(
    ("said", "calls", "visits", "marks"),
    [
        # an import, or a move from another flow, came in with BD done
        ([(1, "done")], [ran("call_legal", 1, None)], [], MARKS),
        ([(1, "skipped")], [], [], {}),
        ([], [], [], {}),  # not reached
        # BD ran here, and its visit went elsewhere: only the stage is done
        ([(8, "in progress"), (10, "done")], AGAIN, [ran("visit", 8, 9)], {"zm_did__bd": "true"}),
        # one that started and ended in the same moment ran here too
        ([(8, "done"), (8, "in progress")], [ran("call_bd", 8, 8)], [], {"zm_did__bd": "true"}),
        # came in as done, and a repair ran it again: what was done before stays done
        ([(1, "done"), (8, "in progress")], [ran("call_bd", 8, None)], [ran("visit", 8, 9)], MARKS),
    ],
)
def test_a_stage_the_case_came_in_with_as_done_can_be_undone_after_a_move(
    said: list[tuple[int, str]], calls: list[Json], visits: list[Json], marks: dict[str, str]
) -> None:
    """Issue 525: its history is only the mark it started with."""

    def release(**clean: str) -> Any:
        undo = [{"id": "refund", **clean}, {"id": "tell"}]
        bd = {"key": "bd", "tasks": [{"id": "visit", "outcomes": BUTTONS}], "cleanup": undo}
        stages = [bd, {"key": "legal", "after": ["bd"], "tasks": []}]
        doc = {"schema_version": 9, "org": {}, "fields": {}, "flows": [{"key": "f"}]}
        doc["flows"][0]["stages"] = stages  # type: ignore[index]
        return SimpleNamespace(workflow=doc, process_keys={"f": "zm_c__f"}, version=2)

    async def move(engine: Entered) -> list[str]:
        old, new = release(), release(undoes="visit")
        return await migration.keep_undoable(engine, old, new, "f", "T-1", "main")  # type: ignore[arg-type]

    engine = Entered(said, calls, visits)
    asyncio.run(move(engine))
    assert engine.sets == marks
    before = engine.sets.copy(), engine.starts.copy()
    asyncio.run(move(engine))  # a retried pass
    assert (engine.sets, engine.starts) == before
    # reopened after it closed: its marks are the closed run's, whose clean-up undid the work
    closed = Entered(said, [c for c in calls if not c["endTime"]], [])
    closed.again = "closed"
    asyncio.run(move(closed))
    assert closed.sets == {}


# --- issue 546: what a stage does when its trigger failed -------------------------------------


def test_the_preview_says_what_a_failed_trigger_does() -> None:
    new = flow(["design", MS])
    stage = new["flows"][0]["stages"][2]
    failed = migration.Gates(["fitout"], {}, {"fitout": []}, {"fitout": [MS]})
    said = {}
    for how in ("skip", "wait", None, {"reason": "No LOI"}):
        stage["if_not_met"] = how
        [said[str(how)]] = migration.gate_notes(new, "f", failed)
    why = "Legal's Sign LOI (signed) can't succeed any more: "
    assert list(said.values()) == [
        why + "Fit-out will be skipped",
        why + "Fit-out will wait until someone starts it",
        why + "Fit-out will wait until someone starts it",
        why + "the move rejects the case",
    ]
    stage["if_not_met"] = "start"
    assert migration.gate_notes(new, "f", failed) == [
        "Fit-out opens on the move: it starts at once"
    ]


def test_a_gate_both_releases_have_still_gets_the_mark_of_a_new_step() -> None:
    old, new = flow([MS]), flow([MS, {"stage": "legal", "step": "register"}])
    row = lambda w: SimpleNamespace(workflow=w)  # noqa: E731
    assert migration.new_triggers(row(old), row(old), "f") == {}  # type: ignore[arg-type]
    assert list(migration.new_triggers(row(old), row(new), "f")) == ["fitout"]  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("did", "ended", "earned"), [(2, True, True), (1, True, False), (2, False, False)]
)
def test_a_step_in_a_for_each_earns_its_mark_once_every_item_did_it(
    did: int, ended: bool, earned: bool
) -> None:
    """One of `ended`, as before v9, by any item."""

    class Loop(History):
        async def history_activities(self, instance_id, kind):  # noqa: ANN001, ANN201
            if instance_id != "lg":
                return []
            end = "t" if ended else None
            return {
                "multiInstanceBody": [{"activityId": "each#multiInstanceBody", "endTime": end}],
                "subProcess": [{"id": f"i{n}", "activityId": "each"} for n in range(2)],
            }.get(kind, [DONE | {"parentActivityInstanceId": f"i{n}"} for n in range(did)])

    found = asyncio.run(
        migration.passed(Loop([]), "T-1", "k", [MS], {"sign_loi": "each"})  # type: ignore[arg-type]
    )
    assert bool(found) is earned
    old = MS | {"needs": "ended"}
    found = asyncio.run(
        migration.passed(Loop([]), "T-1", "k", [old], {"sign_loi": "each"})  # type: ignore[arg-type]
    )
    assert found == {"zm_ms_sign_loi__signed": "true"}


@pytest.mark.parametrize(
    ("after", "how", "changed"),
    [
        ([MS], "wait", False),  # what none means
        ([MS], "skip", True),
        ([MS], {"reason": "No LOI"}, True),
        ([MS | {"needs": "ended"}], None, True),
        ([MS, "design"], None, True),
    ],
)
def test_a_gate_whose_condition_changed_is_read_again(after: Any, how: Any, changed: bool) -> None:
    rows = []
    for a, h in (([MS], None), (after, how)):
        workflow = flow(a) | {"schema_version": 9}
        workflow["flows"][0]["stages"][2]["if_not_met"] = h
        rows.append(SimpleNamespace(workflow=workflow))
    assert bool(migration.new_triggers(rows[0], rows[1], "f")) is changed  # type: ignore[arg-type]


def test_a_release_before_v9_and_its_upgrade_have_the_same_gates() -> None:
    old = flow([MS]) | {"schema_version": 8}
    new = flow([MS | {"needs": "ended"}]) | {"schema_version": 9}
    rows = [SimpleNamespace(workflow=w) for w in (old, new)]
    assert migration.new_triggers(rows[0], rows[1], "f") == {}  # type: ignore[arg-type]


def test_the_preview_tells_of_a_gate_the_case_waits_at_already() -> None:
    new = flow(["design", MS])
    new["flows"][0]["stages"][2]["if_not_met"] = {"reason": "No LOI"}
    failed = migration.Gates([], {}, {}, {"fitout": [MS]})
    assert migration.gate_notes(new, "f", failed) == [
        "Legal's Sign LOI (signed) can't succeed any more: the move rejects the case"
    ]


def test_a_gate_waiting_for_some_of_several_is_told_and_compared_as_one() -> None:
    """Issue 547: another number of the same triggers is another condition; their order isn't."""
    two = {"any": [MS, "design"], "at_least": 2}
    new = flow([two])
    new["flows"][0]["stages"][2]["if_not_met"] = "skip"
    failed = migration.Gates(["fitout"], {}, {"fitout": []}, {"fitout": [two]})
    assert migration.gate_notes(new, "f", failed) == [
        "at least 2 of (Legal's Sign LOI (signed), Design) can't succeed any more:"
        " Fit-out will be skipped"
    ]
    row = lambda *a: SimpleNamespace(workflow=flow([*a]))  # noqa: E731
    changed = lambda x, y: bool(migration.new_triggers(x, y, "f"))  # noqa: E731
    assert not changed(row(two), row({"any": ["design", MS], "at_least": 2}))
    assert changed(row(two), row({"any": [MS, "design"]}))
    assert changed(row(MS, "design"), row({"any": [MS, "design"]}))
