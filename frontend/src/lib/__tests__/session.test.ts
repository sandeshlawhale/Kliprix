import { beforeEach, describe, expect, it } from "vitest";

import {
  forgetTabKey,
  loadTabKeys,
  rememberTabKey,
  setTabActive,
  type TabKey,
} from "@/lib/session";

// Vitest runs in Node: give the module a minimal in-memory sessionStorage.
function memoryStorage(): Pick<Storage, "getItem" | "setItem" | "removeItem"> {
  const data = new Map<string, string>();
  return {
    getItem: (key) => data.get(key) ?? null,
    setItem: (key, value) => void data.set(key, value),
    removeItem: (key) => void data.delete(key),
  };
}

const work: TabKey = {
  id: "0f8fad5b-d9cb-469f-a165-70867728950e",
  name: "Work",
  provider: "gemini",
  model: "gemini-x",
  api_key: "sk-test-work",
  base_url: null,
};
const spare: TabKey = { ...work, id: "7c9e6679-7425-40de-944b-e07fc1f90ae7", name: "Spare" };

describe("tab session keys (D-084)", () => {
  beforeEach(() => {
    Object.assign(globalThis, { window: { sessionStorage: memoryStorage() } });
  });

  it("keeps several keys and which one is in use", () => {
    expect(loadTabKeys()).toEqual({ keys: [], active: null });
    rememberTabKey(work, true);
    rememberTabKey(spare, false);
    expect(loadTabKeys()).toEqual({ keys: [work, spare], active: work.id });
    setTabActive(spare.id);
    expect(loadTabKeys().active).toBe(spare.id);
    // A saved key in use: the tab uses none of its own keys.
    setTabActive(null);
    expect(loadTabKeys().active).toBeNull();
  });

  it("forgets a key and the in-use mark with it", () => {
    rememberTabKey(work, true);
    rememberTabKey(spare, false);
    forgetTabKey(work.id);
    expect(loadTabKeys()).toEqual({ keys: [spare], active: null });
    setTabActive("not-a-tab-key");
    expect(loadTabKeys().active).toBeNull();
  });

  it("moves the single config kept before D-084 over as the key in use", () => {
    window.sessionStorage.setItem(
      "kliprix.llm",
      JSON.stringify({ provider: "openai", model: "gpt-x", api_key: "sk-old" }),
    );
    const moved = loadTabKeys();
    expect(moved.keys).toHaveLength(1);
    expect(moved.keys[0]).toMatchObject({ provider: "openai", model: "gpt-x", name: "" });
    expect(moved.active).toBe(moved.keys[0]?.id);
    expect(window.sessionStorage.getItem("kliprix.llm")).toBeNull();
    expect(loadTabKeys()).toEqual(moved);
  });

  it("ignores broken storage", () => {
    window.sessionStorage.setItem("kliprix.llm.keys", "{not json");
    expect(loadTabKeys()).toEqual({ keys: [], active: null });
    window.sessionStorage.setItem(
      "kliprix.llm.keys",
      JSON.stringify({ keys: [{ id: "x" }, work], active: "x" }),
    );
    expect(loadTabKeys()).toEqual({ keys: [work], active: null });
  });
});
