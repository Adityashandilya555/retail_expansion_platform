import { ajv } from "@zm/forms";
import { expect, test } from "vitest";
import meta from "../manifest.schema.json";
import { blocks, layouts, type BlockManifest, type BlockRegistry } from "./registry";
import { testBlocks } from "./test";

// Manifest rules (#30, #37): every manifest passes the meta-schema (a version, a description, region
// rules, props as an object schema that rejects unknown props, no styling props), its props compile
// as JSON Schema, a block names only regions some layout has, no two layouts share a region key, and
// the registry and the manifest files match one to one.
const validBlock = ajv.compile({ ...meta, $ref: "#/$defs/block" });
const validLayout = ajv.compile({ ...meta, $ref: "#/$defs/layout" });
const REGION_KEYS = Object.values(layouts).flatMap((l) => l.manifest.regions.map((r) => r.key));
const REGIONS = new Set(REGION_KEYS);

type Named = { name: string; version: number };
const blockFiles = import.meta.glob<Named>("../blocks/*/manifest*.json", { eager: true, import: "default" });
const layoutFiles = import.meta.glob<Named>("../layouts/*/manifest.json", { eager: true, import: "default" });

/** [folder, name, version] of each manifest file, sorted. */
const files = (found: Record<string, Named>) =>
  Object.entries(found)
    .map(([path, m]) => [path.split("/").at(-2), m.name, m.version])
    .sort();
/** [key, manifest name, version] of each registry entry, sorted. */
const registeredBlocks = (registry: BlockRegistry) =>
  Object.entries(registry)
    .flatMap(([name, versions]) => Object.entries(versions).map(([v, { manifest }]) => [name, manifest.name, Number(v)]))
    .sort();

/** What's wrong with a block manifest; empty when nothing is. */
function problems(manifest: BlockManifest): string[] {
  const out = validBlock(manifest) ? [] : (validBlock.errors ?? []).map((e) => `manifest${e.instancePath} ${e.message}`);
  for (const region of manifest.regions) if (!REGIONS.has(region)) out.push(`no layout has region "${region}"`);
  try {
    ajv.compile(manifest.props);
  } catch (e) {
    out.push(`props is not valid JSON Schema: ${e instanceof Error ? e.message : String(e)}`);
  }
  return out;
}

test("the registry and the manifest files match one to one", () => {
  expect(registeredBlocks(blocks)).toEqual(files(blockFiles));
  expect(Object.entries(layouts).map(([name, { manifest }]) => [name, manifest.name, manifest.version]).sort()).toEqual(files(layoutFiles));
  // a block registered without its own manifest file (the stand-in kpi_tile) fails it
  expect(registeredBlocks(testBlocks)).not.toEqual(files(blockFiles));
});

test("S3-36: case_table v2 adds `tabs`; a page without tabs still validates against v1 (D14)", () => {
  const { 1: v1, 2: v2 } = blocks.case_table ?? {};
  if (!v1 || !v2) throw new Error("case_table keeps v1 and adds v2");
  const props = (m: BlockManifest) => ajv.compile(m.props);
  const plain = { flow: "store_launch", columns: ["code", "stage"], stages: ["legal"] };
  const tabbed = { ...plain, tabs: [{ kind: "in_stage", stage: "launch", label: "Launching" }, { kind: "closed" }] };
  expect(props(v1.manifest)(plain)).toBe(true);
  expect(props(v2.manifest)(plain)).toBe(true);
  expect(props(v1.manifest)(tabbed)).toBe(false);
  expect(props(v2.manifest)(tabbed)).toBe(true);
  // an in_stage tab needs its stage; kinds are kpi_strip's and `closed`
  expect(props(v2.manifest)({ tabs: [{ kind: "in_stage" }] })).toBe(false);
  expect(props(v2.manifest)({ tabs: [{ kind: "rejected" }] })).toBe(false);
  expect(props(v2.manifest)({ tabs: [] })).toBe(false);
});

