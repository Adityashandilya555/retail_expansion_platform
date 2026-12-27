// The photos' addresses, beside the app's JavaScript: only the blocks loaded lazily import this, so a page without a
// photo never asks for one, and the browser fetches only those on screen.
const FILES = import.meta.glob<string>("./*.webp", { query: "?url", import: "default", eager: true });

export const photoUrl = (file: string): string | undefined => FILES[`./${file}`];
