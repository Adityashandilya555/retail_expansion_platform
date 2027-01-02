"""The sandbox engine (#226): a shared Operaton holding no client data, where a draft is deployed,
tried and deleted before it reaches the client's own engine.

Each call deploys the compiled release as `sandbox-<client>-<uuid>` and deletes it afterwards,
even on failure (`DELETE /deployment/{id}?cascade=true`, its instances and history too). Calls at
once never meet: a case starts from that deployment's own definition (call activities bind to
their deployment) and every query names its business key, a fresh uuid.

`check_publish`: the engine's answer to the draft, as Publish would get it (there is no dry-run
endpoint; a refused deploy persists nothing). `simulate_case`: a case walked by a script, with a
trace of what ran. `explain_flow`: the flow in words, no engine.
"""

import asyncio
import contextlib
import dataclasses
import hashlib
import io
import json
import logging
import re
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator, Collection, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from zm_api import case_controls, cases, hooks, one_value, settings, step_gates, tasks, triggers
from zm_api.errors import ApiError, BadRequest, EngineMessage, FormInvalid
from zm_api.operaton import OperatonClient, OperatonError
from zm_api.words import approver_words, rule_words, who_words
from zm_compiler import Release, event_message, withdraw_message
from zm_compiler.compile import (
    RULE_TOPIC,
    START_CASE_TOPIC,
    child_done_message,
    connector_error,
    connector_topic,
    milestone_flag,
    step_gate,
    step_ref,
)
from zm_schema import approvals as policy
from zm_schema import flat_stages, group_id
from zm_schema.blocks import ASK, asked_field, stage_steps, steps_in, tasks_in
from zm_schema.conditions import engine_value
from zm_schema.connectors import input_fields
from zm_schema.forms import submission_errors
from zm_schema.groups import did_var, region_group, role_group
from zm_schema.models import after_step, after_triggers, after_words
from zm_schema.paths import Run
from zm_schema.reach import trigger_id
from zm_schema.rules import collected, doers_read, person_inputs, person_var
from zm_schema.semantics import BROADCAST_PREFIX, broadcast_message

_log = logging.getLogger(__name__)
SOURCE = "zm-sandbox"
INITIATOR = "sim-initiator"
"""The simulated initiator: a fake id, never a person's."""
Json = dict[str, Any]
MAX_STEPS = 200
"""A script's completions at most, `auto` included: a loop that never ends stops here."""
BUDGET_SECONDS = 60.0
"""One simulation's whole time on the engine; a script that needs more is refused."""
PUBLISH_TIMEOUT = 10.0
"""Each call of the publish path: a slow sandbox mustn't hold Publish (and its lock) for long."""
PING_TIMEOUT = 5.0
ORPHAN_AGE = timedelta(minutes=15)
"""A sandbox deployment older than this belongs to a call that never cleaned up."""
UNSET = "The sandbox engine isn't set up, so the engine check can't run"
DOWN = "The sandbox engine isn't answering, so the engine check can't run"


class EngineFailed(BadRequest):
    """The engine failed on the draft itself, and not on what a script sent (issue 697): the path is
    broken. `at`: the mark of the move it failed at; `passed`: those of the moves before it."""

    def __init__(
        self,
        detail: str,
        *,
        at: str,
        step: str,
        why: str,
        passed: Sequence[str] = (),
        engine: list[EngineMessage] | None = None,
    ) -> None:
        super().__init__(detail, engine=engine)
        self.at, self.step, self.why, self.passed = at, step, why, list(passed)

    @property
    def broken(self) -> dict[str, str]:
        return {"at": self.at, "step": self.step, "why": self.why}


RELEASE_MARK = "release"
"""The mark of the draft's deployment."""


class Unavailable(Exception):
    """No check could run: `UNSET` or `DOWN`, in words an owner reads."""


def client(timeout: float = 30.0) -> OperatonClient | None:
    """The sandbox engine, or None while its `SANDBOX_OPERATON_*` aren't all set."""
    found = settings.sandbox_operaton()
    if found is None:
        return None
    url, auth = found
    return OperatonClient(url, auth=auth, client="sandbox", timeout=timeout)


def _messages(e: OperatonError) -> list[EngineMessage]:
    from zm_api.publish import engine_messages  # publish calls this module

    return engine_messages(e.details) if e.details is not None else []


async def sweep(engine: OperatonClient) -> None:
    """Deletes the sandbox's orphans: deployments of ours older than `ORPHAN_AGE` (a failed
    delete, a crash mid-call, a deploy that timed out after the engine committed it). Failures
    only log: the call that asked for the sweep goes on."""
    try:
        old = await engine.deployments_before(SOURCE, datetime.now(UTC) - ORPHAN_AGE)
        for d in old:
            await engine.delete_deployment(d["id"])
    except ApiError:
        _log.warning("sandbox: couldn't clear old deployments", exc_info=True)


@contextlib.asynccontextmanager
async def deployed(engine: OperatonClient, slug: str, release: Release) -> AsyncIterator[Json]:
    """The release deployed to the sandbox for the block, deleted after it whatever happens.
    BadRequest naming the engine's messages when it refuses the release. Older orphans go first."""
    await sweep(engine)
    name = f"sandbox-{slug}-{uuid.uuid4().hex}"
    try:
        deployment = await engine.deploy(name, release.bpmn, source=SOURCE)
    except OperatonError as e:
        messages = _messages(e)
        if not messages:
            raise
        raise EngineFailed(
            "The process engine refused the release",
            at=RELEASE_MARK,
            step="",
            why="; ".join(m.message for m in messages),
            engine=messages,
        ) from None
    try:
        yield deployment
    finally:
        await _delete(engine, deployment["id"])


DELETE_TRIES = 3


async def _delete(engine: Any, deployment_id: str) -> None:
    """Delete a simulation's deployment, again when it fails: two simulations deploy one process
    key, and the engine refuses a cascade delete while the other's is evicting that key's
    definitions from its cache (a NullValueException, 500). Still failing, the next call's sweep
    removes it; it holds no client data."""
    for attempt in range(DELETE_TRIES):
        try:
            await engine.delete_deployment(deployment_id)
            return
        except ApiError:
            if attempt == DELETE_TRIES - 1:
                _log.warning("sandbox: couldn't delete deployment %s", deployment_id)
                return
            await asyncio.sleep(0.2 * (attempt + 1))


SAID_FOR = 30.0
_said: tuple[float, str | None] | None = None
"""When the sandbox was last asked, and its answer."""


async def unavailable() -> str | None:
    """Why no check can run now; None when the sandbox answers a signed-in query. An answer holds
    for `SAID_FOR` seconds: every `next_steps` asks, and a dead sandbox takes `PING_TIMEOUT` to
    show. Publish doesn't ask here; it runs the check itself."""
    global _said
    engine = client(PING_TIMEOUT)
    if engine is None:
        return UNSET
    try:
        if _said is None or time.monotonic() - _said[0] > SAID_FOR:
            try:
                await engine.count("deployment")
                why = None
            except ApiError:  # an OperatonError, or the NotFound of a URL with no engine there
                why = DOWN
            _said = (time.monotonic(), why)
        return _said[1]
    finally:
        await engine.aclose()


async def check_release(
    slug: str, release: Release, *, per_call: float = 30.0
) -> list[EngineMessage]:
    """The engine's objections to `release` ([] = it deploys). `Unavailable` when it couldn't be
    asked: no sandbox is set, or it is down, slow, refuses our credentials (an OperatonError with
    no parse report) or isn't at that URL (NotFound). Never [] then: nobody may take "not checked"
    for "fine" (#531).
    `per_call`: the seconds each call to it may take."""
    engine = client(per_call)
    if engine is None:
        raise Unavailable(UNSET)
    try:
        async with deployed(engine, slug, release):
            return []
    except BadRequest as e:
        return list(e.engine or [])
    except ApiError as e:  # the client has logged the call and its status
        _log.warning("sandbox: unavailable (%s)", type(e).__name__)
        raise Unavailable(DOWN) from e
    finally:
        await engine.aclose()


# --- simulate ------------------------------------------------------------------------------------

WAY = "zm_way__"
"""The start of the variables that record a simulated case's ways (issue 490)."""


def _gateways(workflow: Mapping[str, Any]) -> set[str]:
    """The gateways of the draft's skip rules, routes and stage `run_if`s, as the compiler names
    them (issue 490)."""
    out: set[str] = set()
    for flow in tasks.flat_flows(workflow):
        for st in flow["stages"]:
            if st.get("run_if"):
                out.add(f"run_{st['key']}")
            for t in tasks_in(stage_steps(st)):
                if t.get("skip_if"):
                    out.add(f"{t['id']}_skip")
                # with buttons, only a route that names one is read (issue 496)
                if any(r.get("outcome") or not t.get("outcomes") for r in t.get("route") or []):
                    out.add(f"{t['id']}_gw")
    return out


