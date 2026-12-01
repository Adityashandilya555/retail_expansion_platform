// A `computed` field's formula (S2-12): the same grammar and arithmetic as zm_schema.formula, so the value the form
// shows is the one the API stores. Both are held to packages/schema/tests/fixtures/formula_cases.json.
//
//   expr   := term (("+" | "-") term)*
//   term   := factor (("*" | "/") factor)*
//   factor := NUMBER | FIELD | "sum" "(" FIELD ")" | "(" expr ")" | "-" factor

export class FormulaError extends Error {}

type Node =
  | { kind: "num"; value: number }
  | { kind: "field"; key: string }
  | { kind: "sum"; key: string }
  | { kind: "neg"; operand: Node }
  | { kind: "bin"; op: "+" | "-" | "*" | "/"; left: Node; right: Node };

type Token = { kind: "num" | "name" | "op"; text: string };

const TOKEN = /\s*(?:(\d+(?:\.\d+)?)|([a-z][a-z0-9_]*)|(.))/y;

function tokens(source: string): Token[] {
  const text = source.trimEnd();
  const out: Token[] = [];
  TOKEN.lastIndex = 0;
  while (TOKEN.lastIndex < text.length) {
    const m = TOKEN.exec(text);
    if (!m) throw new FormulaError(`can't read the formula at ${TOKEN.lastIndex + 1}`);
    const [, num, name, other] = m;
    if (num !== undefined) out.push({ kind: "num", text: num });
    else if (name !== undefined) out.push({ kind: "name", text: name });
    else if (other !== undefined && "+-*/()".includes(other)) out.push({ kind: "op", text: other });
    else throw new FormulaError(`'${other ?? ""}' isn't allowed in a formula`);
  }
  return out;
}

/** The formula's tree; a FormulaError says what is wrong, in the API's words. */
export function parse(source: string): Node {
  const toks = tokens(source);
  if (toks.length === 0) throw new FormulaError("the formula is empty");
  let pos = 0;
  const peek = () => toks[pos];
  const isOp = (t: Token | undefined, op: string) => t?.kind === "op" && t.text === op;

  function take(kind: Token["kind"], value?: string): string {
    const t = peek();
    if (!t || t.kind !== kind || (value !== undefined && t.text !== value)) {
      const want = value ?? (kind === "name" ? "a field or a number" : kind);
      throw new FormulaError(`expected ${want}, found ${t ? `'${t.text}'` : "the end"}`);
    }
    pos++;
    return t.text;
  }

  function factor(): Node {
    const t = peek();
    if (isOp(t, "-")) {
      pos++;
      return { kind: "neg", operand: factor() };
    }
    if (isOp(t, "(")) {
      pos++;
      const node = expr();
      take("op", ")");
      return node;
    }
    if (t?.kind === "num") {
      pos++;
      return { kind: "num", value: Number(t.text) };
    }
    const name = take("name");
    if (name === "sum") {
      take("op", "(");
      const key = take("name");
      take("op", ")");
      return { kind: "sum", key };
    }
    return { kind: "field", key: name };
  }

  function term(): Node {
    let node = factor();
    for (let t = peek(); t && (isOp(t, "*") || isOp(t, "/")); t = peek()) {
      pos++;
      node = { kind: "bin", op: t.text as "*" | "/", left: node, right: factor() };
    }
    return node;
  }

  function expr(): Node {
    let node = term();
    for (let t = peek(); t && (isOp(t, "+") || isOp(t, "-")); t = peek()) {
      pos++;
      node = { kind: "bin", op: t.text as "+" | "-", left: node, right: term() };
    }
    return node;
  }

  const node = expr();
  const rest = toks[pos];
  if (rest) throw new FormulaError(`unexpected '${rest.text}'`);
  return node;
}

const isNumber = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

function evaluate(node: Node, values: Record<string, unknown>): number | null {
  switch (node.kind) {
    case "num":
      return node.value;
    case "field": {
      const v = values[node.key];
      return isNumber(v) ? v : null;
    }
    case "sum": {
      const rows = values[node.key] ?? [];
      if (!Array.isArray(rows)) return null;
      let total = 0;
      for (const row of rows) {
        const amount = row && typeof row === "object" ? (row as Record<string, unknown>).amount : undefined;
        if (!isNumber(amount)) return null;
        total += amount;
      }
      return total;
    }
    case "neg": {
      const v = evaluate(node.operand, values);
      return v === null ? null : -v;
    }
    case "bin": {
      const a = evaluate(node.left, values);
      const b = evaluate(node.right, values);
      if (a === null || b === null) return null;
      if (node.op === "+") return a + b;
      if (node.op === "-") return a - b;
      if (node.op === "*") return a * b;
      return b === 0 ? null : a / b;
    }
  }
}

/** The formula's value over `values`, or null while an input has no number or it divides by zero. */
export function compute(formula: string, values: Record<string, unknown>): number | null {
  return evaluate(parse(formula), values);
}
