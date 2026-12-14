import { notifyManager, QueryClientProvider, useMutation, useQuery } from "@tanstack/react-query";
import { act, render, screen } from "@testing-library/react";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { testQueryClient } from "./queryClients";

function Reader() {
  const { data } = useQuery({ queryKey: ["words"], queryFn: () => Promise.resolve("read") });
  const { mutate, isSuccess } = useMutation({ mutationFn: () => Promise.resolve("sent") });
  return (
    <button
      type="button"
      onClick={() => {
        mutate();
      }}
    >
      {isSuccess ? "sent" : data}
    </button>
  );
}

// Each pair is a test that leaves work behind, then one that looks: the clean-up under test is
// the `afterEach` in setup.ts, which runs between them.
describe("the clean-up after each test", () => {
  beforeAll(() => {
    vi.useFakeTimers();
  });
  afterAll(() => {
    vi.useRealTimers();
  });

  it("(a test reads with a query, sends with a mutation and ends)", async () => {
    render(
      <QueryClientProvider client={testQueryClient()}>
        <Reader />
      </QueryClientProvider>,
    );
    await act(() => vi.advanceTimersByTimeAsync(0));
    act(() => {
      screen.getByRole("button", { name: "read" }).click();
    });
    await act(() => vi.advanceTimersByTimeAsync(0));
    expect(screen.getByRole("button", { name: "sent" })).toBeVisible();
    expect(vi.getTimerCount()).toBeGreaterThan(0);
  });

  it("no query timer is left after a test", () => {
    expect(vi.getTimerCount()).toBe(0);
  });
});

describe("a notification queued as a test ends", () => {
  const heard: string[] = [];

  it("(a test changes what a listener watches, and ends)", () => {
    const client = testQueryClient();
    // Queued the way useQuery and useMutation queue theirs.
    client.getQueryCache().subscribe(
      notifyManager.batchCalls(() => {
        heard.push(typeof window);
      }),
    );
    client.setQueryData(["words"], "late");
    expect(heard).toEqual([]);
  });

  it("is delivered before the next test, while the page still exists", () => {
    expect(heard).toContain("object");
  });
});
