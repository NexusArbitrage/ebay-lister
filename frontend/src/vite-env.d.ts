/// <reference types="vite/client" />

interface ImportMetaEnv {
  /** Backend base URL including the /api/v1 prefix. */
  readonly VITE_API_BASE_URL?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