def with_ways(release: Release, gateways: set[str]) -> tuple[Release, list[str]]:
    """The release with a listener on each flow out of `gateways` that records it was taken, and
    the variables they set. The engine's history holds no sequence flow, and two routes may lead to
    one step, so nothing else tells which was taken. Only a simulation deploys this; Publish and
    `check_publish` deploy the release as it is."""
    if not gateways:
        return release, []
    names: list[str] = []
    files = dict(release.bpmn)
    for file, xml in release.bpmn.items():
        if not file.endswith(".bpmn"):
            continue
        # the namespaces the compiler wrote, kept under the same prefixes when it is written back
        ns = dict(uri for _, uri in ET.iterparse(io.BytesIO(xml), events=["start-ns"]))
        for prefix, uri in ns.items():
            ET.register_namespace(prefix, uri)
        bpmn, operaton = f"{{{ns['bpmn']}}}", f"{{{ns['operaton']}}}"
        root = ET.fromstring(xml)
        here = {g.get("id") for g in root.iter(f"{bpmn}exclusiveGateway")} & gateways
        if not here:
            continue
        count: dict[str, int] = {}
        for flow in root.iter(f"{bpmn}sequenceFlow"):
            gateway = flow.get("sourceRef", "")
            # a way to a step that asks for an empty field (issue 492) decides nothing
            if gateway not in here or ASK.search(flow.get("targetRef", "")):
                continue
            n = count[gateway] = count.get(gateway, -1) + 1
            name = f"{WAY}{gateway}__{n}"
            names.append(name)
            extra = flow.find(f"{bpmn}extensionElements")
            if extra is None:
                extra = ET.Element(f"{bpmn}extensionElements")
                flow.insert(0, extra)  # the schema wants it first
            attrs = {
                "event": "take",
                "expression": f"${{execution.setVariable('{name}', 'true')}}",
            }
            ET.SubElement(extra, f"{operaton}executionListener", attrs)
        files[file] = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return dataclasses.replace(release, bpmn=files), names


def _all_required(schema: dict[str, Any]) -> None:
    """The agent's tool schema lists every property as required (a model fills them all); the
    defaults only spare the callers that build a step in code."""
    schema["required"] = list(schema.get("properties", {}))


class ScriptStep(BaseModel):
    """One move of a simulated case: complete an open task, run the open tasks on their first
    outcome until none is left (`auto`), let time pass (`advance`), send an event (`event`) or
    a broadcast to a stage (`broadcast` with `stage`)."""

    model_config = ConfigDict(
        extra="forbid", use_attribute_docstrings=True, json_schema_extra=_all_required
    )

    task: str | None = None
    """The task (or approval step) id to complete; null with another move."""
    values: dict[str, Any] = Field(default_factory=dict)
    """What its form sends, or the event's values by field id (the fields its `sets` fill)."""
    outcome: str | None = None
    """Its button; null = its first (an approval step: `approve`). A connector's step: null = it
    works, `refused` = the other side refused the data. A step that opens a case and waits for it:
    how that case ended, null = completed, or `rejected` or `withdrawn`."""
    auto: bool = False
    advance: str | None = None
    """An ISO duration, e.g. `P2D`: timers due by then fire."""
    event: str | None = None
    """An event's key: the case receives it, as from the webhook (issue 391)."""
    broadcast: str | None = None
    """A broadcast's key, sent to the case in `stage` (issue 391)."""
    stage: str | None = None
    """The stage a `broadcast` goes to; null with another move."""
    by: dict[str, Any] | None = None
    """Who completes the `task`, for a rule that reads who did it: a place in the org,
    `{"department": "finance", "level": 3}`, and maybe their `region` and `role`; null = the first
    level or role it is offered to, or the initiator."""
    control: Literal["hold", "resume", "withdraw"] | None = None
    """Hold, resume or withdraw the case, as its people would (issue 405)."""

    @model_validator(mode="after")
    def _one_move(self) -> "ScriptStep":
        moves = [
            name
            for name, on in (
                ("task", self.task),
                ("auto", self.auto),
                ("advance", self.advance),
                ("event", self.event),
                ("broadcast", self.broadcast),
                ("control", self.control),
            )
            if on
        ]
        if len(moves) != 1:
            raise ValueError(
                "a step is exactly one of `task`, `auto`, `advance`, `event`, `broadcast` or"
                " `control`" + (f" (got {' and '.join(moves)})" if moves else "")
            )
        if self.task is None and self.by is not None:
            raise ValueError("`by` belongs to a `task` step")
        if self.task is None and self.outcome is not None:
            raise ValueError("`outcome` belongs to a `task` step")
        if self.task is None and self.event is None and self.values:
            raise ValueError("`values` belong to a `task` or an `event` step")
        if (self.broadcast is None) != (self.stage is None):
            raise ValueError("`broadcast` and `stage` go together")
        return self


class Script(BaseModel):
    model_config = ConfigDict(extra="forbid", use_attribute_docstrings=True)

    start: dict[str, Any]
    """The start form's values. A person a rule table reads is a place in the org:
    `{"department": "finance", "level": 3, "region": null}`."""
    initiator_groups: list[str]
    """The initiator's level groups, e.g. `["bd__L1"]`; empty = the flow's first starter's."""
    steps: list[ScriptStep] = Field(max_length=MAX_STEPS)


class Traced(BaseModel):
    task: str
    name: str
    groups: list[str]
    assignee: str | None
    outcome: str | None


CASE_ENDS = ("completed", "rejected", "withdrawn")
"""How a case another one opened can end (#223)."""
HELD_WHY = "the case is on hold"
EMPTY_WHY = "a rule needs a value first. Fill it in earlier, or complete its step with it"
CLOSING_WHY = "the case is closing: its cleanup is running"
"""Why a hold or withdraw is refused while a close's cleanup runs, as production refuses both."""


class Refused(BaseModel):
    step: int
    """The script step, from 1."""
    why: str


class Trace(BaseModel):
    steps: list[Traced]
    """Each task completed, in order, with whom it was offered to."""
    path: list[str]
    """Every step, gateway and stage the case passed, in order, by name: the branches taken."""
    activities: list[str] = []
    """The same by id, wait events too: what proves a path (#354)."""
    timers: list[str]
    """Timers that fired (`advance`), by activity."""
    open_tasks: list[Traced]
    case_status: str | None
    stages: dict[str, str]
    """Stage key → `in progress` / `done`, as the case reads them."""
    refused: list[Refused] = []
    """The moves the engine didn't take (issue 391): nothing waited for the event, or the case
    wasn't in the broadcast's stage. The run went on."""
    ended: list[str] = []
    """Wait events that ended, not cancelled: a timer that fired, an event received."""
    broadcasts: list[str] = []
    """Each broadcast's step opened, as `<key>:<stage>`."""
    ways: list[str] = []
    """The ways taken out of a skip rule's, a route's or a stage condition's gateway, as
    `<gateway>:<n>` (issue 490)."""
    passed: list[str] = Field(default=[], exclude=True)
    """The marks of the moves the engine took (`_Case.mark`)."""
    triggers: list[str] = []
    """How each step trigger started its stage: `<stage>:<from>:<step>[:<outcome>]:open`, the
    other stage still open, or `:not_met`, it had ended without that step."""


def run_of(flow: str, trace: Trace) -> Run:
    """What `zm_schema.paths` reads of a simulated case."""
    return Run(
        flow=flow,
        activities=trace.activities,
        outcomes=[(s.task, s.outcome) for s in trace.steps],
        case_status=trace.case_status,
        ended=trace.ended,
        broadcasts=trace.broadcasts,
        ways=trace.ways,
        triggers=trace.triggers,
        asking=[t.task for t in trace.open_tasks if asked_field(t.task)],
    )


def _duration(iso: str) -> timedelta:
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", iso)
    if m is None or not any(m.groups()):
        raise BadRequest(f"'{iso}' isn't a duration like P2D or PT4H")
    days, hours, minutes = (int(x or 0) for x in m.groups())
    return timedelta(days=days, hours=hours, minutes=minutes)


def _first_outcome(workflow: Mapping[str, Any], task_def_key: str) -> str | None:
    """The button `auto` presses: an approval step's approve, else a task's first outcome."""
    if "__appr_" in task_def_key:
        return "approve"
    for flow in tasks.flat_flows(workflow):
        for st in flow["stages"]:
            for t in tasks_in(stage_steps(st)):
                if t["id"] == task_def_key:
                    outcomes = t.get("outcomes") or []
                    return outcomes[0]["id"] if outcomes else None
    return None


