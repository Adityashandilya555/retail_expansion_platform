"""Cases that belong to a case of another flow (issue 728): `belongs_to` on the flow, which field it
may name, and the block that lists them on the owner's page."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.owned import Owned, owned_flows

AT = "flows[1].belongs_to.field"


def flow(key: str, label: str, form: str) -> dict[str, Any]:
    step = {"id": f"{key}_check", "name": "Check", "performer": {"initiator": True}}
    return {
        "key": key,
        "name": label,
        "case_label": label,
        "case_code": {"pattern": f"{key[0].upper()}-{{seq:4}}"},
        "start": {"performers": [{"department": "legal", "level": 1}], "form": form},
        "stages": [{"key": f"{key}_st", "name": "Check", "department": "legal", "tasks": [step]}],
    }


def form(*fields: str) -> dict[str, Any]:
    return {"sections": [{"key": "s", "title": "S", "rows": [[{"field": f}] for f in fields]}]}


@pytest.fixture
def doc() -> dict[str, Any]:
    """Contracts that belong to the vendor picked on their start form."""
    return {
        "schema_version": 9,
        "org": {
            "departments": [{"key": "legal", "name": "Legal", "levels": [{"n": 1, "name": "Exec"}]}]
        },
        "flows": [
            flow("vendor", "Vendor", "vendor_start"),
            flow("contract", "Contract", "contract_start") | {"belongs_to": {"field": "vendor"}},
        ],
        "fields": {
            "vendor_name": {"type": "text", "label": "Name"},
            "subject": {"type": "text", "label": "Subject"},
            "vendor": {
                "type": "lookup",
                "label": "Vendor",
                "required": True,
                "source": {"flow": "vendor"},
                "show": ["vendor_name", "code"],
            },
            "town": {
                "type": "lookup",
                "label": "Town",
                "required": True,
                "source": {"list": "towns"},
                "show": ["name"],
            },
        },
        "forms": {
            "vendor_start": form("vendor_name"),
            "contract_start": form("subject", "vendor", "town"),
        },
        "lists": [
            {"key": "towns", "label": "Towns", "columns": [{"key": "name", "label": "Name"}]}
        ],
        "apps": {"pages": [], "nav": []},
    }


def errors(doc: dict[str, Any], path: str | None = None) -> list[str]:
    return [e.message for e in validate(doc) if path in (None, e.path)]


def test_a_flow_belongs_to_the_case_its_start_form_picks(doc: dict[str, Any]) -> None:
    assert errors(doc) == []
    assert owned_flows(doc, "vendor") == [Owned("contract", "vendor")]
    assert owned_flows(doc, "contract") == []


def test_a_lookup_alone_is_no_belonging(doc: dict[str, Any]) -> None:
    """A purchase order uses a vendor: the same field, without `belongs_to`."""
    doc["flows"][1].pop("belongs_to")
    assert errors(doc) == [] and owned_flows(doc, "vendor") == []


def later_step(doc: dict[str, Any]) -> None:
    doc["forms"] |= {"contract_start": form("subject", "town"), "later": form("vendor")}
    doc["flows"][1]["stages"][0]["tasks"][0]["form"] = "later"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d["fields"]["vendor"].update(required=False), "must be required"),
        (later_step, "isn't on the start form 'contract_start'"),
        (
            lambda d: d["flows"][1]["belongs_to"].update(field="town"),
            "picks from a list: a case belongs to a case of another flow",
        ),
        (lambda d: d["flows"][1]["belongs_to"].update(field="subject"), "is a text field"),
        (lambda d: d["flows"][1]["belongs_to"].update(field="vendr"), "did you mean 'vendor'?"),
        (lambda d: d["fields"]["vendor"].update(hidden=True), "must always show"),
        (
            lambda d: d["fields"]["vendor"].update(visible_if={"field": "subject", "op": "is_set"}),
            "must always show",
        ),
    ],
)
def test_the_owner_is_a_required_pick_of_a_case_at_the_start(
    doc: dict[str, Any], change: Any, message: str
) -> None:
    change(doc)
    assert any(message in m for m in errors(doc, AT)), validate(doc)


def test_an_owner_in_a_section_that_may_not_show_is_refused(doc: dict[str, Any]) -> None:
    [owner] = form("vendor")["sections"]
    rule = {"field": "subject", "op": "is_set"}
    doc["forms"]["contract_start"] = form("subject", "town")
    doc["forms"]["contract_start"]["sections"].append(owner | {"key": "o", "visible_if": rule})
    assert any("must always show" in m for m in errors(doc, AT)), validate(doc)


def test_flows_that_belong_to_each_other_are_refused(doc: dict[str, Any]) -> None:
    source = {"source": {"flow": "contract"}, "show": ["code"]}
    doc["fields"]["contract"] = {"type": "lookup", "label": "C", "required": True, **source}
    doc["forms"]["vendor_start"] = form("vendor_name", "contract")
    doc["flows"][0]["belongs_to"] = {"field": "contract"}
    loop = "belong to each other in a loop"
    assert any(f"{loop}: contract, vendor" in m for m in errors(doc, AT)), validate(doc)
    theirs = errors(doc, "flows[0].belongs_to.field")
    assert any(f"{loop}: vendor, contract" in m for m in theirs)


def test_a_case_of_its_own_flow_is_a_loop(doc: dict[str, Any]) -> None:
    doc["fields"]["vendor"] |= {
        "source": {"flow": "contract"}, "allow_self": True, "show": ["code"]
    }  # fmt: skip
    assert any("belong to each other in a loop: contract" in m for m in errors(doc, AT))


def test_half_made_drafts_own_nothing(doc: dict[str, Any]) -> None:
    """The assistant's tools and the preview ask it of drafts that aren't valid yet."""
    for field in (None, {"type": "text"}, {"type": "lookup"}, {"source": {"list": "towns"}}):
        draft = copy.deepcopy(doc)
        draft["fields"]["vendor"] = field
        assert owned_flows(draft, "vendor") == []
    assert owned_flows({}, "vendor") == []
    assert owned_flows({"flows": [{"key": "a", "belongs_to": None}]}, "vendor") == []


def page(owner: str, lists: str) -> dict[str, Any]:
    block = {"block": "owned_cases", "props": {"flow": lists}}
    return {"key": "a_case", "layout": "case", "flow": owner, "regions": {"overview": [block]}}


def test_the_list_goes_on_the_owners_page(doc: dict[str, Any]) -> None:
    doc["apps"]["pages"] = [{"key": "home", "layout": "standard"}, page("vendor", "contract")]
    doc["apps"]["nav"] = [
        {"page": "home", "label": "Home", "icon": "store", "visible_to": ["*"]}
    ]  # fmt: skip
    assert errors(doc) == []


@pytest.mark.parametrize("unset", [True, False])
def test_a_list_of_what_the_page_doesnt_own_is_refused(doc: dict[str, Any], unset: bool) -> None:
    if unset:
        doc["flows"][1].pop("belongs_to")
        doc["apps"]["pages"].append(page("vendor", "contract"))
    else:  # the other way round
        doc["apps"]["pages"] = [page("contract", "vendor")]
    assert any("doesn't belong to" in m for m in errors(doc)), validate(doc)


def test_publish_and_the_page_agree(doc: dict[str, Any]) -> None:
    """The check reads the typed document, the page the release's JSON: one answer."""
    typed = WorkflowV1.model_validate(doc).model_dump(by_alias=True)
    for key in ("vendor", "contract", "nope"):
        assert owned_flows(typed, key) == owned_flows(doc, key)
