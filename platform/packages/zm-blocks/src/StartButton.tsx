import { KitButton } from "@zm/ui/kit";
import { Plus } from "lucide-react";
import type { AppUi } from "./registry";
import { StartCase } from "./StartCase";

/** "New <case>" as the kit's main button; nothing for whoever may not start one. Lazy blocks only (it loads the kit). */
export const StartButton = ({ flow }: { flow: AppUi["flows"][number] }) => (
  <StartCase
    flow={flow}
    button={(label, open) => (
      <KitButton kind="main" leftSection={<Plus size={16} aria-hidden />} onClick={open}>
        {label}
      </KitButton>
    )}
  />
);
