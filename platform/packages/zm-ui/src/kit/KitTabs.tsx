import { FloatingIndicator, Tabs } from "@mantine/core";
import type { LucideIcon } from "lucide-react";
import { useState, type ReactNode } from "react";
import { useOwnColours } from "./Ground";

export type KitTab = { key: string; label: string; count?: number | string; icon?: LucideIcon };

/** Tabs as one round bar: the chosen one's fill slides to it, and past its width the bar scrolls sideways. `children` are
 * the panels (`Tabs.Panel`), or whatever the tabs filter. `value` null: none is chosen (a KPI tile took over). */
export function KitTabs({ tabs, value, onChange, label, size = "md", children }: { tabs: KitTab[]; value: string | null; onChange: (key: string) => void; label: string; size?: "sm" | "md"; children?: ReactNode }) {
  const own = useOwnColours();
  const [bar, setBar] = useState<HTMLDivElement | null>(null);
  const [buttons, setButtons] = useState<Record<string, HTMLButtonElement | null>>({});
  return (
    <Tabs value={value} onChange={(key) => key && onChange(key)} unstyled className="zk-tabs-root">
      <div className="zk zk-tabs" data-size={size} style={own}>
        <Tabs.List ref={setBar} className="zk-tabs-bar" aria-label={label}>
          {tabs.map(({ key, label: name, count, icon: Icon }) => (
            <Tabs.Tab key={key} value={key} className="zk-tab" ref={(el) => setButtons((all) => (all[key] === el || !el ? all : { ...all, [key]: el }))}>
              {Icon && <Icon size={16} strokeWidth={1.8} aria-hidden />}
              {/* a real space before the count, so the tab's name reads "Tasks 3" */}
              {count === undefined ? name : `${name} `}
              {count !== undefined && <b>{count}</b>}
            </Tabs.Tab>
          ))}
          <FloatingIndicator target={value ? buttons[value] : null} parent={bar} className="zk-tab-on" />
        </Tabs.List>
      </div>
      {children}
    </Tabs>
  );
}
