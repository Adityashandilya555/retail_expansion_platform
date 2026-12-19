// What the client calls its cases, for words about cases of any flow on the admin pages ("Bring in sites already under
// way"): the flow's own `case_label`/`case_label_plural` when the release has one flow, else "case"/"cases". The shell
// sets them from `GET /app/ui` (`setCaseNouns`), as `zm_schema.locale.case_nouns` does on the server.

type Named = { case_label: string; case_label_plural: string };

let nouns = { one: "case", many: "cases" };

export function setCaseNouns(flows: readonly Named[] | undefined): void {
  const [only] = flows ?? [];
  nouns =
    flows?.length === 1 && only
      ? {
          one: only.case_label.toLowerCase(),
          many: only.case_label_plural.toLowerCase(),
        }
      : { one: "case", many: "cases" };
}

/** (one, many) in lower case: "site", "sites". */
export const caseNouns = () => nouns;