SOMEONE = "00000000-0000-4000-8000-000000000000"


class _Case:
    def __init__(
        self,
        engine: OperatonClient,
        workflow: Mapping[str, Any],
        release: Release,
        key: str,
        main_id: str = "",
        flow_key: str = "",
    ) -> None:
        self.engine, self.workflow, self.release, self.key = engine, workflow, release, key
        self.main_id, self.flow_key = main_id, flow_key
        self.known: dict[str, Any] = {}
        """The routing values the case has: with them a move is the same move in another run."""
        self.sent: list[tuple[str, dict[str, Any]]] = []
        """Each form the script filled in, and with what; an event's values under no form, as
        later forms' limits read them too."""
        self.passed: list[str] = [RELEASE_MARK]
        self.now: tuple[str, str] = "", ""
        """The mark and the step of the move being made."""
        self.jobs_failed: dict[str, int] = {}
        self.held = False  # by a script's `hold`: the only way a sandbox case is held
        self.held_from = timedelta()  # the time passed when it was
        self.done: list[Traced] = []
        self.timers: list[str] = []
        self.offset = timedelta()
        """Time passed so far: `advance` adds to it, so P1D then P1D reaches a 2-day timer."""
        self.began = time.monotonic()
        steps = [
            i for flow in tasks.flat_flows(workflow) for st in flow["stages"]
            for i in steps_in(st["tasks"])
        ]  # fmt: skip
        self.connectors = {i["id"]: i for i in steps if "integration" in i or "start_case" in i}
        """The steps a worker runs: a connector's, and one that opens another flow's case."""
        own = tasks._flow(workflow, flow_key) or {"stages": []}
        self.waited = {
            e
            for st in own["stages"]
            for i in steps_in(st["tasks"])
            if (e := (i.get("wait") or {}).get("event"))
        }
        """The events some wait step of the simulated flow takes (its sub-flows' included)."""
        self.pending = [
            (st["key"], step_ref(a, workflow.get("schema_version")))
            for st in own["stages"]
            for a in after_triggers(st.get("after") or [])
            if after_step(a)
        ]
        """The step triggers (#409) whose stage hasn't started yet, or whose step (issue 548:
        `<stage>/<step>`), but for those of the step's own stage."""
        steps_of = step_gates.waiting(workflow, flow_key).items()
        inner = [(k, f"{k}/{t['id']}", t) for k, (_, ts) in steps_of for t in ts]
        self.pending += [
            (key, step_ref(a, workflow.get("schema_version")))
            for k, key, t in inner
            for a in after_triggers(t["after"])
            if after_step(a) and a["stage"] != k
        ]
        entries = [*((st["key"], st) for st in own["stages"]), *((key, t) for _, key, t in inner)]
        self.skips = {k for k, e in entries if e.get("if_not_met") in ("skip", "start")}
        """The stages and steps a failed trigger skips or starts; another waits, or rejects the
        case (issue 546): it never starts."""
        self.triggers: list[str] = []

    def fills(
        self,
        form: str,
        values: Mapping[str, Any],
        told: Mapping[str, Any],
        outcome: str | None = None,
    ) -> None:
        """The script fills `form` in (`start:<flow>`, or a step's id), and the engine is `told`
        so: its move begins. The form is kept as the client app sends it, with its button."""
        button = {} if outcome is None else {f"{form}_outcome": outcome}
        # a person is a place here (`with_places`), and an id in the form the app sends
        people = {
            k: SOMEONE for k in person_inputs(self.workflow) if isinstance(values.get(k), dict)
        }
        self.sent.append((form, {**values, **people, **button}))
        self.learns(told)
        self.begins(form, outcome)

    def learns(self, told: Mapping[str, Any]) -> None:
        """What the engine is told, whoever says it: a step, an event or a rule table; a field
        emptied is no longer known."""
        self.known = {k: v for k, v in {**self.known, **told}.items() if v is not None}

    def begins(self, step: str, *how: Any) -> None:
        """Marks a move: the step, how it was answered, and the routing values it was made with."""
        said = json.dumps([self.flow_key, step, how, self.known], sort_keys=True, default=str)
        self.now = f"{step}:{hashlib.sha256(said.encode()).hexdigest()[:16]}", step

    def done_with(self) -> None:
        if self.now[0]:
            self.passed.append(self.now[0])
            self.now = "", ""

    def wrong(self) -> str | None:
        """What a form would have refused of what the script sent: a real case never gets there, so
        the engine's trouble with it says nothing about the draft."""
        given: dict[str, Any] = {}  # what the case held by then, for the limits that read it
        for form, values in self.sent:
            plain = {k: v for k, v in values.items() if v is not None}
            given = {k: v for k, v in {**given, **values}.items() if v is not None}
            if (shape := self.release.forms.get(form)) is None:
                continue
            fields = {*shape.schema.get("properties", {}), *given}
            given = tasks.with_computed({"schema": shape.schema}, given, fields)
            if errors := submission_errors(shape.schema, plain, given=given):
                said = ", ".join(f"{e['path'].lstrip('/')}: {e['message']}" for e in errors[:3])
                return f"its form refuses what the script sends for '{form}' ({said})"
        return None

    def check_budget(self) -> None:
        if time.monotonic() - self.began > BUDGET_SECONDS:
            raise BadRequest(
                f"The simulation ran past its {BUDGET_SECONDS:.0f} s budget; use fewer steps"
            )

    async def settle(self, definitions: Sequence[str]) -> None:
        """Runs the async continuations (a stage's start, #261) until none is left, so the open
        tasks are those a person would see."""
        await self._continue(definitions)
        if self.pending:
            await self.watch_triggers()

    async def watch_triggers(self) -> None:
        """Issue 490: what each stage waiting for a step sees as it starts, read once the case is
        at rest: the other stage's state then is what a person would see."""
        names = {n for key, ref in self.pending
                 for n in (f"m_{key}", f"m_{ref.stage}", milestone_flag(ref))}  # fmt: skip
        found = await self.engine.history_variables([self.main_id], sorted(names))
        held = {v["name"]: v.get("value") for v in found}
        held |= await self._steps_begun({key for key, _ in self.pending if "/" in key})
        for key, ref in list(self.pending):
            over = held.get(f"m_{ref.stage}") in ("done", "skipped")
            if held.get(f"m_{key}") is None and (
                key in self.skips or not over or held.get(milestone_flag(ref)) == "true"
            ):
                continue
            self.pending.remove((key, ref))
            done, other = held.get(milestone_flag(ref)) == "true", held.get(f"m_{ref.stage}")
            end = "open" if done and other == "in progress" else ""
            if not done and other in ("done", "skipped"):
                end = "not_met"
            if end:
                tid = trigger_id("", key, ref.stage, ref.step, ref.outcome)
                self.triggers.append(f"{tid.removeprefix('trigger::')}:{end}")

    async def _steps_begun(self, keys: set[str]) -> dict[str, str]:
        """Issue 548: `m_<stage>/<step>` for each of these steps that is past its gate."""
        if not keys:
            return {}
        out: dict[str, str] = {}
        for call in await self.engine.history_activities(self.main_id):
            stage = str(call["activityId"]).removeprefix("call_")
            mine = {step_gate(k.split("/")[1]): k for k in keys if k.startswith(f"{stage}/")}
            if not mine or not call.get("calledProcessInstanceId"):
                continue
            for a in await self.engine.history_activities(
                call["calledProcessInstanceId"], "intermediateConditional"
            ):
                if (key := mine.get(a["activityId"])) and a.get("endTime"):
                    out[f"m_{key}"] = "begun"
        return out

    async def _fill(self) -> bool:
        """What a collecting rule table found goes in its field, as the worker does it (issue 557);
        False when there is nothing to do."""
        if not any(t.get("into") for t in (self.workflow.get("rules") or {}).values()):
            return False
        found = await self.engine.fetch_and_lock(SOURCE, [RULE_TOPIC], 60_000, 50, self.key)
        for task in found:
            step, field, value = tasks.rule_result(self.workflow, task)
            engine_values = tasks.routing_values(
                self.release.routing_vars.get(step, []),
                {field: value},
                encode=tasks.encodes_lists(self.workflow),
                counts=tasks.count_names(self.workflow),
            )
            self.learns(engine_values)
            async with self.everywhere([task["processInstanceId"]], engine_values):
                await self.engine.complete_external(task["id"], SOURCE, engine_values)
        return bool(found)

    @contextlib.asynccontextmanager
    async def everywhere(
        self, own: Collection[str], values: Mapping[str, Any]
    ) -> AsyncIterator[one_value.Told]:
        """Every stage of the case gets the values two steps fill, as `one_value` does it."""
        both = one_value.shared(self.release.routing_vars, self.workflow)
        sent = {k: v for k, v in values.items() if k in both}
        nested, told = bool(self.workflow.get("subflows")), one_value.Told()
        for instance in own:
            await one_value.tell_case(
                self.engine, self.main_id, instance, sent, told, nested=nested
            )
        yield told
        if told.taken:
            await one_value.tell_others(self.engine, self.key, sent)
        else:
            await one_value.put_back(self.engine, told)

    async def _continue(self, definitions: Sequence[str]) -> None:
        quiet = False
        for _ in range(50):
            found = [
                j
                for d in definitions
                for j in await self.engine.jobs(
                    {
                        "processDefinitionId": d,
                        "messages": "true",
                        "executable": "true",
                        "active": "true",  # a held case's continuations wait (issue 405)
                    }
                )
            ]
            if not found and not await self._fill():
                if quiet:
                    return
                # read twice: the job executor may finish one process's job, which starts another
                # process's, between the reads of the two
                quiet = True
                continue
            quiet = False
            for job in found:
                try:
                    await self.engine.execute_job(job["id"])
                except OperatonError as e:
                    if e.locked or e.upstream_message is None:
                        continue  # the job executor took it first
                    self.jobs_failed[job["id"]] = self.jobs_failed.get(job["id"], 0) + 1
                    if self.jobs_failed[job["id"]] > 1:  # twice: it is the draft
                        raise
                except ApiError:  # gone: it was run meanwhile
                    continue
            await asyncio.sleep(0.05)

    async def held_at(self, step: str | None = None) -> bool:
        """Whether the held case is at connector step `step`: its external task is there,
        suspended. The engine hands out no suspended external task, so `open_tasks` can't list
        it (`GET /external-task/count`, ExternalTaskQueryDto.java:104,148,187 at v2.2.2)."""
        found = await self.engine.find_instances({"businessKey": self.key})
        if not found:
            return False
        ids = ",".join(i["id"] for i in found)
        params = {"processInstanceIdIn": ids, "suspended": "true"}
        if step is not None:  # None: at any connector step
            params["activityId"] = step
        return await self.engine.count("external-task", **params) > 0

    async def open_tasks(self) -> list[Json]:
        """The open tasks, then the connectors' steps (#245), which no worker runs here: the script
        answers for the other system. Locked for 1 ms, so the next call finds them again."""
        found = await self.engine.all_tasks({"processInstanceBusinessKey": self.key})
        if not self.connectors:
            return found
        topics = {
            connector_topic(s["integration"]["connector"])
            if "integration" in s
            else START_CASE_TOPIC
            for s in self.connectors.values()
        }
        waiting = await self.engine.fetch_and_lock(SOURCE, sorted(topics), 1, 50, self.key)
        return found + [
            {
                "id": t["id"],
                "taskDefinitionKey": t["activityId"],
                "name": self.connectors[t["activityId"]]["name"],
                "processInstanceId": t.get("processInstanceId"),
            }
            for t in waiting
        ]

    async def traced(self, task: Json, outcome: str | None) -> Traced:
        step = task["taskDefinitionKey"] in self.connectors  # nobody's task
        links = [] if step else await self.engine.identity_links(task["id"])
        return Traced(
            task=task["taskDefinitionKey"],
            name=task.get("name") or task["taskDefinitionKey"],
            groups=sorted({x["groupId"] for x in links if x.get("groupId")}),
            assignee=task.get("assignee"),
            outcome=outcome,
        )

    async def _doer(self, task: Json, by: Mapping[str, Any] | None) -> str:
        """The groups of whoever does the step (issue 493): `by`'s, else those of the first group it
        is offered to, else the initiator's."""
        if by is not None:
            return place_groups(by)
        links = await self.engine.identity_links(task["id"])
        if offered := sorted({x["groupId"] for x in links if x.get("groupId")}):
            return tasks.initiator_groups(offered[:1])
        return str(await self.engine.variable(self.main_id, "initiator_groups") or ",,")

    async def complete(
        self,
        task: Json,
        values: Mapping[str, Any],
        outcome: str | None,
        by: Mapping[str, Any] | None = None,
    ) -> None:
        key = task["taskDefinitionKey"]
        outcome = outcome or _first_outcome(self.workflow, key)
        sent = with_places(self.workflow, values)
        if key in self.connectors:
            names = self.release.routing_vars.get(key, [])
            encode = tasks.encodes_lists(self.workflow)
            self.fills(key, values, tasks.routing_values(names, sent, encode=encode), outcome)
            return await self.answer(task, sent, outcome)
        if outcome is not None:
            sent[f"{key}_outcome"] = outcome
        if key in doers_read(self.workflow):
            sent[did_var(key)] = await self._doer(task, by)
        names = self.release.routing_vars.get(key, [])
        engine_values = tasks.routing_values(
            [*names, f"{key}_outcome"],
            sent,
            encode=tasks.encodes_lists(self.workflow),
            counts=tasks.count_names(self.workflow),
        )
        self.fills(key, values, engine_values, outcome)
        self.done.append(await self.traced(task, outcome))
        async with self.everywhere([task["processInstanceId"]], engine_values):
            await self.engine.complete(task["id"], engine_values)

    async def answer(self, task: Json, values: Mapping[str, Any], outcome: str | None) -> None:
        """What the other system said to a connector's step: it worked, or `refused`."""
        key = task["taskDefinitionKey"]
        if "start_case" in self.connectors[key]:
            return await self.open_case(task, outcome)
        it = self.connectors[key]["integration"]
        self.done.append(await self.traced(task, outcome))
        if outcome is None:
            names = self.release.routing_vars.get(key, [])
            engine_values = tasks.routing_values(
                names, values, encode=tasks.encodes_lists(self.workflow)
            )
            async with self.everywhere([task["processInstanceId"]], engine_values):
                await self.engine.complete_external(task["id"], SOURCE, engine_values)
            return
        if outcome != "refused" or not it.get("on_error"):
            raise BadRequest(
                f"'{key}' is a connector's step: its outcome is null"
                + (" or `refused`" if it.get("on_error") else " (it has no `on_error`)")
            )
        await self.engine.external_bpmn_error(
            task["id"], SOURCE, connector_error(it["connector"]), "Refused in the simulation"
        )

    async def open_case(self, task: Json, outcome: str | None) -> None:
        """A step that opens another flow's case (#223), as the worker completes it: no case is
        opened here, the script says how it ended when the step waits for it."""
        key = task["taskDefinitionKey"]
        waits = bool(self.connectors[key]["start_case"].get("wait"))
        if outcome not in ((None, *CASE_ENDS) if waits else (None,)):
            raise BadRequest(
                f"'{key}' opens a case: its outcome is null"
                + (f" or {', '.join(f'`{e}`' for e in CASE_ENDS)}" if waits else " (no wait)")
            )
        self.done.append(await self.traced(task, outcome))
        await self.engine.complete_external(task["id"], SOURCE, {f"{key}_child": "SIM-child"})
        if waits:
            result = {f"{key}_result": outcome or "completed"}
            stage = str(task["processInstanceId"])
            if not await self.engine.correlate(child_done_message(key), stage, result):
                raise BadRequest(f"'{key}' didn't wait for the case it opened")

    async def control(
        self, kind: str, flow: Mapping[str, Any], definitions: Sequence[str]
    ) -> str | None:
        """Hold, resume or withdraw the case with production's engine steps (issue 405): why the
        engine didn't, or None. A control the flow doesn't offer is the script's mistake."""
        offered = "hold" if kind == "resume" else kind
        if case_controls.control_of(self.workflow, self.flow_key, offered) is None:  # type: ignore[arg-type]
            raise BadRequest(f"Flow '{flow['key']}' has no `{offered}` control")
        found = await self.engine.find_instances({"businessKey": self.key})
        instances = sorted(found, key=lambda i: i["id"] != self.main_id)
        if not any(i["id"] == self.main_id for i in instances):
            return "the case has already ended"
        if kind != "resume":  # as `case_controls._not_closing` refuses them
            found = await self.engine.history_variables([self.main_id], ["case_status"])
            if cases.case_status({v["name"]: v.get("value") for v in found}) == "closing":
                return CLOSING_WHY
        held = bool(instances[0].get("suspended"))
        if kind == "hold":
            if held:
                return "the case is already on hold"
            await case_controls.suspend_case(self.engine, self.key, self.main_id, instances)
            self.held, self.held_from = True, self.offset
            return None
        if kind == "resume":
            if not held:
                return "the case isn't on hold"
            if case_controls.hold_clock(self.workflow, self.flow_key) == "pause":  # issue 521
                passed = self.offset - self.held_from
                await case_controls.move_timers(self.engine, instances, passed)
            await case_controls.activate_case(self.engine, self.main_id, instances)
            self.held = False
            await self.advance(timedelta(), definitions)  # what fell due meanwhile
            return None
        await case_controls.set_suspended(self.engine, instances, False)
        self.held = False
        message = withdraw_message(self.release.process_keys[self.flow_key])
        values = case_controls.withdraw_values("Simulated", INITIATOR)
        if await self.engine.correlate(message, self.main_id, values):
            return None
        return "nothing took the withdraw"

    async def send_event(self, event: str, values: Mapping[str, Any]) -> str | None:
        """Event `event` with `values`, as `hooks.deliver` sends it: why the engine didn't take
        it, or None. One the flow has no wait for is the script's mistake."""
        found = hooks.event_def(self.workflow, event)
        if found is None or event not in self.waited:
            raise BadRequest(f"No step of the flow waits for event '{event}'")
        try:
            checked = hooks.check_values(self.workflow, found, values)
        except FormInvalid as e:
            said = "; ".join(f"{x.path}: {x.message}" for x in e.errors or [])
            raise BadRequest(f"Event '{event}': {said}") from None
        sent = tasks.event_routing(self.workflow, self.release.routing_vars, event, checked)
        message = event_message(event)
        if waiting := await self.engine.waiting_for(message, self.key):
            async with self.everywhere(waiting, sent) as told:
                told.taken = bool(await self._correlate(message, sent))
            if told.taken:
                self.learns(sent)
                self.sent.append(("", dict(checked)))
                return None
        return f"nothing waits for {event}"

    async def send_broadcast(self, flow: Mapping[str, Any], key: str, stage: str) -> str | None:
        """Broadcast `key` to this case in `stage`, as `bulk` sends it: why the engine didn't take
        it, or None."""
        found = next((b for b in flow.get("broadcasts", []) if b["key"] == key), None)
        if found is None:
            raise BadRequest(f"The flow has no broadcast '{key}'")
        if stage not in found.get("stages", []):
            said = ", ".join(found.get("stages", [])) or "none"
            raise BadRequest(f"Broadcast '{key}' doesn't go to stage '{stage}' (it goes to {said})")
        if await self._correlate(broadcast_message(flow["key"], key, stage), {}):
            return None
        return f"{key} opened nowhere: the case isn't in {stage}"

    async def _correlate(self, message: str, values: Mapping[str, Any]) -> int:
        """How many executions took `message`: a refusal (4xx) is none, as in production."""
        try:
            return await self.engine.correlate_all(message, self.key, values)
        except OperatonError as e:
            if e.upstream_status is None or e.upstream_status >= 500:
                raise
            return 0

    async def advance(self, by: timedelta, definitions: Sequence[str]) -> None:
        self.offset += by
        due = (
            (datetime.now(UTC) + self.offset)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "+0000")
        )
        for d in definitions:
            for job in await self.engine.jobs(
                {
                    "processDefinitionId": d,
                    "timers": "true",
                    "dueDates": f"lt_{due}",
                    # `execute` runs a suspended job too: a held case's timers wait, as in
                    # production (issue 405)
                    "active": "true",
                }
            ):
                await self.engine.execute_job(job["id"])
                self.timers.append(job.get("activityId") or job["id"])


