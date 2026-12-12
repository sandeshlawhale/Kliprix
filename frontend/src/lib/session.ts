// Keys added "for this session" in this browser tab (docs/02 flow D, D-084): kept in
// sessionStorage so they come back after a backend restart while the tab is open, and
// forgotten when the tab closes. Saved keys live encrypted in the backend, never here.
import type { LlmConfig } from "@/lib/api";

const KEY = "kliprix.llm.keys";
// Before D-084 the tab kept one config under this key; it is moved over once.
const OLD_KEY = "kliprix.llm";

export interface TabKey extends LlmConfig {
  id: string;
  name: string;
}

interface TabKeys {
  keys: TabKey[];
  // The session key this tab chose to use, or null when it uses a saved key (or none).
  active: string | null;
}

const EMPTY: TabKeys = { keys: [], active: null };

function isKey(value: unknown): value is TabKey {
  if (!value || typeof value !== "object") return false;
  const item = value as Partial<TabKey>;
  return (
    typeof item.id === "string" &&
    typeof item.name === "string" &&
    typeof item.provider === "string" &&
    typeof item.model === "string" &&
    typeof item.api_key === "string" &&
    item.api_key.length > 0
  );
}

function write(value: TabKeys): void {
  try {
    window.sessionStorage.setItem(KEY, JSON.stringify(value));
  } catch {
    // Storage blocked: the backend still holds the keys until it restarts.
  }
}

/** Moves the one config kept before D-084 into the list, as the key in use. */
function migrate(): TabKeys | null {
  const raw = window.sessionStorage.getItem(OLD_KEY);
  if (!raw) return null;
  window.sessionStorage.removeItem(OLD_KEY);
  const old = JSON.parse(raw) as Partial<LlmConfig>;
  if (!old.provider || !old.model || !old.api_key) return null;
  const key: TabKey = {
    id: crypto.randomUUID(),
    name: "",
    provider: old.provider,
    model: old.model,
    api_key: old.api_key,
    base_url: old.base_url ?? null,
  };
  const value = { keys: [key], active: key.id };
  write(value);
  return value;
}

export function loadTabKeys(): TabKeys {
  try {
    const moved = migrate();
    if (moved) return moved;
    const raw = window.sessionStorage.getItem(KEY);
    if (!raw) return EMPTY;
    const value = JSON.parse(raw) as Partial<TabKeys>;
    const keys = Array.isArray(value.keys) ? value.keys.filter(isKey) : [];
    const active =
      typeof value.active === "string" && keys.some((key) => key.id === value.active)
        ? value.active
        : null;
    return { keys, active };
  } catch {
    return EMPTY;
  }
}

/** Keeps a session key in this tab and, when `use`, marks it as the one in use. */
export function rememberTabKey(key: TabKey, use: boolean): void {
  const current = loadTabKeys();
  const keys = [...current.keys.filter((item) => item.id !== key.id), key];
  write({ keys, active: use ? key.id : current.active });
}

/** Forgets a session key (deleted by the user). */
export function forgetTabKey(id: string): void {
  const current = loadTabKeys();
  write({
    keys: current.keys.filter((key) => key.id !== id),
    active: current.active === id ? null : current.active,
  });
}

/** Records which key this tab uses: a session key's id, or null for a saved key. */
export function setTabActive(id: string | null): void {
  const current = loadTabKeys();
  write({ ...current, active: id !== null && current.keys.some((k) => k.id === id) ? id : null });
}
