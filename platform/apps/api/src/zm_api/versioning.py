"""Field versioning (#35, S2-25): fields and document types change additively, by key.

Compared with every published release's fields (`releases.published_fields`), each field as the
newest release that has it defines it, so reactivating an older release doesn't lift the rules
for the fields a newer one added:
- adding a field, a document type (a `document` field) or a select option is allowed;
- a label may change, the key never (a field's key is its name in `fields`);
- a published field is removed by hiding it (`hidden: true`), never deleted, so the values stored
  under its key keep their meaning;
- a type change is refused, except to a type that stores values the same way (`COMPATIBLE`, e.g.
  text → textarea, number → currency): that one needs the owner's migration decision in the
  console (#66, `pending`; `app.field_decisions`), which says the stored values keep their meaning;
- making a field required binds sites started from then on (`required_from_version`), unless the
  owner decides it binds running sites too (#66): a site keeps its own release's forms, and one
  moved to a newer release (`zm_api.migration`) is still held only to what binds it;
- removing a select option and changing a document field's rules are allowed: a stored value keeps
  its raw option id, a site keeps its own release's forms, and document rules apply to new uploads.

`errors` runs on every draft change (`drafts.patched`), on undo and at publish; `pending` (the
decisions still to make) at validate and publish; `stamp` is publish's. (`zm_schema.versioning`
is something else: schema_version upgrades, D14.)
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from zm_schema import Error
from zm_schema.countries import address_rules
from zm_schema.locale import locale_of

# types whose stored values are the same JSON (a string, a number): a change within one group
# keeps every stored value readable as it was entered, so the owner may confirm it (#66)
COMPATIBLE: tuple[frozenset[str], ...] = (
    frozenset({"text", "textarea"}),
    frozenset({"number", "currency", "percent"}),
)


def compatible(was: str, now: str) -> bool:
    return any(was in group and now in group for group in COMPATIBLE)


def _newest(published: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Each published key's field as the newest release that has it defines it."""
    return {key: field for released in published for key, field in released.items()}


PUBLISHED_COUNTRY = "_country"
"""Key `with_country` puts on a published address field: the country its release compiled it for.
Never in a workflow: only in what `releases.published_fields` hands the rules."""


def with_country(fields: Mapping[str, Any], country: str | None) -> dict[str, Any]:
    """A release's fields, each address one marked with the country it was compiled for: the
    release's `org.locale.country`, or "IN" (a release from before locales was India's)."""
    at = country or locale_of(None).country
    return {
        k: {**f, PUBLISHED_COUNTRY: at} if isinstance(f, dict) and f.get("type") == "address" else f
        for k, f in fields.items()
    }


def _country_errors(
    key: str, was: Mapping[str, Any], now: Mapping[str, Any], draft: Any
) -> list[Error]:
    """An address field published for one country, still shown, while the draft's locale names a
    country whose regions or postal code differ: a saved address would fail its form (a state
    that isn't one of the new regions, a PIN code that isn't a postcode) on any correction."""
    if was.get("type") != "address" or now.get("type") != "address" or now.get("hidden"):
        return []
    then = str(was.get(PUBLISHED_COUNTRY) or locale_of(None).country)
    try:
        country = locale_of(draft).country
    except ValueError:  # a broken locale: validate says why
        return []
    if address_rules(then) == address_rules(country):
        return []
    return [
        Error(
            "org.locale.country",
            f"{key} is an address published with {then} addresses: under {country} its saved"
            f" addresses wouldn't validate. Keep {then}, or hide {key} and add a new address field",
        )
    ]


def errors(published: Sequence[Mapping[str, Any]], draft: Mapping[str, Any]) -> list[Error]:
    """What `draft` does to the published fields (each release's, oldest first) that the rules
    refuse; none before the first publish. A type is checked against the newest release that has
    the key, so a type changed before these rules existed doesn't block every publish."""
    found = draft.get("fields")
    fields = found if isinstance(found, dict) else {}  # a broken draft: validate says why
    out = []
    for key, was in _newest(published).items():
        now = fields.get(key)
        if not isinstance(now, dict):
            out.append(
                Error(
                    f"fields.{key}",
                    f"{key} is in a published release: hide it instead of deleting it, so its"
                    " stored values stay readable",
                )
            )
        elif now.get("type") != was["type"] and not compatible(was["type"], now.get("type")):
            out.append(
                Error(
                    f"fields.{key}.type",
                    f"{key} is a {was['type']} in a published release: its stored values can't"
                    f" be read as a {now.get('type')}; add a new field instead",
                )
            )
        else:
            out += _country_errors(key, was, now, draft)
    return out


