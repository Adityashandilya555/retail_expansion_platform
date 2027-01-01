"""BPMN 2.0 XML for one process, ported from the prototype's `Proc`
(platform/prototype/matrix.py:160-334).

Changes from the prototype (#19): no `historyTimeToLive` (D7); form keys are plain `zm:<id>`
strings, never expressions; a user task takes an assignee expression, candidate users (an
expression over a `people_from_field` variable) or a comma list of candidate groups, and may set
`operaton:priority` (#250: a number, or the one generated attribute expression, built only from a
validated rule); several listeners can be set on an inline end event. Output is deterministic:
nodes and flows keep insertion order and coordinates are formatted with fixed precision.
"""

from dataclasses import dataclass, field
from typing import Any
from xml.sax.saxutils import escape, quoteattr

from zm_schema.rules import ROW
from zm_schema.semantics import EXPRESSION

NAMESPACE = "https://z-matrix/workflow"
MESSAGE_PREFIX = "zm_child_done__"
RETRY_CYCLE = "R3/PT1M"
"""An async point's job (#261): three tries a minute apart, then an incident for the owner."""

ORIGIN = "zm_def"
"""#422: a user task's local variable holding the process definition that created it, so the
release whose group names it carries is known after a migration moves it to another definition
(Operaton keeps a migrated task's variables, MigratingUserTaskInstance.java:64-73@v2.2.2, and
overwrites its processDefinitionId, :82)."""
ORIGIN_SET = f"${{task.setVariableLocal('{ORIGIN}', task.processDefinitionId)}}"


class CompileError(ValueError):
    pass


@dataclass
class End:
    """An end event created inline as a flow target."""

    name: str
    error: str | None = None
    terminate: bool = False
    sets: list[tuple[str, str]] = field(default_factory=list)
    """Variables set by a start listener on the end event, in order."""
    async_before: bool = False
    """It runs as a job of its own."""


def msg_id(message: str) -> str:
    """A message's element id: a waiting start-case step's `Msg_<step>` (#223), an event's
    `Msg_event__<key>` (issue 244, its name `zm_<key>`)."""
    if message.startswith(MESSAGE_PREFIX):
        return f"Msg_{message.removeprefix(MESSAGE_PREFIX)}"
    return f"Msg_event__{message.removeprefix('zm_')}"


def _sla_timer(id_: str, when: str) -> str:
    """An SLA's timer: a duration from the task's creation, or an expression giving its date."""
    tag = "timeDate" if when.startswith("${") else "timeDuration"
    return (
        f'<bpmn:timerEventDefinition id="{id_}_timer"><bpmn:{tag}>{escape(when)}</bpmn:{tag}>'
        "</bpmn:timerEventDefinition>"
    )


def set_var(name: str, value: str) -> str:
    # JUEL string literal: escape the escape character first, then the quote
    escaped = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"${{execution.setVariable('{name}', '{escaped}')}}"


