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
    def mb(self) -> int:
        """What it takes on one case, every file as big as it may be. A slot with no most counts
        its least."""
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


def by_form(doc: Doc) -> dict[str, list[Slot]]:
    """The slots on each form that has some, each where it is placed first."""
    fields, seen = _dict(doc.get("fields")), set()
    out: dict[str, list[Slot]] = {}
    for key, form in _dict(doc.get("forms")).items():
        for section in _list(_dict(form).get("sections")):
            for row in _list(_dict(section).get("rows")):
                for cell in _list(row):
                    name = _dict(cell).get("field")
                    field = _dict(fields.get(name)) if isinstance(name, str) else {}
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
    """The number in the owner's answer; None when nobody gave one."""
    for item in map(_dict, _list(_dict(doc.get("brief")).get("items"))):
        if item.get("id") == CASES and item.get("state") in ("answered", "default"):
            found = re.search(r"\d[\d,]*", str(item.get("answer") or ""))
            return int(found[0].replace(",", "")) if found else None
    return None


def space(doc: Doc) -> dict[str, Any] | None:
    """The most the draft's uploads take, to read back to the owner; None without uploads."""
    each = sum(s.mb for slots in by_form(doc).values() for s in slots)
    if not each:
        return None
    out: dict[str, Any] = {"mb_per_case": each}
    if cases := cases_per_month(doc):
        month = each * cases / 1000
        out |= {"cases_per_month": cases, "gb_per_month": round(month, 1),
                "gb_per_year": round(month * 12, 1)}  # fmt: skip
    return out
