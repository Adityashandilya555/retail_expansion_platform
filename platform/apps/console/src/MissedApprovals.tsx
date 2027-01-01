// The question before Publish (issue 844): running sites have already done a step the draft adds an approval to. Ask them for
// just that approval, move them without it, leave them on their release, or have the stage redone. Nothing to ask, nothing shown.
import { Paper, Radio, Stack, Text } from "@mantine/core";
import type { components } from "@zm/api-client";
import type { CaseNouns } from "./nouns";

export type Asks = components["schemas"]["PublishAsksOut"];
type Ask = Asks["asks"][number];
export type MissedChoice = Ask["choice"];

export function MissedApprovals({ asks, chosen, choose, nouns }: { asks: Ask[]; chosen: Record<string, MissedChoice>; choose: (key: string, choice: MissedChoice) => void; nouns: CaseNouns }) {
  return asks.map((a) => {
    const n = a.sites.length;
    const sites = n === 1 ? `1 ${nouns.one}` : `${n} ${nouns.many}`;
    return (
      <Paper key={a.key} withBorder p="sm">
        <Radio.Group
          label={`${sites} already passed ${a.step}${a.imported ? " before the import" : ""}. Ask ${n === 1 ? "it" : "them"} for the new approval?`}
          description={`${a.approval}: ${a.sites.join(", ")}`}
          value={chosen[a.key] ?? a.choice}
          onChange={(v) => choose(a.key, v as MissedChoice)}
        >
          <Stack gap="xs" mt="xs">
            <Radio value="ask" label="Ask them" description="Only the stages that need the approval wait for it" />
            <Radio value="keep" label="Only from now on" description={`These ${nouns.many} move and never need it`} />
            <Radio value="leave" label="Leave them on the old release" />
            <Radio value="reopen" label="Redo the stage" description={`These ${nouns.many} move, and do its steps again`} />
          </Stack>
        </Radio.Group>
      </Paper>
    );
  });
}

/** When it can't be worked out, the release's own default holds: Publish says so instead of stopping. */
export function AsksUnknown({ nouns }: { nouns: CaseNouns }) {
  return <Text size="sm">{`Couldn't check which running ${nouns.many} miss an approval this release adds. They are asked for it once they move, except for steps done before an import.`}</Text>;
}
