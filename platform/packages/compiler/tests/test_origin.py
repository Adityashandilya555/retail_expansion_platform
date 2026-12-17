"""#422: every user task records the process definition that created it (`zm_def`)."""

import re
from xml.sax.saxutils import quoteattr

import pytest

from zm_compiler import ORIGIN, compile
from zm_compiler.bpmn import ORIGIN_SET

from .conftest import template
from .test_compile import every_construct

USER_TASK = re.compile(r"<bpmn:userTask\b.*?</bpmn:userTask>", re.S)
LISTENER = f'<operaton:taskListener event="create" expression={quoteattr(ORIGIN_SET)} />'


@pytest.mark.parametrize("source", ["every_construct", "matrix-retail", "qsr"])
def test_every_user_task_sets_its_origin_on_create(source: str) -> None:
    model = every_construct() if source == "every_construct" else template(source)
    release = compile(model, "pilot")
    found = [t for xml in release.bpmn.values() for t in USER_TASK.findall(xml.decode())]
    assert len(found) > 5
    assert all(t.count(LISTENER) == 1 for t in found), [t[:120] for t in found if LISTENER not in t]


def test_the_marker_reads_the_tasks_own_definition() -> None:
    assert ORIGIN == "zm_def"
    assert ORIGIN_SET == "${task.setVariableLocal('zm_def', task.processDefinitionId)}"
