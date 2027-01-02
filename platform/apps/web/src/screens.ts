// The screens of a preview, as the API names them (issue 740, zm_api.screens): `page:legal`, `case:<flow>`,
// `start:<flow>` and `step:<task id>`.

/** Where in the app a screen is; its first page for anything else. A page is its own address; the others need a sample
 * case or a form first, which PreviewScreen finds. */
export function screenPath(screen: string | null): string {
  const [, kind, key] = /^(page|case|start|step):([A-Za-z][A-Za-z0-9_-]*)$/.exec(screen ?? "") ?? [];
  if (!kind || !key) return "/app";
  return kind === "page" ? `/app/${key}` : `/app/open/${kind}/${key}`;
}
