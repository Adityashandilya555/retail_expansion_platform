// `/app/admin/assistants`: a client admin connects their own Claude to `/app/mcp` with a personal token. It gets the flow
// tools only, on that admin's private copy: it can draw a change and send it for review, nothing else.
import { List, Paper, SimpleGrid, Stack, Text, ThemeIcon, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CopyCode, PageHeader, Tokens } from "@zm/ui";
import { Check, X } from "lucide-react";
import { useState } from "react";
import { must } from "./People";
import { api, assistantUrl } from "./session";
import { caseNouns } from "./nouns";

// a function, so the client's case nouns are read when drawn, after the shell set them
const rules = () => [
  {
    title: "It can",
    icon: Check,
    color: "green",
    items: [
      "Read your live workflow: flows, stages, steps and forms",
      "Draw a changed version and check it",
      "Send that version to us as a change request",
      "See how your change requests are doing",
    ],
  },
  {
    title: "It can't",
    icon: X,
    color: "gray",
    items: [
      "Change the live workflow",
      `See your ${caseNouns().many}, files or anything people typed`,
      "See or change people, or change departments and roles",
      "Reach any other company's workspace",
    ],
  },
];

export function Assistants({ client }: { client: string }) {
  const queries = useQueryClient();
  const tokens = useQuery({ queryKey: ["assistant-tokens"], queryFn: () => must(api.GET("/app/admin/assistant-tokens")) });
  const [token, setToken] = useState<string | null>(null);
  const refresh = () => queries.invalidateQueries({ queryKey: ["assistant-tokens"] });
  const url = assistantUrl();
  const secret = token ?? "zmcat_…";

  return (
    <>
      <PageHeader title="AI assistants" description="Connect your own Claude, so you can ask for workflow changes from there." />
      <Stack gap="xl" maw={980}>
        <SimpleGrid cols={{ base: 1, sm: 2 }}>
          {rules().map(({ title, icon: Icon, color, items }) => (
            <Paper key={title} withBorder radius="lg" p="lg">
              <Title order={2} size="h5" mb="sm">
                {title}
              </Title>
              <List
                spacing="xs"
                size="sm"
                center
                icon={
                  <ThemeIcon variant="light" color={color} size={20} radius="xl">
                    <Icon size={12} strokeWidth={2.4} aria-hidden />
                  </ThemeIcon>
                }
              >
                {items.map((item) => (
                  <List.Item key={item}>{item}</List.Item>
                ))}
              </List>
            </Paper>
          ))}
        </SimpleGrid>
        <Tokens
          tokens={tokens.data ?? []}
          loading={tokens.isLoading}
          failed={tokens.isError}
          onRetry={() => void tokens.refetch()}
          create={async (name) => {
            const made = await must(api.POST("/app/admin/assistant-tokens", { body: { name } }));
            await refresh();
            return made;
          }}
          revoke={async (id) => {
            // a 204 has no body, so not `must` (it reads a missing body as a failure)
            const { error } = await api.DELETE("/app/admin/assistant-tokens/{token_id}", { params: { path: { token_id: id } } });
            if (error) throw new Error(error.detail ?? "Request failed");
            await refresh();
          }}
          onMade={setToken}
        />
        <Stack gap="xs">
          <Title order={2} size="h5">
            Connect
          </Title>
          <Text size="sm">Claude Code: run this{token ? "" : " with your token in place"}.</Text>
          <CopyCode label="Copy the Claude Code command">{`claude mcp add --transport http ${client} ${url} --header "Authorization: Bearer ${secret}"`}</CopyCode>
          <Text size="sm">Claude Desktop: add this server to its config (needs Node).</Text>
          <CopyCode label="Copy the Claude Desktop config">
            {JSON.stringify({ mcpServers: { [client]: { command: "npx", args: ["mcp-remote", url, "--header", "Authorization:${ZM_TOKEN}"], env: { ZM_TOKEN: `Bearer ${secret}` } } } }, null, 2)}
          </CopyCode>
          <Text size="sm">Then ask Claude, for example: “Show me our workflow, add a budget check before the last stage, and send it as a change request.”</Text>
          <Text size="sm">What it draws also shows on your Workflow page, where you can look at it before it's sent. Claude in the browser (claude.ai) can't connect with a token yet.</Text>
        </Stack>
      </Stack>
    </>
  );
}
