import { Button, Group, Stack, Text, TextInput } from "@mantine/core";
import { useClipboard } from "@mantine/hooks";
import { timeText } from "./dates";
import { Notice } from "./Notice";

/** A one-time invite link (S3-01) for the inviter to copy and hand over, shown once, right after the
 * invite: the API never answers it again. Read-only, so it can still be selected by hand when the
 * browser has no clipboard (plain http) or refuses it, which the panel then says. With email not set
 * up (`emailed` false, issue 472) it says the invite wasn't sent: the link is the only way in. While
 * nobody knows yet (`emailed` null) it promises neither. A password link (issue 711) is one too, under its own `label`. */
export function InviteLink({ url, expiresAt, emailed, label = "Invite link" }: { url: string; expiresAt: string; emailed: boolean | null; label?: string }) {
  const clipboard = useClipboard();
  const until = timeText(expiresAt);
  return (
    <Stack gap="xs">
      {emailed === false && (
        <Notice tone="warning" title="The email wasn't sent">
          <Text size="sm">Email isn't set up. Copy the link and send it to them yourself.</Text>
        </Notice>
      )}
      <Group align="flex-end" wrap="nowrap" gap="xs">
        <TextInput
          flex={1}
          readOnly
          label={label}
          description={`Works once, until ${until}.${emailed ? " We'll email it too; if it doesn't arrive, send them this link." : emailed === null ? " If no email reaches them, send it to them yourself." : ""}`}
          value={url}
          onFocus={(e) => e.currentTarget.select()}
        />
        <Button variant="default" onClick={() => clipboard.copy(url)}>
          {clipboard.copied ? "Copied" : "Copy link"}
        </Button>
      </Group>
      {clipboard.error && (
        <Text size="sm" role="alert">
          This browser didn't let us copy. Select the link and copy it yourself: it isn't shown again.
        </Text>
      )}
    </Stack>
  );
}
