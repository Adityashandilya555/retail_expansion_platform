// Where blocks find the client's brand images (S3-40): a brand key (welcome_hero's `image`) to a URL.
// The shell provides it once the client's brand assets exist (S3-39); until then nothing resolves and
// a block draws its fallback (welcome_hero: the preset's pattern).
import { createContext, use } from "react";

export type BrandImageResolver = (key: string) => string | null;

export const BrandImages = createContext<BrandImageResolver>(() => null);

/** The URL of the client's brand image `key`, or null (no key, or none uploaded). */
export function useBrandImage(key: string | undefined): string | null {
  const resolve = use(BrandImages);
  return key ? resolve(key) : null;
}
