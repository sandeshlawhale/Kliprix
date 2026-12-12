"use client";

// Server data through TanStack Query (docs/12). Query keys live here so invalidation is
// consistent across pages.
import {
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
  type QueryClient,
} from "@tanstack/react-query";

import * as api from "@/lib/api";
import { forgetTabKey, loadTabKeys } from "@/lib/session";

export const keys = {
  system: ["system"] as const,
  downloaderRelease: ["downloader-release"] as const,
  settings: ["settings"] as const,
  providers: ["providers"] as const,
  llmSession: ["llm-session"] as const,
  llmKeys: ["llm-keys"] as const,
  storage: ["storage"] as const,
  batches: ["batches"] as const,
  batch: (id: string) => ["batch", id] as const,
  clip: (id: string) => ["clip", id] as const,
};

export const useSystem = () => useQuery({ queryKey: keys.system, queryFn: api.getSystem });
/** Newest yt-dlp on PyPI vs the installed one; only used while Settings is open (D-068). */
export const useDownloaderRelease = () =>
  useQuery({
    queryKey: keys.downloaderRelease,
    queryFn: api.getDownloaderRelease,
    staleTime: 60 * 60 * 1000,
    refetchOnWindowFocus: false,
  });
export const useSettings = () => useQuery({ queryKey: keys.settings, queryFn: api.getSettings });
export const useProviders = () =>
  useQuery({ queryKey: keys.providers, queryFn: api.getProviders, staleTime: Infinity });

/** Puts this tab's session keys back after a backend restart (D-084), with their ids, and
 * uses again the one the tab was using. A key another call already restored is skipped. */
async function restoreTabKeys(): Promise<void> {
  if (loadTabKeys().keys.length === 0) return;
  const listed = new Set((await api.getLlmKeys()).keys.map((key) => key.id));
  for (const { id } of loadTabKeys().keys) {
    // Read again: the user may have deleted the key while the list was loading.
    const tab = loadTabKeys();
    const key = tab.keys.find((item) => item.id === id);
    if (!key || listed.has(id)) continue;
    try {
      await api.addLlmKey(key, { kind: "session", name: key.name, id, use: id === tab.active });
    } catch (error) {
      if (!(error instanceof api.ApiError)) throw error;
      // CONFLICT: another call put it back first. A key the backend refuses (for example a
      // provider no longer offered) can never come back, so the tab forgets it.
      if (error.code === "VALIDATION_ERROR") forgetTabKey(id);
    }
  }
}

/** The key in use (provider and model); restores the tab's session keys first. */
export function useLlmSession() {
  return useQuery({
    queryKey: keys.llmSession,
    queryFn: async () => {
      await restoreTabKeys();
      return api.getLlmSession();
    },
    refetchInterval: 30_000,
  });
}

/** Every key the user added and which one is in use (D-084). */
export function useLlmKeys() {
  return useQuery({
    queryKey: keys.llmKeys,
    queryFn: async () => {
      await restoreTabKeys();
      return api.getLlmKeys();
    },
  });
}

export function useUpdateSettings() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: api.putSettings,
    onSuccess: (settings) => client.setQueryData(keys.settings, settings),
  });
}

export function useBatchHistory() {
  return useInfiniteQuery({
    queryKey: keys.batches,
    queryFn: ({ pageParam }) => api.listBatches(pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    // Faster while a batch works, so its sidebar marker clears soon after it finishes.
    refetchInterval: (query) =>
      query.state.data?.pages.some((page) => page.items.some((item) => item.working))
        ? 3_000
        : 10_000,
  });
}

export const useBatch = (id: string) =>
  useQuery({ queryKey: keys.batch(id), queryFn: () => api.getBatch(id) });

export const useClip = (id: string) =>
  useQuery({ queryKey: keys.clip(id), queryFn: () => api.getClip(id) });

export function invalidateBatch(client: QueryClient, batchId: string): void {
  void client.invalidateQueries({ queryKey: keys.batch(batchId) });
  void client.invalidateQueries({ queryKey: keys.batches });
}

export const useStorage = () =>
  useQuery({ queryKey: keys.storage, queryFn: api.getStorage, refetchInterval: 60_000 });
