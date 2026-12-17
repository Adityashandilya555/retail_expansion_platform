import { ActionIcon, Group, Text, Title } from "@mantine/core";
import { ArrowLeft } from "lucide-react";
import type { ReactNode } from "react";

export function PageHeader({
  title,
  description,
  tabs,
  actions,
  onBack,
  backLabel = "Back",
}: {
  title: string;
  description?: ReactNode;
  /** The page's tab list: beside the title, or under a title that leaves no room. */
  tabs?: ReactNode;
  actions?: ReactNode;
  onBack?: () => void;
  backLabel?: string;
}) {
  return (
    <Group justify="space-between" align="flex-start" mb="lg">
      {/* on a phone the actions go under the title; a long description alone never pushes them there */}
      <Group gap="md" miw={0} flex="1 1 220px" align="flex-start">
        <Group gap="sm" align="flex-start" wrap="nowrap" miw={0} flex={tabs ? undefined : 1}>
          {onBack && (
            <ActionIcon variant="subtle" color="gray" size="lg" aria-label={backLabel} onClick={onBack}>
              <ArrowLeft size={18} strokeWidth={1.5} aria-hidden />
            </ActionIcon>
          )}
          <div>
            <Title order={1} size="h2">
              {title}
            </Title>
            {description && (
              <Text c="dimmed" size="sm">
                {description}
              </Text>
            )}
          </div>
        </Group>
        {tabs}
      </Group>
      {actions && <Group gap="xs">{actions}</Group>}
    </Group>
  );
}
