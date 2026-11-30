"""#185: @zm/forms' FileSlot PUTs each file with its extension's type from its own copy of
`STORED_TYPES`; the API (and the bucket's `allowed_mime_types`) refuse any other. The two lists
must be the same, or a file the slot accepts is refused at the PUT or at confirm."""

import re
from pathlib import Path

from zm_api.storage import STORED_TYPES

FILESLOT = Path(__file__).resolve().parents[3] / "packages/zm-forms/src/FileSlot.tsx"


def test_fileslot_stores_each_extension_as_the_api_allows() -> None:
    source = FILESLOT.read_text()
    block = re.search(r"const STORED_TYPES: Record<string, string> = \{(.*?)\};", source, re.S)
    assert block, "FileSlot.tsx no longer declares STORED_TYPES as this test reads it"
    pairs = dict(re.findall(r'^\s*(\w+): "([^"]+)",?$', block.group(1), re.M))
    assert pairs == STORED_TYPES
