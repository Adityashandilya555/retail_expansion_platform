"""Thin typed client for the Operaton REST endpoints the platform uses (#21).

One instance per client (`zm_api.context`), on that client's `/engine-rest` base URL as its
service account. Every call logs `op`, `status` and `ms`, with Operaton's message in the log only.

How Operaton's answers map (verified at v2.1.5: exception/ExceptionHandlerHelper.java:114-127, read
from GitHub at the tag, and probed against the operaton/operaton:2.1.5 image):
- 404, and a 500 saying the task/user doesn't exist → our 404. Operaton answers an unknown task
  on `claim`/`complete` (and an unknown user on `add_member`) with 500 `NullValueException` /
  `RestException` "Cannot find task with id …" / "No user found with id …", not 404.
- 400 (`BadUserRequestException`, e.g. a variable of the wrong type) → our 400.
- anything else (other 4xx such as 401, 5xx, timeout, connection, a non-JSON answer) → 502.
  `OperatonError.upstream_type` keeps the engine's exception type, e.g.
  `TaskAlreadyClaimedException` (also a 500), for callers that handle it.
"""

import asyncio
import logging
import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import quote

import httpx

from zm_api.errors import ApiError, NotFound
from zm_api.logs import request_id

Json = dict[str, Any]
_log = logging.getLogger("zm_api.operaton")
# what `TaskDto.updateTask` copies onto the task (`followUp` is TaskDto's name for followUpDate)
_TASK_FIELDS = (
    "name",
    "description",
    "assignee",
    "owner",
    "delegationState",
    "due",
    "followUp",
    "priority",
    "parentTaskId",
    "caseInstanceId",
    "tenantId",
)
_STAMP = "%Y-%m-%dT%H:%M:%S.000+0000"  # the format Operaton reads and writes
READ_AGAIN = 3
"""Times a read is asked again that met a write (`OperatonClient._call`)."""
_LOCKED = re.compile(r"ENGINE-03005|updated by another transaction concurrently")
_NOT_FOUND = re.compile(r"Cannot find \w+ with id|No \w+ found with id|execution \S+ doesn't exist")


def time_of(value: str) -> datetime:
    """An Operaton timestamp (`2026-10-18T09:00:00.000+0000`: no colon in the offset, which some
    browsers' `Date.parse` rejects) as an aware UTC datetime, so the API sends ISO 8601 with `Z`."""
    return datetime.fromisoformat(value).astimezone(UTC)


def time_or_none(value: str | None) -> datetime | None:
    return time_of(value) if value else None


def operaton_time(at: datetime) -> str:
    """A time as Operaton's query parameters read it (`2026-10-18T09:00:00.000+0000`)."""
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def _fault(kind: str | None, status: int | None, code: int | None) -> str:
    said = [kind or "no type", f"answered {status}"] if status is not None else ["no answer"]
    return ", ".join(said + ([f"code {code}"] if code is not None else []))


class OperatonError(ApiError):
    """Operaton refused or failed: 400 when it rejected the values, else 502.
    `upstream_status` is None when it was unreachable or didn't answer JSON."""

    def __init__(
        self,
        op: str,
        upstream_status: int | None,
        upstream_type: str | None,
        details: dict[str, Any] | None = None,
    ) -> None:
        rejected = upstream_status == 400
        super().__init__(
            "The process engine rejected the values"
            if rejected
            else "The process engine could not handle the request"
        )
        self.status = 400 if rejected else 502
        self.op, self.upstream_status, self.upstream_type = op, upstream_status, upstream_type
        # a refused deployment's parse report: {resource: {errors: [{message, elementIds, …}]}}
        # (engine-rest ParseExceptionDto); None for every other failure
        self.details = details
        self.upstream_message: str | None = None
        """What the engine said (`message`), set where the answer was read; for callers that show
        it to a person (a refused repair, #243). It can quote what someone typed, so a log line
        has `fault` instead (issue 703)."""
        self.upstream_code: int | None = None
        """The engine's error `code`, set with the message: a RestException's is its cause's
        (rest/exception/ExceptionHandlerHelper.java:58-72 at v2.2.2)."""

    @property
    def fault(self) -> str:
        """What a log line says of it: its type, status and code, never the engine's own words."""
        return _fault(self.upstream_type, self.upstream_status, self.upstream_code)

    @property
    def locked(self) -> bool:
        """Lost an optimistic lock: another transaction changed the same rows. Task complete
        rethrows it as a RestException (sub/task/impl/TaskResourceImpl.java:130-132 at v2.2.2),
        so the type alone misses it; the code survives (OPTIMISTIC_LOCKING is 1,
        impl/errorcode/BuiltinExceptionCode.java:36 at v2.2.2)."""
        return self.upstream_type == "OptimisticLockingException" or self.upstream_code == 1


def variables(values: Mapping[str, Any]) -> dict[str, Json]:
    """Plain values → typed Operaton variables. Only routing values go to the engine (D5): an
    untyped object or list would become a Java-serialized Map, which Operaton Run refuses
    (dto/VariableValueDto.java:82-86 at v2.1.5)."""
    out: dict[str, Json] = {}
    for name, value in values.items():
        if value is None:
            out[name] = {"value": None, "type": "Null"}
        elif isinstance(value, bool):
            out[name] = {"value": value, "type": "Boolean"}
        elif isinstance(value, int):
            out[name] = {"value": value, "type": "Long"}
        elif isinstance(value, float):
            out[name] = {"value": value, "type": "Double"}
        elif isinstance(value, str):
            out[name] = {"value": value, "type": "String"}
        else:
            raise TypeError(f"{name}: only strings, numbers, booleans and null go to Operaton (D5)")
    return out


def _id(value: str) -> str:
    return quote(value, safe="")


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return None


