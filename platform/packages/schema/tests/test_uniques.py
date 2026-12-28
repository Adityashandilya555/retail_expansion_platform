"""Unique fields (#481): what a rule may name, which cases it binds and what is the same value."""

import copy
from typing import Any

import pytest

from zm_schema import WorkflowV1, validate
from zm_schema.uniques import code_field, code_rule, code_text, fingerprint, rules_for, rules_of
from zm_schema.versioning import upgrade

DRAFT: dict[str, Any] = {
    "schema_version": 9,
    "org": {
        "departments": [
            {"key": "bd", "name": "BD",
             "levels": [{"n": 1, "name": "Exec"}, {"n": 2, "name": "Head"}]},
        ]
    },
    "flows": [
        {
            "key": "launch",
            "name": "Launch",
            "case_label": "Site",
            "case_code": {"pattern": "T-{seq:3}"},
            "start": {"performers": [{"department": "bd", "level": 1}], "form": "start"},
            "stages": [
                {"key": "bd", "name": "BD", "department": "bd",
                 "tasks": [{"id": "codes", "name": "Codes", "performer": {"initiator": True},
                            "form": "codes"}]},
            ],
        }
    ],
    "fields": {
        "site_name": {"type": "text", "label": "Site name"},
        "city": {"type": "text", "label": "City"},
        "ready": {"type": "yes_no", "label": "Ready"},
        "ca_code": {"type": "text", "label": "CA code"},
        "unused": {"type": "text", "label": "Unused"},
    },
    "forms": {
        "start": {"sections": [{"key": "s", "title": "Site",
                                "rows": [[{"field": "site_name"}], [{"field": "city"}]]}]},
        "codes": {"sections": [{"key": "c", "title": "Codes",
                                "rows": [[{"field": "ca_code"}], [{"field": "ready"}]]}]},
    },
}  # fmt: skip
RULE: dict[str, Any] = {"key": "ca", "fields": ["ca_code"]}


def draft(*rules: dict[str, Any], second: bool = False) -> dict[str, Any]:
    doc = copy.deepcopy(DRAFT)
    doc["flows"][0]["unique"] = [copy.deepcopy(r) for r in rules]
    if second:
        other = copy.deepcopy(DRAFT["flows"][0])
        other |= {"key": "renewal", "name": "Renewal", "case_code": {"pattern": "R-{seq:3}"}}
        other["stages"][0]["tasks"][0]["id"] = "codes_2"
        doc["flows"].append(other)
    return doc


def errors(doc: dict[str, Any]) -> list[str]:
    return [f"{e.path}: {e.message}" for e in validate(doc)]


def test_one_field_or_several_together_are_valid() -> None:
    together = {"key": "place", "fields": ["site_name", "city"], "match": "exact"}
    assert errors(draft(RULE, together)) == []
    assert errors(draft(RULE | {"across": ["renewal"]}, second=True)) == []


def test_the_defaults_count_every_case_and_refuse() -> None:
    [rule] = rules_of(draft(RULE))
    assert (rule.id, rule.label, rule.on_clash) == ("launch.ca", "CA code", "refuse")
    assert rule.counts == {"open", "completed", "rejected", "closed", "withdrawn", "archived"}
    WorkflowV1.model_validate(draft(RULE))


def test_a_rule_from_before_v8_that_counts_closed_cases_counts_rejected_ones() -> None:
    """Issue 552: they were closed then. A release is read as it is, a draft is upgraded; from v8 on
    a rule means what it says."""
    said = ["open", "closed"]
    doc = draft(RULE | {"counts": said}, {"key": "b", "fields": ["city"], "counts": ["open"]})
    counts = lambda d: {r.id: r.counts for r in rules_of(d)}  # noqa: E731
    now = {"launch.ca": {"open", "closed"}, "launch.b": {"open"}}
    old = now | {"launch.ca": {"open", "rejected", "closed"}}
    assert counts(doc | {"schema_version": 9}) == now
    assert counts(doc | {"schema_version": 7}) == old
    assert counts(upgrade(doc | {"schema_version": 7})) == old


