// What a client calls its cases, for the console's words about them ("Running sites", "New work orders only"): the
// overview's `case_nouns`, from the client's active release (`zm_schema.locale.case_nouns`), else "case"/"cases".
import { useQuery } from "@tanstack/react-query";
import { api, must } from "./session";
import type { components } from "@zm/api-client";

type ClientOverview = components["schemas"]["ClientOverview"];
export type CaseNouns = { one: string; many: string };

export const CASES: CaseNouns = { one: "case", many: "cases" };

/** The client's nouns from the dashboard's overview, else "case"/"cases". */
export function nounsOf(
  overview: ClientOverview[] | undefined,
  clientId: string,
): CaseNouns {
  return (
    (Array.isArray(overview) ? overview : []).find((c) => c.id === clientId)
      ?.case_nouns ?? CASES
  );
}

/** The same, read from the dashboard's overview (cached there; fetched once when the console opens on a client). */
export function useCaseNouns(clientId: string): CaseNouns {
  const overview = useQuery({
    queryKey: ["clients", "overview"],
    queryFn: () => must(api.GET("/owner/clients/overview")),
  });
  return nounsOf(overview.data, clientId);
}

/** "sites" → "Sites". */
export const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
