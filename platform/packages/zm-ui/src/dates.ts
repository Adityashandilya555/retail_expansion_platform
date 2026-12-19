import { dateFormat } from "./locale";

// Dates as people read them, in their own language: the month in letters (12/11/2026 reads as two different days),
// the year only when it isn't this one, and never broken over two lines.
// They are written in the client's format and timezone (`locale.ts`), as its deadlines are counted.
const text = (at: string, time: boolean) => {
  const date = new Date(at);
  return dateFormat({
    day: "numeric",
    month: "short",
    year: date.getFullYear() === new Date().getFullYear() ? undefined : "numeric",
    ...(time && { hour: "numeric", minute: "2-digit" }),
  })
    .format(date)
    .replace(/ /g, "\u00a0");
};
export const dayText = (at: string) => text(at, false);
export const timeText = (at: string) => text(at, true);
