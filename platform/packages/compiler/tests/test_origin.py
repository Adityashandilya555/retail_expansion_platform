"""#422: every user task records the process definition that created it (`zm_def`)."""

import re
from xml.sax.saxutils import quoteattr

import pytest

from zm_compiler import ORIGIN, compile
from zm_compiler.bpmn import ORIGIN_SET

from .conftest import doc, template
from .test_compile import every_construct
from .test_multi import n_of_m, per_store

USER_TASK = re.compile(r"<bpmn:userTask\b.*?</bpmn:userTask>", re.S)
LISTENER = f'<operaton:taskListener event="create" expression={quoteattr(ORIGIN_SET)} />'


BUILT = {
    "every_construct": every_construct,  # approval steps and subflows included
    "for_each": lambda: doc(per_store()),  # one task per item
    "n_of_m": lambda: doc(n_of_m()),  # N of M approvers
}


@pytest.mark.parametrize("source", [*BUILT, "matrix-retail", "qsr"])
def test_every_user_task_sets_its_origin_on_create(source: str) -> None:
    model = BUILT[source]() if source in BUILT else template(source)
    release = compile(model, "pilot")
    found = [t for xml in release.bpmn.values() for t in USER_TASK.findall(xml.decode())]
    assert found
    assert all(t.count(LISTENER) == 1 for t in found), [t[:120] for t in found if LISTENER not in t]


def test_the_marker_reads_the_tasks_own_definition() -> None:
    assert ORIGIN == "zm_def"
    assert ORIGIN_SET == "${task.setVariableLocal('zm_def', task.processDefinitionId)}"