@pytest.mark.parametrize(
    ("change", "found"),
    [
        ({"fields": ["ghost"]}, "fields[0]: unknown field 'ghost'"),
        ({"fields": ["ready"]}, "'ready' is a yes_no field: it can't identify a case"),
        ({"fields": ["unused"]}, "'unused' is not a field of 'launch'"),
        ({"fields": ["ca_code", "ca_code"]}, "a field is listed twice"),
        ({"across": ["nope"]}, "across[0]: unknown flow 'nope'"),
        ({"across": ["launch"]}, "across[0]: 'launch' is already covered by this rule"),
        ({"on_clash": "warn"}, "has no approval after these fields are filled"),
    ],
)
def test_a_rule_that_could_never_work_is_an_error(change: dict[str, Any], found: str) -> None:
    said = errors(draft(RULE | change))
    assert any(found in e for e in said), said


def test_two_rules_need_two_keys() -> None:
    assert any("duplicate unique rule key" in e for e in errors(draft(RULE, RULE)))


def test_a_warning_rule_needs_an_approval_after_the_field() -> None:
    doc = draft(RULE | {"on_clash": "warn"})
    doc["flows"][0]["stages"].append(
        {"key": "head", "name": "Head", "department": "bd", "after": ["bd"],
         "tasks": [{"id": "ok", "name": "Approve", "performer": {"department": "bd", "level": 2},
                    "approval": {"steps": [{"department": "bd", "level": 2}]}}]}
    )  # fmt: skip
    assert not any("on_clash" in e for e in errors(doc)), errors(doc)


def test_a_rule_across_flows_binds_both() -> None:
    doc = draft(RULE | {"across": ["renewal"]}, second=True)
    assert [r.id for r in rules_for(doc, "renewal")] == ["launch.ca"]
    assert rules_for(draft(RULE, second=True), "renewal") == []


def same(a: Any, b: Any, **change: Any) -> bool:
    [rule] = rules_of(draft(RULE | change))
    return fingerprint(rule, {"ca_code": a}) == fingerprint(rule, {"ca_code": b})


def test_case_spaces_and_punctuation_are_ignored_unless_exact() -> None:
    assert same("CA-101", "ca 101")
    assert not same("CA-101", "ca 101", match="exact")
    assert not same("CA-101", "CA-102")
    assert same("कोड 1", "कोड-1") and not same("कि", "की")  # vowel signs are letters here
    assert same("CA-101", "CA101") and same("CA-१०१", "ca 101")  # one number, in any script
    # numbers next to each other stay apart, so two real addresses or codes never run together
    assert not same("Shop 1, 12 MG Road", "Shop 11, 2 MG Road")
    assert not same("CA-10-1", "CA-101") and same("CA-10-1", "ca 10/1")
    assert not same("1.5", "15")
    assert same(5, 5.0) and not same(5, -5) and not same(1.5, 15)
    lookup = {"source": "s", "id": "7", "label": "A"}
    assert same(lookup, lookup | {"label": "B"}) and not same(lookup, lookup | {"id": "8"})


def test_a_rule_counts_once_every_field_is_filled() -> None:
    [rule] = rules_of(draft({"key": "p", "fields": ["site_name", "city"]}))
    assert fingerprint(rule, {"site_name": "A", "city": " "}) is None
    ab, a_b = {"site_name": "ab", "city": "c"}, {"site_name": "a", "city": "bc"}
    assert fingerprint(rule, ab) != fingerprint(rule, a_b)


# --- an approval must be able to see the clash (`on_clash: warn`) --------------------------------

HEAD = {"department": "bd", "level": 2}


def step(key: str, form: str | None = None, *, approved: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"id": key, "name": key.title(), "performer": HEAD}
    if form:
        out["form"] = form
    if approved:
        out["approval"] = {"chain": [{"approver": HEAD}]}
    return out


def refused(tasks: list[Any], **more: Any) -> bool:
    doc = draft(RULE | {"on_clash": "warn"})
    doc["flows"][0]["stages"][0]["tasks"] = tasks
    doc |= more
    found = errors(doc)
    said = [e for e in found if "on_clash" in e]
    assert found == said, found
    return bool(said)


