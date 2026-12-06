import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, flat_stage_models, flat_stages, validate


def _stage(key: str, task: str, after: list[str] | None = None) -> dict[str, Any]:
    return {
        "key": key,
        "name": key.title(),
        "department": "bd",
        "after": after or [],
        "tasks": [{"id": task, "name": task, "performer": {"initiator": True}}],
    }


@pytest.fixture
def doc(minimal: dict[str, Any]) -> dict[str, Any]:
    d = copy.deepcopy(minimal)
    d["subflows"] = {
        "kyc": {
            "name": "KYC",
            "stages": [_stage("id_check", "t_id"), _stage("aml", "t_aml", ["id_check"])],
        }
    }
    d["flows"][0]["stages"].append({"use": "kyc", "key": "kyc_step", "after": ["bd_qualification"]})
    return d


def test_valid_with_a_use(doc: dict[str, Any]) -> None:
    assert validate(doc) == []


def test_flat_stages_inlines_a_use(doc: dict[str, Any]) -> None:
    flat = flat_stages(doc, doc["flows"][0])
    assert [(s["key"], s["via"], s["via_name"]) for s in flat] == [
        ("bd_qualification", None, None),
        ("id_check", "kyc_step", "KYC"),
        ("aml", "kyc_step", "KYC"),
    ]
    assert "via" not in doc["subflows"]["kyc"]["stages"][0]
    wf = WorkflowV1.model_validate(doc)
    assert [s.key for s in flat_stage_models(wf, wf.flows[0])] == [s["key"] for s in flat]


def test_flat_stages_skips_an_unknown_subflow(doc: dict[str, Any]) -> None:
    doc["flows"][0]["stages"][1]["use"] = "nope"
    assert [s["key"] for s in flat_stages(doc, doc["flows"][0])] == ["bd_qualification"]
    wf = WorkflowV1.model_construct(
        **{**WorkflowV1.model_validate(doc, context={"structural_only": True}).__dict__}
    )
    assert [s.key for s in flat_stage_models(wf, wf.flows[0])] == ["bd_qualification"]


def test_inner_key_clashing_with_the_flow_is_refused(doc: dict[str, Any]) -> None:
    doc["flows"][0]["stages"][0]["key"] = "aml"
    doc["flows"][0]["stages"][1]["after"] = ["aml"]
    errors = validate(doc)
    assert [e.path for e in errors] == ["flows[0].stages[1].use"]
    assert "clashes" in errors[0].message


def test_use_key_clashing_is_refused(doc: dict[str, Any]) -> None:
    doc["flows"][0]["stages"][1]["key"] = "bd_qualification"
    doc["flows"][0]["stages"][1]["after"] = []
    assert [e.path for e in validate(doc)] == ["flows[0].stages[1].key"]


def test_duplicate_own_stage_key_is_refused(doc: dict[str, Any]) -> None:
    other = _stage("bd_qualification", "t_dup")
    doc["flows"][0]["stages"].append(other)
    assert [e.path for e in validate(doc)] == ["flows[0].stages[2].key"]


def test_after_crossing_out_of_a_subflow_is_refused(doc: dict[str, Any]) -> None:
    doc["subflows"]["kyc"]["stages"][0]["after"] = ["bd_qualification"]
    errors = validate(doc)
    assert [e.path for e in errors] == ["subflows.kyc.stages[0].after[0]"]


def test_unknown_and_repeated_use(doc: dict[str, Any]) -> None:
    doc["flows"][0]["stages"].append({"use": "kyc", "key": "again"})
    doc["flows"][0]["stages"].append({"use": "nope", "key": "x", "after": ["ghost"]})
    errors = validate(doc)
    assert sorted((e.path, e.message.split("'")[0]) for e in errors) == [
        ("flows[0].stages[2].use", "sub-flow "),
        ("flows[0].stages[3].after[0]", "unknown stage "),
        ("flows[0].stages[3].use", "unknown sub-flow "),
    ]


def test_a_flow_keyed_sub_is_refused(doc: dict[str, Any]) -> None:
    doc["flows"][0]["key"] = "sub"
    assert [e.path for e in validate(doc)] == ["flows[0].key"]


