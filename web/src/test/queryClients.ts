import { QueryClient, type QueryClientConfig } from "@tanstack/react-query";
import { vi } from "vitest";
import { createQueryClient } from "../app/queryClient";

// Taken at import, before any test turns fake timers on.
const realSetTimeout = globalThis.setTimeout;

const made = new Set<QueryClient>();

function remember(client: QueryClient): QueryClient {
  made.add(client);
  return client;
}

/** A plain query client that `clearQueryClients` empties after the test. Tests never call `new QueryClient()`. */
export function testQueryClient(options?: QueryClientConfig): QueryClient {
  return remember(new QueryClient(options));
}

/** The app's own client, emptied after the test too. */
export function testAppQueryClient(): QueryClient {
  return remember(createQueryClient());
}

/**
 * Cancels every timer the tests' clients still hold, then lets the notifications they have already
 * queued run. One that ran after jsdom had gone made React read a missing `window`, which fails
 * the whole Vitest run although every test passed. Call it after the components have unmounted.
 */
export async function clearQueryClients(): Promise<void> {
  for (const client of made) {
    // `clear` cancels the queries' timers but only forgets the mutations, whose timers stay.
    for (const mutation of client.getMutationCache().getAll()) mutation.destroy();
    client.clear();
  }
  made.clear();
  if (vi.isFakeTimers()) vi.advanceTimersByTime(0);
  await new Promise<void>((resolve) => realSetTimeout(resolve, 0));
}
