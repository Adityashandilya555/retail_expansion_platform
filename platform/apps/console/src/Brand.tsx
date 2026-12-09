// The client's brand (S3-39): its logo, square mark and photos, saved to the draft like the look.
// Uploads go through the API, which checks each file; the previews use links it signs.
import { Box, Button, FileButton, Group, Image, SimpleGrid, Stack, Text, TextInput, Title } from "@mantine/core";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import type { components } from "@zm/api-client";
import { BrandImage, FILLER_SEEDS, Monogram, notifyError } from "@zm/ui";
import { useState } from "react";
import { api, apiLink, must } from "./session";

type DraftOut = components["schemas"]["DraftOut"];
type BrandOut = components["schemas"]["BrandOut"];
type BrandImageIn = components["schemas"]["BrandImage"];
type BrandIn = Partial<components["schemas"]["BrandIn"]>;

const LOGO_TYPES = "image/svg+xml,image/png";
const IMAGE_TYPES = "image/jpeg,image/png,image/webp";
const MAX_IMAGES = 12;
const raw = (body: unknown) => body as BodyInit;

const STEP = 0.05;
const clamp = (v: number) => Math.round(Math.min(1, Math.max(0, v)) * 100) / 100;

/** Picks the point a crop keeps in view: the whole photo, uncropped, so a click lands where it looks; a dot marks the
 * current point. Arrow keys move it for keyboard users; a click the keyboard made (no pointer, `detail` 0) is
 * ignored, since it has no position. */
function FocalPicker({ src, alt, focal, disabled, onPick }: { src: string | null; alt: string; focal?: { x: number; y: number } | null; disabled: boolean; onPick: (focal: { x: number; y: number }) => void }) {
  const at = focal ?? { x: 0.5, y: 0.5 };
  const keys: Record<string, [number, number]> = { ArrowLeft: [-STEP, 0], ArrowRight: [STEP, 0], ArrowUp: [0, -STEP], ArrowDown: [0, STEP] };
  return (
    <Box
      role="slider"
      tabIndex={disabled ? -1 : 0}
      aria-label={`Focal point of ${alt}`}
      aria-valuetext={`${Math.round(at.x * 100)}% across, ${Math.round(at.y * 100)}% down`}
      aria-disabled={disabled}
      pos="relative"
      style={{ cursor: disabled ? "default" : "crosshair", lineHeight: 0 }}
      onClick={(e) => {
        if (disabled || e.detail === 0) return;
        const r = e.currentTarget.getBoundingClientRect();
        onPick({ x: clamp((e.clientX - r.left) / (r.width || 1)), y: clamp((e.clientY - r.top) / (r.height || 1)) });
      }}
      onKeyDown={(e) => {
        const move = keys[e.key];
        if (disabled || !move) return;
        e.preventDefault();
        onPick({ x: clamp(at.x + move[0]), y: clamp(at.y + move[1]) });
      }}
    >
      {src ? <img src={src} alt="" style={{ width: "100%", height: "auto", display: "block", borderRadius: "var(--mantine-radius-md)" }} /> : <BrandImage alt={alt} height={140} />}
      <Box
        aria-hidden
        pos="absolute"
        w={14}
        h={14}
        style={{ left: `${at.x * 100}%`, top: `${at.y * 100}%`, transform: "translate(-50%, -50%)", borderRadius: "50%", border: "2px solid var(--mantine-color-white)", boxShadow: "0 0 0 2px var(--mantine-primary-color-filled)" }}
      />
    </Box>
  );
}

