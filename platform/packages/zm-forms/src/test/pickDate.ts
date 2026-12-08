// Picks a date in a @mantine/dates picker that is open (S3-55), as a person would: up to the decade, then down by
// year, month and day. Tests only; the e2e fill() helper does the same in a browser.
import { screen, within } from "@testing-library/react";
import type { UserEvent } from "@testing-library/user-event";

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export async function pickDate(user: UserEvent, iso: string): Promise<void> {
  const [year = 0, month = 1, day = 1] = iso.split("-").map(Number);
  const pickers = await screen.findAllByRole("dialog");
  const picker = pickers[pickers.length - 1] as HTMLElement;
  await user.click(within(picker).getByRole("button", { name: "Pick a month" })); // month → year
  await user.click(within(picker).getByRole("button", { name: "Pick a year" })); // year → decade
  for (let i = 0; i < 20 && !within(picker).queryByRole("button", { name: String(year) }); i++) {
    const first = Number(within(picker).getAllByRole("button", { name: /^\d{4}$/ })[0]?.textContent);
    await user.click(within(picker).getByRole("button", { name: year < first ? "Previous decade" : "Next decade" }));
  }
  await user.click(within(picker).getByRole("button", { name: String(year) }));
  await user.click(within(picker).getByRole("button", { name: MONTHS[month - 1] }));
  const name = `${day} ${new Date(year, month - 1, 1).toLocaleString("en-GB", { month: "long" })} ${year}`;
  await user.click(within(picker).getByRole("button", { name }));
}