class Proc:
    SIZE = {
        "task": (110, 80),
        "call": (120, 80),
        "xor": (50, 50),
        "par": (50, 50),
        "start": (36, 36),
        "end": (36, 36),
        "boundary": (36, 36),
        "external": (110, 80),
        "message": (36, 36),
        "rule": (110, 80),
        "watch": (120, 80),
        "sub": (120, 80),
        "timer": (36, 36),
        "until": (36, 36),
        "throw": (36, 36),
        "withdraw": (120, 80),
        "evgw": (50, 50),
        "compensate": (36, 36),
        "pass": (110, 80),
    }

    def __init__(
        self, pid: str, name: str, starters: list[str] | None = None, startable: bool = True
    ) -> None:
        self.pid, self.name, self.starters, self.startable = pid, name, starters, startable
        self.nodes: dict[str, dict[str, Any]] = {}
        self.flows: list[dict[str, Any]] = []
        self.drops: list[str] = []
        """Variables the process removes as it ends, before its caller copies every variable back
        (`operaton:out variables="all"`): another stage's that its own copy holds stale (#394)."""
        self.opens: list[str] = []
        """Expressions the process runs once, as it starts with its copy of the case's variables."""
        self.ends: list[str] = []
        """Expressions it runs as it ends, before it drops any."""
        self.scope: str | None = None
        """The sub-process new nodes go in: a for-each's embedded one (issue 218) or a watch's
        event subprocess (issue 249); None: the process itself."""

    def node(self, id_: str, kind: str, name: str = "", **kw: Any) -> str:
        if id_ in self.nodes:
            raise ValueError(f"duplicate BPMN node id {id_!r} in {self.pid}")
        if kw.get("form") and "${" in kw["form"]:
            raise ValueError(f"form key {kw['form']!r} must not contain an expression")
        if kind == "task" and any(e in name for e in EXPRESSION):
            # Operaton evaluates a user task's name when it creates the task (TaskDecorator)
            raise CompileError(f"task name {name!r} of {id_} must not contain an expression")
        # a boundary event sits where its host does
        parent = self.nodes[kw["host"]].get("parent") if kind == "boundary" else self.scope
        if parent is not None:
            kw["parent"] = parent
        self.nodes[id_] = dict(kind=kind, name=name, **kw)
        return id_

    def flow(
        self,
        src: str,
        tgt: str | End,
        cond: str | None = None,
        name: str = "",
        hint: str = "",
        listeners: list[tuple[str, str]] | None = None,
        *,
        default: bool = False,
    ) -> None:
        """A sequence flow; `default`: the exclusive gateway `src` takes it when no conditional
        flow holds (#215), instead of a negated condition."""
        if isinstance(tgt, End):
            on_end = [("start", set_var(k, v)) for k, v in tgt.sets]
            tgt = self.node(
                (hint or src) + "_end",
                "end",
                tgt.name,
                error=tgt.error,
                terminate=tgt.terminate,
                listeners=on_end,
                **({"async_before": True} if tgt.async_before else {}),
            )
        fid = f"f{len(self.flows) + 1}"
        if default:
            if cond is not None or self.nodes[src]["kind"] != "xor":
                raise CompileError(f"'{src}': only an exclusive gateway has a default flow")
            self.nodes[src]["default"] = fid
        self.flows.append(
            dict(id=fid, src=src, tgt=tgt, cond=cond, name=name, listeners=listeners or [])
        )

    def xml(self) -> str:
        for f in self.flows:
            if f["src"] not in self.nodes or f["tgt"] not in self.nodes:
                raise ValueError(f"dangling flow {f} in {self.pid}")
            if self.nodes[f["src"]].get("parent") != self.nodes[f["tgt"]].get("parent"):
                raise CompileError(f"flow {f['src']} -> {f['tgt']} leaves its sub-process")
        for gw, n in self.nodes.items():
            outs = [f for f in self.flows if f["src"] == gw]
            if n["kind"] == "xor" and len(outs) == 1 and outs[0]["cond"]:
                # Operaton refuses it (BpmnParse validateExclusiveGateway, ENGINE-09005)
                task = next((f["src"] for f in self.flows if f["tgt"] == gw), "?")
                raise CompileError(
                    f"gateway {gw} after {task} in {self.pid}: one outgoing flow with a condition"
                )
        errors = sorted({n["error"] for n in self.nodes.values() if n.get("error")})
        body = [f'<bpmn:error id="Error_{c}" name="{c}" errorCode="{c}" />' for c in errors]
        messages = {  # a catch's, or an event subprocess's message start (issue 248)
            n["message"]
            for n in self.nodes.values()
            if n.get("message") and n["kind"] in ("message", "start")
        }
        body += [f'<bpmn:message id="{msg_id(m)}" name={quoteattr(m)} />' for m in sorted(messages)]
        body += [  # issue 220: a withdrawable flow's message
            f'<bpmn:message id="Msg_{i}" name={quoteattr(n["message"])} />'
            for i, n in self.nodes.items()
            if n["kind"] == "withdraw"
        ]
        attrs = f'id="{self.pid}" name={quoteattr(self.name)} isExecutable="true"'
        if self.starters:
            attrs += f' operaton:candidateStarterGroups="{",".join(self.starters)}"'
        if not self.startable:
            attrs += ' operaton:isStartableInTasklist="false"'
        body.append(f"<bpmn:process {attrs}>")
        if self.opens or self.ends or self.drops:
            body.append(
                "<bpmn:extensionElements>"
                + "".join(
                    f'<operaton:executionListener event="start" expression={quoteattr(e)} />'
                    for e in self.opens
                )
                # a process-level end listener runs before the caller's output mapping
                + "".join(
                    f'<operaton:executionListener event="end" expression={quoteattr(e)} />'
                    for e in self.ends
                )
                + "".join(
                    '<operaton:executionListener event="end" '
                    f"expression=\"${{execution.removeVariable('{v}')}}\" />"
                    for v in self.drops
                )
                + "</bpmn:extensionElements>"
            )
        body += self._scope_xml(None)
        body += ["</bpmn:process>", self._di(None)]
        # each sub-process (a for-each's or a watch's) is drawn collapsed, on a plane of its own
        body += [self._di(i) for i, n in self.nodes.items() if n["kind"] in ("sub", "watch")]
        return (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<bpmn:definitions xmlns:bpmn="http://www.omg.org/spec/BPMN/20100524/MODEL" '
            'xmlns:bpmndi="http://www.omg.org/spec/BPMN/20100524/DI" '
            'xmlns:dc="http://www.omg.org/spec/DD/20100524/DC" '
            'xmlns:di="http://www.omg.org/spec/DD/20100524/DI" '
            'xmlns:operaton="http://operaton.org/schema/1.0/bpmn" '
            'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            f'id="defs_{self.pid}" targetNamespace="{NAMESPACE}">\n'
            + "\n".join(body)
            + "\n</bpmn:definitions>\n"
        )

    def _scope_xml(self, scope: str | None) -> list[str]:
        """The nodes, then the flows, of the process (None) or of one embedded sub-process."""
        out = [self._node_xml(i, n) for i, n in self.nodes.items() if n.get("parent") == scope]
        for f in self.flows:
            if self.nodes[f["src"]].get("parent") != scope:
                continue
            a = f'id="{f["id"]}" sourceRef="{f["src"]}" targetRef="{f["tgt"]}"'
            if f["name"]:
                a += f" name={quoteattr(f['name'])}"
            ext = self._ext({"kind": "flow", "listeners": f["listeners"]})
            cond = (
                '<bpmn:conditionExpression xsi:type="bpmn:tFormalExpression">'
                f"{escape(f['cond'])}</bpmn:conditionExpression>"
                if f["cond"]
                else ""
            )
            if ext or cond:
                out.append(f"<bpmn:sequenceFlow {a}>{ext}{cond}</bpmn:sequenceFlow>")
            else:
                out.append(f"<bpmn:sequenceFlow {a} />")
        # issue 247: an association is an artifact, and BPMN20.xsd puts artifacts after every flow
        # element of the scope (Operaton refuses the deployment otherwise, ENGINE-09005)
        out += [
            f'<bpmn:association id="{i}_assoc" associationDirection="One" '
            f'sourceRef="{i}" targetRef="{n["handler"]}" />'
            for i, n in self.nodes.items()
            if n.get("parent") == scope and n.get("handler")
        ]
        return out

    @staticmethod
    def _mi(n: dict[str, Any]) -> str:
        """Issue 218: a multi-instance, `(cardinality, completion condition or None)`; parallel
        unless `sequential` (issue 262)."""
        if not n.get("mi"):
            return ""
        cardinality, completion = n["mi"]
        inner = f"<bpmn:loopCardinality>{escape(cardinality)}</bpmn:loopCardinality>"
        if completion:
            inner += f"<bpmn:completionCondition>{escape(completion)}</bpmn:completionCondition>"
        mi = "bpmn:multiInstanceLoopCharacteristics"
        attr = ' isSequential="true"' if n.get("sequential") else ""
        return f"<{mi}{attr}>{inner}</{mi}>"

    @staticmethod
    def _ext(n: dict[str, Any]) -> str:
        inner = "".join(
            f'<operaton:executionListener event="{ev}" expression={quoteattr(ex)} />'
            for ev, ex in n.get("listeners", [])
        )
        if n["kind"] == "task":  # #422: the definition that named its groups (`ORIGIN`)
            inner += f'<operaton:taskListener event="create" expression={quoteattr(ORIGIN_SET)} />'
        inner += "".join(  # issue 218: an N-of-M step's counters
            f'<operaton:taskListener event="{ev}" expression={quoteattr(ex)} />'
            for ev, ex in n.get("task_listeners", [])
        )
        for id_, when, ex in n.get("timeouts", []):  # #219: escalations
            inner += (
                f'<operaton:taskListener event="timeout" id="{id_}" expression={quoteattr(ex)}>'
                f"{_sla_timer(id_, when)}</operaton:taskListener>"
            )
        if n.get("outputs"):  # a rule step (#228): the decision's outputs as plain variables
            inner += (
                "<operaton:inputOutput>"
                + "".join(
                    f'<operaton:outputParameter name="{var}">'
                    f"${{decisionResult.isEmpty() ? null : "
                    f"decisionResult.getSingleResult().getEntry('{out}')}}"
                    "</operaton:outputParameter>"
                    for var, out in n["outputs"]
                )
                + "</operaton:inputOutput>"
            )
        if n.get("found"):  # issue 557: which rows a collecting table matched, as text (D5)
            inner += (
                f'<operaton:inputOutput><operaton:outputParameter name="{n["found"]}">'
                f"${{decisionResult.collectEntries('{ROW}').toString()}}"
                "</operaton:outputParameter></operaton:inputOutput>"
            )
        if n.get("async_before"):
            cycle = "operaton:failedJobRetryTimeCycle"
            inner += f"<{cycle}>{RETRY_CYCLE}</{cycle}>"
        if n["kind"] == "call":
            inner += (
                '<operaton:in businessKey="#{execution.processBusinessKey}" />'
                '<operaton:in variables="all" /><operaton:out variables="all" />'
            )
        return f"<bpmn:extensionElements>{inner}</bpmn:extensionElements>" if inner else ""

    def _node_xml(self, id_: str, n: dict[str, Any]) -> str:
        name = f" name={quoteattr(n['name'])}" if n["name"] else ""
        k, ext = n["kind"], self._ext(n)
        wait = ' operaton:asyncBefore="true"' if n.get("async_before") else ""  # #261
        if k == "start" and n.get("condition"):  # issue 249: a watch's conditional start
            var = f' operaton:variableName="{n["variable"]}"' if n.get("variable") else ""
            # #392: an exit watch interrupts; read as TRUE.equalsIgnoreCase, always written out
            stops = "true" if n.get("interrupting") else "false"
            return (
                f'<bpmn:startEvent id="{id_}"{name} isInterrupting="{stops}">{ext}'
                f'<bpmn:conditionalEventDefinition id="{id_}_cond"{var} '
                'operaton:variableEvents="create, update">'
                '<bpmn:condition xsi:type="bpmn:tFormalExpression">'
                f"{escape(n['condition'])}</bpmn:condition>"
                "</bpmn:conditionalEventDefinition></bpmn:startEvent>"
            )
        if k == "start" and n.get("message"):  # issue 248: a message event subprocess's start
            # isInterrupting is read as TRUE.equalsIgnoreCase: always written out
            return (
                f'<bpmn:startEvent id="{id_}"{name} isInterrupting="false">{ext}'
                f'<bpmn:messageEventDefinition messageRef="{msg_id(n["message"])}" />'
                "</bpmn:startEvent>"
            )
        if k == "watch":  # issue 249 (and 248): a non-interrupting event subprocess
            inner = "\n".join(self._scope_xml(id_))
            return (
                f'<bpmn:subProcess id="{id_}"{name} triggeredByEvent="true">{ext}\n'
                f"{inner}\n</bpmn:subProcess>"
            )
        if k == "start" and n.get("error"):  # issue 247: a close's interrupting event subprocess
            return (
                f'<bpmn:startEvent id="{id_}"{name} isInterrupting="true">{ext}'
                f'<bpmn:errorEventDefinition errorRef="Error_{n["error"]}" /></bpmn:startEvent>'
            )
        if k == "start":
            form = f' operaton:formKey="{n["form"]}"' if n.get("form") else ""
            init = ' operaton:initiator="initiator"' if n.get("initiator") else ""
            # issue 247: a cleanup process starts in a job of its own (`wait`)
            return f'<bpmn:startEvent id="{id_}"{name}{form}{init}{wait}>{ext}</bpmn:startEvent>'
        if k == "end":
            inner = (
                f'<bpmn:errorEventDefinition errorRef="Error_{n["error"]}" />'
                if n.get("error")
                else "<bpmn:terminateEventDefinition />"
                if n.get("terminate")
                else ""
            )
            return f'<bpmn:endEvent id="{id_}"{name}{wait}>{ext}{inner}</bpmn:endEvent>'
        if k == "task":
            who = (
                f" operaton:assignee={quoteattr(n['assignee'])}"
                if n.get("assignee")
                else f" operaton:candidateUsers={quoteattr(n['users'])}"
                if n.get("users")
                else f' operaton:candidateGroups="{n["groups"]}"'
                if "groups" in n
                else ""  # issue 256: a manager step with a fallback adds its own, on create
            )
            due = f" operaton:dueDate={quoteattr(n['due'])}" if n.get("due") else ""
            prio = f" operaton:priority={quoteattr(n['priority'])}" if n.get("priority") else ""
            return (
                f'<bpmn:userTask id="{id_}"{name} operaton:formKey="{n["form"]}"{who}{due}{prio}>'
                f"{ext}{self._mi(n)}</bpmn:userTask>"
            )
        if k == "pass":  # issue 525: nothing to do, its end registers a stage's cleanup
            return f'<bpmn:task id="{id_}"{name}>{ext}</bpmn:task>'
        if k == "sub":
            inner = "\n".join(self._scope_xml(id_))
            return (
                f'<bpmn:subProcess id="{id_}"{name}>{ext}{self._mi(n)}\n{inner}\n</bpmn:subProcess>'
            )
        if k == "xor":
            default = f' default="{n["default"]}"' if n.get("default") else ""
            gw = f'<bpmn:exclusiveGateway id="{id_}"{name}{default}'
            if ext:  # a skipped stage's markers (#216); other gateways have none
                return f"{gw}>{ext}</bpmn:exclusiveGateway>"
            return f"{gw} />"
        if k == "par":
            return f'<bpmn:parallelGateway id="{id_}"{name} />'
        if k == "call":
            # issue 247: a stage's cleanup, started only by a compensation throw
            undo = ' isForCompensation="true"' if n.get("for_compensation") else ""
            return (
                f'<bpmn:callActivity id="{id_}"{name}{undo} calledElement="{n["called"]}" '
                f'operaton:calledElementBinding="deployment"{wait}>{ext}</bpmn:callActivity>'
            )
        if k == "compensate":  # issue 247: undo every finished stage, and wait
            return (
                f'<bpmn:intermediateThrowEvent id="{id_}"{name}>{ext}'
                '<bpmn:compensateEventDefinition waitForCompletion="true" />'
                "</bpmn:intermediateThrowEvent>"
            )
        if k == "external":
            return (
                f'<bpmn:serviceTask id="{id_}"{name} operaton:type="external" '
                f'operaton:topic="{n["topic"]}">{ext}</bpmn:serviceTask>'
            )
        if k == "rule":  # #228: no resultVariable, the engine can't store its Map (D5)
            return (
                f'<bpmn:businessRuleTask id="{id_}"{name} operaton:decisionRef="{n["decision"]}" '
                'operaton:decisionRefBinding="deployment" '
                f'operaton:mapDecisionResult="singleResult"{wait}>{ext}</bpmn:businessRuleTask>'
            )
        if k == "evgw":  # issue 244: whichever comes first, an event or its timeout
            return f'<bpmn:eventBasedGateway id="{id_}"{name} />'
        if k == "message":
            ref = msg_id(n["message"])
            return (
                f'<bpmn:intermediateCatchEvent id="{id_}"{name}>{ext}'
                f'<bpmn:messageEventDefinition messageRef="{ref}" />'
                "</bpmn:intermediateCatchEvent>"
            )
        if k == "throw":  # #409: a milestone, a none event its start listener marks
            return (
                f'<bpmn:intermediateThrowEvent id="{id_}"{name}{wait}>{ext}'
                "</bpmn:intermediateThrowEvent>"
            )
        if k == "until":  # #394: wait until a condition holds (state-based: at once if it does)
            return (
                f'<bpmn:intermediateCatchEvent id="{id_}"{name}>{ext}'
                f'<bpmn:conditionalEventDefinition id="{id_}_cond" '
                'operaton:variableEvents="create, update">'
                '<bpmn:condition xsi:type="bpmn:tFormalExpression">'
                f"{escape(n['condition'])}</bpmn:condition>"
                "</bpmn:conditionalEventDefinition></bpmn:intermediateCatchEvent>"
            )
        if k == "timer":  # issue 220: a wait step
            when = (
                f"<bpmn:timeDate>{escape(n['date'])}</bpmn:timeDate>"
                if n.get("date")
                else f"<bpmn:timeDuration>{n['duration']}</bpmn:timeDuration>"
            )
            return (
                f'<bpmn:intermediateCatchEvent id="{id_}"{name}>{ext}'
                f'<bpmn:timerEventDefinition id="{id_}_timer">{when}</bpmn:timerEventDefinition>'
                "</bpmn:intermediateCatchEvent>"
            )
        if k == "withdraw":  # issue 220: an interrupting event subprocess, started by a message
            marks = self._ext(
                {"kind": "end", "listeners": [("start", set_var(*x)) for x in n["sets"]]}
            )
            # issue 247: with cleanup, the start marks the case closing, and the end withdrawn
            ends = n.get("cleanup")
            done = (
                self._ext({"kind": "end", "listeners": [("start", set_var(*x)) for x in ends]})
                if ends
                else ""
            )
            to = f"{id_}_cleanup" if ends else f"{id_}_end"
            undo = (
                f'<bpmn:intermediateThrowEvent id="{id_}_cleanup" name="Clean up">'
                '<bpmn:compensateEventDefinition waitForCompletion="true" />'
                "</bpmn:intermediateThrowEvent>"
                f'<bpmn:sequenceFlow id="{id_}_flow2" sourceRef="{id_}_cleanup" '
                f'targetRef="{id_}_end" />'
                if ends
                else ""
            )
            return (
                f'<bpmn:subProcess id="{id_}"{name} triggeredByEvent="true">'
                # isInterrupting is read as TRUE.equalsIgnoreCase: always written out
                f'<bpmn:startEvent id="{id_}_start" name="Withdraw" isInterrupting="true">'
                f"{marks}"
                f'<bpmn:messageEventDefinition messageRef="Msg_{id_}" /></bpmn:startEvent>'
                f'<bpmn:sequenceFlow id="{id_}_flow" sourceRef="{id_}_start" targetRef="{to}" />'
                f"{undo}"
                f'<bpmn:endEvent id="{id_}_end" name="Withdrawn">{done}</bpmn:endEvent>'
                "</bpmn:subProcess>"
            )
        if k == "boundary" and n.get("timer"):  # #219: an interrupting SLA breach
            return (
                f'<bpmn:boundaryEvent id="{id_}"{name} attachedToRef="{n["host"]}" '
                f'cancelActivity="true">{_sla_timer(id_, n["timer"])}</bpmn:boundaryEvent>'
            )
        if k == "boundary" and n.get("handler"):  # issue 247: a finished stage's cleanup
            return (
                f'<bpmn:boundaryEvent id="{id_}"{name} attachedToRef="{n["host"]}">'
                "<bpmn:compensateEventDefinition /></bpmn:boundaryEvent>"
            )
        if k == "boundary":
            return (
                f'<bpmn:boundaryEvent id="{id_}"{name} attachedToRef="{n["host"]}">'
                f'<bpmn:errorEventDefinition errorRef="Error_{n["error"]}" /></bpmn:boundaryEvent>'
            )
        raise ValueError(k)

    # auto layout: column = longest path from start, rows by branch order, loops drawn over the top
    def _layout(
        self, nodes: dict[str, dict[str, Any]], flows: list[dict[str, Any]]
    ) -> tuple[dict[str, int], dict[str, int], set[tuple[str, str]]]:
        succ: dict[str, list[str]] = {i: [] for i in nodes}
        for f in flows:
            succ[f["src"]].append(f["tgt"])
        back: set[tuple[str, str]] = set()
        state: dict[str, int] = {}
        order = list(nodes)

        for root in sorted(order, key=lambda i: nodes[i]["kind"] != "start"):
            if root in state:
                continue
            stack = [(root, iter(succ[root]))]
            state[root] = 1
            while stack:  # iterative DFS (large stages must not hit the recursion limit)
                u, it = stack[-1]
                v = next(it, None)
                if v is None:
                    state[u] = 2
                    stack.pop()
                elif state.get(v) == 1:
                    back.add((u, v))
                elif v not in state:
                    state[v] = 1
                    stack.append((v, iter(succ[v])))
        fwd = [(f["src"], f["tgt"]) for f in flows if (f["src"], f["tgt"]) not in back]
        col = dict.fromkeys(order, 0)
        for _ in order:
            for u, v in fwd:
                col[v] = max(col[v], col[u] + 1)
            for i, n in nodes.items():
                if n["kind"] == "boundary":
                    col[i] = max(col[i], col[n["host"]])
        row: dict[str, int] = {}
        used: set[tuple[int, int]] = set()

        def place(i: str, pref: int) -> None:
            r = pref
            while (col[i], r) in used:
                r += 1
            row[i] = r
            used.add((col[i], r))

        for u in sorted(order, key=lambda i: (col[i], order.index(i))):
            n = nodes[u]
            if n["kind"] == "boundary":
                row[u] = row[n["host"]]
            elif u not in row:
                place(u, 0)
            for k, v in enumerate([v for (a, v) in fwd if a == u]):
                if v not in row:
                    place(v, row[u] + (1 if n["kind"] == "boundary" else k))
        return col, row, back

    def _di(self, scope: str | None) -> str:
        """The diagram of the process (None) or of one embedded sub-process's plane."""
        nodes = {i: n for i, n in self.nodes.items() if n.get("parent") == scope}
        flows = [f for f in self.flows if f["src"] in nodes]
        col, row, back = self._layout(nodes, flows)
        box = {}
        for i, n in nodes.items():
            w, h = self.SIZE[n["kind"]]
            cx, cy = 120 + col[i] * 165, 120 + row[i] * 140
            if n["kind"] == "boundary":
                cx, cy = cx + 20, cy + 40
            box[i] = (cx - w / 2, cy - h / 2, w, h)
        element = scope or self.pid
        out = [
            f'<bpmndi:BPMNDiagram id="dia_{element}"><bpmndi:BPMNPlane id="plane_{element}" '
            f'bpmnElement="{element}">'
        ]
        for i, (x, y, w, h) in box.items():
            collapsed = ' isExpanded="false"' if nodes[i]["kind"] in ("sub", "watch") else ""
            out.append(
                f'<bpmndi:BPMNShape id="{i}_di" bpmnElement="{i}"{collapsed}><dc:Bounds '
                f'x="{x:.0f}" y="{y:.0f}" width="{w}" height="{h}" /></bpmndi:BPMNShape>'
            )
        loops = 0
        for f in flows:
            sx, sy, sw, sh = box[f["src"]]
            tx, ty, tw, th = box[f["tgt"]]
            scx, scy, tcx, tcy = sx + sw / 2, sy + sh / 2, tx + tw / 2, ty + th / 2
            if (f["src"], f["tgt"]) in back:
                top = min(scy, tcy) - 58 - 8 * (loops % 4)
                loops += 1
                pts = [(scx, sy), (scx, top), (tcx, top), (tcx, ty)]
            elif abs(scy - tcy) < 1:
                pts = [(sx + sw, scy), (tx, tcy)]
            elif tcy > scy:
                pts = [(scx, sy + sh), (scx, tcy), (tx, tcy)]
            else:
                pts = [(sx + sw, scy), (tcx, scy), (tcx, ty + th)]
            wps = "".join(f'<di:waypoint x="{x:.0f}" y="{y:.0f}" />' for x, y in pts)
            edge = f'<bpmndi:BPMNEdge id="{f["id"]}_di" bpmnElement="{f["id"]}">'
            out.append(f"{edge}{wps}</bpmndi:BPMNEdge>")
        out.append("</bpmndi:BPMNPlane></bpmndi:BPMNDiagram>")
        return "\n".join(out)
