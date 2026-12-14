import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { delay, http, HttpResponse } from "msw";
import type { ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { server } from "../test/setup";
import { AmbiguousFlag, GlossaryChip, LineMeanings, MeaningButtons } from "./GlossaryChip";
import type { DraftLine } from "./trace";
import { TraceCard } from "./TraceCard";
import { useActOnLine } from "./writes";
import { testQueryClient } from "../test/queryClients";

const MS = {
  entry_id: "G001",
  term: "MS",
  meanings: ["morphine sulfate", "mental status"],
  entry_version: 1,
  ambiguous: true,
};

describe("GlossaryChip", () => {
  it("reads as the term, its meaning and where it came from", () => {
    render(
      <ul>
        <GlossaryChip
          chip={{
            key: "G002",
            term: "hilo",
            meanings: ["dizziness"],
            text: "hilo = dizziness · glossary",
          }}
        />
      </ul>,
    );
    const item = screen.getByRole("listitem");
    expect(item).toHaveTextContent("hilo = dizziness · glossary");
    expect(item.querySelector("b")).toHaveTextContent("hilo");
  });
});

describe("AmbiguousFlag", () => {
  it("shows the words, with an icon that says nothing by itself", () => {
    const { container } = render(<AmbiguousFlag text="Ambiguous term — check" />);
    expect(screen.getByText("Ambiguous term — check")).toBeInTheDocument();
    expect(container.querySelector("svg")).toHaveAttribute("aria-hidden", "true");
  });
});

describe("MeaningButtons", () => {
  const line: DraftLine = {
    id: "e1-D3",
    section: "data",
    text: "MS reviewed with MD.",
    ai_text: "MS reviewed with MD.",
    status: "source_found",
    review: "pending",
    source_quotes: [],
    number_mismatches: [],
    ambiguous_terms: ["MS"],
    glossary_refs: [MS],
  };

  it("is a group per term with one button per meaning", () => {
    render(<MeaningButtons line={line} busy={false} onChoose={() => undefined} />);
    expect(screen.getByRole("group", { name: "Meaning of MS" })).toBeInTheDocument();
    expect(screen.getAllByRole("button").map((b) => b.textContent)).toEqual([
      "Morphine sulfate",
      "Mental status",
    ]);
  });

  it("sends the nurse's own edit only when she clicks", async () => {
    const onChoose = vi.fn();
    render(<MeaningButtons line={line} busy={false} onChoose={onChoose} />);
    expect(onChoose).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Mental status" }));
    expect(onChoose).toHaveBeenCalledWith(
      expect.objectContaining({
        meaning: "mental status",
        text: "MS (mental status) reviewed with MD.",
      }),
    );
  });

  it("does nothing while a change is being saved", async () => {
    const onChoose = vi.fn();
    render(<MeaningButtons line={line} busy onChoose={onChoose} />);
    const button = screen.getByRole("button", { name: "Mental status" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    await userEvent.click(button);
    expect(onChoose).not.toHaveBeenCalled();
  });

  it("renders nothing when the term is not in the text", () => {
    const { container } = render(
      <MeaningButtons
        line={{ ...line, text: "Reviewed." }}
        busy={false}
        onChoose={() => undefined}
      />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("says in words what the buttons do", () => {
    render(<MeaningButtons line={line} busy={false} onChoose={() => undefined} />);
    expect(screen.getByText("Write the meaning into this line:")).toBeVisible();
  });
});

describe("LineMeanings", () => {
  const NOTE = "00000000-0000-4000-8000-0000000000aa";
  const line: DraftLine = {
    id: "g1-D3",
    section: "data",
    text: "MS reviewed with MD.",
    ai_text: "MS reviewed with MD.",
    status: "source_found",
    review: "pending",
    source_quotes: [],
    number_mismatches: [],
    ambiguous_terms: ["MS"],
    glossary_refs: [MS],
  };
  const saved = { ...line, text: "MS (mental status) reviewed with MD.", review: "edited" };

  function mount(extra?: ReactNode) {
    const announce = vi.fn();
    const onSettled = vi.fn();
    const client = testQueryClient({ defaultOptions: { mutations: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <LineMeanings line={line} noteId={NOTE} announce={announce} onSettled={onSettled} />
        {extra}
      </QueryClientProvider>,
    );
    return { announce, onSettled };
  }

  it("sends the nurse's own edit, says so, and hands the focus back", async () => {
    let body: unknown;
    server.use(
      http.patch("*/api/v1/notes/:id/lines/:lineId", async ({ request, params }) => {
        body = await request.json();
        expect(params["lineId"]).toBe("g1-D3");
        return HttpResponse.json(
          { id: NOTE, draft: { entries: [{ focus: saved, data: [], action: [], response: [] }] } },
          { headers: { ETag: '"v2"' } },
        );
      }),
    );
    const { announce, onSettled } = mount();
    await userEvent.click(screen.getByRole("button", { name: "Mental status" }));
    await waitFor(() => {
      expect(onSettled).toHaveBeenCalledWith("g1-D3");
    });
    expect(body).toEqual({ action: "edit", text: "MS (mental status) reviewed with MD." });
    expect(announce).toHaveBeenCalledWith("Line saved with “MS” as mental status.");
  });

  it("shows why it failed and does not announce a save", async () => {
    server.use(
      http.patch("*/api/v1/notes/:id/lines/:lineId", () =>
        HttpResponse.json({ code: "server_error" }, { status: 500 }),
      ),
    );
    const { announce, onSettled } = mount();
    await userEvent.click(screen.getByRole("button", { name: "Mental status" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("That change was not saved");
    expect(announce).not.toHaveBeenCalled();
    expect(onSettled).not.toHaveBeenCalled();
  });

  it("is disabled while another write to the note is pending, and says it is saving", async () => {
    server.use(
      http.patch("*/api/v1/notes/:id/lines/:lineId", async () => {
        await delay(150);
        return HttpResponse.json({ code: "server_error" }, { status: 500 });
      }),
    );
    function OtherWrite() {
      const act = useActOnLine(NOTE);
      return (
        <button
          type="button"
          onClick={() => {
            act.mutate({ lineId: "g1-D1", body: { action: "confirm" } });
          }}
        >
          Other write
        </button>
      );
    }
    const { announce } = mount(<OtherWrite />);
    const choice = screen.getByRole("button", { name: "Mental status" });
    expect(choice).not.toHaveAttribute("aria-disabled");
    await userEvent.click(screen.getByRole("button", { name: "Other write" }));
    await waitFor(() => {
      expect(choice).toHaveAttribute("aria-disabled", "true");
    });
    await userEvent.click(choice);
    expect(announce).not.toHaveBeenCalled();
    expect(screen.getByText("Saving…")).toHaveAttribute("aria-live", "polite");
    await waitFor(() => {
      expect(choice).not.toHaveAttribute("aria-disabled");
    });
  });

  it("tells the card while its own write is pending", async () => {
    server.use(
      http.patch("*/api/v1/notes/:id/lines/:lineId", async () => {
        await delay(100);
        return HttpResponse.json({ code: "server_error" }, { status: 500 });
      }),
    );
    const seen: boolean[] = [];
    const client = testQueryClient({ defaultOptions: { mutations: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <LineMeanings
          line={line}
          noteId={NOTE}
          announce={() => undefined}
          onSettled={() => undefined}
          onWriting={(writing) => seen.push(writing)}
        />
      </QueryClientProvider>,
    );
    await userEvent.click(screen.getByRole("button", { name: "Mental status" }));
    await waitFor(() => {
      expect(seen).toContain(true);
    });
    await waitFor(() => {
      expect(seen.at(-1)).toBe(false);
    });
  });
});

describe("TraceCard with a two-meaning term", () => {
  const NOTE = "00000000-0000-4000-8000-0000000000bb";
  const TEXT = "MS reviewed with MD.";
  const flagged: DraftLine = {
    id: "t1-D3",
    section: "data",
    text: TEXT,
    ai_text: TEXT,
    status: "source_found",
    review: "pending",
    source_quotes: [],
    number_mismatches: [],
    ambiguous_terms: ["MS"],
    glossary_refs: [MS],
  };
  const actions = { noteId: NOTE, announce: () => undefined, onSettled: () => undefined };

  function card(line: DraftLine, withActions: boolean, client: QueryClient) {
    return (
      <QueryClientProvider client={client}>
        <TraceCard
          line={line}
          noteText={TEXT}
          open
          onClose={() => undefined}
          actions={withActions ? actions : undefined}
        />
      </QueryClientProvider>
    );
  }

  it("asks which meaning she meant only where she can act on the line", () => {
    const client = testQueryClient();
    const { rerender } = render(card(flagged, false, client));
    // A signed or discarded note: the meanings, and no question with nothing to do.
    expect(screen.getByText(/has more than one meaning/)).toHaveTextContent(
      "“MS” has more than one meaning in the glossary: morphine sulfate or mental status.",
    );
    expect(screen.queryByText(/Which did you mean\?/)).toBeNull();
    rerender(card(flagged, true, client));
    expect(screen.getByText(/has more than one meaning/)).toHaveTextContent(
      "morphine sulfate or mental status. Which did you mean?",
    );
  });

  it("clears a failed meaning write once a later save changes the line", async () => {
    server.use(
      http.patch("*/api/v1/notes/:id/lines/:lineId", () =>
        HttpResponse.json({ code: "server_error" }, { status: 500 }),
      ),
    );
    const client = testQueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { rerender } = render(card(flagged, true, client));
    await userEvent.click(screen.getByRole("button", { name: "Mental status" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("That change was not saved");
    // She then confirmed the wording with the line's own button: the flag stays (MS is still
    // open in the text), and the old error must not.
    rerender(card({ ...flagged, review: "confirmed" }, true, client));
    expect(screen.getByText("Ambiguous term — check")).toBeInTheDocument();
    expect(screen.queryByText(/That change was not saved/)).toBeNull();
  });
});
