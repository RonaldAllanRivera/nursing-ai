import { useEffect } from "react";
import { Icon } from "../components/Icon";
import { WriteProblem } from "./WriteProblem";
import { meaningChoices, type Chip, type DraftLine, type MeaningChoice } from "./trace";
import { useActOnLine, useNoteWriting } from "./writes";

/** One glossary entry that explained a word: "hilo = dizziness · glossary". Ballpoint blue, never a status. */
export function GlossaryChip({ chip }: { chip: Chip }) {
  return (
    <li className="gloss-chip">
      <b>{chip.term}</b> = {chip.meanings.join(" or ")} <span>· glossary</span>
    </li>
  );
}

/**
 * "Ambiguous term — check": the mockup's fork icon and the words, in the review amber. It sits
 * beside the status and never replaces it, in the trace card and in the draft list.
 */
export function AmbiguousFlag({ text }: { text: string }) {
  return (
    <span className="amb-flag">
      <Icon name="fork" />
      {text}
    </span>
  );
}

/** One button per meaning of each flagged term. Nothing is sent until the nurse presses one. */
export function MeaningButtons({
  line,
  busy,
  onChoose,
}: {
  line: DraftLine;
  busy: boolean;
  onChoose: (choice: MeaningChoice) => void;
}) {
  const choices = meaningChoices(line);
  if (choices.length === 0) return null;
  const terms = [...new Set(choices.map((c) => c.term))];
  return (
    <>
      <p className="meaning-lead">Write the meaning into this line:</p>
      {terms.map((term) => (
        <div key={term} className="actions" role="group" aria-label={`Meaning of ${term}`}>
          {choices
            .filter((c) => c.term === term)
            .map((choice) => (
              <button
                key={choice.meaning}
                type="button"
                className="btn btn-firm"
                aria-disabled={busy || undefined}
                onClick={() => {
                  if (busy) return;
                  onChoose(choice);
                }}
              >
                {choice.label}
              </button>
            ))}
        </div>
      ))}
    </>
  );
}

/** The meaning buttons wired to the line-edit action: the nurse's own edit, the one "Save line" sends. */
export function LineMeanings({
  line,
  noteId,
  announce,
  onSettled,
  onWriting,
}: {
  line: DraftLine;
  noteId: string;
  announce: (message: string) => void;
  onSettled: (lineId: string) => void;
  /** Told whether this component's own write is pending: the card holds the other buttons still meanwhile. */
  onWriting?: (writing: boolean) => void;
}) {
  const act = useActOnLine(noteId);
  // Any write to the note (this one, or a button of the line's own actions) holds the choices
  // still: two edits to one line must not run together, the second would undo the first.
  const { writing } = useNoteWriting(noteId);
  const pending = act.isPending;
  useEffect(() => {
    onWriting?.(pending);
    return () => {
      onWriting?.(false);
    };
  }, [pending, onWriting]);
  return (
    <div aria-busy={writing || undefined}>
      <MeaningButtons
        line={line}
        busy={writing || pending}
        onChoose={(choice) => {
          act.mutate(
            { lineId: line.id, body: { action: "edit", text: choice.text } },
            {
              onSuccess: () => {
                announce(`Line saved with “${choice.term}” as ${choice.meaning}.`);
                onSettled(line.id);
              },
            },
          );
        }}
      />
      {act.isError ? (
        <WriteProblem
          error={act.error}
          withText={false}
          noteId={noteId}
          onReloaded={() => {
            act.reset();
          }}
        />
      ) : null}
      <span aria-live="polite" className="sr-only">
        {writing || pending ? "Saving…" : ""}
      </span>
    </div>
  );
}
