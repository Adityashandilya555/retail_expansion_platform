import { afterEach, expect, test } from "vitest";
import { dayText, timeText } from "./dates";
import { setLocale } from "./locale";

// Times are written in the client's timezone, not the machine's (CI runs in UTC): pin both.
afterEach(() => setLocale(null));

test("a date names its month, has its year only when it isn't this one, and never breaks over two lines", () => {
  setLocale({ timezone: "UTC" });
  const year = new Date().getFullYear();
  expect(dayText(`${year}-03-05T12:00:00Z`)).toMatch(/Mar/);
  expect(dayText(`${year}-03-05T12:00:00Z`)).not.toContain(String(year));
  expect(dayText(`${year - 1}-03-05T12:00:00Z`)).toContain(String(year - 1));
  expect(timeText(`${year}-03-05T12:34:00Z`)).toMatch(/Mar.*12:34/);
  expect(timeText(`${year - 1}-03-05T12:34:00Z`)).not.toContain(" ");
});

test("a time is in the client's timezone, whatever the machine's", () => {
  const year = new Date().getFullYear();
  setLocale({ timezone: "Asia/Dubai" }); // UTC+4
  expect(timeText(`${year}-03-05T12:34:00Z`)).toMatch(/Mar.*4:34/);
});
