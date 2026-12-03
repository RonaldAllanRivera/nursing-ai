import { useState } from "react";
import { Icon } from "../components/Icon";
import { LineActions } from "./LineActions";
import { AmbiguousFlag, GlossaryChip, LineMeanings } from "./GlossaryChip";
import { Segments } from "./Segments";
import {
  ambiguousFlag,
  ambiguousReason,
  glossaryChips,
  quoteSegments,
  reasonFor,
  shownStatus,
  type DraftLine,
} from "./trace";

/**
 * "Where the selected line came from". Under the note on a wide screen; on a small one a bottom
 * drawer (not modal: the draft stays usable behind it). Close, Escape or tapping the line again
 * closes it.
 */
export function TraceCard({
  line,
  noteText,
  open,
  onClose,
  actions,
}: {
  line: DraftLine | undefined;
  /** The nurse's note: the quotes are shown as her own words at their spans. */
  noteText: string;
  /** Small screens only: whether the drawer is up. */
  open: boolean;
  onClose: () => void;
  /** What she can do to the line: only on a draft (a signed or discarded note has none). */
  actions?:
    | {
        noteId: string;
        announce: (message: string) => void;
        onSettled: (id: string) => void;
      }
    | undefined;
}) {
  const shown = line ? shownStatus(line) : undefined;
  const quotes = line ? quoteSegments(line, noteText) : [];
  const chips = line ? glossaryChips(line) : [];
  // A pending line has the flag; a checked or edited one keeps it while its text still holds the term.
  const flag = line ? ambiguousFlag(line) : null;
  // A meaning write is under way: the line's other buttons wait (two edits to one line must not run together).
  const [meaningWriting, setMeaningWriting] = useState(false);
  // Without actions (a signed or discarded note) the meanings are named, and no question is asked.
  const flagReason = line && flag ? ambiguousReason(line, { ask: actions !== undefined }) : null;
  return (
    <aside
      id="trace"
      aria-label="Where the selected line came from"
      className={open ? "trace open" : "trace"}
    >
      <div className="drawer-bar">
        <span>Where this line came from</span>
        <button type="button" className="btn" onClick={onClose}>
          <Icon name="close" />
          Close
        </button>
      </div>
      {line && shown ? (
        <div>
          <p className="trace-line">
            <q>{line.text}</q>
          </p>
          <div className="trace-status-row">
            <h2 className={`trace-status tone-${shown.tone}`}>
              <Icon name={shown.icon} />
              {shown.label}
            </h2>
            {flag ? <AmbiguousFlag text={flag} /> : null}
          </div>
          <p className="trace-reason">{reasonFor(line)}</p>
          {flagReason ? <p className="trace-reason amb-reason">{flagReason}</p> : null}
          <h3>From your note</h3>
          {quotes.length > 0 ? (
            <ul className="quotes">
              {quotes.map(({ index, segments }) => (
                <li key={index}>
                  <Segments segments={segments} />
                </li>
              ))}
            </ul>
          ) : (
            <p className="no-quote">
              <Icon name="flag" />
              No words in your note match this line.
            </p>
          )}
          {chips.length > 0 ? (
            <>
              <h3>Glossary used</h3>
              <ul className="gloss-list">
                {chips.map((chip) => (
                  <GlossaryChip key={chip.key} chip={chip} />
                ))}
              </ul>
            </>
          ) : null}
          {actions && flag ? (
            <LineMeanings
              // A later save that changes the line starts it afresh, so an old error goes with it.
              key={`m-${line.id}-${line.review}-${line.text}`}
              line={line}
              {...actions}
              onWriting={setMeaningWriting}
            />
          ) : null}
          {actions ? (
            <div inert={meaningWriting}>
              <LineActions key={line.id} line={line} {...actions} />
            </div>
          ) : null}
        </div>
      ) : (
        <p className="trace-empty">
          Tap a line in the draft. The words it came from light up in your note,{" "}
          <mark className="hl">like this</mark>.
        </p>
      )}
    </aside>
  );
}
