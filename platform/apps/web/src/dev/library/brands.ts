import type { Logo } from "@zm/blocks/signup";

const named = (files: Record<string, unknown>): Logo[] => Object.entries(files).map(([path, logo]) => ({ name: path.slice(path.lastIndexOf("/") + 1, -4), logo: String(logo) }));

/** To try the sign-up page with: brands we made up, and the technologies the API starts its own list with. */
export const BRANDS = named(import.meta.glob("./brands/*.svg", { eager: true, query: "?url", import: "default" }));
export const TECHNOLOGIES = named(import.meta.glob("../../../../api/alembic/signup_logos/*.svg", { eager: true, query: "?url", import: "default" }));
