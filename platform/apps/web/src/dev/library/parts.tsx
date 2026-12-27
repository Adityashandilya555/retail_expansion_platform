// Small things the pages of /dev/library share.
import type { ReactNode } from "react";

/** `light_rays` as words: "Light rays". */
export const sentence = (key: string) => key.charAt(0).toUpperCase() + key.slice(1).replaceAll("_", " ");
export const words = (list: readonly string[]) => list.map((key) => ({ key, label: sentence(key) }));
export const Choice = ({ label, children }: { label: string; children: ReactNode }) => (
  <div>
    <span>{label}</span>
    {children}
  </div>
);
