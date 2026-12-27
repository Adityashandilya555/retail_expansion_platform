import { Stack, Tabs } from "@mantine/core";
import { useSearchParams } from "react-router";
import type { LayoutProps } from "../../src/registry";
import manifest from "./manifest.json";

const TABS = manifest.regions.map((r) => r.key).filter((key) => key !== "header");
const label = (key: string) => key.charAt(0).toUpperCase() + key.slice(1);

/** `case`: the header, then one tab per non-empty region: those the page's `tabs` lists, in its order and under its
 * names, then the rest (issue 464). The open tab lives in `?tab=`, by its region's key. A link naming a comment
 * (`?comment=`, a mention's notice) and no tab opens the tab holding `case_comments`. */
export function CaseLayout({ regions, placed = {}, tabs: arranged }: LayoutProps) {
  const [params, setParams] = useSearchParams();
  const listed = arranged ?? [];
  const tabs = [...new Set([...listed.map((t) => t.region), ...TABS])].filter((key) => TABS.includes(key) && regions[key]);
  const asked = params.get("tab");
  const comments = params.has("comment") ? tabs.find((key) => placed[key]?.includes("case_comments")) : undefined;
  const open = asked && tabs.includes(asked) ? asked : (comments ?? tabs[0] ?? null);

  return (
    <Stack gap="lg">
      {regions.header}
      {tabs.length > 0 && (
        <Tabs
          value={open}
          keepMounted={false}
          onChange={(tab) =>
            tab &&
            setParams(
              (p) => {
                p.set("tab", tab);
                p.delete("comment"); // the comment was opened once; a tab picked later stays picked
                return p;
              },
              { replace: true },
            )
          }
        >
          <Tabs.List>
            {tabs.map((key) => (
              <Tabs.Tab key={key} value={key}>
                {listed.find((t) => t.region === key)?.label ?? label(key)}
              </Tabs.Tab>
            ))}
          </Tabs.List>
          {tabs.map((key) => (
            <Tabs.Panel key={key} value={key} pt="lg">
              <Stack gap="lg">{regions[key]}</Stack>
            </Tabs.Panel>
          ))}
        </Tabs>
      )}
    </Stack>
  );
}
