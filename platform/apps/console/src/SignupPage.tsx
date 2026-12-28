// Our own sign-up page's two lists (`@zm/blocks/signup`): the brands we work with, on the hill under its form, and the
// technologies we use, in orbit round our logo. Saved at once, for every visitor: no draft and no publish.
import { Button, Center, FileButton, Group, Loader, Paper, SimpleGrid, Stack, Text, TextInput, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { notifyError, notifyInfo, PageHeader } from "@zm/ui";
import { lazy, Suspense, useState } from "react";
import { useNavigate } from "react-router";
import { api, apiLink, must } from "./session";

type Page = components["schemas"]["SignupPageOut"];
const SignUpPage = lazy(() => import("@zm/blocks/signup").then((m) => ({ default: m.SignUpPage })));

const TYPES = "image/svg+xml,image/png,image/jpeg,image/webp";
const LISTS = [
  { kind: "brands", title: "Brands we work with", about: "They ride over the hill under the form. Add a company once it has agreed to be shown.", one: "Brand", most: 60, round: "50%" },
  { kind: "technologies", title: "Technologies we use", about: "They circle our logo on the right: the first two thirds on the outer ring, the rest on the inner one.", one: "Technology", most: 24, round: "23.5%" },
] as const;

const usePage = () => useQuery({ queryKey: ["signup-page"], queryFn: () => must(api.GET("/signup-page")) });

function List({ kind, title, about, one, most, round, logos }: (typeof LISTS)[number] & { logos: Page["brands"] }) {
  const queries = useQueryClient();
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const known = logos.some((l) => l.name.toLowerCase() === name.trim().toLowerCase());

  async function run(call: () => Promise<Page>, failed: string) {
    setBusy(true);
    try {
      await call();
      // read afresh rather than taken from the answer, which can be older than a change to the other list
      await queries.invalidateQueries({ queryKey: ["signup-page"] });
      return true;
    } catch (e) {
      notifyError(e instanceof Error && !(e instanceof TypeError) && e.message !== "Request failed" ? e.message : failed);
      return false;
    } finally {
      setBusy(false);
    }
  }
  async function save(file: File | null) {
    if (!file) return;
    const raw = (body: unknown) => body as BodyInit;
    const saved = await run(
      () => must(api.PUT("/owner/signup-page/{kind}", { params: { path: { kind }, query: { name: name.trim() } }, body: raw(file) as never, bodySerializer: raw, headers: { "content-type": file.type } })),
      "Couldn't save the logo.",
    );
    if (saved) setName("");
  }

  return (
    <Stack component="section" aria-label={title} gap="sm">
      <Title order={2} size="h3">
        {title} ({logos.length} of {most})
      </Title>
      <Text size="sm">{about}</Text>
      <Group align="flex-end">
        <TextInput label={one} placeholder="Name" value={name} onChange={(e) => setName(e.currentTarget.value)} maxLength={60} w={280} />
        <FileButton accept={TYPES} onChange={(f) => void save(f)}>
          {(props) => (
            <Button {...props} variant="default" disabled={busy || !name.trim() || (!known && logos.length >= most)}>
              {known ? "Replace its logo" : "Upload logo and add"}
            </Button>
          )}
        </FileButton>
      </Group>
      <Text size="xs" c="dimmed">
        A square SVG, PNG, JPEG or WebP looks best. A name that is already here gets the new logo.
      </Text>
      {logos.length === 0 && <Text size="sm">None yet: the page leaves this part out.</Text>}
      <SimpleGrid cols={{ base: 2, sm: 3, md: 4, lg: 6 }}>
        {logos.map((l) => (
          <Paper key={l.id} withBorder p="sm">
            <Stack gap="xs" align="center">
              <img src={apiLink(l.logo) ?? undefined} alt="" width={56} height={56} style={{ objectFit: "contain", background: "white", borderRadius: round, padding: kind === "technologies" ? 12 : 0 }} />
              <Text size="sm" fw={500} ta="center">
                {l.name}
              </Text>
              <Button variant="subtle" size="compact-sm" disabled={busy} aria-label={`Remove ${l.name}`} onClick={() => void run(() => must(api.DELETE("/owner/signup-page/{kind}/{logo_id}", { params: { path: { kind, logo_id: l.id } } })), `Couldn't remove ${l.name}.`)}>
                Remove
              </Button>
            </Stack>
          </Paper>
        ))}
      </SimpleGrid>
    </Stack>
  );
}

/** `/signup-page` */
export function SignupLists() {
  const page = usePage();
  return (
    <Stack gap="xl">
      <PageHeader
        title="Sign-up page"
        description="The logos on our own sign-up page. A change here is on the page the next time it opens."
        actions={
          <Button component="a" href="/signup-page/preview" target="_blank" variant="default">
            Preview the page
          </Button>
        }
      />
      {page.isError && <Text size="sm">Couldn't load the page's logos. Reload to try again.</Text>}
      {page.data && LISTS.map((list) => <List key={list.kind} {...list} logos={page.data[list.kind]} />)}
    </Stack>
  );
}

/** `/signup-page/preview`: the page as a visitor sees it, with nothing behind its buttons. */
export function SignupPreview() {
  const navigate = useNavigate();
  const page = usePage();
  const wait = (
    <Center mih="100vh">
      <Loader aria-label="Opening the preview" />
    </Center>
  );
  if (!page.data) return page.isError ? <Text p="xl">Couldn't load the page's logos. Reload to try again.</Text> : wait;
  const shown = (logos: Page["brands"]) => logos.map(({ name, logo }) => ({ name, logo: apiLink(logo) ?? "" }));
  return (
    <Suspense fallback={wait}>
      <SignUpPage
        brands={shown(page.data.brands)}
        technologies={shown(page.data.technologies)}
        onSignUp={() => notifyInfo("Preview", "No account was made.")}
        onSignIn={() => navigate("/signup-page")}
      />
    </Suspense>
  );
}
