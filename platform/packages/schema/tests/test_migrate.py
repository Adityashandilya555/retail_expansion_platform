from typing import Any

import pytest

from zm_schema import CURRENT_VERSION, SchemaVersionError, WorkflowV1, migrate, validate
from zm_schema import versioning as migrate_module


@pytest.mark.parametrize(
    ("version", "message"),
    [
        (10, "unknown schema_version 10 (supported: 1..9)"),
        (0, "unknown schema_version 0"),
        ("1", "must be an integer"),
        (None, "is required"),
    ],
)
def test_unknown_or_missing_version(minimal: dict[str, Any], version: Any, message: str) -> None:
    if version is None:
        minimal.pop("schema_version")
    else:
        minimal["schema_version"] = version
    errors = validate(minimal)
    assert [e.path for e in errors] == ["schema_version"]
    assert message in errors[0].message
    with pytest.raises(SchemaVersionError, match="schema_version"):
        migrate(minimal)


def test_current_version_passes(minimal: dict[str, Any]) -> None:
    assert CURRENT_VERSION == 9
    assert isinstance(migrate(minimal), WorkflowV1)


def test_registered_steps_run(monkeypatch: pytest.MonkeyPatch, minimal: dict[str, Any]) -> None:
    # Pretend v10 is current and v9 documents need their flow names upper-cased.
    def v9_to_v10(doc: dict[str, Any]) -> dict[str, Any]:
        for f in doc["flows"]:
            f["name"] = f["name"].upper()
        return doc

    monkeypatch.setattr(migrate_module, "CURRENT_VERSION", 10)
    monkeypatch.setitem(migrate_module.MIGRATIONS, 9, v9_to_v10)
    upgraded = migrate_module.upgrade(minimal)
    assert upgraded["schema_version"] == 10
    assert upgraded["flows"][0]["name"] == "SITE LAUNCH"


def test_missing_step_is_an_error(monkeypatch: pytest.MonkeyPatch, minimal: dict[str, Any]) -> None:
    monkeypatch.setattr(migrate_module, "CURRENT_VERSION", 10)
    with pytest.raises(SchemaVersionError, match="no migration registered"):
        migrate_module.upgrade(minimal)


def test_non_object_document() -> None:
    assert [e.path for e in validate([1, 2])] == ["$"]


@pytest.mark.parametrize("doc", [[], "workflow", 3, None])
def test_a_non_object_is_a_version_error_not_a_crash(doc: Any) -> None:
    # #187: publishing such a draft answered 500 from an AttributeError
    with pytest.raises(SchemaVersionError, match="JSON object"):
        migrate(doc)


def test_the_v2_to_v3_step_keeps_every_other_construct_and_the_old_behaviour() -> None:
    """#217: a document with the later constructs (SLAs, priorities, start-case steps, statuses)
    migrates to v3 (from v1, through v2) with its approvals in the new step shape and
    `allow_self: true`."""
    import json
    from pathlib import Path

    path = Path(__file__).parents[2] / "compiler" / "tests" / "fixtures" / "every_construct.json"
    raw = json.loads(path.read_text())
    sla = {"due": "P2D", "escalate": [{"after": "P1D", "to": "initiator"}]}
    approval = next(
        t["approval"]
        for flow in raw["flows"]
        for stage in flow["stages"]
        for t in stage.get("tasks", [])
        if t.get("approval")
    )
    approval["sla"] = sla
    out = migrate(raw).model_dump(mode="json")  # validated by the migration
    assert out["schema_version"] == CURRENT_VERSION
    approvals = [
        t["approval"]
        for flow in out["flows"]
        for stage in flow["stages"]
        for t in stage.get("tasks", [])
        if t.get("approval")
    ]
    assert approvals
    for a in approvals:
        assert a["allow_self"] is True
        keys = {"approver", "when", "mode", "of", "k", "sla", "name", "form", "needed_by"}
        assert all(set(step) == keys and step["sla"] is None for step in a["chain"])
        assert all(step["mode"] == "one" for step in a["chain"])  # issue 218's default
    assert any(a.get("sla") and a["sla"]["due"] == "P2D" for a in approvals)


def test_v6_sla_times_keep_counting_from_the_steps_opening(minimal: dict[str, Any]) -> None:
    """Issue 514: v7's escalations and breaches count from the due date; an older document's
    keep their timing, wherever its steps are, and need no due."""
    minimal["schema_version"] = 6
    sla = {
        "remind": [],
        "escalate": [{"after": "P1D", "to": "initiator"}],
        "on_breach": {"after": "P3D", "do": "close_case"},
    }
    stage = minimal["flows"][0]["stages"][0]
    stage["tasks"][0]["sla"] = sla
    stage["cleanup"] = [
        {"id": "undo", "name": "Undo", "performer": {"initiator": True}, "sla": {"due": "P1D"}}
    ]
    stage["cleanup"][0]["sla"]["escalate"] = [{"after": "P2D", "to": "initiator"}]
    out = migrate_module.upgrade(minimal)["flows"][0]["stages"][0]
    assert out["tasks"][0]["sla"]["escalate"][0]["from"] == "created"
    assert out["tasks"][0]["sla"]["on_breach"]["from"] == "created"
    assert out["cleanup"][0]["sla"]["escalate"][0]["from"] == "created"
    assert "from" not in sla["escalate"][0]  # the stored document is never changed
    assert validate(minimal) == []