def place_groups(who: Any) -> str:
    """The groups of a person at a place in the org, `{department, level, region}` (issue 498),
    maybe with the `role` they hold (issue 493)."""
    match who:
        case {"department": str(d), "level": int(n), **rest} if rest.keys() <= {"region", "role"}:
            region, role = rest.get("region"), rest.get("role")
            return tasks.initiator_groups(
                [
                    group_id(d, n),
                    *([region_group(d, n, region)] if region else []),
                    *([role_group(role)] if role else []),
                ]
            )
        case {"role": str(role)} if len(who) == 1:
            return tasks.initiator_groups([role_group(role)])
    raise BadRequest(
        'A person a rule reads is a place in the org: {"department": "finance", "level": 3},'
        ' with a "region" or a "role" if they have one'
    )


def with_places(workflow: Mapping[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """A script's values, each person a rule table reads as their groups (issue 498): the sandbox
    has no accounts, so the script names their place and the field holds a stand-in."""
    out = dict(values)
    for k in person_inputs(workflow) & values.keys():
        if values[k] in (None, ""):  # cleared: nobody's groups, as `tasks.with_groups`
            out |= {k: None, person_var(k): None}
        else:
            out |= {k: f"sim-{k}", person_var(k): place_groups(values[k])}
    return out


async def simulate(
    engine: OperatonClient,
    slug: str,
    workflow: Mapping[str, Any],
    release: Release,
    flow_key: str,
    script: Script,
) -> Trace:
    """Walks one case of `flow_key` by `script` on the sandbox; the deployment goes afterwards."""
    flow = tasks._flow(workflow, flow_key)  # its sub-flows' stages in place, as a start reads it
    if flow is None:
        raise BadRequest(f"No flow '{flow_key}'")
    groups = script.initiator_groups or _starter_groups(flow)
    recorded, way_names = with_ways(release, _gateways(workflow))
    async with deployed(engine, slug, recorded) as deployment:
        definitions = [d["id"] for d in await engine.definitions_in(deployment["id"])]
        main = await engine.definition_in(deployment["id"], release.process_keys[flow_key])
        start_key = f"start:{flow_key}"
        values = {
            **dict.fromkeys(tasks.flow_routing_names(release.routing_vars, flow)),
            **tasks.routing_values(
                release.routing_vars.get(start_key, []),
                with_places(workflow, script.start),
                encode=tasks.encodes_lists(workflow),
                counts=tasks.count_names(workflow),
            ),
            "initiator": INITIATOR,
            "initiator_groups": tasks.initiator_groups(groups),
            **tasks.initiator_up(workflow, flow, groups),
        }
        key = f"SIM-{uuid.uuid4().hex[:12]}"
        n = 0  # the script step being run, from 1 (0 = the start)
        refused: list[Refused] = []
        case = _Case(engine, workflow, release, key, "", flow_key)
        try:
            case.fills(start_key, script.start, values)
            instance = await engine.start(main["id"], business_key=key, values=values)
            case.main_id = instance["id"]
            await case.settle(definitions)
            case.done_with()
            moves = 0
            for n, step in enumerate(script.steps, 1):  # noqa: B007
                case.check_budget()
                if not (step.task or step.auto):
                    move = step.model_dump(exclude_none=True)
                    what = step.event or step.broadcast or step.control or step.advance or ""
                    case.begins(what, move, len(case.done), str(case.offset))
                if step.advance:
                    await case.advance(_duration(step.advance), definitions)
                elif step.auto:
                    held, open_now = False, []
                    while moves < MAX_STEPS and (open_now := await case.open_tasks()):
                        case.check_budget()
                        if held := bool(open_now[0].get("suspended")):
                            break
                        # a step asking for an empty field (issue 492) would ask again and again
                        ready = [t for t in open_now if not asked_field(t["taskDefinitionKey"])]
                        if not ready:
                            keys = ", ".join(t["taskDefinitionKey"] for t in open_now)
                            refused.append(Refused(step=n, why=f"{EMPTY_WHY}: {keys}"))
                            break
                        open_now = ready
                        await case.complete(open_now[0], {}, None)
                        moves += 1
                        await case.settle(definitions)
                        case.done_with()
                    # a held case's connector steps aren't handed out, so nothing looked open
                    stopped = moves >= MAX_STEPS
                    if held or (
                        case.held and not open_now and not stopped and await case.held_at()
                    ):
                        refused.append(Refused(step=n, why=HELD_WHY))
                    continue
                elif step.control:
                    if why := await case.control(step.control, flow, definitions):
                        refused.append(Refused(step=n, why=why))
                elif step.event:
                    if why := await case.send_event(step.event, step.values):
                        refused.append(Refused(step=n, why=why))
                elif step.broadcast and step.stage:
                    if why := await case.send_broadcast(flow, step.broadcast, step.stage):
                        refused.append(Refused(step=n, why=why))
                elif step.task:
                    matching = [
                        t for t in await case.open_tasks() if t["taskDefinitionKey"] == step.task
                    ]
                    # the engine hands out no suspended external task: a held case's connector
                    # step isn't among the open ones
                    held_connector = (
                        not matching
                        and step.task in case.connectors
                        and await case.held_at(step.task)
                    )
                    if not matching and not held_connector:
                        open_ids = [t["taskDefinitionKey"] for t in await case.open_tasks()]
                        raise BadRequest(
                            f"'{step.task}' isn't open (step {n}); open: "
                            + (", ".join(open_ids) or "nothing")
                        )
                    if not matching or matching[0].get("suspended"):  # as tasks.py refuses it
                        refused.append(Refused(step=n, why=HELD_WHY))
                    else:
                        await case.complete(matching[0], step.values, step.outcome, step.by)
                        moves += 1
                await case.settle(definitions)
                case.done_with()
                if moves >= MAX_STEPS:
                    break
            open_tasks = [await case.traced(t, None) for t in await case.open_tasks()]
            names = ["case_status", *(f"m_{st['key']}" for st in flow["stages"])]
            found = {
                v["name"]: v.get("value")
                for v in await engine.history_variables([instance["id"]], names)
            }
            n = 0  # the reads below are no step's
            path, activities, ended, broadcasts = await _path(
                engine, key, release.process_keys[flow_key]
            )
            ways = await _ways(engine, key, way_names)
        except OperatonError as e:
            away = e.upstream_status is None or e.upstream_status in (502, 503, 504)
            if away or (e.upstream_message is None and (e.upstream_status or 0) >= 500):
                raise  # the sandbox itself, or what is before it, didn't answer: a 502, and not
                # the draft's fault. The engine says why when it fails
            where = f"step {n}" if n else "the start or the final reads"
            why = e.upstream_message or e.op
            said = f"The process engine failed at {where}: {why}"
            mark, at = case.now
            if not mark or e.upstream_type == "InvalidRequestException":  # a read, or a bad value
                raise BadRequest(said) from None
            if wrong := case.wrong():
                raise BadRequest(f"{said}. The script is wrong, not the draft: {wrong}") from None
            raise EngineFailed(said, at=mark, step=at, why=why, passed=case.passed) from None
        status = found.get("case_status")
        stages = {
            st["key"]: found[f"m_{st['key']}"]
            for st in flow["stages"]
            if found.get(f"m_{st['key']}")
        }
        return Trace(
            steps=case.done,
            timers=case.timers,
            open_tasks=open_tasks,
            case_status=status,
            stages=stages,
            path=path,
            activities=activities,
            refused=refused,
            ended=ended,
            broadcasts=broadcasts,
            ways=ways,
            triggers=case.triggers,
            passed=case.passed,
        )


async def _ways(engine: OperatonClient, key: str, names: list[str]) -> list[str]:
    """The ways of `with_ways` the case took, in the draft's order."""
    if not names:
        return []
    ids = [i["id"] for i in await engine.history_instances(key)]
    took = {v["name"] for v in await engine.history_variables(ids, names)}
    return [":".join(n.removeprefix(WAY).rsplit("__", 1)) for n in names if n in took]


def _starter_groups(flow: Mapping[str, Any]) -> list[str]:
    for p in flow["start"]["performers"]:
        if "department" in p:
            return [f"{p['department']}__L{p['level']}"]
    return []


PATH_KINDS = (
    "userTask",
    "businessRuleTask",
    "exclusiveGateway",
    "parallelGateway",
    "callActivity",
    "serviceTask",  # a connector's step, or one that opens a case
)
WAIT_KINDS = ("intermediateTimer", "intermediateMessageCatch")
"""A wait step's event (#354): in the activity ids, not the named path."""
START_KINDS = ("conditionalStartEvent", "messageStartEvent")
"""A watch's start and a broadcast's (issue 391): in the activity ids too."""


async def _path(
    engine: OperatonClient, key: str, process_key: str
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Every activity of the case and its stages, by start time: named, then by id (waits and
    event subprocess starts too); the wait events that ended uncancelled (a timer fired, an event
    received); and each broadcast's start, as `<key>:<stage>` by the stage process it ran in."""
    acts: list[Json] = []
    others: list[Json] = []
    broadcasts: list[str] = []
    stage_of = f"{process_key}__"
    for inst in await engine.history_instances(key):
        for kind in PATH_KINDS:
            acts += await engine.history_activities(inst["id"], kind)
        for kind in (*WAIT_KINDS, *START_KINDS):
            found = await engine.history_activities(inst["id"], kind)
            others += found
            if kind != "messageStartEvent":
                continue
            stage = (inst.get("processDefinitionKey") or "").removeprefix(stage_of)
            for a in found:
                bc = (a.get("activityId") or "").removeprefix(BROADCAST_PREFIX)
                if bc != a.get("activityId") and bc.endswith("__start"):
                    broadcasts.append(f"{bc.removesuffix('__start')}:{stage}")
    acts.sort(key=lambda a: (a.get("startTime") or "", a.get("id") or ""))
    ids = list(dict.fromkeys(a["activityId"] for a in [*acts, *others] if a.get("activityId")))
    ended = list(
        dict.fromkeys(
            a["activityId"]
            for a in others
            if a.get("activityType") in WAIT_KINDS
            and a.get("endTime")
            and not a.get("canceled")
            and a.get("activityId")
        )
    )
    return (
        [a.get("activityName") or a["activityId"] for a in acts],
        ids,
        ended,
        list(dict.fromkeys(broadcasts)),
    )


# --- rule tables (issue 228) ---------------------------------------------------------------------


async def test_rule(
    engine: OperatonClient,
    slug: str,
    release: Release,
    rule: str,
    values: Mapping[str, Any],
    people: Collection[str] = (),
    table: Mapping[str, Any] | None = None,
) -> Json:
    """Rule table `rule` of `release` (`table` in the draft), deployed to the sandbox and evaluated
    over REST on `values` (its inputs by field key, as forms hold them; those in `people` as places
    in the org): `{row, outputs}`, `row` counting from 1 and null when no row matched (`outputs` is
    then empty). A table that collects (issue 557): `{rows, result}`, every row that matched as
    `{row, outputs}` and the value its field gets."""
    from zm_compiler.dmn import ROW, decision_key  # only this call needs the compiler's names

    plain = {
        person_var(k) if k in people else k: place_groups(v)
        if k in people and v is not None
        else engine_value(v)
        for k, v in values.items()
    }
    async with deployed(engine, slug, release) as deployment:
        found = await engine.evaluate_decision(
            await engine.decision_id(deployment["id"], decision_key(slug, rule)), plain
        )
    rows = [{k: v.get("value") for k, v in row.items()} for row in found]
    matched = [{"row": outputs.pop(ROW, None), "outputs": outputs} for outputs in rows]
    if table and table.get("into"):
        return {"rows": matched, "result": collected(table, [m["row"] for m in matched])}
    return matched[0] if matched else {"row": None, "outputs": {}}


# --- explain -------------------------------------------------------------------------------------


def _items(
    items: Sequence[Json],
    fields: Mapping[str, Any],
    names: Mapping[str, str],
    pad: str,
    steps: Mapping[str, str] = {},  # noqa: B006
    version: int = policy.ALLOW_SELF_FROM,
) -> list[str]:
    """`steps`: task id → name; `version`: the document's schema version."""
    out: list[str] = []
    for item in items:
        if "lanes" in item:
            out.append(f"{pad}- At once, then wait for all:")
            for i, lane in enumerate(item["lanes"], 1):
                out.append(f"{pad}  - Lane {i}:")
                out += _items(lane, fields, names, pad + "    ", steps, version)
        elif "branches" in item:
            how = "every branch that holds" if item.get("mode") == "all" else "the first that holds"
            out.append(f"{pad}- {item['name']} ({how}):")
            for b in item["branches"]:
                when = rule_words(b["when"], fields, names, steps)
                out.append(f"{pad}  - {b['label']}, if {when}:")
                out += _items(b["steps"], fields, names, pad + "    ", steps, version)
            other = item.get("otherwise") or []
            out.append(f"{pad}  - Otherwise:" + ("" if other else " go on"))
            out += _items(other, fields, names, pad + "    ", steps, version)
        elif "parallel" in item:
            out.append(f"{pad}- At once: " + ", ".join(t["name"] for t in item["parallel"]))
        elif "rule" in item:  # issue 228: the engine looks the case up in a rule table
            out.append(f"{pad}- {item['name']}: looks the case up in rule table {item['rule']}")
        elif "for_each" in item:  # issue 218: every item at once, then wait for all
            key = item["for_each"]
            label = (fields.get(key) or {}).get("label") or key
            until = item.get("until")  # issue 262; a draft isn't checked here
            stop = rule_words(until, fields, names, steps) if until else ""
            if item.get("order") == "sequential":
                how = "one at a time, in order" + (f", stopping once {stop}" if stop else "")
            elif stop:
                how = f"at once, until {stop} (the items still open end)"
            else:
                how = "at once, then wait for all"
            out.append(f"{pad}- For each item of {label}, {how}:")
            out += _items(item["steps"], fields, names, pad + "  ", steps, version)
        elif "wait" in item:  # issue 220: a timer
            w = item["wait"]
            if "until" in w:
                when = f"until {(fields.get(w['until']) or {}).get('label') or w['until']}"
            elif "event" in w:  # issue 244: a webhook or "Mark received"
                when = f"for the event {w['event']} from outside"
                if w.get("timeout"):
                    on = w["on_timeout"]
                    then = (
                        "a follow-up task each time, while it still waits for the event"
                        if on == "remind"
                        else "the case closes"
                        if on == "close_case"
                        else f"goes to {steps.get(on['to'], on['to'])}"
                    )
                    when += f", whichever comes first: it or {w['timeout']}, then {then}"
            else:
                when = f"for {w['after']}"
            out.append(f"{pad}- {item['name']}: waits {when}")
        elif "start_case" in item:  # #223: no performer, the worker opens the case
            sc = item["start_case"]
            wait = ", and waits until it ends" if sc.get("wait") else ""
            out.append(f"{pad}- {item['name']}: opens a {sc['flow']} case{wait}")
        elif "integration" in item:  # #245: the worker runs it
            out.append(f"{pad}- {item['name']}: {_connector(item['integration'], fields, steps)}")
        else:
            out += _task(item, fields, names, pad, steps, version)
    return out


def _connector(it: Json, fields: Mapping[str, Any], steps: Mapping[str, str]) -> str:
    """`sends data to erp from Rent, City and fills Vendor code; if it is refused, goes to Fix
    it`."""

    def labels(keys: Iterable[str]) -> str:
        return ", ".join((fields.get(k) or {}).get("label") or k for k in dict.fromkeys(keys))

    sent = labels(f for v in it["inputs"].values() for f in input_fields(v))
    filled = labels((it.get("outputs") or {}).values())
    does = {
        "email": "sends an e-mail",
        "pdf_letter": "writes a PDF letter",
        "gstin_verify": f"checks the GSTIN with {it.get('connection')}",
        "pan_verify": f"checks the PAN with {it.get('connection')}",
        "penny_drop": f"checks the bank account with {it.get('connection')}",
    }.get(it["connector"])
    out = does or f"sends data to {it.get('connection')}"
    out += f" from {sent}" if sent else ""
    out += f" and fills {filled}" if filled else ""
    on = (it.get("on_error") or {}).get("to")
    return out + (f"; if it is refused, goes to {steps.get(on, on)}" if on else "")


AT_STAGE_END = {
    None: "it may be done until the case ends",
    "stay_open": "it may be done until the case ends",
    "close": "it closes when the stage ends",
    "move_to_case": "the case completes only once it is done",
}


def _task(
    t: Json,
    fields: Mapping[str, Any],
    names: Mapping[str, str],
    pad: str,
    steps: Mapping[str, str] = {},  # noqa: B006
    version: int = policy.ALLOW_SELF_FROM,
) -> list[str]:
    out = [f"{pad}- {t['name']}: {who_words(t['performer'], fields, names)}"]
    if apart := t.get("not_done_by"):  # issue 504
        out.append(f"{pad}  not by whoever did {', '.join(steps.get(k, k) for k in apart)}")
    if t.get("after"):  # issue 548
        how = t.get("if_not_met")
        fails = f" (if that can't happen: {_not_met(how, t['name'])})" if how else ""
        out.append(f"{pad}  waits for {', '.join(map(after_words, t['after']))}{fails}")
    if key := t.get("documents_from"):  # issue 557
        label = (fields.get(key) or {}).get("label") or key
        out.append(f"{pad}  asks only for the documents named in {label}")
    if t.get("skip_if"):
        out.append(f"{pad}  skipped if {rule_words(t['skip_if'], fields, names, steps)}")
    if not t.get("holds_stage", True):  # issue 507
        out.append(f"{pad}  doesn't hold the stage: {AT_STAGE_END[t.get('at_stage_end')]}")

    def goes(to: Any) -> str:
        return {
            None: "goes on",
            "@reject": "rejects the case",
            "@close": "closes the case",
            "@end": "ends the stage",
        }.get(to, f"goes to {steps.get(to, to)}")

    for o in t.get("outcomes") or []:
        mine = [r for r in t.get("route") or [] if r.get("outcome") == o["id"]]  # issue 496
        for r in mine:
            when = rule_words(r["when"], fields, names, steps)
            out.append(f"{pad}  [{o['label']}] if {when}: {goes(r['to'])}")
        out.append(f"{pad}  [{o['label']}] {'otherwise ' if mine else ''}{goes(o.get('to'))}")
    for r in t.get("route") or [] if not t.get("outcomes") else []:
        when = rule_words(r["when"], fields, names, steps)
        out.append(f"{pad}  if {when}: {goes(r['to'])}")
    approval = t.get("approval")
    if approval:
        approvers = []
        for link in approval["chain"]:
            words = approver_words(link, fields, names)
            mode = link.get("mode", "one")
            # issue 218; a draft isn't checked here, so a count may be missing
            of, k = link.get("of", "?"), link.get("k", "?")
            if mode == "all":
                words += f" (all {of} of them, each a different person)"
            elif mode == "at_least":
                words += f" ({k} of {of}, each a different person)"
            if mode in ("all", "at_least") and (of == "?" or (mode == "at_least" and k == "?")):
                words += " (its count is missing)"
            if link.get("when"):
                words += f" (only if {rule_words(link['when'], fields, names, steps)})"
            if link.get("name"):  # issue 505
                words += f", as '{link['name']}'"
            if link.get("form"):
                words += f", filling in form {link['form']}"
            approvers.append(words)
        self_ok = "" if policy.allows_self(approval, version) else "; not by whoever submitted it"
        if to := approval.get("if_all_barred"):  # issue 503
            self_ok += "; if that leaves nobody, " + (
                f"{who_words(to, fields, names)} approves"
                if isinstance(to, dict)
                else "they may approve with a reason"
            )
        on_reject = policy.on_reject(approval, version)
        if not approval.get("allow_reject", True):
            pass
        elif on_reject == "reject_case":
            self_ok += "; a reject rejects the case"
        elif on_reject == "end_stage":
            self_ok += "; a reject ends only this stage"
        elif isinstance(on_reject, dict):
            self_ok += f"; a reject sends it back to {steps.get(on_reject['to'], on_reject['to'])}"
        out.append(f"{pad}  then approved by: {' → '.join(approvers)}{self_ok}")
    return out


COLLECTS = {
    "collect": "the list of what is given by",
    "sum": "the sum of",
    "highest": "the highest of",
    "lowest": "the lowest of",
    "count": "the number of",
}


def explain(workflow: Mapping[str, Any], flow_key: str) -> str:
    """The flow in plain words: who starts it, each stage (and what it waits for), each step and
    who does it, every condition, approvals, SLAs and exits."""
    flow = next((f for f in workflow["flows"] if f["key"] == flow_key), None)
    if flow is None:
        raise BadRequest(f"No flow '{flow_key}'")
    fields = workflow.get("fields", {})
    names = {d["key"]: d["name"] for d in workflow["org"]["departments"]}
    version = workflow.get("schema_version") or policy.ALLOW_SELF_FROM
    stages = flat_stages(workflow, flow)
    steps = {t["id"]: t["name"] for st in stages for t in steps_in(stage_steps(st))}
    starters = ", ".join(who_words(p, fields, names) for p in flow["start"]["performers"])
    lines = [f"{flow['name']}: started by {starters}."]
    for kind, verb in (
        ("withdraw", "withdrawn"),
        ("hold", "put on hold and resumed"),
        ("close", "closed"),
    ):
        control = (flow.get("controls") or {}).get(kind)
        if control:  # issue 220
            who = ", ".join(who_words(p, fields, names) for p in control["who"])
            asks = control.get("reason_required") or kind == "close"  # a close always asks
            why = " with a reason" if asks else ""
            if kind == "hold":
                runs = case_controls.hold_clock(workflow, flow["key"]) == "keep_running"
                why = f"; its deadlines {'keep running' if runs else 'wait'} meanwhile"
            lines.append(f"A case may be {verb} by {who}{why}.")
    delete = (flow.get("controls") or {}).get("delete")
    if delete:  # issue 556
        who = ", ".join(who_words(p, fields, names) for p in delete["who"])
        lines.append(
            f"A case in Junk may be deleted for good by {who}, once another of them agrees."
        )
    for r in flow.get("unique") or []:  # #481
        what = " + ".join((fields.get(f) or {}).get("label") or f for f in r["fields"])
        others = f", {', '.join(r['across'])} cases included" if r.get("across") else ""
        then = "refused" if r.get("on_clash") != "warn" else "allowed once an approver accepts it"
        lines.append(f"No two cases may have the same {what}{others}: a second one is {then}.")
    lines += _step_policy(flow, stages, fields, names, steps)
    if (shown := flow.get("taken_visible_to")) is not None:  # issue 500
        told = {"previous_holder": "whoever held it before", "group": "the people it is offered to"}
        whom = " and ".join(told[k] for k in shown) or "nobody"
        lines.append(f'"Taken by <name>" on a step someone else has is shown to {whom}.')
    lines += _start_rules(flow, stages, fields, names, steps)
    waits = triggers.entries(workflow, flow)
    uses = {e["key"]: e for e in flow["stages"] if "use" in e}
    for st in stages:
        after = waits[st["key"]]
        head = f"Stage {st['name']} ({names.get(st['department'], st['department'])})"
        head += "" if after else ", from the start"
        if st.get("sla_days"):
            working = "working " if st.get("sla_count") == "working" else ""
            head += f", due in {st['sla_days']} {working}days"
        if st.get("run_if"):
            how = st.get("if_not_met") if after else None  # issue 483
            other = (
                _not_met(how, st["name"]) if how == "wait" or isinstance(how, dict) else "skipped"
            )
            head += f", only if {rule_words(st['run_if'], fields, names)} (else {other})"
        lines.append(head + ":")
        if after:  # issue 549
            said = triggers.sentence(workflow, flow, st["name"], after)
            use = {} if st.get("after") else uses.get(st["via"], {})
            if how := (use or st).get("if_not_met"):  # issue 546
                said += f" {triggers.unless(after)}, {_not_met(how, st['name'])}."
            lines.append(f"  {said}")
        lines += _items(st["tasks"], fields, names, "  ", steps, version)
        for i in steps_in(st["tasks"]):  # issue 498
            table = workflow.get("rules", {}).get(i.get("rule")) or {}
            into = table.get("into")
            if into:  # issue 557
                label = (fields.get(into) or {}).get("label") or into
                what = COLLECTS.get(table["hit"], table["hit"])
                lines.append(f"  {label} gets {what} every row of {i['rule']} that matches.")
            if ask := table.get("ask"):
                who = who_words(ask, fields, names)
                gives = "it" if into else "its outputs"
                lines.append(f"  When no row of {i['rule']} matches, {who} gives {gives}.")
        for w in st.get("watch") or []:
            lines += _watch(w, fields, names, "  ", steps, version)
        if st.get("cleanup"):  # issue 247
            lines.append("  If the case closes or is withdrawn after this stage, first clean up:")
            for t in st["cleanup"]:
                lines += _task(t, fields, names, "    ", steps, version)
                if undoes := t.get("undoes"):  # issue 525
                    done = steps.get(undoes, undoes)
                    lines.append(f"      only once '{done}' was done, even before the stage ends")
    for w in flow.get("watch") or []:
        lines += _watch(w, fields, names, "", steps, version)
    return "\n".join(lines)


def _not_met(how: str | Mapping[str, Any], name: str) -> str:
    """The `if_not_met` of the stage (issue 546) or step (issue 548) `name`, in words."""
    if isinstance(how, Mapping):
        return f'the case is rejected, "{how["reason"]}"'
    return {
        "skip": f"{name} is skipped",
        "start": f"{name} starts anyway",
        "wait": f"{name} waits until someone starts it",
    }[how]


def _step_policy(
    flow: Mapping[str, Any],
    stages: Sequence[Json],
    fields: Mapping[str, Any],
    names: Mapping[str, str],
    steps: Mapping[str, str],
) -> list[str]:
    """Issue 501: who may see and take over a step that isn't theirs, in words, when it is set."""
    policy = flow.get("reassign")
    if not policy:
        return []

    def who(by: Any) -> str:
        if not isinstance(by, list):
            above = "above" if by == "level_above" else "at or above"
            return f"reassigned by the stage's department {above} the step's level"
        found = []
        for p in by:  # a department entry admits that level or above
            words = who_words({**p, "or_above": True} if "department" in p else p, fields, names)
            if p.get("when") is not None:
                words += f" (if {rule_words(p['when'], fields, names)})"
            found.append(words)
        return f"seen, taken and reassigned only by {' or '.join(found) or 'nobody'}"

    stage_names = {s["key"]: s["name"] for s in stages}
    out = [f"A step that isn't one's own is {who(policy.get('by', 'level_above'))}."]
    if policy.get("holder"):
        out.append("Whoever holds a step may give it to others who could do it.")
    for x in policy.get("exceptions") or []:
        what = {"approvals": "approvals", "work": "work"}.get(x.get("only") or "", "steps")
        if x.get("step"):
            what += f" of {steps.get(x['step'], x['step'])}"
        elif x.get("stage"):
            what += f" of stage {stage_names.get(x['stage'], x['stage'])}"
        out.append(f"- Except the {what}: {who(x['by'])}.")
    return out


def _start_rules(
    flow: Mapping[str, Any],
    stages: Sequence[Json],
    fields: Mapping[str, Any],
    names: Mapping[str, str],
    steps: Mapping[str, str],
) -> list[str]:
    """Issue 394: each start rule in words: what it opens, who may use it, when, and while
    what is pending."""
    rules = flow.get("start_rules") or []
    if not rules:
        return []
    by_key = {st["key"]: st for st in stages}

    def stage_name(key: str) -> str:
        return (by_key.get(key) or {}).get("name") or key

    def who(p: Mapping[str, Any]) -> str:  # a department entry admits that level or above
        return who_words({**p, "or_above": True} if "department" in p else p, fields, names)

    out = ["Out of the normal order, on one case:"]
    for r in rules:
        opens = r.get("opens") or {}
        if "stage" in opens:
            st = by_key.get(opens["stage"]) or {}
            before = [stage_name(a) if isinstance(a, str) else after_words(a)
                      for a in st.get("after") or []]  # fmt: skip
            end, it = ("ends", "it ends") if len(before) == 1 else ("end", "they end")
            what = f"starts stage {stage_name(opens['stage'])} before {' and '.join(before)} {end}"
            what += f" (once only: it doesn't start again when {it})"
        else:
            b = next(
                (x for x in flow.get("broadcasts") or [] if x["key"] == opens.get("step")), None
            )
            if b is None:
                what = f"opens the step {opens.get('step')}"
            else:
                where = ", ".join(stage_name(k) for k in b["stages"])
                how = "in each of" if r.get("where") == "each" else "in the first running of"
                what = f"opens the step {b['step'].get('name', b['key'])} {how} {where}"
            n = r.get("max_open") or 1
            what += f", at most {n} open at once"
        by = " or ".join(who(p) for p in r.get("who") or [])
        by += ", or a client admin" if r.get("admins", True) else " (not client admins)"
        line = f"- {r['label']}: {what}; by {by}"
        if r.get("when"):
            line += f"; only if {rule_words(r['when'], fields, names, steps)}"
        if r.get("while_pending"):
            pending = " or ".join(steps.get(t, t) for t in r["while_pending"])
            line += f"; only while {pending} is pending"
        out.append(line + ".")
    return out


def _watch(
    w: Json,
    fields: Mapping[str, Any],
    names: Mapping[str, str],
    pad: str,
    steps: Mapping[str, str],
    version: int,
) -> list[str]:
    """A watch rule (issue 249) in words: when it fires, and what it does."""
    how = "each time" if w.get("repeat") else "the first time"
    head = f"{pad}- Watch {w['key']}: {how} {rule_words(w['when'], fields, names)} mid-stage"
    then = w["then"]
    if then.get("close_case"):  # #392: exit criteria
        return [f"{head}, closes the case (the stage's open steps are cancelled)"]
    if then.get("end_stage"):
        return [f"{head}, ends this stage with the result rejected"]
    if then.get("add_step"):  # `add_step: null` is none
        return [
            f"{head}, opens at once:",
            *_task(then["add_step"], fields, names, pad + "  ", steps, version),
        ]
    who = [
        "the initiator" if n["to"] == "initiator" else who_words(n["to"], fields, names)
        for n in then.get("notify") or []
    ]
    return [f"{head}, notifies {', '.join(who)}"]