/** The brand panel of a ready client's overview. */
export function Brand({ clientId, clientName, slug }: { clientId: string; clientName: string; slug: string }) {
  const queries = useQueryClient();
  const path = { params: { path: { client_id: clientId } } };
  const brand = useQuery({ queryKey: ["brand", clientId], queryFn: () => must(api.GET("/owner/clients/{client_id}/draft/brand", path)) });
  const [busy, setBusy] = useState(false);
  const [alt, setAlt] = useState("");

  async function run(call: () => Promise<DraftOut>, failed: string) {
    setBusy(true);
    try {
      queries.setQueryData(["draft", clientId], await call());
      await queries.invalidateQueries({ queryKey: ["brand", clientId] });
      return true;
    } catch (e) {
      notifyError(e instanceof Error && e.message !== "Request failed" ? e.message : failed);
      return false;
    } finally {
      setBusy(false);
    }
  }

  const upload = (slot: "logo" | "mark", file: File | null) =>
    file &&
    void run(
      () =>
        must(
          api.PUT("/owner/clients/{client_id}/draft/brand/{slot}", {
            params: { path: { client_id: clientId, slot } },
            body: raw(file) as never,
            bodySerializer: raw,
            headers: { "content-type": file.type },
          }),
        ),
      `Couldn't upload the ${slot}.`,
    );

  const patch = (body: BrandIn) => run(() => must(api.PATCH("/owner/clients/{client_id}/draft/brand", { ...path, body: { remove: [], ...body } })), "Couldn't save the brand.");

  async function addImage(file: File | null) {
    if (!file) return;
    const added = await run(
      () =>
        must(
          api.POST("/owner/clients/{client_id}/draft/brand/images", {
            params: { path: { client_id: clientId }, query: { alt: alt.trim() } },
            body: raw(file) as never,
            bodySerializer: raw,
            headers: { "content-type": file.type },
          }),
        ),
      "Couldn't upload the image.",
    );
    if (added) setAlt("");
  }

  if (!brand.data) return null; // the Look panel says when the draft didn't load
  const b: BrandOut = brand.data;
  const images: BrandImageIn[] = b.images.map(({ key, alt: text, focal }) => ({ key, alt: text, focal }));
  const saveImages = (next: BrandImageIn[]) => void patch({ images: next });

  return (
    <Stack gap="sm">
      <Title order={2} size="h3">
        Brand
      </Title>
      <Text size="sm">
        Saved to the draft: the sign-in page and the sidebar show it once you publish. Without a logo, people see the generated mark below.
      </Text>

      <Group align="flex-start" gap="xl">
        <Stack gap="xs">
          <Text size="sm" fw={500}>
            Logo
          </Text>
          {b.logo_url ? <Image src={apiLink(b.logo_url)} alt={`${clientName} logo`} h={40} w="auto" fit="contain" /> : <Text size="sm">None yet</Text>}
          <Group gap="xs">
            <FileButton accept={LOGO_TYPES} onChange={(f) => upload("logo", f)}>
              {(props) => (
                <Button {...props} variant="default" size="compact-sm" disabled={busy}>
                  Upload logo
                </Button>
              )}
            </FileButton>
            {b.logo_url && (
              <Button variant="subtle" size="compact-sm" disabled={busy} onClick={() => void patch({ remove: ["logo"] })}>
                Remove logo
              </Button>
            )}
          </Group>
          <Text size="xs" c="dimmed">
            SVG or PNG, up to 512 KB.
          </Text>
        </Stack>

        <Stack gap="xs">
          <Text size="sm" fw={500}>
            Square mark
          </Text>
          {b.mark_url ? <Image src={apiLink(b.mark_url)} alt={`${clientName} mark`} h={40} w={40} fit="contain" /> : <Text size="sm">None yet</Text>}
          <Group gap="xs">
            <FileButton accept={LOGO_TYPES} onChange={(f) => upload("mark", f)}>
              {(props) => (
                <Button {...props} variant="default" size="compact-sm" disabled={busy}>
                  Upload mark
                </Button>
              )}
            </FileButton>
            {b.mark_url && (
              <Button variant="subtle" size="compact-sm" disabled={busy} onClick={() => void patch({ remove: ["mark"] })}>
                Remove mark
              </Button>
            )}
          </Group>
          <Text size="xs" c="dimmed">
            For the collapsed sidebar and the browser tab.
          </Text>
        </Stack>

        <Stack gap="xs">
          <Text size="sm" fw={500}>
            Generated mark
          </Text>
          <Monogram name={clientName} seed={slug} fillerSeed={b.filler_seed} size={40} label={`Generated mark, pattern ${b.filler_seed + 1} of ${FILLER_SEEDS}`} />
          <Button variant="default" size="compact-sm" disabled={busy} onClick={() => void patch({ filler_seed: (b.filler_seed + 1) % FILLER_SEEDS })}>
            Try another pattern
          </Button>
        </Stack>
      </Group>

      <Text size="sm" fw={500} mt="sm">
        Images ({b.images.length} of {MAX_IMAGES})
      </Text>
      <Text size="sm">Photos for the page heroes. Click a photo to pick the point a crop keeps in view.</Text>
      <Group align="flex-end">
        <TextInput
          label="Alt text"
          description="What the photo shows, for people using a screen reader. Required."
          value={alt}
          onChange={(e) => setAlt(e.currentTarget.value)}
          maxLength={200}
          w={360}
        />
        <FileButton accept={IMAGE_TYPES} onChange={(f) => void addImage(f)}>
          {(props) => (
            <Button {...props} variant="default" disabled={busy || !alt.trim() || b.images.length >= MAX_IMAGES}>
              Upload image
            </Button>
          )}
        </FileButton>
      </Group>
      <Text size="xs" c="dimmed">
        JPEG, PNG or WebP, up to 4 MB.
      </Text>
      <SimpleGrid cols={{ base: 1, sm: 2, md: 3 }}>
        {b.images.map((image, i) => (
          <Stack key={image.key} gap={6}>
            <FocalPicker
              src={apiLink(image.url_small) ?? apiLink(image.url)}
              alt={image.alt}
              focal={image.focal}
              disabled={busy}
              onPick={(focal) => saveImages(images.map((x, j) => (j === i ? { ...x, focal } : x)))}
            />
            <Text size="xs" c="dimmed">
              {image.key}
            </Text>
            <TextInput
              disabled={busy}
              aria-label={`Alt text of ${image.key}`}
              defaultValue={image.alt}
              maxLength={200}
              onBlur={(e) => {
                const text = e.currentTarget.value.trim();
                if (text && text !== image.alt) saveImages(images.map((x, j) => (j === i ? { ...x, alt: text } : x)));
              }}
            />
            <Button variant="subtle" size="compact-sm" disabled={busy} onClick={() => saveImages(images.filter((_, j) => j !== i))}>
              Remove
            </Button>
          </Stack>
        ))}
      </SimpleGrid>
    </Stack>
  );
}