def test_the_approval_must_come_after_every_step_that_fills_the_field() -> None:
    assert not refused([step("a", "codes", approved=True)])
    assert not refused([step("a", "codes"), step("ok", approved=True)])
    assert refused([step("ok", approved=True), step("a", "codes")])
    lanes = {"key": "both", "lanes": [[step("a", "codes")], [step("ok", approved=True)]]}
    assert refused([lanes]), "side by side: the approval may be over first"
    assert not refused([lanes, step("last", approved=True)])


def test_what_the_last_approver_fills_in_needs_an_approval_after_it() -> None:
    """Greptile on #662: nobody of their chain is left to accept the clash."""

    def approvers(*forms: str | None) -> dict[str, Any]:
        chain = [{"approver": HEAD} | ({"form": f} if f else {}) for f in forms]
        return step("a") | {"approval": {"chain": chain}}

    assert refused([approvers("codes")])
    assert refused([approvers(None, "codes")])
    assert not refused([approvers("codes", None)])
    assert not refused([approvers("codes"), step("ok", approved=True)])


def test_an_event_that_fills_the_field_needs_an_approval_after_it() -> None:
    events = [
        {"key": "signed", "label": "Signed", "case_code_from": "code",
         "sets": [{"from": "no", "field": "ca_code"}]}
    ]  # fmt: skip
    wait = {"id": "w", "name": "Signed", "wait": {"event": "signed"}}
    assert refused([step("ok", approved=True), wait], events=events)
    assert not refused([wait, step("ok", approved=True)], events=events)


def test_an_address_is_the_same_with_or_without_its_parts() -> None:
    old = {"text": "12 Main Rd, Pune, Maharashtra 411001", "lat": 18.5, "lng": 73.8}
    parts = {"line1": "12 Main Rd", "city": "Pune", "state": "Maharashtra", "pin": "411001"}
    new = {"text": "12 Main Rd, Pune, Maharashtra 411001", **parts, "lat": 18.6}
    for match in ("normalised", "exact"):
        assert same(old, new, match=match)
    assert not same(old, new | {"text": "14 Main Rd, Pune, Maharashtra 411001"})
    assert same({"text": "12 Main Rd", "pin": "411001"}, {"text": "12 Main Rd 411001"})


# --- issue 482: a business code from a unique field ----------------------------------------------


def coded(*rules: dict[str, Any], field: str = "ca_code", second: bool = False) -> dict[str, Any]:
    doc = draft(*rules, second=second)
    doc["flows"][-1]["case_code"]["field"] = field
    return doc


def test_a_business_code_is_a_unique_field() -> None:
    assert errors(coded(RULE)) == []
    assert code_field(coded(RULE), "launch") == "ca_code"
    assert code_field(draft(RULE), "launch") is None and code_rule(draft(RULE), "launch") is None
    # the rule of a flow that covers this one keeps its codes apart too
    across = coded(RULE | {"across": ["renewal"]}, second=True)
    assert errors(across) == []
    rule = code_rule(across, "renewal")
    assert rule is not None and rule.id == "launch.ca"


@pytest.mark.parametrize(
    ("doc", "said"),
    [
        (coded(), "two cases could share a code"),
        (coded(RULE | {"fields": ["ca_code", "city"]}), "two cases could share a code"),
        (coded(RULE | {"on_clash": "warn"}), "two cases could share a code"),
        (coded(RULE, field="nope"), "unknown field 'nope'"),
        (coded(RULE, field="ready"), "'ready' is a yes_no field"),
    ],
)
def test_what_a_business_code_needs(doc: dict[str, Any], said: str) -> None:
    [error] = [e for e in errors(doc) if ".case_code.field" in e]
    assert said in error


def test_a_business_code_as_people_read_it() -> None:
    assert [code_text(v) for v in (" CA-101 ", 101, 101.0, "", "  ", None, True, ["x"])] == [
        "CA-101", "101", "101", None, None, None, None, None,
    ]  # fmt: skip