def test_v7_approvals_keep_closing_the_case(minimal: dict[str, Any]) -> None:
    """Issue 552: a reject left out rejects the case since v8. An older document's still closes
    it, wherever its step is; one that says what it does, or can't reject, is untouched."""
    minimal["schema_version"] = 7
    stage = minimal["flows"][0]["stages"][0]
    task = stage["tasks"][0]

    def approval(**more: Any) -> dict[str, Any]:
        level = {"department": stage["department"], "level": 1}
        return {"chain": [{"approver": level}], "allow_self": True} | more

    def step(id_: str, a: dict[str, Any]) -> dict[str, Any]:
        return {"id": id_, "name": id_, "performer": {"initiator": True}, "approval": a}

    task["approval"] = approval()
    stage["cleanup"] = [step("undo", approval())]
    lanes = [[step("one", approval(on_reject="end_stage"))], [step("two", approval())]]
    stage["tasks"].append({"key": "both", "lanes": lanes})
    stage["tasks"].append(step("never", approval(allow_reject=False)))
    out = migrate_module.upgrade(minimal)["flows"][0]["stages"][0]
    assert out["tasks"][0]["approval"]["on_reject"] == "close_case"
    assert out["cleanup"][0]["approval"]["on_reject"] == "close_case"
    one, two = (lane[0]["approval"] for lane in out["tasks"][1]["lanes"])
    assert (one["on_reject"], two["on_reject"]) == ("end_stage", "close_case")
    assert "on_reject" not in out["tasks"][2]["approval"]
    assert "on_reject" not in task["approval"]  # the stored document is never changed


def test_a_raw_approvals_reject_is_read_by_its_release() -> None:
    """A published release is never migrated: what its approval left out means what it did."""
    from zm_schema.approvals import on_reject

    assert on_reject({}, 7) == on_reject({}, None) == "close_case"
    assert on_reject({}, 8) == "reject_case"
    assert on_reject({"on_reject": {"to": "fix"}}, 7) == {"to": "fix"}


@pytest.mark.parametrize(
    "sla",
    [
        {"due": "P2D", "remind": ["P3D"]},
        {"due": "P1D", "remind": ["PT30H"], "count": "working"},
    ],
)
def test_a_v6_reminder_longer_than_its_due_is_still_valid(
    minimal: dict[str, Any], sla: dict[str, Any]
) -> None:
    """Issue 514: published releases have them (the worker reminds as the step opens), and one
    refused by `compat-live` would stop every client's deploy."""
    minimal["schema_version"] = 6
    minimal["flows"][0]["stages"][0]["tasks"][0]["sla"] = sla
    assert validate(minimal) == [] and validate(minimal, rules=False) == []


def test_v8_triggers_keep_what_they_waited_for(minimal: dict[str, Any]) -> None:
    """Issue 546: a trigger needs success since v9. An older one was met by its stage's end too:
    written out on a step, and on a stage that can be skipped or rejected."""
    minimal["schema_version"] = 8
    first = minimal["flows"][0]["stages"][0]
    who = {"department": first["department"], "level": 1}

    def stage(key: str, *after: Any, **more: Any) -> dict[str, Any]:
        steps = [{"id": f"{key}_task", "name": key, "performer": who}]
        head = {"key": key, "name": key, "department": first["department"], "after": [*after]}
        return head | {"tasks": steps} | more

    step = first["tasks"][0]["id"]
    rule = {"stage": first["key"], "is": "completed"}
    ref = {"stage": first["key"], "step": step}
    minimal["flows"][0]["stages"] = [
        first,
        stage("ruled", first["key"], run_if=rule),
        stage("both", "ruled", ref),
    ]
    assert validate(minimal) == []
    _, ruled, both = migrate_module.upgrade(minimal)["flows"][0]["stages"]
    assert ruled["after"] == [first["key"]]  # it always completes
    assert both["after"] == [{"stage": "ruled", "needs": "ended"}, {**ref, "needs": "ended"}]
    assert ref == {"stage": first["key"], "step": step}  # the stored document is never changed
    late = {"due": "P1D", "on_breach": {"after": "P1D", "do": "end_stage"}}  # issue 516
    first["tasks"][0]["sla"] = late
    ruled = migrate_module.upgrade(minimal)["flows"][0]["stages"][1]
    assert ruled["after"] == [{"stage": first["key"], "needs": "ended"}]
