/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Platform API base URL (Railway `api` domain when deployed). */
  readonly VITE_API_BASE_URL?: string;
  /** The owner console, which frames the live preview and hands it its tokens (issue 740). */
  readonly VITE_CONSOLE_URL?: string;
  /** Sentry DSN (#60); unset = no Sentry. */
  readonly VITE_SENTRY_DSN?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
