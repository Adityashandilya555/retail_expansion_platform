// The client's locale (GET /app/ui's `locale`) drives every number, amount and date the browser writes; India is only
// the default. And the icon list the agent picks from (the schema's `Icon`) is the one the shell can draw.
import { afterEach, describe, expect, test } from "vitest";
import schema from "../../schema/workflow.schema.json";
import { DEFAULT_LOCALE, currencySymbol, dateFormat, getLocale, moneyFormat, numberFormat, setLocale, usesLakh } from "./locale";
import { ICONS, iconFor } from "./stageIcons";

afterEach(() => setLocale(null));

describe("locale", () => {
  test("India until the shell sets the client's", () => {
    expect(getLocale()).toEqual(DEFAULT_LOCALE);
    expect(numberFormat().format(2500000)).toBe("25,00,000");
    expect(moneyFormat().format(2500000)).toBe("₹25,00,000.00");
    expect([currencySymbol(), usesLakh()]).toEqual(["₹", true]);
  });

  test("another client's currency, grouping and words", () => {
    setLocale({ currency: "AED", number_format: "en-AE", country: "AE", timezone: "Asia/Dubai" });
    expect(numberFormat().format(2500000)).toBe("2,500,000");
    expect(moneyFormat({ maximumFractionDigits: 0 }).format(2500000)).toMatch(/^AED\s2,500,000$/);
    expect([currencySymbol(), usesLakh()]).toEqual(["AED", false]);
  });

  test("missing parts are the default's", () => {
    setLocale({ currency: "GBP" });
    expect(getLocale()).toEqual({ ...DEFAULT_LOCALE, currency: "GBP" });
    expect(currencySymbol()).toBe("£");
  });

  test("dates are in the client's timezone, not the browser's", () => {
    const instant = new Date("2026-12-31T20:00:00Z"); // 1 Jan in India, still 31 Dec in London
    const day = () => dateFormat({ day: "numeric", month: "short" }).format(instant);
    expect(day()).toBe("1 Jan");
    setLocale({ number_format: "en-GB", timezone: "Europe/London" });
    expect(day()).toBe("31 Dec");
  });
});

describe("icons", () => {
  test("the shell draws every icon the schema lets the agent pick, and no other", () => {
    const defs = (schema as { $defs: Record<string, { properties: Record<string, { anyOf?: { enum?: string[] }[] }> }> }).$defs;
    const names = defs.Stage?.properties.icon?.anyOf?.find((a) => a.enum)?.enum ?? [];
    expect(names.length).toBeGreaterThan(40);
    expect(Object.keys(ICONS).sort()).toEqual([...names].sort());
  });

  test("an unknown or missing name falls back", () => {
    expect(iconFor("store")).toBe(ICONS.store);
    expect(iconFor("nope", ICONS.folder)).toBe(ICONS.folder);
    expect(iconFor(undefined, ICONS.flag)).toBe(ICONS.flag);
  });

  test("a part this browser can't use falls back to the default's, so formatting never throws", () => {
    setLocale({ currency: "AED", number_format: "en-12", country: "AE", timezone: "Mars/Olympus" });
    expect(getLocale()).toEqual({ currency: "AED", number_format: "en-IN", country: "AE", timezone: "Asia/Kolkata" });
    expect(() => moneyFormat().format(2500000)).not.toThrow();
    expect(() => dateFormat().format(new Date(0))).not.toThrow();
  });
});
