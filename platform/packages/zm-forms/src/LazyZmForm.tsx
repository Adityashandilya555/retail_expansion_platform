// The ZmForm other packages import (S3-55): the form, its field types and its help formatting load the first time a
// page shows a form (a task, "New <case>", a correction), so the client app's initial JS stays within its budget
// (apps/web check-build). This package's own tests render the real ZmForm from ./ZmForm.
import { Skeleton, Stack } from "@mantine/core";
import { Suspense, lazy } from "react";
import type { ZmFormProps } from "./ZmForm";

const Form = lazy(() => import("./ZmForm").then((m) => ({ default: m.ZmForm })));

export function ZmForm(props: ZmFormProps) {
  return (
    <Suspense
      fallback={
        <Stack role="status" gap="sm" aria-busy="true" aria-label="Loading the form">
          <Skeleton h={36} />
          <Skeleton h={36} />
          <Skeleton h={36} w="40%" />
        </Stack>
      }
    >
      <Form {...props} />
    </Suspense>
  );
}
