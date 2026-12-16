---
id: ADR-004
title: Connectors stay external tasks run by our worker; room left for a catalogue
status: accepted
date: 2026-12-16
plan: issue 348 (Part D, D7), issue 365
decision-makers: Adi (repo owner)
---

# ADR-004: Connectors stay external tasks run by our worker; room left for a catalogue

> **Accepted by Adi on 2026-12-16** as written below. This copy lives in the repo next to the docs
> that apply it. It is filed in the decisions vault (`vault/20-Decisions/` in the Retailexpansion
> workspace, outside this repo) as **ADR-004**, with the research note
> `vault/40-Research/flowable-cmmn-version-changes.md` (§3 Connectors). Plan: issue 348, decision D7.
> Applied in [TRANSACTIONS.md](../TRANSACTIONS.md#connector-steps-245).

## Context
A connector step is work a system does instead of a person: create the vendor in the ERP, check a GSTIN, send an e-mail, write the LOI. Since #245, the compiler emits each step as an Operaton **external task** on the topic `zm.<connector>`, and our worker runs it.
- `connector_topic` and `connector_error` are at `platform/packages/compiler/src/zm_compiler/compile.py:106-113`; the step is emitted at `:902-916`.
- Steps are dispatched by `zm_worker/external_tasks.handle_connector` (`:261`) to `zm_worker/connectors.CONNECTORS` (`:390`).
- The kinds and their manifests are `zm_schema/connectors.CONNECTORS` (`:32`).
- All paths are at `main` `bcca0ffb6f`.

Plan #348 (Part D) asks to settle the runtime before rehearsal (#364) depends on it. Adi wants the scope left open for Flowable-style connectors later, with nothing configured now.

**Operaton evidence** (verified at `rev:v2.2.2` with `gh api …/contents?ref=v2.2.2`; the local upstream checkout has no tags):
- **Run doesn't ship an HTTP connector.**
  - `distro/run/core/pom.xml:37-40` adds `operaton-engine-plugin-connect`.
  - That plugin depends on `operaton-connect-core` only (`engine-plugins/connect-plugin/pom.xml:13-16`). `operaton-connect-http-client` and `soap-http-client` are `test` scope (`:23-32`).
  - So `http-connector` needs a custom image carrying the extra jar.
- **A 4xx or 5xx never becomes a BPMN error.**
  - `AbstractHttpConnector.execute` (`connect/http-client/src/main/java/org/operaton/connect/httpclient/impl/AbstractHttpConnector.java:103-114`) returns the response normally.
  - Only with the config option `throw-http-error` does `handleErrorResponse` (`:116-125`) throw. What it throws is `ConnectorRequestException` (`HttpConnectorLogger.java:63-66`), a technical failure. Inside a job (e.g. after `asyncBefore`) it leads to retries, then an incident; in a synchronous call it rolls back the request and throws back to the caller, with no automatic retry.
  - Routing a refusal to `on_error` would need a script on every call.
- **No test seam.** The connector runs inside the engine's transaction, so the sandbox and the rehearsal can't answer it the way they answer an external task.

**What our worker already does** (`apps/worker/src/zm_worker/connectors.py:1-15`):
- It sorts failures into three kinds:
  - **busy:** retry after 1 and 10 minutes, then an incident;
  - **data refused:** the step's `on_error`, as a BPMN error;
  - **refused:** an incident at once.
- It holds connection secrets that never enter the engine.
- It guards addresses: allow-listed URLs only, private and loopback addresses refused before any request, no redirects, the checked address pinned.
- It is the one place the rehearsal switch (#364) has to answer: "never call out in a rehearsal".

## Options
1. **Keep our worker on external tasks as the one connector runtime** (proposed).
   - Every connector is an external task on `zm.<connector>`. Each new kind is one worker handler plus one manifest.
   - The `integration: {connector, connection, inputs, outputs, on_error}` object's shape and the compiler don't change; only the list of allowed connector names grows.
   - Costs: we write each connector ourselves, and an action waits for the worker's fetch interval.
2. **Operaton's connect plugin with `http-connector`** in a custom image.
   - Generic HTTP calls from the BPMN itself (`operaton:connector`).
   - Costs:
     - we build and ship a custom engine image (an `area:engine` change, and every upgrade carries it);
     - error routing needs scripts;
     - secrets would sit in process variables or expressions;
     - the address guard and the rehearsal switch would have to live in the engine.
3. **A Flowable-style catalogue now:** connectors as data (endpoint, method, status-code outcomes, response mapping) plus inbound and outbound event channels.
   - It is the most general model.
   - Costs: it builds a catalogue, channels and queues nobody needs yet. Flowable's service registry and AI connectors are paid-edition features, so there is no open-source implementation to follow for those parts.

## Decision (Adi, 2026-12-16)
**Option 1.**
- Every connector is an external task on `zm.<connector>`, run by our worker. We don't use Operaton's connect plugin.
- **Room left (recorded, not built):** if connectors ever become data, Flowable is the model:
  - the HTTP task's handle and fail status codes, and its response mapping;
  - the event registry's inbound and outbound channels with deployed, versioned event definitions.

  Each fits behind the worker without changing the `integration` object's shape: a catalogue entry would be one more manifest (and connector name) whose handler is generic.
- **Rule:** a new connector kind fits `integration: {connector, connection, inputs, outputs, on_error}` and adds exactly one worker handler (`zm_worker/connectors.CONNECTORS`), one manifest (`zm_schema/connectors.CONNECTORS`) and its name to the allowed `Integration.connector` names (`zm_schema/models.py:855`), with the JSON Schema and TS types regenerated (`zm-schema export`, `pnpm --filter @zm/schema gen`). The `integration` object's shape and the compiler don't change for it.

## Consequences
- The engine image stays the unmodified official `operaton/operaton` release. No connector jar and no custom image.
- Secrets, retries, the address guard, refusals as `on_error`, and the rehearsal switch stay in one Python runtime with unit tests. The sandbox (`simulate_case`) answers a connector step by its id.
- Each connector kind is code we write and review. A client can't add an arbitrary HTTP call by configuration: that is deliberate, since the allow-list is the point.
- An external task waits for the worker's fetch (seconds), which is fine for back-office steps.
- Revisit if clients need many near-identical REST calls (then option 3's catalogue, behind the worker), or inbound events beyond the webhooks of #244.
- `platform/docs/TRANSACTIONS.md` (connector section) states the rule and links this ADR (#365).
