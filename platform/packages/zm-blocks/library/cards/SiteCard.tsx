// The site card: what case_table's `view: cards` shows (code, title, priority, status, stages, History and Open), in the
// kit's look, with the city's photo and the person's next task on it.
import { Tooltip } from "@mantine/core";
import { StageTracker } from "@zm/ui";
import { KitButton, Lit } from "@zm/ui/kit";
import { useState, type CSSProperties } from "react";
import { Link } from "react-router";
import { CaseStatus, currentStage, fieldOf, isHidden, PriorityMark, shortName, startFieldText, trackerStages, type CaseRow, type FlowOf } from "../../src/cases";
import { CityPhoto, cityOf } from "../photos/photos";
import type { SiteCardSettings } from "../settings";
import { mainAction, TaskButton, type Task } from "./tasks";

const pathOf = (code: string) => `/app/cases/${encodeURIComponent(code)}`;

/** The city a case is in, by whichever of its fields names one we have a photo of. */
export const cityIn = (c: CaseRow) => Object.entries(c.fields).find(([key, v]) => !isHidden(c, key) && typeof v === "string" && cityOf(v))?.[1] as string | undefined;

export function SiteCard({ row: c, flow, settings, photo, task }: { row: CaseRow; flow: NonNullable<FlowOf>; settings: SiteCardSettings; /** The client's own photo of the site. */ photo?: string; /** The person's next task here. */ task?: Task }) {
  const { photos, subtitle = [], details = [], stages = true } = settings;
  const at = currentStage(c);
  const n = flow.stages.findIndex((s) => s.key === at?.key) + 1;
  const text = (key: string) => (isHidden(c, key) ? "Hidden" : startFieldText(flow, key, c.fields[key]));
  const has = (key: string) => isHidden(c, key) || !["", null, undefined].includes(c.fields[key] as string);
  const line = subtitle.filter(has).map(text).join(", ");
  const facts = details.filter((key) => has(key) && !subtitle.includes(key));
  const city = cityIn(c);
  const marks = (
    <span className="zl-site-marks">
      <PriorityMark level={c.priority} />
      <CaseStatus c={c} flow={flow} />
    </span>
  );
  return (
    <Lit className="zl-site" aria-label={`${c.code} ${c.title}`}>
      {photos !== "none" && (
        <div className="zl-site-art">
          <CityPhoto city={city} own={photo} of={c.code} {...(photos !== "city" && { kind: photos })} />
          {marks}
        </div>
      )}
      <div className="zl-site-in">
        <div className="zl-site-top">
          <span className="zl-code">{c.code}</span>
          {photos === "none" && marks}
        </div>
        <div>
          <h3 className="zl-name">{c.title}</h3>
          {line && <p className="zl-quiet">{line}</p>}
        </div>
        {stages && (
          <div>
            <p className="zl-between">
              <span>{at ? `At ${shortName(flow, at.key)}` : "Not started"}</span>
              {n > 0 && <span className="zl-quiet">{`${n} of ${flow.stages.length}`}</span>}
            </p>
            <StageTracker compact stages={trackerStages(c.stages, flow)} label={`${c.code} stages`} />
          </div>
        )}
        {facts.length > 0 && (
          <dl className="zl-pairs">
            {facts.map((key) => (
              <div key={key}>
                <dt>{fieldOf(flow, key)?.label ?? key}</dt>
                <dd>{text(key)}</dd>
              </div>
            ))}
          </dl>
        )}
        <div className="zl-site-foot">
          {settings.task && task && mainAction(task) !== "open" && (
            <Tooltip label={task.name} withArrow>
              <span className="zl-push">
                <TaskButton task={task} size="sm" />
              </span>
            </Tooltip>
          )}
          <KitButton kind="bare" size="sm" component={Link} to={`${pathOf(c.code)}?tab=activity`} aria-label={`History of ${c.code}`}>
            History
          </KitButton>
          <KitButton kind="go" size="sm" component={Link} to={pathOf(c.code)} aria-label={`Open ${c.code}`}>
            Open
          </KitButton>
        </div>
      </div>
    </Lit>
  );
}

/** The cards in columns, the same gaps as the tiles and charts above them; they arrive one after the other. Past `most`
 * the rest wait behind "Show all". */
export function SiteCards({ rows, flow, settings, taskOf, photoOf }: { rows: CaseRow[]; flow: NonNullable<FlowOf>; settings: SiteCardSettings; taskOf?: (row: CaseRow) => Task | undefined; photoOf?: (row: CaseRow) => string | undefined }) {
  const [all, setAll] = useState(false);
  const most = settings.most ?? 12;
  return (
    <div className="zl-some">
      <ul className="zl-cards">
        {(all ? rows : rows.slice(0, most)).map((row, i) => (
          <li key={row.code} className="zm-enter" style={{ "--i": Math.min(i % most, 8) } as CSSProperties}>
            <SiteCard row={row} flow={flow} settings={settings} task={taskOf?.(row)} photo={photoOf?.(row)} />
          </li>
        ))}
      </ul>
      {rows.length > most && (
        <KitButton kind="line" onClick={() => setAll(!all)}>
          {all ? "Show fewer" : `Show all ${rows.length}`}
        </KitButton>
      )}
    </div>
  );
}
