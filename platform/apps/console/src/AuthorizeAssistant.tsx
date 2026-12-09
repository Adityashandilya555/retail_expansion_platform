// Consent for an assistant's sign-in (S3-06): claude.ai or ChatGPT sent the owner here, through the
// API's /oauth/authorize, to approve or deny it. Either answer goes back to the assistant.
import { Button, Center, Group, Loader, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import type { paths } from "@zm/api-client";
import { AuthCard, Notice } from "@zm/ui";
import { useState } from "react";
import { useSearchParams } from "react-router";
import { api, must } from "./session";

type AuthorizeParams = paths["/owner/oauth/request"]["get"]["parameters"]["query"];

const KEYS = ["client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method", "state", "scope", "resource"] as const;

/** Sends the browser on: a seam, so tests can see where to. */
export const go = { to: (url: string) => window.location.assign(url) };

export function AuthorizeAssistant() {
  const [search] = useSearchParams();
  const query = Object.fromEntries(KEYS.flatMap((k) => (search.get(k) === null ? [] : [[k, search.get(k)]]))) as AuthorizeParams;
  const asked = useQuery({
    queryKey: ["oauth-request", search.toString()],
    queryFn: () => must(api.GET("/owner/oauth/request", { params: { query } })),
  });
  const [busy, setBusy] = useState<"allow" | "deny" | null>(null);
  const [failed, setFailed] = useState<string | null>(null);

  async function answer(approve: boolean) {
    setBusy(approve ? "allow" : "deny");
    setFailed(null);
    try {
      const { redirect_to } = await must(api.POST("/owner/oauth/authorize", { body: { ...query, approve } }));
      go.to(redirect_to);
    } catch (e) {
      setFailed(e instanceof Error && !(e instanceof TypeError) ? e.message : "Couldn't reach Z-Matrix. Try again.");
      setBusy(null);
    }
  }

  if (asked.isLoading) {
    return (
      <Center mih="40vh">
        <Loader aria-label="Checking the sign-in" />
      </Center>
    );
  }
  if (!asked.data) {
    return (
      <AuthCard title="This sign-in can't go ahead" description="Start connecting the assistant again from its settings.">
        <Notice tone="error" title="Not a valid sign-in">
          {asked.error instanceof Error ? asked.error.message : "Something went wrong."}
        </Notice>
      </AuthCard>
    );
  }
  const { client_name, redirect_host } = asked.data;
  return (
    <AuthCard title={`Allow ${client_name} to work on your clients' drafts?`} description="It acts as you, through the same tools as the console's agent.">
      <Stack gap="md">
        <Text size="sm">
          It can read every client and change their drafts. It can't publish: a person still previews and publishes here. You can sign it out at any time on the AI
          assistants page.
        </Text>
        <Text size="sm">
          After you answer, you go back to <strong>{redirect_host}</strong>. If that isn't the assistant you were connecting, deny.
        </Text>
        {failed && (
          <Notice tone="error" title="Couldn't answer">
            {failed}
          </Notice>
        )}
        <Group justify="flex-end" gap="xs">
          <Button variant="default" loading={busy === "deny"} disabled={busy !== null} onClick={() => void answer(false)}>
            Deny
          </Button>
          <Button loading={busy === "allow"} disabled={busy !== null} onClick={() => void answer(true)}>
            Allow
          </Button>
        </Group>
      </Stack>
    </AuthCard>
  );
}
