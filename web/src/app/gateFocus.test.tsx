import { render, screen } from "@testing-library/react";
import { useRef } from "react";
import { describe, expect, it } from "vitest";
import { GATE_ATTRIBUTE, useRestoreFocusAfterGate } from "./gateFocus";

function Page({ gateUp, scope }: { gateUp: boolean; scope: string }) {
  const page = useRef<HTMLElement>(null);
  useRestoreFocusAfterGate(gateUp, page, scope);
  return (
    <main ref={page} tabIndex={-1} aria-label="page">
      {gateUp ? (
        <section {...{ [GATE_ATTRIBUTE]: "" }}>
          <input aria-label="pin" id="unlock-pin" />
        </section>
      ) : (
        <>
          <textarea aria-label="note" id="rough-note" />
          <button>Save</button>
        </>
      )}
    </main>
  );
}

/** A page whose content was dropped behind the lock and is loading again after unlock. */
function LoadingPage({
  gateUp,
  scope,
  loaded,
}: {
  gateUp: boolean;
  scope: string;
  loaded: boolean;
}) {
  const page = useRef<HTMLElement>(null);
  useRestoreFocusAfterGate(gateUp, page, scope);
  return (
    <main ref={page} tabIndex={-1} aria-label="page">
      {gateUp ? (
        <section {...{ [GATE_ATTRIBUTE]: "" }}>
          <input aria-label="pin" id="unlock-pin" />
        </section>
      ) : loaded ? (
        <textarea aria-label="note" id="rough-note" />
      ) : (
        <p>Loading</p>
      )}
    </main>
  );
}

/** Lets the page's MutationObserver see what the last render added. */
const observed = () => new Promise((resolve) => setTimeout(resolve, 0));

describe("restoring the cursor after a page that loads again", () => {
  it("gives it to the element once the same page has loaded", async () => {
    const view = render(<LoadingPage gateUp={false} scope="/patients/a" loaded />);
    screen.getByLabelText("note").focus();
    view.rerender(<LoadingPage gateUp scope="/patients/a" loaded={false} />);
    screen.getByLabelText("pin").focus();
    view.rerender(<LoadingPage gateUp={false} scope="/patients/a" loaded={false} />);
    expect(screen.getByRole("main")).toHaveFocus();
    view.rerender(<LoadingPage gateUp={false} scope="/patients/a" loaded />);
    await observed();
    expect(screen.getByLabelText("note")).toHaveFocus();
  });

  it("stops waiting when she leaves for another page before it loads", async () => {
    const view = render(<LoadingPage gateUp={false} scope="/patients/a" loaded />);
    screen.getByLabelText("note").focus();
    view.rerender(<LoadingPage gateUp scope="/patients/a" loaded={false} />);
    screen.getByLabelText("pin").focus();
    view.rerender(<LoadingPage gateUp={false} scope="/patients/a" loaded={false} />);
    // A link tap in Safari moves no focus: only the address changes, then the other patient's
    // page loads with the same ids.
    view.rerender(<LoadingPage gateUp={false} scope="/patients/b" loaded={false} />);
    view.rerender(<LoadingPage gateUp={false} scope="/patients/b" loaded />);
    await observed();
    expect(screen.getByLabelText("note")).not.toHaveFocus();
    expect(screen.getByRole("main")).toHaveFocus();
  });
});

describe("restoring the cursor after a gate", () => {
  it("puts it back on the element that had it", () => {
    const view = render(<Page gateUp={false} scope="/patients/a" />);
    screen.getByLabelText("note").focus();
    view.rerender(<Page gateUp scope="/patients/a" />);
    screen.getByLabelText("pin").focus();
    view.rerender(<Page gateUp={false} scope="/patients/a" />);
    expect(screen.getByLabelText("note")).toHaveFocus();
  });

  it("forgets an id once the focus has moved to an element without one", () => {
    const view = render(<Page gateUp={false} scope="/patients/a" />);
    screen.getByLabelText("note").focus();
    screen.getByRole("button", { name: "Save" }).focus();
    view.rerender(<Page gateUp scope="/patients/a" />);
    screen.getByLabelText("pin").focus();
    view.rerender(<Page gateUp={false} scope="/patients/a" />);
    expect(screen.getByRole("main")).toHaveFocus();
  });

  it("does not hand another page's focus to a page with the same ids", () => {
    const view = render(<Page gateUp={false} scope="/patients/a" />);
    screen.getByLabelText("note").focus();
    // She went to another patient (the same ids), and the gate came up there.
    view.rerender(<Page gateUp={false} scope="/patients/b" />);
    view.rerender(<Page gateUp scope="/patients/b" />);
    screen.getByLabelText("pin").focus();
    view.rerender(<Page gateUp={false} scope="/patients/b" />);
    expect(screen.getByRole("main")).toHaveFocus();
  });
});
