// S3-55: help text's light formatting, drawn in one linear scan
import { MantineProvider } from "@mantine/core";
import { render } from "@testing-library/react";
import { describe, expect, test } from "vitest";
import { Guidance } from "./Guidance";

const html = (text: string) => render(<MantineProvider><Guidance text={text} /></MantineProvider>).container.innerHTML;
const text = (t: string) => render(<MantineProvider><Guidance text={t} /></MantineProvider>).container.querySelector("p")?.textContent;

describe("Guidance", () => {
  test("bold and links, side by side", () => {
    const out = html("**Rent** see [the guide](https://example.com/g) and **more**");
    expect(out).toContain("<strong>Rent</strong>");
    expect(out).toContain("<strong>more</strong>");
    expect(out).toMatch(/<a [^>]*href="https:\/\/example.com\/g"[^>]*>the guide<\/a>/);
  });

  test("an unclosed ** doesn't stop a later link", () => {
    const out = html("5 ** 2 then [mail](mailto:a@b.c)");
    expect(out).toMatch(/href="mailto:a@b.c"/);
    expect(text("5 ** 2 then [mail](mailto:a@b.c)")).toBe("5 ** 2 then mail");
  });

  test("not links: other schemes, a ']' in the label, an empty label", () => {
    for (const t of ["[x](javascript:alert(1))", "[a]b](https://x.y)", "[](https://x.y)"]) {
      expect(html(t)).not.toContain("<a ");
      expect(text(t)).toBe(t);
    }
  });

  test("a link after a bracket that isn't one", () => {
    expect(html("[a] and [b](https://x.y)")).toMatch(/<a [^>]*>b<\/a>/);
  });

  test("long lines without closing marks stay fast", () => {
    const t0 = performance.now();
    for (const t of ["**a".repeat(20000), "[".repeat(50000) + "](", "[]".repeat(25000) + "](https://x.y)"]) text(t);
    expect(performance.now() - t0).toBeLessThan(2000);
  });
});