class OperatonClient:
    def __init__(
        self,
        base_url: str,
        *,
        auth: tuple[str, str],
        client: str,
        timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.client = client
        self.http = httpx.AsyncClient(
            base_url=base_url,
            auth=auth,
            timeout=timeout,
            headers={"Accept": "application/json"},  # GET /task/{id} answers 406 to other types
            transport=transport,
        )

    @property
    def base_url(self) -> httpx.URL:
        return self.http.base_url

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _call(self, op: str, method: str, path: str, **kwargs: Any) -> Any:
        """The parsed JSON answer, or None for an empty one (204). A read that met a write of the
        same case, which the engine answers with a 500, is asked again."""
        for _ in range(READ_AGAIN if method == "GET" else 0):
            try:
                return await self._ask(op, method, path, **kwargs)
            except OperatonError as e:
                if e.upstream_type != "OptimisticLockingException":
                    raise
        return await self._ask(op, method, path, **kwargs)

    async def _ask(self, op: str, method: str, path: str, **kwargs: Any) -> Any:
        start, status, error = time.perf_counter(), None, None
        try:
            response = await self.http.request(method, path, **kwargs)
            status = response.status_code
            if status >= 400:
                body = _json(response)
                upstream = body if isinstance(body, dict) else {}
                kind, message = upstream.get("type"), str(upstream.get("message") or "")
                code = upstream.get("code") if isinstance(upstream.get("code"), int) else None
                error = _fault(kind, status, code)  # its words may quote a value (issue 703)
                # a job that fails is a 404 as well (JobResourceImpl.executeJob), with its reason
                failed = op == "execute_job" and message and not _NOT_FOUND.search(message)
                if (status == 404 and not failed) or (status == 500 and _NOT_FOUND.search(message)):
                    raise NotFound("Not found")
                details = upstream.get("details")
                refused = OperatonError(
                    op, status, kind, details if isinstance(details, dict) else None
                )
                refused.upstream_message = message or None
                refused.upstream_code = code
                if failed and _LOCKED.search(message):  # its type and code are lost on the way
                    refused.upstream_type = "OptimisticLockingException"
                raise refused
            if not response.content:
                return None
            try:
                return response.json()
            except ValueError:
                error = "answer is not JSON"
                raise OperatonError(op, None, None) from None
        except httpx.HTTPError as exc:
            error = repr(exc)
            raise OperatonError(op, None, None) from exc
        finally:
            _log.log(
                logging.WARNING if error else logging.INFO,
                "operaton",
                extra={
                    "client": self.client,
                    "request_id": request_id.get(),
                    "op": op,
                    "status": status,
                    "ms": round((time.perf_counter() - start) * 1000, 1),
                    "error": error,
                },
            )

    # Repository
    async def deploy(
        self,
        name: str,
        files: Mapping[str, bytes],
        *,
        source: str = "zm-platform",
        changed_only: bool = False,
    ) -> Json:
        """`POST /deployment/create` with duplicate filtering against the latest deployment of the
        same name and source. If nothing changed, Operaton returns that existing deployment; if
        anything changed, `changed_only=False` redeploys every resource, which call activities
        bound with `calledElementBinding="deployment"` need (DeployCmd.java:207-263)."""
        data = {
            "deployment-name": name,
            "deployment-source": source,
            "enable-duplicate-filtering": "true",
            "deploy-changed-only": "true" if changed_only else "false",
        }
        # one part per resource, named after it: the engine keys parts by name
        multipart = [(filename, (filename, content)) for filename, content in files.items()]
        return await self._call("deploy", "POST", "deployment/create", data=data, files=multipart)

    async def delete_deployment(self, deployment_id: str) -> None:
        """`DELETE /deployment/{id}?cascade=true`: the deployment, its instances and history."""
        path = f"deployment/{_id(deployment_id)}"
        await self._call("delete_deployment", "DELETE", path, params={"cascade": "true"})

    async def deployments_before(self, source: str, before: datetime) -> list[Json]:
        """`GET /deployment?source=..&before=..`: the deployments of one source made before
        `before` (Operaton's date format: `2013-01-23T13:42:42.000+0000`)."""
        stamp = before.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000+0000")
        params = {"source": source, "before": stamp, "maxResults": 100}
        return await self._call("deployments_before", "GET", "deployment", params=params)

    async def jobs(self, query: Mapping[str, Any]) -> list[Json]:
        """`GET /job` (JobQueryDto), e.g. `processDefinitionId`, `timers`, `executable`."""
        return await self._call("jobs", "GET", "job", params=dict(query))

    async def execute_job(self, job_id: str) -> None:
        """`POST /job/{id}/execute`: runs it now, due or not (a timer, an async continuation)."""
        await self._call("execute_job", "POST", f"job/{_id(job_id)}/execute")

    async def recalculate_due(self, job_id: str, *, from_creation: bool = False) -> None:
        """`POST /job/{id}/duedate/recalculate`: a timer's due date from its expression again
        after the variable it reads changed; a duration counts as of now, or `from_creation`, as
        of when the timer was made."""
        params = {"creationDateBased": "true" if from_creation else "false"}
        await self._call(
            "recalculate_due", "POST", f"job/{_id(job_id)}/duedate/recalculate", params=params
        )

    async def all_jobs(self, query: Mapping[str, Any], *, page: int = 200) -> list[Json]:
        """Every job `query` matches (`GET /job`, JobQueryDto), `page` at a time."""
        out: list[Json] = []
        while True:
            params = {**query, "firstResult": len(out), "maxResults": page}
            found = await self._call("jobs", "GET", "job", params=params)
            out += found
            if len(found) < page:
                return out

    async def job_definition(self, definition_id: str) -> Json:
        """`GET /job-definition/{id}`: its `activityId` and `jobConfiguration` (a timer's is
        its type and text, e.g. `DURATION: P2D`, BpmnParse.java:3630 at v2.2.2)."""
        path = f"job-definition/{_id(definition_id)}"
        return await self._call("job_definition", "GET", path)

    async def set_job_due(self, job_id: str, at: datetime) -> None:
        """`PUT /job/{id}/duedate` (JobResource, JobDuedateDto at v2.2.2): a timer fires then."""
        body = {"duedate": at.astimezone(UTC).strftime(_STAMP), "cascade": False}
        await self._call("set_job_due", "PUT", f"job/{_id(job_id)}/duedate", json=body)

    async def set_task_due(self, task_id: str, at: datetime | None) -> None:
        """The task's due date (None clears it), by `PUT /task/{id}` sending the task back with
        only `due` changed. There is no partial update, so call it within `reassign.moving`, as
        `set_follow_up`."""
        task = await self.get_task(task_id)
        body = {k: task.get(k) for k in _TASK_FIELDS}
        body["due"] = at.astimezone(UTC).strftime(_STAMP) if at else None
        await self._call("set_task_due", "PUT", f"task/{_id(task_id)}", json=body)

    async def process_definition(self, key: str) -> Json:
        """The latest version of a process definition."""
        return await self._call("process_definition", "GET", f"process-definition/key/{_id(key)}")

    async def process_definition_by_id(self, definition_id: str) -> Json:
        """One process definition, e.g. a task's `processDefinitionId`; has `deploymentId`."""
        path = f"process-definition/{_id(definition_id)}"
        return await self._call("process_definition_by_id", "GET", path)

    async def definition_in(self, deployment_id: str, key: str) -> Json:
        """The definition of `key` deployed by one deployment (a release), whatever is latest."""
        params = {"deploymentId": deployment_id, "key": key}
        found = await self._call("definition_in", "GET", "process-definition", params=params)
        if not found:
            raise NotFound("No such process in this release")
        return found[0]

    # Runtime
    async def start(
        self,
        definition_id: str,
        *,
        business_key: str | None = None,
        values: Mapping[str, Any] | None = None,
        before: list[str] | None = None,
    ) -> Json:
        """Start one exact process definition (`POST /process-definition/{id}/start`). With
        `before` (S3-59: an imported case placed at its stage), the instance starts before each of
        those activities instead of at its start event, listeners and IO mappings still running
        (ProcessDefinitionResourceImpl.java:160-167, `startInstructions`)."""
        body: Json = {"variables": variables(values or {})}
        if business_key is not None:
            body["businessKey"] = business_key
        if before:
            body["startInstructions"] = [
                {"type": "startBeforeActivity", "activityId": a} for a in before
            ]
            body["skipCustomListeners"] = False
            body["skipIoMappings"] = False
        path = f"process-definition/{_id(definition_id)}/start"
        return await self._call("start", "POST", path, json=body)

    async def start_by_key(
        self, key: str, *, business_key: str | None = None, values: Mapping[str, Any] | None = None
    ) -> Json:
        body: Json = {"variables": variables(values or {})}
        if business_key is not None:
            body["businessKey"] = business_key
        path = f"process-definition/key/{_id(key)}/start"
        return await self._call("start_by_key", "POST", path, json=body)

    async def find_instances(self, query: Mapping[str, Any]) -> list[Json]:
        """`POST /process-instance` with a ProcessInstanceQueryDto body; each instance has
        `businessKey`. A body, not a query string: hundreds of ids would pass Tomcat's 8 KB
        request-line limit."""
        return await self._call("find_instances", "POST", "process-instance", json=dict(query))

    async def process_instances(self, ids: list[str]) -> list[Json]:
        """Running process instances by id, in one call (ProcessInstanceQueryDto.java:75). Stage
        processes get the case's business key from their call activity."""
        if not ids:
            return []
        return await self.find_instances({"processInstanceIds": ids})

    async def suspend(self, instance_id: str, suspended: bool) -> None:
        """`PUT /process-instance/{id}/suspended`: suspend (or activate) one instance. A suspended
        instance's tasks can't be completed and its jobs, timers included, don't run (issue 220)."""
        path = f"process-instance/{_id(instance_id)}/suspended"
        await self._call("suspend", "PUT", path, json={"suspended": suspended})

    async def count_instances(self, key: str) -> int:
        """Running instances of every version of process `key` (`GET /process-instance/count`,
        ProcessInstanceRestService.java:84-87 at v2.1.5)."""
        params = {"processDefinitionKey": key}
        found = await self._call("count_instances", "GET", "process-instance/count", params=params)
        return found["count"]

    # Release to client (issue 363): the rehearsal's runtime, history and test users go
    async def count(self, resource: str, **params: Any) -> int:
        """`GET /{resource}/count`: process-instance, history/process-instance, external-task,
        incident, history/decision-instance, batch."""
        found = await self._call(f"count {resource}", "GET", f"{resource}/count", params=params)
        return found["count"]

    async def delete_async(self, resource: str, body: Json) -> Json:
        """`POST /{resource}/delete`, a batch: process-instance, history/process-instance or
        history/decision-instance (DeleteProcessInstancesDto.java:27-34,
        DeleteHistoricProcessInstancesDto.java:26-29, DeleteHistoricDecisionInstancesDto.java:25-27
        at v2.2.2). One that matches nothing is a 400
        (DeleteHistoricProcessInstancesBatchCmd.java:62), so count first."""
        return await self._call(f"delete {resource}", "POST", f"{resource}/delete", json=body)

    async def delete_user(self, user_id: str) -> None:
        """`DELETE /user/{id}`: its memberships go too; one already gone is a no-op."""
        await self._call("delete_user", "DELETE", f"user/{_id(user_id)}")

    async def authorizations_of(self, user_id: str) -> list[Json]:
        """`GET /authorization?userIdIn=`: what was granted to the user, which deleting the user
        keeps (AuthorizationManager.java:458-467 at v2.2.2)."""
        return await self._paged("authorizations_of", "authorization", {"userIdIn": user_id})

    async def delete_authorization(self, authorization_id: str) -> None:
        await self._call("delete_authorization", "DELETE", f"authorization/{_id(authorization_id)}")

    async def health(self) -> Json:
        """Operaton Run's `GET /health` beside `/engine-rest`, no sign-in: 200 while UP, else 503
        (run/health/HealthController.java:58-72 at v2.1.5; on with
        `operaton.run.health.rest-endpoint.enabled`, infra/operaton/default.yml)."""
        return await self._call("health", "GET", str(self.base_url.join("../health")))

    async def delete_history_instance(self, instance_id: str) -> None:
        """Remove an ended instance's history (S3-59: an import undone)."""
        path = f"history/process-instance/{_id(instance_id)}"
        await self._call("delete_history_instance", "DELETE", path)

    async def delete_process_instance(self, instance_id: str) -> None:
        path = f"process-instance/{_id(instance_id)}"
        params = {"skipCustomListeners": "true"}
        for attempt in range(5):
            try:
                await self._call("delete_process_instance", "DELETE", path, params=params)
                return
            except OperatonError as e:
                # a stage start runs as a job (#261): the job executor may hold the instance's row
                if not e.locked or attempt == 4:
                    raise
                await asyncio.sleep(0.2 * (attempt + 1))

    async def list_tasks(
        self, query: Mapping[str, Any], *, first: int = 0, max_results: int = 200
    ) -> list[Json]:
        """`POST /task` with a TaskQueryDto body, e.g. `candidateGroups`, `assignee`."""
        params = {"firstResult": first, "maxResults": max_results}
        return await self._call("list_tasks", "POST", "task", params=params, json=dict(query))

    async def all_tasks(self, query: Mapping[str, Any], *, page: int = 200) -> list[Json]:
        """Every task `query` matches, `page` at a time: an inbox shows the whole queue (#30)."""
        out: list[Json] = []
        while True:
            found = await self.list_tasks(query, first=len(out), max_results=page)
            out += found
            if len(found) < page:
                return out

    async def variable_instances(self, body: Mapping[str, Any], *, page: int = 500) -> list[Json]:
        """Every runtime variable `body` matches, `page` at a time: `POST /variable-instance` with
        a VariableInstanceQueryDto, e.g. `variableName`, `taskIdIn` (:125@v2.2.2)."""
        out: list[Json] = []
        while True:
            params = {"firstResult": len(out), "maxResults": page, "deserializeValues": "false"}
            found = await self._call(
                "variable_instances", "POST", "variable-instance", params=params, json=dict(body)
            )
            out += found
            if len(found) < page:
                return out

    async def get_task(self, task_id: str) -> Json:
        return await self._call("get_task", "GET", f"task/{_id(task_id)}")

    async def identity_links(self, task_id: str) -> list[Json]:
        """The task's candidate users and groups: `[{userId, groupId, type: "candidate"}]`."""
        path = f"task/{_id(task_id)}/identity-links"
        return await self._call("identity_links", "GET", path, params={"type": "candidate"})

    async def add_candidate_user(self, task_id: str, user_id: str) -> None:
        """`POST /task/{id}/identity-links` (TaskResource.java): `user_id` may do the task too."""
        path = f"task/{_id(task_id)}/identity-links"
        body = {"userId": user_id, "type": "candidate"}
        await self._call("add_candidate_user", "POST", path, json=body)

    async def add_candidate_group(self, task_id: str, group_id: str) -> None:
        """`POST /task/{id}/identity-links` (TaskResource.java:93-96 at v2.2.2): `group_id` may do
        the task too. Each call inserts a link (TaskEntity.addIdentityLink), so callers read the
        task's links first (issue 332)."""
        path = f"task/{_id(task_id)}/identity-links"
        body = {"groupId": group_id, "type": "candidate"}
        await self._call("add_candidate_group", "POST", path, json=body)

    async def delete_candidate_group(self, task_id: str, group_id: str) -> None:
        """`POST /task/{id}/identity-links/delete` (TaskResource.java:98-101 at v2.2.2): removes
        every candidate link to `group_id`; none is no error (TaskEntity.deleteIdentityLink)."""
        path = f"task/{_id(task_id)}/identity-links/delete"
        body = {"groupId": group_id, "type": "candidate"}
        await self._call("delete_candidate_group", "POST", path, json=body)

    async def delete_candidate_user(self, task_id: str, user_id: str) -> None:
        """As `delete_candidate_group`, for a person's candidate links."""
        path = f"task/{_id(task_id)}/identity-links/delete"
        body = {"userId": user_id, "type": "candidate"}
        await self._call("delete_candidate_user", "POST", path, json=body)

    async def claim(self, task_id: str, user_id: str) -> None:
        await self._call("claim", "POST", f"task/{_id(task_id)}/claim", json={"userId": user_id})

    async def set_assignee(self, task_id: str, user_id: str | None) -> None:
        """`POST /task/{id}/assignee`: hand the task to someone, whoever holds it now
        (TaskResource.setAssignee, engine-rest at v2.1.5); unlike claim, never refused. None leaves
        it with nobody."""
        path = f"task/{_id(task_id)}/assignee"
        await self._call("set_assignee", "POST", path, json={"userId": user_id})

    async def hand(self, task_id: str, user_id: str | None) -> None:
        """Give the task to `user_id` (None: back to its group) as a new holder: no owner and no
        delegation left from an earlier Ask a colleague (#553). Operaton's `delegate` sets the
        owner only when it is empty and `resolve` hands the task to that owner
        (TaskEntity.java:398-409 at v2.2.2), so an owner kept past a release or a reassign would
        take a later colleague's answer back to the old holder. A task with neither is handed with
        `POST /task/{id}/assignee`; one with either with `PUT /task/{id}`, read first and sent back
        with only the holder, the owner and the delegation changed (not atomic, as
        `set_follow_up`; the assignee is replaced either way, as `set_assignee` does)."""
        task = await self.get_task(task_id)
        if not task.get("owner") and not task.get("delegationState"):
            return await self.set_assignee(task_id, user_id)
        body = {k: task.get(k) for k in _TASK_FIELDS}
        body |= {"assignee": user_id, "owner": None, "delegationState": None}
        await self._call("hand", "PUT", f"task/{_id(task_id)}", json=body)

    async def restore_holder(self, task: Mapping[str, Any]) -> None:
        """Undo a `hand` (#553): the holder, owner and delegation `task` had when it was read, or a
        colleague's `resolve` would hand it to no one."""
        if not task.get("owner") and not task.get("delegationState"):
            return await self.set_assignee(task["id"], task.get("assignee"))
        now = await self.get_task(task["id"])
        body = {k: now.get(k) for k in _TASK_FIELDS}
        body |= {k: task.get(k) for k in ("assignee", "owner", "delegationState")}
        await self._call("restore_holder", "PUT", f"task/{_id(task['id'])}", json=body)

    async def set_owner(self, task_id: str, user_id: str) -> None:
        """Make `user_id` the task's owner (#553), before a `delegate`, so the colleague's
        `resolve` hands it back to them. `PUT /task/{id}`, read first, as `set_follow_up`."""
        task = await self.get_task(task_id)
        body = {k: task.get(k) for k in _TASK_FIELDS}
        body["owner"] = user_id
        await self._call("set_owner", "PUT", f"task/{_id(task_id)}", json=body)

    async def set_follow_up(self, task_id: str, at: datetime | None) -> None:
        """Set (or clear, with None) the task's follow-up date. `PUT /task/{id}` replaces every
        field `TaskDto.updateTask` reads (engine-rest at v2.2.2), so the task is read first and
        sent back with only `followUp` changed.

        Not atomic: Operaton's PUT replaces every updatable field from the DTO (there is no
        partial update), so a reassignment between our read and our PUT would be reverted: call it
        within `reassign.moving` (issue 858). That keeps people out, not the engine's own
        escalation, which is still reverted if it comes in those milliseconds."""
        task = await self.get_task(task_id)
        body = {k: task.get(k) for k in _TASK_FIELDS}
        body["followUp"] = None if at is None else at.astimezone(UTC).strftime(_STAMP)
        await self._call("set_follow_up", "PUT", f"task/{_id(task_id)}", json=body)

    async def variable(self, instance_id: str, name: str) -> Any:
        """`GET /process-instance/{id}/variables/{name}`: its value, or None if it isn't set."""
        path = f"process-instance/{_id(instance_id)}/variables/{_id(name)}"
        try:
            found = await self._call("variable", "GET", path, params={"deserializeValue": "false"})
        except NotFound:
            return None
        return found.get("value")

    async def values(self, instance_id: str) -> Json:
        """`GET /process-instance/{id}/variables`: the variables it holds, by name."""
        path = f"process-instance/{_id(instance_id)}/variables"
        found = await self._call(
            "variable_names", "GET", path, params={"deserializeValues": "false"}
        )
        return {k: v.get("value") for k, v in found.items()}

    async def variable_names(self, instance_id: str) -> set[str]:
        """The names of the variables it holds."""
        return set(await self.values(instance_id))

    async def set_variables(self, instance_id: str, values: Mapping[str, Any]) -> None:
        """`POST /process-instance/{id}/variables` with `modifications`: set (or replace) variables
        on a running instance."""
        path = f"process-instance/{_id(instance_id)}/variables"
        body = {"modifications": variables(values)}
        await self._call("set_variables", "POST", path, json=body)

    async def delete_variables(self, instance_id: str, names: list[str]) -> None:
        """`POST /process-instance/{id}/variables` with `deletions` (issue 550)."""
        path = f"process-instance/{_id(instance_id)}/variables"
        await self._call("delete_variables", "POST", path, json={"deletions": names})

    async def set_variable(self, instance_id: str, name: str, value: Any) -> None:
        """`PUT /process-instance/{id}/variables/{name}`: one variable, for a write that may end
        the instance (issue 548), where `set_variables` fails: it runs a second command on it
        (AbstractPatchVariablesCmd.java:49 at v2.2.2)."""
        path = f"process-instance/{_id(instance_id)}/variables/{_id(name)}"
        await self._call("set_variable", "PUT", path, json=variables({name: value})[name])

    async def modify(self, instance_id: str, instructions: list[Json], annotation: str) -> None:
        """`POST /process-instance/{id}/modification` (#243): cancel and start activities of a
        running instance (`cancel` with an `activityInstanceId`, `startBeforeActivity`,
        `startAfterActivity` with an `activityId`). One call is one transaction: refused, it
        changes nothing. Listeners and IO mappings run (neither is skipped)."""
        body = {
            "skipCustomListeners": False,
            "skipIoMappings": False,
            "instructions": instructions,
            "annotation": annotation,
        }
        await self._call(
            "modify", "POST", f"process-instance/{_id(instance_id)}/modification", json=body
        )

    async def restart(
        self, definition_id: str, instance_ids: list[str], instructions: list[Json]
    ) -> None:
        """`POST /process-definition/{id}/restart` (#243): a new instance of each ended instance,
        with its business key and last variables, started by `instructions`. Synchronous, and
        answers nothing: find the new instance by business key."""
        body = {
            "processInstanceIds": instance_ids,
            "instructions": instructions,
            "initialVariables": False,
            "skipCustomListeners": False,
            "skipIoMappings": False,
            "withoutBusinessKey": False,
        }
        await self._call(
            "restart", "POST", f"process-definition/{_id(definition_id)}/restart", json=body
        )

    async def unclaim(self, task_id: str) -> None:
        await self._call("unclaim", "POST", f"task/{_id(task_id)}/unclaim")

    async def delegate(self, task_id: str, user_id: str) -> None:
        """`POST /task/{id}/delegate` (#232): ask `user_id` to help. The holder becomes the owner
        and the task's assignee is `user_id`, with delegation state PENDING until `resolve`."""
        path = f"task/{_id(task_id)}/delegate"
        await self._call("delegate", "POST", path, json={"userId": user_id})

    async def resolve(self, task_id: str) -> None:
        """`POST /task/{id}/resolve` (#232): the delegate is done and the task goes back to its
        owner. Sends no variables: only routing variables reach Operaton (D5)."""
        await self._call("resolve", "POST", f"task/{_id(task_id)}/resolve", json={"variables": {}})

    async def task_variable(self, task_id: str, name: str) -> Any:
        """`GET /task/{id}/variables/{name}`: the value as the task sees it (its execution's
        scopes included, e.g. a for-each instance's `loopCounter`, issue 218); None if unset."""
        try:
            found = await self._call(
                "task_variable", "GET", f"task/{_id(task_id)}/variables/{_id(name)}"
            )
        except NotFound:
            return None
        return found.get("value") if isinstance(found, dict) else None

    async def set_task_local(self, task_id: str, values: Mapping[str, Any]) -> None:
        """`POST /task/{id}/localVariables`: variables kept on the task itself, in history after
        it completes (issue 218: an N-of-M decision's audit, which process variables would
        overwrite)."""
        body = {"modifications": variables(values)}
        await self._call("set_task_local", "POST", f"task/{_id(task_id)}/localVariables", json=body)

    async def complete(self, task_id: str, values: Mapping[str, Any]) -> None:
        body = {"variables": variables(values)}
        await self._call("complete", "POST", f"task/{_id(task_id)}/complete", json=body)

    # External tasks and messages (#223): the worker's start-case steps
    async def fetch_and_lock(
        self,
        worker_id: str,
        topics: list[str],
        lock_ms: int,
        max_tasks: int,
        business_key: str | None = None,
    ) -> list[Json]:
        """`POST /external-task/fetchAndLock`: up to `max_tasks` open tasks of the topics, locked
        to `worker_id` for `lock_ms`; each with `id`, `topicName`, `activityId`, `retries`,
        `processInstanceId` and `businessKey` (the case code); `business_key`: one case's only."""
        one = {"businessKey": business_key} if business_key else {}
        body = {
            "workerId": worker_id,
            "maxTasks": max_tasks,
            "topics": [{"topicName": t, "lockDuration": lock_ms, **one} for t in topics],
        }
        return await self._call("fetch_and_lock", "POST", "external-task/fetchAndLock", json=body)

    async def complete_external(
        self, task_id: str, worker_id: str, values: Mapping[str, Any]
    ) -> None:
        """`POST /external-task/{id}/complete`; the variables are set on the stage's instance."""
        body = {"workerId": worker_id, "variables": variables(values)}
        await self._call(
            "complete_external", "POST", f"external-task/{_id(task_id)}/complete", json=body
        )

    async def external_task(self, task_id: str) -> Json:
        """`GET /external-task/{id}`: its `topicName`, `activityId` and `businessKey`."""
        return await self._call("external_task", "GET", f"external-task/{_id(task_id)}")

    async def lock_external(self, task_id: str, worker_id: str, lock_ms: int) -> None:
        """`POST /external-task/{id}/lock`, whatever its retries; 400 while another worker holds
        it (LockExternalTaskCmd.java `validateWorkerViolation` at v2.2.2)."""
        body = {"workerId": worker_id, "lockDuration": lock_ms}
        await self._call("lock_external", "POST", f"external-task/{_id(task_id)}/lock", json=body)

    async def unlock_external(self, task_id: str) -> None:
        """`POST /external-task/{id}/unlock`: any worker may fetch it now."""
        await self._call("unlock_external", "POST", f"external-task/{_id(task_id)}/unlock")

    async def external_bpmn_error(
        self, task_id: str, worker_id: str, code: str, message: str
    ) -> None:
        """`POST /external-task/{id}/bpmnError`: the step's error boundary takes it on."""
        body = {"workerId": worker_id, "errorCode": code, "errorMessage": message[:500]}
        await self._call(
            "external_bpmn_error", "POST", f"external-task/{_id(task_id)}/bpmnError", json=body
        )

    async def external_failure(
        self, task_id: str, worker_id: str, message: str, retries: int, retry_timeout_ms: int
    ) -> None:
        """`POST /external-task/{id}/failure`: with `retries` 0 an incident carrying `message`
        (`errorMessage`); else the task is fetched again after `retry_timeout_ms`."""
        body = {
            "workerId": worker_id,
            "errorMessage": message[:500],
            "retries": retries,
            "retryTimeout": retry_timeout_ms,
        }
        await self._call(
            "external_failure", "POST", f"external-task/{_id(task_id)}/failure", json=body
        )

    async def correlate(
        self, message: str, process_instance_id: str, values: Mapping[str, Any]
    ) -> bool:
        """`POST /message` to one instance. False on a 400: nothing waits for it yet (the stage
        hasn't reached the catch event); the caller tries again."""
        body = {
            "messageName": message,
            "processInstanceId": process_instance_id,
            "processVariables": variables(values),
        }
        try:
            await self._call("correlate", "POST", "message", json=body)
        except OperatonError as e:
            if e.upstream_status == 400:
                return False
            raise
        return True

    async def correlate_all(
        self, message: str, business_key: str, values: Mapping[str, Any]
    ) -> int:
        """`POST /message` to every execution of the case (its business key) waiting for it
        (issue 244): how many took it; 0, not an error, when nothing waits."""
        body = {
            "messageName": message,
            "businessKey": business_key,
            "all": True,
            "resultEnabled": True,
            "processVariables": variables(values),
        }
        found = await self._call("correlate_all", "POST", "message", json=body)
        return len(found) if isinstance(found, list) else 0

    async def waiting_for(self, message: str, business_key: str) -> list[str]:
        """The process instances of the case where `correlate_all` would find someone waiting."""
        query = {
            "messageEventSubscriptionName": message,
            "businessKey": business_key,
            "active": True,
        }
        found = await self._call("waiting_for", "POST", "execution", json=query)
        return sorted({str(e["processInstanceId"]) for e in found})

    async def correlate_everywhere(self, message: str) -> list[str]:
        """`POST /message` with `all` and no business key or instance (issue 248): every active
        execution waiting for it takes it, as a signal would reach every subscription
        (DefaultCorrelationHandler: active executions only, so a held case is left out). Returns
        the process instance ids that took it."""
        body = {"messageName": message, "all": True, "resultEnabled": True}
        found = await self._call("correlate_everywhere", "POST", "message", json=body)
        results = found if isinstance(found, list) else []
        executions = [r.get("execution") for r in results if isinstance(r, dict)]
        return [str(e["processInstanceId"]) for e in executions if isinstance(e, dict)]

    async def decision_history(self, instance_id: str) -> list[Json]:
        """The decisions evaluated in one process instance, with their outputs, each with its
        `activityId`, oldest first (issue 366; history level full,
        HistoricDecisionInstanceQueryDto.java; unsorted, they come by id, a UUID)."""
        params = {
            "processInstanceId": instance_id,
            "includeOutputs": "true",
            "sortBy": "evaluationTime",
            "sortOrder": "asc",
        }
        return await self._call(
            "decision_history", "GET", "history/decision-instance", params=params
        )

    async def history_instance(self, instance_id: str) -> Json:
        """`GET /history/process-instance/{id}`: its `state` (ACTIVE, COMPLETED,
        EXTERNALLY_TERMINATED, ...) and `endTime`."""
        return await self._call(
            "history_instance", "GET", f"history/process-instance/{_id(instance_id)}"
        )

    async def activity_instances(self, instance_id: str) -> Json:
        """`GET /process-instance/{id}/activity-instances`: the instance's activity tree, each
        node with `activityId`, `activityName`, `activityType`, `childActivityInstances` and
        `childTransitionInstances`."""
        path = f"process-instance/{_id(instance_id)}/activity-instances"
        return await self._call("activity_instances", "GET", path)

    async def incidents(self, instance_id: str) -> list[Json]:
        """`GET /incident` of one process instance: a job that ran out of retries (#261), with
        its `activityId` and `incidentMessage`."""
        params = {"processInstanceId": instance_id}
        return await self._call("incidents", "GET", "incident", params=params)

    async def root_incidents(self) -> list[Json]:
        """`GET /incident`, every one where the failure happened (#245): not its copies on the
        processes that called the failing one, which have another `rootCauseIncidentId`."""
        out: list[Json] = []
        while True:
            params = {"firstResult": len(out), "maxResults": 200}
            params |= {"sortBy": "incidentId", "sortOrder": "asc"}
            found = await self._call("root_incidents", "GET", "incident", params=params)
            out += found
            if len(found) < 200:
                return [i for i in out if i["id"] == i.get("rootCauseIncidentId")]

    async def incident(self, incident_id: str) -> Json:
        """`GET /incident/{id}`: its `incidentType` and `configuration`, the id of the failed job
        or external task."""
        return await self._call("incident", "GET", f"incident/{_id(incident_id)}")

    async def retry_job(self, job_id: str) -> None:
        """`PUT /job/{id}/retries`: one more try, which resolves the incident. No due date, as the
        last failure moved it a minute on (`failedJobRetryTimeCycle`): it runs at once."""
        body = {"retries": 1, "dueDate": None}
        await self._call("retry_job", "PUT", f"job/{_id(job_id)}/retries", json=body)

    async def retry_external(self, task_id: str) -> None:
        """`PUT /external-task/{id}/retries`: the worker's next pass takes it once more."""
        body = {"retries": 1}
        await self._call(
            "retry_external", "PUT", f"external-task/{_id(task_id)}/retries", json=body
        )

    # Migration (#66): MigrationRestService.java:33-56, MigrationRestServiceImpl.java:51-138
    async def definitions_in(self, deployment_id: str) -> list[Json]:
        """Every process definition one deployment (a release) holds."""
        params = {"deploymentId": deployment_id, "maxResults": 500}
        return await self._call("definitions_in", "GET", "process-definition", params=params)

    async def generate_migration(self, source_id: str, target_id: str) -> Json:
        """`POST /migration/generate`: a plan mapping the activities with equal ids
        (`mapEqualActivities`); gateways and events that hold no state aren't mapped."""
        body = {
            "sourceProcessDefinitionId": source_id,
            "targetProcessDefinitionId": target_id,
            "updateEventTriggers": False,
        }
        return await self._call("generate_migration", "POST", "migration/generate", json=body)

    async def validate_migration(self, plan: Mapping[str, Any]) -> Json:
        """`POST /migration/validate`: `{instructionReports: [{instruction, failures}],
        variableReports}`, empty when the plan holds. It checks the plan against the two
        definitions only: whether an instance's active activities are mapped is the caller's
        to check (Operaton checks it only on execute)."""
        return await self._call("validate_migration", "POST", "migration/validate", json=plan)

    async def migrate_async(self, plan: Mapping[str, Any], instance_ids: list[str]) -> Json:
        """`POST /migration/executeAsync`: a batch (`id`, `totalJobs`, ...) that migrates the
        instances; listeners and IO mappings of the moved activities don't run again."""
        body = {
            "migrationPlan": dict(plan),
            "processInstanceIds": instance_ids,
            "skipCustomListeners": True,
            "skipIoMappings": True,
        }
        return await self._call("migrate_async", "POST", "migration/executeAsync", json=body)

    async def batch_statistics(self, batch_id: str) -> Json | None:
        """`GET /batch/statistics?batchId=`: `remainingJobs`, `completedJobs`, `failedJobs`; None
        once Operaton removed the finished batch (BatchMonitorJobHandler.java:47-53)."""
        params = {"batchId": batch_id}
        found = await self._call("batch_statistics", "GET", "batch/statistics", params=params)
        return found[0] if found else None

    async def historic_batch(self, batch_id: str) -> Json:
        """`GET /history/batch/{id}`: a finished batch has `endTime`."""
        return await self._call("historic_batch", "GET", f"history/batch/{_id(batch_id)}")

    # History
    async def history_task(self, task_id: str) -> list[Json]:
        return await self._call("history_task", "GET", "history/task", params={"taskId": task_id})

    async def history_tasks_of(self, instance_id: str, key: str) -> list[Json]:
        """`GET /history/task` of one step in one process instance: assignee, endTime (#516)."""
        params = {"processInstanceId": instance_id, "taskDefinitionKey": key}
        return await self._call("history_tasks_of", "GET", "history/task", params=params)

    async def history_variables(
        self, instance_ids: list[str], names: list[str], *, max_results: int = 20000
    ) -> list[Json]:
        """`POST /history/variable-instance` for many process instances and variable names in one
        call (HistoricVariableInstanceQueryDto.java:67,71); a body, not a query string."""
        if not instance_ids or not names:
            return []
        body = {"processInstanceIdIn": instance_ids, "variableNameIn": names}
        params = {"maxResults": max_results, "deserializeValues": "false"}
        return await self._call(
            "history_variables", "POST", "history/variable-instance", params=params, json=body
        )

    async def decision_id(self, deployment_id: str, key: str) -> str:
        """The id of the decision `key` in one deployment (`GET /decision-definition`):
        decisions of other deployments may share its key."""
        params = {"deploymentId": deployment_id, "key": key}
        found = await self._call(
            "decision_definitions", "GET", "decision-definition", params=params
        )
        if not found:
            raise NotFound(f"No decision {key} in the deployment")
        return str(found[0]["id"])

    async def evaluate_decision(self, decision_id: str, values: Mapping[str, Any]) -> list[Json]:
        """`POST /decision-definition/{id}/evaluate`: one entry per matched rule, each output's
        `{value, type}` by name."""
        path = f"decision-definition/{_id(decision_id)}/evaluate"
        body = {"variables": variables(values)}
        return await self._call("evaluate_decision", "POST", path, json=body)

    async def histories(self, ids: Sequence[str]) -> dict[str, Json]:
        """`history_instance` of many, by id, 100 a call (`POST /history/process-instance`,
        `processInstanceIds`); one the history no longer has is left out."""
        out: dict[str, Json] = {}
        for n in range(0, len(ids), 100):
            found = await self._call(
                "histories",
                "POST",
                "history/process-instance",
                json={"processInstanceIds": list(ids[n : n + 100])},
            )
            out |= {i["id"]: i for i in found}
        return out

    async def history_instances(self, business_key: str) -> list[Json]:
        """`GET /history/process-instance` of one business key: a case's main process and every
        stage it ran, ended ones too."""
        params = {"processInstanceBusinessKey": business_key, "maxResults": 500}
        return await self._call(
            "history_instances", "GET", "history/process-instance", params=params
        )

    async def all_history_instances(self, business_key: str) -> list[Json]:
        """`history_instances`, however many (issue 556)."""
        params = {
            "processInstanceBusinessKey": business_key,
            "sortBy": "instanceId",
            "sortOrder": "asc",
        }
        return await self._paged("history_instances", "history/process-instance", params)

    async def annotated_operations(self, instance_id: str) -> set[str]:
        """The user operations on one process instance that carry a note (a repair's reason):
        `GET /history/user-operation` (UserOperationLogRestService.java at v2.2.2). They outlive
        the instance, and REST can only clear the note."""
        params = {"processInstanceId": instance_id, "sortBy": "timestamp", "sortOrder": "asc"}
        found = await self._paged("user_operations", "history/user-operation", params)
        return {e["operationId"] for e in found if e.get("annotation")}

    async def clear_annotation(self, operation_id: str) -> None:
        path = f"history/user-operation/{_id(operation_id)}/clear-annotation"
        await self._call("clear_annotation", "PUT", path)

    async def history_detail(
        self, process_instance_id: str, variable_name: str | None = None
    ) -> list[Json]:
        """`GET /history/detail` of one process instance: each update of its variables (#251),
        oldest first, with `time` and `activityInstanceId`; `variableName` keeps one."""
        params = {
            "variableUpdates": "true",
            "processInstanceId": process_instance_id,
            "deserializeValues": "false",
            "sortBy": "time",
            "sortOrder": "asc",
        }
        if variable_name:
            params["variableName"] = variable_name
        return await self._call("history_detail", "GET", "history/detail", params=params)

    async def history_updates(self, activity_instance_id: str, variable: str) -> list[Json]:
        """`GET /history/detail`: each value one variable was given in one run of a step, oldest
        first (HistoricDetailQueryDto.java:106 and 131 at v2.2.2; it filters names by a pattern)."""
        params = {
            "variableUpdates": "true",
            "activityInstanceId": activity_instance_id,
            "variableNameLike": variable,
            "deserializeValues": "false",
            "sortBy": "time",
            "sortOrder": "asc",
        }
        found = await self._call("history_updates", "GET", "history/detail", params=params)
        return [d for d in found if d.get("variableName") == variable]

    async def history_activities(
        self, instance_id: str, activity_type: str = "callActivity"
    ) -> list[Json]:
        """`GET /history/activity-instance` of one process instance: start/end times and
        `canceled` per activity (HistoricActivityInstanceQueryDto.java:70,76)."""
        params = {
            "processInstanceId": instance_id,
            "activityType": activity_type,
            "sortBy": "startTime",
            "sortOrder": "asc",
        }
        return await self._call(
            "history_activities", "GET", "history/activity-instance", params=params
        )

    async def _paged(
        self, op: str, path: str, params: Mapping[str, Any], *, page: int = 200
    ) -> list[Json]:
        """Every row of a GET list, `page` at a time (the caller sorts, so pages don't shift)."""
        out: list[Json] = []
        while True:
            found = await self._call(
                op, "GET", path, params={**params, "firstResult": len(out), "maxResults": page}
            )
            out += found
            if len(found) < page:
                return out

    async def history_tasks_started_after(self, at: datetime) -> list[Json]:
        """`GET /history/task` of tasks created after `at`, oldest first: id, name,
        taskDefinitionKey, assignee, startTime, rootProcessInstanceId (#231)."""
        params = {
            "startedAfter": operaton_time(at),
            "sortBy": "startTime",
            "sortOrder": "asc",
        }
        return await self._paged("history_tasks_started_after", "history/task", params)

    async def history_activities_after(
        self,
        *,
        started_after: datetime | None = None,
        finished_after: datetime | None = None,
        activity_type: str = "callActivity",
        activity_id: str | None = None,
    ) -> list[Json]:
        """`GET /history/activity-instance` across instances: activities started or finished after
        a time, oldest first, with `rootProcessInstanceId`, `activityId`, `startTime`, `endTime`,
        `canceled` (#231: stage starts and ends, a case's completed end event)."""
        params: dict[str, Any] = {
            "activityType": activity_type,
            "sortBy": "startTime" if started_after else "endTime",
            "sortOrder": "asc",
        }
        if started_after:
            params["startedAfter"] = operaton_time(started_after)
        if finished_after:
            params["finishedAfter"] = operaton_time(finished_after)
            params["finished"] = "true"
        if activity_id:
            params["activityId"] = activity_id
        return await self._paged("history_activities_after", "history/activity-instance", params)

    async def history_ended_externally_after(self, at: datetime) -> list[Json]:
        """`GET /history/process-instance` of instances someone deleted after `at` (state
        EXTERNALLY_TERMINATED): id, endTime, deleteReason (#231: a withdrawn case)."""
        params = {
            "finishedAfter": operaton_time(at),
            "externallyTerminated": "true",
            "sortBy": "endTime",
            "sortOrder": "asc",
        }
        return await self._paged(
            "history_ended_externally_after", "history/process-instance", params
        )

    async def identity_link_log_after(
        self, at: datetime, operation: Literal["add", "delete"] = "add"
    ) -> list[Json]:
        """`GET /history/identity-link-log` of added (or deleted) links after `at`, oldest first
        (query params at v2.2.2: dateAfter, operationType, sortBy=time): id, time, type, userId,
        groupId, taskId, operationType, assignerId (#231: an escalation adds a candidate)."""
        params = {
            "dateAfter": operaton_time(at),
            "operationType": operation,
            "sortBy": "time",
            "sortOrder": "asc",
        }
        return await self._paged("identity_link_log_after", "history/identity-link-log", params)

    async def identity_link_log_of(self, task_id: str) -> list[Json]:
        """Every link added to or deleted from one task, oldest first: it outlives the task, whose
        end deletes its links without an entry (#516)."""
        params = {"taskId": task_id, "sortBy": "time", "sortOrder": "asc"}
        return await self._paged("identity_link_log_of", "history/identity-link-log", params)

    async def tasks_follow_up_before(self, at: datetime) -> list[Json]:
        """Open tasks whose follow-up (#250) has passed: they are due back with their holder."""
        return await self.all_tasks({"followUpBefore": operaton_time(at)})

    # Identity (reads first: creating a user or group twice is a 400, a membership twice a 500)
    async def user_profile(self, user_id: str) -> Json:
        return await self._call("user_profile", "GET", f"user/{_id(user_id)}/profile")

    async def group(self, group_id: str) -> Json:
        return await self._call("group", "GET", f"group/{_id(group_id)}")

    async def groups_of(self, user_id: str) -> list[Json]:
        params = {"member": user_id, "maxResults": 500}
        return await self._call("groups_of", "GET", "group", params=params)

    async def create_group(self, group_id: str, name: str, *, type: str = "zm") -> None:  # noqa: A002
        await self._call(
            "create_group",
            "POST",
            "group/create",
            json={"id": group_id, "name": name, "type": type},
        )

    async def update_group(self, group_id: str, name: str, *, type: str = "zm") -> None:  # noqa: A002
        await self._call(
            "update_group",
            "PUT",
            f"group/{_id(group_id)}",
            json={"id": group_id, "name": name, "type": type},
        )

    async def create_user(
        self, user_id: str, *, first_name: str, last_name: str, email: str, password: str
    ) -> None:
        profile = {"id": user_id, "firstName": first_name, "lastName": last_name, "email": email}
        body = {"profile": profile, "credentials": {"password": password}}
        await self._call("create_user", "POST", "user/create", json=body)

    async def add_member(self, group_id: str, user_id: str) -> None:
        await self._call("add_member", "PUT", f"group/{_id(group_id)}/members/{_id(user_id)}")

    async def remove_member(self, group_id: str, user_id: str) -> None:
        await self._call("remove_member", "DELETE", f"group/{_id(group_id)}/members/{_id(user_id)}")