def test_subflow_department_must_exist(doc: dict[str, Any]) -> None:
    doc["subflows"]["kyc"]["stages"][0]["department"] = "ghost"
    assert [e.path for e in validate(doc)] == ["subflows.kyc.stages[0].department"]


def test_task_ids_are_unique_across_subflows_and_flows(doc: dict[str, Any]) -> None:
    doc["subflows"]["kyc"]["stages"][0]["tasks"][0]["id"] = "bd_qualify"
    assert [e.path for e in validate(doc)] == ["flows[0].stages[0].tasks[0].id"] or [
        e.path for e in validate(doc)
    ] == ["subflows.kyc.stages[0].tasks[0].id"]


def test_kpis_and_a_use_in_a_subflow(doc: dict[str, Any]) -> None:
    doc["kpis"] = [{"key": "k", "label": "K", "type": "duration", "from": "aml", "to": "id_check"}]
    assert validate(doc) == []
    doc["subflows"]["kyc"]["stages"].append({"use": "kyc", "key": "inner"})
    assert validate(doc) != []


def test_show_sees_a_subflows_fields(doc: dict[str, Any]) -> None:
    doc["flows"][0]["stages"].append(
        {
            **_stage("after_kyc", "t_after", ["kyc_step"]),
            "tasks": [
                {
                    "id": "t_after",
                    "name": "x",
                    "performer": {"initiator": True},
                    "show": ["kyc_doc"],
                }
            ],
        }
    )
    doc["fields"]["kyc_doc"] = {"type": "text", "label": "Doc"}
    doc["forms"]["kycf"] = {
        "sections": [{"key": "s", "title": "S", "rows": [[{"field": "kyc_doc"}]]}]
    }
    doc["subflows"]["kyc"]["stages"][0]["tasks"][0]["form"] = "kycf"
    assert validate(doc) == []
    doc["subflows"]["kyc"]["stages"][0]["tasks"][0].pop("form")
    assert [e.path for e in validate(doc)] == ["flows[0].stages[2].tasks[0].show[0]"]


def test_a_flow_key_starting_sub_dunder_is_refused(doc: dict[str, Any]) -> None:
    doc["flows"][0]["key"] = "sub__kyc"
    errors = validate(doc)
    assert [e.path for e in errors] == ["flows[0].key"]
    assert "reserved" in errors[0].message


def test_a_rule_after_a_use_reads_its_outcomes_and_a_stage_key_is_unreadable(
    doc: dict[str, Any],
) -> None:
    """#214 with #252: a sub-flow's tasks are decided once its use is done, and its stages'
    `m_<key>` are the engine's names, not fields."""
    doc["subflows"]["kyc"]["stages"][1]["tasks"][0]["outcomes"] = [
        {"id": "ok", "label": "Clear"},
        {"id": "stop", "label": "Stop"},
    ]
    later = _stage("wrap_up", "t_wrap", ["kyc_step"])
    later["tasks"][0]["skip_if"] = {"outcome": {"task": "t_aml", "is": "stop"}}
    doc["flows"][0]["stages"].append(later)
    assert validate(doc) == []
    early = doc["flows"][0]["stages"][0]["tasks"][0]
    early["skip_if"] = {"outcome": {"task": "t_aml", "is": "stop"}}
    assert [e.path for e in validate(doc)] == ["flows[0].stages[0].tasks[0].skip_if.outcome.task"]
    del early["skip_if"]
    doc["fields"]["m_aml"] = {"type": "text", "label": "Oops"}
    later["tasks"][0]["skip_if"] = {"field": "m_aml", "op": "is_set"}
    assert any("engine" in e.message for e in validate(doc))


def test_a_v1_rule_inside_a_subflow_is_migrated(doc: dict[str, Any]) -> None:
    from zm_schema.versioning import upgrade

    v1 = copy.deepcopy(doc) | {"schema_version": 1}
    v1["subflows"]["kyc"]["stages"][1]["tasks"][0]["skip_if"] = "not empty vendor_code"
    task = upgrade(v1)["subflows"]["kyc"]["stages"][1]["tasks"][0]
    assert task["skip_if"] == {"legacy": "not empty vendor_code"}
