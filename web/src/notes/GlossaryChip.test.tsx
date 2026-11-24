import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { AmbiguousFlag, GlossaryChip, MeaningButtons } from "./GlossaryChip";
import type { DraftLine } from "./trace";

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
});