Decisions = Mapping[tuple[str, str], Mapping[str, Any]]
"""`(field, kind)` → `{choice, detail}`, as `app.field_decisions` holds them (#66)."""


@dataclass(frozen=True)
class Needed:
    """A decision the draft asks the owner for (#66). `kind` "type": a published field changes
    type within a `COMPATIBLE` group, which publish refuses until it is confirmed. `kind`
    "required": the draft makes a field required, which binds new sites only unless the owner
    decides otherwise; publish never waits for it."""

    field: str
    kind: str
    was: str | None = None
    """"type": the published type."""
    now: str | None = None
    """"type": the draft's type."""


def needed(published: Sequence[Mapping[str, Any]], draft: Mapping[str, Any]) -> list[Needed]:
    """The decisions the draft asks for against the published fields: type changes first, then
    by field (a stored draft's key order isn't kept); none before the first publish (v1 binds
    every site it starts)."""
    if not published:
        return []
    found = draft.get("fields")
    fields = found if isinstance(found, dict) else {}
    old = _newest(published)
    out = []
    for key, now in fields.items():
        if not isinstance(now, dict):
            continue
        was = old.get(key)
        if was and now.get("type") != was["type"] and compatible(was["type"], now.get("type")):
            out.append(Needed(key, "type", was["type"], now.get("type")))
        if now.get("required") and not (was and was.get("required")):
            out.append(Needed(key, "required"))
    return sorted(out, key=lambda n: (n.kind != "type", n.field))


def decided(need: Needed, decisions: Decisions) -> Mapping[str, Any] | None:
    """The owner's decision for `need`, if it still fits the draft: a type decision confirms
    one change (from, to), so retyping the field again asks again."""
    row = decisions.get((need.field, need.kind))
    if row is None:
        return None
    if need.kind == "type" and row.get("detail") != {"from": need.was, "to": need.now}:
        return None
    return row


def pending(
    published: Sequence[Mapping[str, Any]], draft: Mapping[str, Any], decisions: Decisions
) -> list[Error]:
    """The type changes the owner hasn't confirmed: publish refuses the draft until they do."""
    return [
        Error(
            f"fields.{n.field}.type",
            f"{n.field} changes from {n.was} to {n.now}: confirm it in Publish (stored values are"
            " kept as entered)",
        )
        for n in needed(published, draft)
        if n.kind == "type" and decided(n, decisions) is None
    ]


def stamp(
    published: Sequence[Mapping[str, Any]],
    workflow: dict[str, Any],
    version: int,
    decisions: Decisions | None = None,
) -> None:
    """Stamp `workflow`, about to be recorded as release `version`: a field no release had gets
    `since`, a field required from this release on `required_from_version`, unless the owner
    decided it binds running sites too (#66: no stamp, like a v1 field); the others keep the
    stamps of the newest release that has them. Whatever the draft said is replaced. The first
    release is the baseline: nothing is stamped."""
    old = _newest(published)
    running = {
        f
        for (f, kind), row in (decisions or {}).items()
        if kind == "required" and row.get("choice") == "running_cases"
    }
    for key, field in workflow.get("fields", {}).items():
        was = old.get(key)
        stamps = {"since": None, "required_from_version": None}
        if published:
            stamps["since"] = was.get("since") if was else version
            if field.get("required"):
                if was and was.get("required"):
                    stamps["required_from_version"] = was.get("required_from_version")
                elif key not in running:
                    stamps["required_from_version"] = version
        for name, value in stamps.items():
            if value is None:
                field.pop(name, None)
            else:
                field[name] = value
