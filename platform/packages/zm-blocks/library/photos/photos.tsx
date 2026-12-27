// City photos, picked by rule: a page says "city" (or a kind), never a file. The files are static, beside the app's
// JavaScript; the app says where they are served (`PhotoFiles`). Credits: CREDITS.md, nothing on screen.
import { createContext, useContext } from "react";
import library from "./catalogue.json";

export const PHOTO_KINDS = ["landmark", "street", "skyline", "water", "cafe"] as const;
export type PhotoKind = (typeof PHOTO_KINDS)[number];
/** `focus`: the point that stays in view when the photo is cropped, in percent. */
export type Photo = { key: string; kind: PhotoKind; shows: string; focus: [number, number]; file: string };
export type City = { key: string; name: string; also: string[]; state: string; tier: number; cover: string; photos: Photo[] };

export const CITIES = library.cities as unknown as City[];
const BY_NAME = new Map(CITIES.flatMap((c) => [c.name, ...c.also].map((name) => [name.toLowerCase(), c] as const)));
/** A city by any of its names ("Bangalore"). */
export const cityOf = (name: string | null | undefined): City | undefined => (name ? BY_NAME.get(name.trim().toLowerCase()) : undefined);

/** Codes that follow each other land far apart (FNV-1a), so neighbours rarely share a photo. */
const turn = (text: string) => [...text].reduce((n, c) => Math.imul(n ^ c.charCodeAt(0), 16777619), -2128831035) >>> 0;

/** The photo for a city: of the `kind` asked for, else its cover; `of` (a case's code) shares the city's photos out over
 * its cases, the same one each time. A café could be anywhere, so it shows only when asked for. Undefined: we have none, and another city's is never shown instead. */
export function photoFor(city: string | null | undefined, { kind, of }: { kind?: PhotoKind; of?: string } = {}): Photo | undefined {
  const c = cityOf(city);
  if (!c) return undefined;
  const cover = c.photos.find((p) => p.key === c.cover) ?? c.photos[0];
  if (kind) return c.photos.find((p) => p.kind === kind) ?? cover;
  const places = c.photos.filter((p) => p.kind !== "cafe");
  return of && places.length > 0 ? places[turn(of) % places.length] : cover;
}

/** Where a photo's file is served. Without one, every picture is the pattern. */
export const PhotoFiles = createContext<(file: string) => string | undefined>(() => undefined);

/** A picture that fills its (positioned) parent: the client's own (`own`), the city's, or a pattern in the look's colours. */
export function CityPhoto({ city, kind, of, own }: { city?: string | null; kind?: PhotoKind; of?: string; own?: string }) {
  const urlOf = useContext(PhotoFiles);
  const photo = own ? undefined : photoFor(city, { kind, of });
  const src = own ?? (photo && urlOf(photo.file));
  if (!src) return <span className="zl-photo zl-weave" aria-hidden />;
  return <img className="zl-photo" src={src} alt="" loading="lazy" decoding="async" draggable={false} style={photo && { objectPosition: `${photo.focus[0]}% ${photo.focus[1]}%` }} />;
}
