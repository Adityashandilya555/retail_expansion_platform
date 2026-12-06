from typing import Any

import pytest

from zm_schema import CURRENT_VERSION, SchemaVersionError, WorkflowV1, migrate, validate
from zm_schema import versioning as migrate_module


@pytest.mark.parametrize(
    ("version", "message"),
    [
        (4, "unknown schema_version 4 (supported: 1..3)"),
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
    assert CURRENT_VERSION == 3
    assert isinstance(migrate(minimal), WorkflowV1)


def test_registered_steps_run(monkeypatch: pytest.MonkeyPatch, minimal: dict[str, Any]) -> None:
    # Pretend v4 is current and v3 documents need their flow names upper-cased.
    def v3_to_v4(doc: dict[str, Any]) -> dict[str, Any]:
        for f in doc["flows"]:
            f["name"] = f["name"].upper()
        return doc

    monkeypatch.setattr(migrate_module, "CURRENT_VERSION", 4)
    monkeypatch.setitem(migrate_module.MIGRATIONS, 3, v3_to_v4)
    upgraded = migrate_module.upgrade(minimal)
    assert upgraded["schema_version"] == 4
    assert upgraded["flows"][0]["name"] == "SITE LAUNCH"


def test_missing_step_is_an_error(monkeypatch: pytest.MonkeyPatch, minimal: dict[str, Any]) -> None:
    monkeypatch.setattr(migrate_module, "CURRENT_VERSION", 4)
    with pytest.raises(SchemaVersionError, match="no migration registered"):
        migrate_module.upgrade(minimal)


def test_non_object_document() -> None:
    assert [e.path for e in validate([1, 2])] == ["$"]


@pytest.mark.parametrize("doc", [[], "workflow", 3, None])
def test_a_non_object_is_a_version_error_not_a_crash(doc: Any) -> None:
    # #187: publishing such a draft answered 500 from an AttributeError
    with pytest.raises(SchemaVersionError, match="JSON object"):
        migrate(doc)
