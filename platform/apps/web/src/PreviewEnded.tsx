import { Center, Stack, Text, Title } from "@mantine/core";
import { ZmProvider } from "@zm/ui";

/** A preview whose token ended (issue 740). In the console's own frame the next token brings it back by itself. */
export default function PreviewEnded() {
  return (
    <ZmProvider>
      <Center mih="100vh" p="md">
        <Stack align="center" gap="xs" maw={420}>
          <Title order={1} size="h3">
            This preview has ended
          </Title>
          <Text ta="center">To open it again, press Preview on the client's page in the owner console.</Text>
        </Stack>
      </Center>
    </ZmProvider>
  );
}
