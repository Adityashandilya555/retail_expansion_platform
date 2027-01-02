"""The upload slots of a draft (issue 752): what each takes, whether the owner said so, and how much
space that needs. A size is confirmed by a settled brief item that names the slot in its `refs`
(`fields.<key>`), so it is the owner's words that settle it and not the number in the draft."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

Doc = Mapping[str, Any]
CASES = "sites_per_month"
"""The brief item with how many cases start in a month."""
MOST_MB = 25
"""A slot's `max_mb` when the draft says none (`DocumentRule.max_mb`)."""


@dataclass(frozen=True)
class Slot:
    key: str
    label: str
    accept: tuple[str, ...]
    max_mb: int
    least: int | None
    most: int | None
    keep_versions: bool

    @property
    def endless(self) -> bool:
        """It takes as many files as somebody uploads."""
        return self.least is not None and self.most is None

    @property
    def mb(self) -> int:
        """What it takes on one case, every file as big as it may be, one version of each. A slot
        with no most counts its least: `space` says so."""
        return self.max_mb * (self.most or self.least or 1)

    def said(self) -> str:
        """ "Site photos: 3 to 10 files, JPG or PNG, at most 10 MB each"."""
        if self.most == 1 or (self.least is None and self.most is None):
            files = "1 file"
        elif self.most is None:
            files = f"{self.least} files or more"
        elif self.least in (None, self.most):
            files = f"{'up to ' if self.least is None else ''}{self.most} files"
        else:
            files = f"{self.least} to {self.most} files"
        kinds = " or ".join(a.upper() for a in self.accept)
        size = f"at most {self.max_mb} MB{'' if files == '1 file' else ' each'}"
        kept = "every version kept" if self.keep_versions else "only the last version kept"
        return f"{self.label}: {', '.join(x for x in (files, kinds, size, kept) if x)}"


def _dict(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _slot(key: str, field: Mapping[str, Any]) -> Slot:
    rule = _dict(field.get("document"))
    return Slot(
        key,
        str(field.get("label") or key),
        tuple(a for a in _list(rule.get("accept")) if isinstance(a, str)),
        _int(rule.get("max_mb")) or MOST_MB,
        _int(rule.get("min_files")),
        _int(rule.get("max_files")),
        rule.get("keep_versions") is True,
    )


def _used(value: Any) -> Iterator[str]:
    """The forms somebody fills in: those a flow's start or a step names, wherever it is."""
    if isinstance(value, Mapping):
        if isinstance(form := value.get("form"), str):
            yield form
        value = list(value.values())
    for part in _list(value):
        yield from _used(part)


def by_form(doc: Doc) -> dict[str, list[Slot]]:
    """The slots on each form that has some, each where it is placed first. Not a removed one,
    which the draft keeps as `hidden`, nor those of a form no step has any more."""
    fields, seen = _dict(doc.get("fields")), set()
    used = {*_used(doc.get("flows")), *_used(doc.get("subflows"))}
    out: dict[str, list[Slot]] = {}
    for key, form in _dict(doc.get("forms")).items():
        if key not in used:
            continue
        for section in _list(_dict(form).get("sections")):
            for row in _list(_dict(section).get("rows")):
                for cell in _list(row):
                    name = _dict(cell).get("field")
                    field = _dict(fields.get(name)) if isinstance(name, str) else {}
                    if field.get("hidden"):
                        continue
                    if field.get("type") == "document" and name not in seen:
                        seen.add(name)
                        out.setdefault(key, []).append(_slot(name, field))
    return out


def confirmed(doc: Doc) -> set[str]:
    """The slots whose size the owner gave or accepted."""
    refs = [
        ref
        for item in map(_dict, _list(_dict(doc.get("brief")).get("items")))
        if item.get("state") in ("answered", "default")
        for ref in _list(item.get("refs"))
        if isinstance(ref, str)
    ]
    return {m[1] for ref in refs if (m := re.match(r"/?fields[./]([a-z0-9_]+)", ref))}


def unconfirmed(doc: Doc) -> Iterator[tuple[str, list[Slot]]]:
    """Each form with slots nobody confirmed the size of, and those."""
    known = confirmed(doc)
    for form, slots in by_form(doc).items():
        if left := [s for s in slots if s.key not in known]:
            yield form, left


def cases_per_month(doc: Doc) -> int | None:
    """The number in the owner's answer; None when nobody gave one, or their words aren't one
    plain number ("50 to 100", "1.5k"): a guess would make every total wrong."""
    for item in map(_dict, _list(_dict(doc.get("brief")).get("items"))):
        if item.get("id") == CASES and item.get("state") in ("answered", "default"):
            words = re.findall(r"[\w.,]+", str(item.get("answer")))
            numbers = [w.rstrip(".,") for w in words if re.search(r"\d", w)]
            plain = len(numbers) == 1 and re.fullmatch(r"\d+|\d{1,3}(,\d{2,3})+", numbers[0])
            return int(numbers[0].replace(",", "")) if plain else None
    return None


def space(doc: Doc) -> dict[str, Any] | None:
    """What the draft's uploads take, to read back to the owner; None without uploads. `counts`
    says what the figure stands for, and what can make it more."""
    slots = [s for on_form in by_form(doc).values() for s in on_form]
    each = sum(s.mb for s in slots)
    if not each:
        return None
    counts = "Every file at its largest, one version of each."
    if endless := [s.label for s in slots if s.endless]:
        counts += f" No most is set for {', '.join(endless)}, so it can be more."
    if kept := [s.label for s in slots if s.keep_versions]:
        counts += f" Each new version of {', '.join(kept)} adds to it."
    out: dict[str, Any] = {"mb_per_case": each, "counts": counts}
    if cases := cases_per_month(doc):
        month = each * cases / 1000
        out |= {"cases_per_month": cases, "gb_per_month": round(month, 1),
                "gb_per_year": round(month * 12, 1)}  # fmt: skip
    return out
