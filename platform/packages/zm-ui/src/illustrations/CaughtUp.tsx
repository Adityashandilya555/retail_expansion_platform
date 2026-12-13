// "You're all caught up" (S3-40): a ticked-off list beside a warm cup. Drawn here, in the theme's own variables, so it
// follows every preset, accent and scheme. Decoration only: the words beside it say what it means.
const PRIMARY = "var(--mantine-primary-color-filled)";
const TINT = "var(--mantine-primary-color-light)";
const LINE = "var(--mantine-color-default-border)";
const PAPER = "var(--mantine-color-body)";

export function CaughtUp({ height = 112 }: { height?: number }) {
  return (
    <svg viewBox="0 0 200 140" height={height} fill="none" strokeLinecap="round" strokeLinejoin="round" aria-hidden focusable="false">
      <circle cx="100" cy="70" r="62" fill={TINT} />
      <path d="M22 124h156" stroke={LINE} strokeWidth="3" />
      <rect x="58" y="28" width="66" height="96" rx="8" fill={PAPER} stroke={PRIMARY} strokeWidth="3" />
      <rect x="77" y="20" width="28" height="15" rx="5" fill={PRIMARY} />
      {[54, 76, 98].map((y) => (
        <g key={y}>
          <path d={`m69 ${y} 4 4 8-8`} stroke={PRIMARY} strokeWidth="3" />
          <path d={`M90 ${y}h23`} stroke={LINE} strokeWidth="4" />
        </g>
      ))}
      <path d="M138 96h26v16a12 12 0 0 1-12 12h-2a12 12 0 0 1-12-12Z" fill={PAPER} stroke={PRIMARY} strokeWidth="3" />
      <path d="M164 101h4a6 6 0 0 1 0 12h-5M146 88c-4-5 4-8 0-13M156 88c-4-5 4-8 0-13" stroke={PRIMARY} strokeWidth="3" />
    </svg>
  );
}