test("issue 459: kpi_strip v3 adds `title` and takes up to 8 tiles; v1 and v2 keep their 4", () => {
  const { 1: v1, 2: v2, 3: v3 } = blocks.kpi_strip ?? {};
  if (!v1 || !v2 || !v3) throw new Error("kpi_strip keeps v1 and v2 and adds v3");
  const takes = (m: BlockManifest, n: number, more = {}) => ajv.compile(m.props)({ tiles: Array(n).fill({ kind: "done" }), ...more });
  for (const { manifest } of [v1, v2]) {
    expect([1, 2, 4, 5].map((n) => takes(manifest, n))).toEqual([false, true, true, false]);
    expect(takes(manifest, 4, { title: "Pipeline" })).toBe(false);
  }
  expect([1, 2, 4, 8, 9].map((n) => takes(v3.manifest, n))).toEqual([false, true, true, true, false]);
  expect(takes(v3.manifest, 6, { title: "Pipeline", view: "cards" })).toBe(true);
});

test("no two layouts share a region key", () => {
  // A block lists the region keys it fits, so a key two layouts shared would take the same blocks in
  // both. A new layout picks keys of its own, or block manifests move to `<layout>.<region>`.
  expect(REGION_KEYS).toEqual([...REGIONS]);
});

test("every registered manifest follows the rules", () => {
  for (const { manifest } of Object.values(layouts)) expect(validLayout(manifest), ajv.errorsText(validLayout.errors)).toBe(true);
  for (const versions of Object.values(blocks))
    for (const { manifest } of Object.values(versions)) expect(problems(manifest), manifest.name).toEqual([]);
});

test("every prop that names something says what (issue 469), at any depth; so validation checks a new block's names", () => {
  const named = (properties: Record<string, unknown>): BlockManifest => ({
    name: "board",
    version: 1,
    description: "x",
    regions: ["main"],
    props: { type: "object", additionalProperties: false, properties },
  });
  const field = { type: "string", "x-zm-holds": "start_field", "x-zm-or": ["code"] };
  expect(problems(named({ field, all: { type: "array", items: field }, view: { type: "string", enum: ["a"] }, limit: { type: "integer" } }))).toEqual([]);
  const bare = { type: "string" };
  for (const props of [
    { field: bare },
    { field: { type: ["string", "null"] } },
    { fields: { type: "array", items: bare } },
    { tiles: { type: "array", items: { type: "object", properties: { stage: bare } } } },
    { measure: { oneOf: [{ type: "object", properties: { stage_done: bare } }] } },
    { field: { ...bare, "x-zm-holds": "colour" } }, // no such kind
    { field: { minLength: 1 } }, // no type: it could be a name
  ])
    expect(problems(named(props)), JSON.stringify(props)).not.toEqual([]);
});

test("a manifest with a styling prop at any depth, an invalid schema, no version or an unknown region fails", () => {
  const bad: BlockManifest = {
    name: "bad",
    version: 0,
    description: "",
    regions: ["sidebar"],
    props: { type: "object", properties: { color: { enum: ["red"] }, size: { type: "huge" } } },
  };
  expect(problems(bad)).toEqual([
    "manifest/version must be >= 1",
    "manifest/description must NOT have fewer than 1 characters",
    "manifest/props/properties/color boolean schema is false",
    "manifest/props must have required property 'additionalProperties'",
    'no layout has region "sidebar"',
    expect.stringContaining("props is not valid JSON Schema"),
  ]);
  const text = { type: "string", "x-zm-holds": "text" };
  const deep: BlockManifest = {
    name: "deep",
    version: 1,
    description: "x",
    regions: ["main"],
    props: {
      type: "object",
      additionalProperties: false,
      properties: {
        textColor: text,
        filter: { type: "object", properties: { className: text, header_style: text, label: text } },
        rows: { type: "array", items: { anyOf: [{ type: "object", properties: { bg_colour: text, sx: text } }] } },
        darkTheme: { type: "boolean" },
      },
    },
  };
  // styling props at any depth, in any spelling; `label` is fine
  expect(problems(deep)).toEqual([
    "manifest/props/properties/filter/properties/className boolean schema is false",
    "manifest/props/properties/filter/properties/header_style boolean schema is false",
    "manifest/props/properties/rows/items/anyOf/0/properties/bg_colour boolean schema is false",
    "manifest/props/properties/rows/items/anyOf/0/properties/sx boolean schema is false",
    "manifest/props/properties/textColor boolean schema is false",
    "manifest/props/properties/darkTheme boolean schema is false",
  ]);
  const layout = { name: "x", version: 1, description: "x", regions: [{ key: "main", description: "x", allowed_blocks: [] }] };
  expect(validLayout(layout)).toBe(false); // allowed_blocks is derived in catalogue.json, never written
});
