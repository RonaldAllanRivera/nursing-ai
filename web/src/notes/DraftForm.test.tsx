import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DraftForm, type LineHandlers } from "./DraftForm";
import type { Draft, DraftLine } from "./trace";

const handlers: LineHandlers = {
  selectedId: undefined,
  register: () => undefined,
  onPick: () => undefined,
  onArrow: () => undefined,
};

function line(over: Partial<DraftLine>): DraftLine {
  return {
    id: "x",
    section: "data",
    text: "Some line.",
    ai_text: "Some line.",
    status: "source_found",
    review: "pending",
    source_quotes: [],
    number_mismatches: [],
    ...over,
  };
}

function showDraft(...lines: DraftLine[]) {
  const [focus, ...data] = lines;
  const draft: Draft = {
    entries: [{ focus: focus ?? line({}), data, action: [], response: [] }],
  };
  render(<DraftForm draft={draft} time={{ date: "3 Dec", clock: "14:00" }} handlers={handlers} />);
}

const FLAG = "Ambiguous term — check";

describe("DraftForm", () => {
  it("shows a term with two meanings beside the line's status, as the trace card does", () => {
    showDraft(
      line({ id: "f", section: "focus", text: "Pain." }),
      line({ id: "d1", text: "MS given.", ambiguous_terms: ["MS"] }),
    );
    // The line still reads "Source found": the flag sits beside the status, never in its place.
    const flagged = screen.getByRole("button", { name: /^MS given\./ });
    expect(flagged).toHaveTextContent("Source found");
    expect(flagged).toHaveTextContent(FLAG);
    expect(screen.getByRole("button", { name: /^Pain\./ })).not.toHaveTextContent(FLAG);
  });

  it("drops the flag where the trace card does: a removed line, or a meaning she wrote in", () => {
    showDraft(
      line({ id: "f", section: "focus", text: "Pain." }),
      line({ id: "d1", text: "MS given.", review: "removed", ambiguous_terms: ["MS"] }),
      line({
        id: "d2",
        text: "MS (mental status) checked.",
        review: "edited",
        ambiguous_terms: ["MS"],
      }),
      line({ id: "d3", text: "MS reviewed.", review: "confirmed", ambiguous_terms: ["MS"] }),
    );
    expect(screen.getByRole("button", { name: /^MS given\./ })).not.toHaveTextContent(FLAG);
    expect(screen.getByRole("button", { name: /^MS \(mental status\)/ })).not.toHaveTextContent(
      FLAG,
    );
    // Confirmed with the term still open in its words: the flag stays, as information.
    expect(screen.getByRole("button", { name: /^MS reviewed\./ })).toHaveTextContent(FLAG);
  });
});
