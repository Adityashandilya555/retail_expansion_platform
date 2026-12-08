"""Rule tables → DMN 1.3 decision tables (#228), deployed with the release beside the BPMN.

Every cell becomes a FEEL unary test built here from a typed #214 op (FEEL is Operaton's default
for input expressions and entries, DefaultDmnEngineConfiguration.initFeelDefaultBehavior): field
keys are checked names, text is a quoted literal (the validator refuses `"` and `\\` in it),
numbers are formatted here. An extra output, `zm_row`, says which row matched, for
`test_rule_table`. A `rule` step reads the outputs into `<rule>__<output>` (`bpmn.Proc`'s `rule`
node).
"""

import math
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from zm_compiler.bpmn import NAMESPACE, CompileError
from zm_schema.conditions import CONTROL
from zm_schema.models import FieldDef, RuleCell, RuleTable
from zm_schema.rules import FEEL_UNSAFE

ROW = "zm_row"
"""The output holding the matched row's number, from 1."""
HIT = {"first": "FIRST", "unique": "UNIQUE"}


def decision_key(client_slug: str, rule: str) -> str:
    """The decision's key: one per rule table, prefixed like the client's process keys."""
    return f"zm_{client_slug.replace('-', '_')}__rule__{rule}"


def feel(x: Any) -> str:
    """A FEEL literal: true/false, a number in plain digits, or a quoted string."""
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, int):
        return str(x)
    if isinstance(x, float):
        if not math.isfinite(x):
            raise CompileError(f"a rule table number must be finite, not {x!r}")
        return format(Decimal(repr(x)), "f")  # FEEL has no exponent notation
    if not isinstance(x, str) or CONTROL.search(x) or any(c in x for c in FEEL_UNSAFE):
        raise CompileError(f"{x!r} can't be a rule table value")
    return f'"{x}"'


def unary_test(cell: RuleCell) -> str:
    """A cell as a FEEL unary test; "" (matches anything) for `any`."""
    op, x = cell.op, cell.value
    many = x if isinstance(x, list) else [x]
    match op:
        case "any":
            return ""
        case "eq":
            return feel(x)
        case "ne":
            return f"not({feel(x)})"
        case "gt" | "gte" | "lt" | "lte":
            sign = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[op]
            return f"{sign} {feel(x)}"
        case "between":
            return f"[{feel(many[0])}..{feel(many[1])}]"
        case "in":
            return ", ".join(feel(v) for v in many)
        case "not_in":
            return "not(" + ", ".join(feel(v) for v in many) + ")"
        case "is_true" | "is_false":
            return "true" if op == "is_true" else "false"
    raise CompileError(f"unknown cell op {op!r}")  # pragma: no cover - the model's Literal


def dmn(decision: str, table: RuleTable, fields: dict[str, FieldDef]) -> bytes:
    """The table as one decision of a DMN file; `decision`: its id (`decision_key`)."""
    d = decision
    body = [
        f'<decision id="{d}" name={quoteattr(table.name)}>',
        f'<decisionTable id="{d}_table" hitPolicy="{HIT[table.hit]}">',
    ]
    for i, key in enumerate(table.inputs):
        label = quoteattr(fields[key].label)
        body.append(
            f'<input id="{d}_in{i}" label={label}><inputExpression id="{d}_in{i}_expr">'
            f"<text>{key}</text></inputExpression></input>"
        )
    body += [f'<output id="{d}_out{i}" name="{o.key}" />' for i, o in enumerate(table.outputs)]
    body.append(f'<output id="{d}_row" name="{ROW}" />')
    for r, row in enumerate(table.rows):
        cells = [
            f'<inputEntry id="{d}_r{r}_i{i}"><text>{escape(unary_test(c))}</text></inputEntry>'
            for i, c in enumerate(row.when)
        ]
        cells += [
            f'<outputEntry id="{d}_r{r}_o{i}"><text>{escape(feel(row.then[o.key]))}</text>'
            "</outputEntry>"
            for i, o in enumerate(table.outputs)
        ]
        cells.append(f'<outputEntry id="{d}_r{r}_row"><text>{r + 1}</text></outputEntry>')
        body.append(f'<rule id="{d}_r{r}">{"".join(cells)}</rule>')
    body += ["</decisionTable>", "</decision>"]
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<definitions xmlns="https://www.omg.org/spec/DMN/20191111/MODEL/" '
        f'id="defs_{d}" name={quoteattr(table.name)} namespace="{NAMESPACE}">\n'
        + "\n".join(body)
        + "\n</definitions>\n"
    ).encode()
