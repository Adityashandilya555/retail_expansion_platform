import { expect, test } from "vitest";
import { dayText, timeText } from "./dates";

test("a date names its month, has its year only when it isn't this one, and never breaks over two lines", () => {
  const year = new Date().getFullYear();
  expect(dayText(`${year}-03-05T12:00:00`)).toMatch(/Mar/);
  expect(dayText(`${year}-03-05T12:00:00`)).not.toContain(String(year));
  expect(dayText(`${year - 1}-03-05T12:00:00`)).toContain(String(year - 1));
  expect(timeText(`${year}-03-05T12:34:00`)).toMatch(/Mar.*34/);
  expect(timeText(`${year - 1}-03-05T12:34:00`)).not.toContain(" ");
});
