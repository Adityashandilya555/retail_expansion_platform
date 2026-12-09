import { fireEvent, screen } from "@testing-library/react";
import { expect, test } from "vitest";
import { AppFrame } from "./AppFrame";
import { BrandImage, BrandMark, FILLER_SEEDS, Monogram, initials } from "./Monogram";
import { AuthCard } from "./SignIn";
import { expectNoAxeViolations, renderWithZm } from "./test";

const markup = (seed: string, fillerSeed = 0) =>
  renderWithZm(<Monogram name="Matrix Retail" seed={seed} fillerSeed={fillerSeed} label="Matrix Retail" />).container.innerHTML;

test("initials: two words' first letters, or a one-word name's first two", () => {
  expect(initials("Matrix Retail")).toBe("MR");
  expect(initials("pilot-local")).toBe("PL");
  expect(initials("Chaayos")).toBe("CH");
  expect(initials("  ")).toBe("?");
});

test("the generated mark is the same on every load, and the six seeds give six patterns", () => {
  expect(markup("matrix-retail")).toBe(markup("matrix-retail"));
  expect(markup("matrix-retail")).not.toBe(markup("qsr-local"));
  const patterns = new Set(
    Array.from({ length: FILLER_SEEDS }, (_, n) => {
      const { container } = renderWithZm(<Monogram name="Matrix Retail" seed="matrix-retail" fillerSeed={n} />);
      return container.querySelector("svg")?.getAttribute("data-pattern");
    }),
  );
  expect(patterns.size).toBe(FILLER_SEEDS);
  // the look's colours, never a colour of its own
  expect(markup("matrix-retail")).toContain("var(--mantine-primary-color-filled)");
  expect(screen.getAllByRole("img", { name: "Matrix Retail" })[0]?.textContent).toBe("MR");
});

test("no logo: the sidebar and sign-in show the generated mark with the client's initials", async () => {
  const { container } = renderWithZm(
    <AppFrame clientName="Matrix Retail" brand={{ seed: "matrix-retail" }} nav={[]}>
      <p>Page</p>
    </AppFrame>,
  );
  expect(container.querySelector("header svg[data-pattern]")?.textContent).toBe("MR");
  expect(screen.getByText("Matrix Retail")).toBeDefined();
  await expectNoAxeViolations(container);
  renderWithZm(
    <AuthCard title="Matrix Retail" brand={<BrandMark name="Matrix Retail" brand={{ seed: "matrix-retail" }} />}>
      <p>Form</p>
    </AuthCard>,
  );
  expect(screen.getByRole("img", { name: "Matrix Retail" }).textContent).toBe("MR");
  expect(screen.queryByText("Z-Matrix")).toBeNull();
});

test("an uploaded logo stands for the name in the sidebar; collapsed, the mark", () => {
  const brand = { seed: "matrix-retail", logoUrl: "https://api.test/brand/logo.svg", markUrl: "https://api.test/brand/mark.png" };
  renderWithZm(
    <AppFrame clientName="Matrix Retail" brand={brand} nav={[]}>
      <p>Page</p>
    </AppFrame>,
  );
  expect(screen.getByRole("img", { name: "Matrix Retail" }).getAttribute("src")).toBe(brand.logoUrl);
  fireEvent.click(screen.getByRole("button", { name: "Collapse sidebar" }));
  const mark = document.querySelector("header img");
  expect(mark?.getAttribute("src")).toBe(brand.markUrl);
  expect(mark?.getAttribute("alt")).toBe(""); // the name beside it says it
});

test("a logo that fails to load falls back to the generated mark", () => {
  renderWithZm(<BrandMark name="Matrix Retail" variant="logo" brand={{ seed: "m", logoUrl: "https://api.test/expired.svg" }} />);
  fireEvent.error(screen.getByRole("img", { name: "Matrix Retail" }));
  expect(screen.getByRole("img", { name: "Matrix Retail" }).tagName.toLowerCase()).toBe("svg");
});

test("a brand image keeps its focal point; a missing or broken one draws the look's pattern", () => {
  const { container } = renderWithZm(
    <>
      <BrandImage src="https://api.test/a-1600.webp" srcSmall="https://api.test/a-800.webp" alt="The store" focal={{ x: 0.25, y: 0.75 }} />
      <BrandImage src={null} alt="Removed" />
    </>,
  );
  const photo = screen.getByRole("img", { name: "The store" });
  expect(photo.style.objectPosition).toBe("25% 75%");
  expect(photo.getAttribute("srcset")).toContain("a-800.webp 800w");
  expect(container.querySelectorAll(".zm-canvas[data-filler]")).toHaveLength(1);
  fireEvent.error(photo);
  expect(screen.queryByRole("img", { name: "The store" })).toBeNull();
  expect(container.querySelectorAll(".zm-canvas[data-filler]")).toHaveLength(2);
});
