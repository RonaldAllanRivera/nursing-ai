import type { components } from "../api/schema";

export type DraftLine = components["schemas"]["DraftLine"];
export type Draft = components["schemas"]["FdarDraft"];
type NoteStatus = components["schemas"]["NoteStatus"];
type LineStatus = DraftLine["status"];

// ---------------------------------------------------------------------------------------------
// Spans: the server's [start, end) in code points, turned into pieces for React to render.

/** A highlight carries its quote's index (the swipe is staggered by it); `bad` is a differing number. */
export type Mark =
  | { kind: "highlight"; start: number; end: number; index: number }
  | { kind: "bad"; start: number; end: number };

export interface Part {
  text: string;
  bad: boolean;
}

/** `highlight: null` is a plain run; otherwise one `<mark>` holding its parts, `num-bad` ones nested. */
export interface Segment {
  highlight: number | null;
  parts: Part[];
}

interface Range {
  start: number;
  end: number;
}

function clamp(mark: Range, length: number): Range | null {
  const start = Math.max(0, Math.min(mark.start, length));
  const end = Math.max(0, Math.min(mark.end, length));
  return end > start ? { start, end } : null;
}

/** Highlights that overlap or touch become one; the merged mark keeps the lowest quote index. */
function mergeHighlights(ranges: (Range & { index: number })[]) {
  const sorted = [...ranges].sort((a, b) => a.start - b.start || a.end - b.end);
  const merged: (Range & { index: number })[] = [];
  for (const range of sorted) {
    const last = merged.at(-1);
    if (last && range.start <= last.end) {
      last.end = Math.max(last.end, range.end);
      last.index = Math.min(last.index, range.index);
    } else {
      merged.push({ ...range });
    }
  }
  return merged;
}

/**
 * Cuts `text` into runs by the marks. Offsets count code points, so the text is split with
 * `Array.from` (never `text.slice`: an emoji is two UTF-16 units but one code point).
 */
export function spansFor(text: string, marks: Mark[]): Segment[] {
  const chars = Array.from(text);
  const length = chars.length;

  const highlights: (Range & { index: number })[] = [];
  const bads: Range[] = [];
  for (const mark of marks) {
    const range = clamp(mark, length);
    if (!range) continue;
    if (mark.kind === "highlight") highlights.push({ ...range, index: mark.index });
    else bads.push(range);
  }
  const merged = mergeHighlights(highlights);

  // Every place a run can change: the ends of a mark, and the ends of the text.
  const cuts = new Set<number>([0, length]);
  for (const range of [...merged, ...bads]) {
    cuts.add(range.start);
    cuts.add(range.end);
  }
  const points = [...cuts].sort((a, b) => a - b);

  const segments: Segment[] = [];
  let currentMark: (typeof merged)[number] | null | undefined;
  for (let i = 0; i + 1 < points.length; i++) {
    const from = points[i] ?? 0;
    const to = points[i + 1] ?? length;
    const mark = merged.find((m) => m.start <= from && to <= m.end) ?? null;
    const bad = bads.some((b) => b.start <= from && to <= b.end);
    const piece = chars.slice(from, to).join("");

    const last = segments.at(-1);
    if (last && mark === currentMark) {
      const lastPart = last.parts.at(-1);
      if (lastPart?.bad === bad) lastPart.text += piece;
      else last.parts.push({ text: piece, bad });
    } else {
      segments.push({ highlight: mark?.index ?? null, parts: [{ text: piece, bad }] });
      currentMark = mark;
    }
  }
  return segments;
}

interface Span {
  start: number;
  end: number;
}

/** The words at a span of the nurse's text (code points, so an emoji before it can't shift it). */
export function wordsAt(text: string, span: Span): string {
  return Array.from(text).slice(span.start, span.end).join("");
}

/** The text with the code points of `span` replaced (an emoji is one code point, so it can't shift the span). */
export function replaceAtSpan(text: string, span: Span, replacement: string): string {
  const chars = Array.from(text);
  const start = Math.max(0, Math.min(span.start, chars.length));
  const end = Math.max(start, Math.min(span.end, chars.length));
  return [...chars.slice(0, start), replacement, ...chars.slice(end)].join("");
}

/**
 * The differing number is marked while the line is pending, or while it is edited and the re-check
 * still found a difference (an edit that fixed one of two numbers must not hide the other). It is
 * not marked once she confirmed or removed the line, or the code no longer finds a difference.
 */
function showsDifference(line: DraftLine): boolean {
  return (
    line.status === "number_mismatch" && (line.review === "pending" || line.review === "edited")
  );
}

/** What a selected line lights up in the nurse's note: its quotes, and the number that differs. */
export function noteMarks(line: DraftLine): Mark[] {
  if (line.review === "removed") return [];
  const marks: Mark[] = [];
  line.source_quotes.forEach((quote, index) => {
    if (quote.span) marks.push({ kind: "highlight", ...quote.span, index });
  });
  if (showsDifference(line)) {
    for (const mismatch of line.number_mismatches) {
      if (mismatch.note_span) marks.push({ kind: "bad", ...mismatch.note_span });
    }
  }
  return marks;
}

/** The line's own text, with the number the draft got wrong marked. */
export function lineSegments(line: DraftLine): Segment[] {
  const marks: Mark[] = showsDifference(line)
    ? line.number_mismatches.map((m) => ({ kind: "bad", ...m.draft_span }))
    : [];
  return spansFor(line.text, marks);
}

/**
 * The quotes the trace card lists under "From your note": only those the server found in the
 * note (a span), each shown as the nurse's own words at that span (never the AI's quote string),
 * with the note's differing number marked inside. A quote with no span isn't in the note.
 */
export function quoteSegments(
  line: DraftLine,
  noteText: string,
): { index: number; segments: Segment[] }[] {
  const found: { index: number; segments: Segment[] }[] = [];
  line.source_quotes.forEach((quote, index) => {
    const at = quote.span;
    if (!at) return;
    const words = wordsAt(noteText, at);
    const marks: Mark[] = [{ kind: "highlight", start: 0, end: Array.from(words).length, index }];
    if (showsDifference(line)) {
      for (const { note_span: bad } of line.number_mismatches) {
        if (bad && at.start <= bad.start && bad.end <= at.end) {
          marks.push({ kind: "bad", start: bad.start - at.start, end: bad.end - at.start });
        }
      }
    }
    found.push({ index, segments: spansFor(words, marks) });
  });
  return found;
}

// ---------------------------------------------------------------------------------------------
// Status, review and the answer line.

export type Tone = "ok" | "review" | "stop" | "you" | "muted";
export type StatusIcon = "check" | "pen" | "neq" | "flag" | "you" | "removed";

export interface Shown {
  /** Which status this is: the key for counting, or what the nurse did. */
  key: LineStatus | "confirmed" | "edited" | "removed";
  label: string;
  tone: Tone;
  icon: StatusIcon;
}

const BY_STATUS: Record<LineStatus, Shown> = {
  source_found: { key: "source_found", label: "Source found", tone: "ok", icon: "check" },
  summary: { key: "summary", label: "AI wording — check", tone: "review", icon: "pen" },
  number_mismatch: { key: "number_mismatch", label: "Number differs", tone: "stop", icon: "neq" },
  no_source: { key: "no_source", label: "Not in your note", tone: "stop", icon: "flag" },
};

/** The four statuses, in the order the key lists them. */
export const KEY_ORDER: LineStatus[] = ["source_found", "summary", "number_mismatch", "no_source"];

export function statusLook(status: LineStatus): Shown {
  return BY_STATUS[status];
}

/** What the nurse sees on a line: what she did to it, or else what the code found. */
export function shownStatus(line: DraftLine): Shown {
  switch (line.review) {
    case "confirmed":
      return { key: "confirmed", label: "Checked by you", tone: "you", icon: "you" };
    // Edited lines are checked again on save, but they stay "Edited by you" whatever that finds.
    case "edited":
      return { key: "edited", label: "Edited by you", tone: "you", icon: "pen" };
    case "removed":
      return { key: "removed", label: "Removed by you", tone: "muted", icon: "removed" };
    case "pending":
      return BY_STATUS[line.status];
  }
}

/**
 * A line needs the nurse while her review is pending and either the code did not find its source
 * or a term in it has two meanings. (The server's sign gate does not count the second one.)
 */
export function needsReview(line: DraftLine): boolean {
  return (
    line.review === "pending" &&
    (line.status !== "source_found" || (line.ambiguous_terms ?? []).length > 0)
  );
}

// ---------------------------------------------------------------------------------------------
// The glossary: which entry explained a word, and a term with two meanings.

type GlossaryRef = NonNullable<DraftLine["glossary_refs"]>[number];

export interface Chip {
  /** The glossary entry (a key for React). */
  key: string;
  term: string;
  meanings: string[];
  /** "hilo = dizziness · glossary" */
  text: string;
}

/** One chip per glossary entry that explained a word in this line. Several meanings are all listed. */
export function glossaryChips(line: DraftLine): Chip[] {
  return (line.glossary_refs ?? []).map((ref) => ({
    key: ref.entry_id,
    term: ref.term,
    meanings: ref.meanings,
    text: `${ref.term} = ${ref.meanings.join(" or ")} · glossary`,
  }));
}

const AMBIGUOUS = "Ambiguous term — check";

const WORDY = /[\p{L}\p{N}]/u;

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&");
}

/** The term as a whole word, as written (case-sensitive); a symbol edge such as # needs no boundary. */
function termPattern(term: string, flags: string): RegExp {
  const chars = Array.from(term);
  const before = WORDY.test(chars[0] ?? "") ? "(?<![\\p{L}\\p{N}])" : "";
  const after = WORDY.test(chars.at(-1) ?? "") ? "(?![\\p{L}\\p{N}])" : "";
  return new RegExp(`${before}${escapeRegExp(term)}${after}`, `u${flags}`);
}

/** The term is in the text and the nurse has not written a bracketed meaning after it. */
function termIsOpen(text: string, term: string): boolean {
  return [...text.matchAll(termPattern(term, "g"))].some(
    (m) => !text.startsWith(" (", m.index + m[0].length),
  );
}

/**
 * Shown beside the status, never in place of it: a line can differ in a number and be ambiguous.
 * A pending line shows it; one she confirmed or edited keeps it while its text still holds the
 * term as written with no meaning after it (information there, not a gate). A removed line has none.
 */
export function ambiguousFlag(line: DraftLine): string | null {
  const terms = line.ambiguous_terms ?? [];
  if (terms.length === 0 || line.review === "removed") return null;
  if (line.review === "pending") return AMBIGUOUS;
  return terms.some((term) => termIsOpen(line.text, term)) ? AMBIGUOUS : null;
}

function refFor(line: DraftLine, term: string): GlossaryRef | undefined {
  return (line.glossary_refs ?? []).find((r) => r.term === term && r.meanings.length > 0);
}

/** "a", "a or b", "a, b or c". */
function either(items: string[]): string {
  const last = items.at(-1) ?? "";
  return items.length < 2 ? last : `${items.slice(0, -1).join(", ")} or ${last}`;
}

/**
 * Names each flagged term and its meanings and, when she can act on the line (`ask`), asks which
 * she meant: a signed or discarded note has nothing to do, so there it only names them. It never
 * says one was chosen.
 */
export function ambiguousReason(
  line: DraftLine,
  { ask = true }: { ask?: boolean } = {},
): string | null {
  const terms = line.ambiguous_terms ?? [];
  if (terms.length === 0) return null;
  const question = ask ? " Which did you mean?" : "";
  return terms
    .map((term) => {
      const ref = refFor(line, term);
      return ref
        ? `“${term}” has more than one meaning in the glossary: ${either(ref.meanings)}.${question}`
        : `“${term}” has more than one meaning.${question}`;
    })
    .join(" ");
}

/** The meaning before its first " (", trimmed: the seed explains a meaning in brackets, and that is not the nurse's wording. */
export function shortMeaning(meaning: string): string {
  const at = meaning.indexOf(" (");
  return (at > 0 ? meaning.slice(0, at) : meaning).trim();
}

/**
 * The text with the first whole-word, case-sensitive occurrence of `term` followed by `meaning`
 * in brackets; `null` when the term isn't in the text.
 */
export function replaceMeaning(text: string, term: string, meaning: string): string | null {
  const found = termPattern(term, "").exec(text);
  if (!found) return null;
  const end = found.index + found[0].length;
  const rest = text.slice(end);
  // A # glued to a digit ("#3"): keep the brackets from running into it.
  const gap = /^[\p{L}\p{N}]/u.test(rest) ? " " : "";
  return `${text.slice(0, end)} (${meaning})${gap}${rest}`;
}

export interface MeaningChoice {
  term: string;
  /** The short meaning: what is written into the line, and what the button says. */
  meaning: string;
  /** The button's words: the meaning with a capital. */
  label: string;
  /** The line's text with this meaning written in by the nurse's own edit. */
  text: string;
}

const MAX_LINE_LENGTH = 500;

/**
 * One choice per meaning of each flagged term that is in the line's text. Only a pending line
 * whose source was found gets buttons: on any other line one click must not settle a different
 * problem (she uses Edit line). A choice that would take the line past 500 characters is left out.
 */
export function meaningChoices(line: DraftLine): MeaningChoice[] {
  if (line.review !== "pending" || line.status !== "source_found") return [];
  return (line.ambiguous_terms ?? []).flatMap((term) => {
    const ref = refFor(line, term);
    if (!ref) return [];
    return ref.meanings.flatMap((full) => {
      const meaning = shortMeaning(full);
      const text = replaceMeaning(line.text, term, meaning);
      if (text === null || Array.from(text).length > MAX_LINE_LENGTH) return [];
      const label = meaning.charAt(0).toUpperCase() + meaning.slice(1);
      return [{ term, meaning, label, text }];
    });
  });
}

/** Every line in the order the form shows them: each entry's focus, then its D, A and R lines. */
export function linesInOrder(draft: Draft): DraftLine[] {
  return draft.entries.flatMap((entry) => [
    entry.focus,
    ...entry.data,
    ...entry.action,
    ...entry.response,
  ]);
}

/** The first line after `afterId` that needs the nurse, wrapping round (the same line if it is the only one). */
export function nextLineNeedingReview(draft: Draft, afterId?: string): DraftLine | undefined {
  const lines = linesInOrder(draft);
  const at = afterId === undefined ? -1 : lines.findIndex((l) => l.id === afterId);
  for (let step = 1; step <= lines.length; step++) {
    const candidate = lines[(at + step) % lines.length];
    if (candidate && needsReview(candidate)) return candidate;
  }
  return undefined;
}

/** The one sentence that answers "can I sign?". */
export function answerText(draft: Draft, status: NoteStatus): string {
  if (status === "signed") return "Signed. This note is locked.";
  if (status === "discarded") return "Discarded. This draft won't reach the record.";
  const left = linesInOrder(draft).filter(needsReview).length;
  if (left === 0) return "All lines checked. Ready to sign.";
  return `${String(left)} ${left === 1 ? "line needs" : "lines need"} you before you sign.`;
}

/** Why the line has the status it has, in plain words. */
export function reasonFor(line: DraftLine): string {
  switch (line.review) {
    case "confirmed":
      return "You confirmed this wording.";
    case "edited":
      return "You edited this line. Code checked it again when you saved.";
    case "removed":
      return "You removed this line. It won't be in the signed note.";
    case "pending":
      break;
  }
  switch (line.status) {
    case "source_found":
      return "The words the AI quoted for this line are in your note, and its numbers match. Read it before you sign: code doesn't check the meaning.";
    case "summary":
      return "The AI wrote this in its own words, from the words below. Code found those words in your note, but it can't check the meaning. Read it before you sign.";
    case "number_mismatch": {
      if (line.number_mismatches.length === 0)
        return "A number in this line differs from your note.";
      return line.number_mismatches
        .map((m) =>
          m.note_text === null
            ? `The draft says ${m.draft_text}. The check couldn't match this to your note. Check it against what you wrote.`
            : `The draft says ${m.draft_text}. Your note says ${m.note_text}.`,
        )
        .join(" ");
    }
    case "no_source":
      return "Nothing in your note says this. The AI added it. Remove it, or add it to your note first if you did it.";
  }
}

// ---------------------------------------------------------------------------------------------
// What the nurse can do to a line, and the signed view.

export type LineAction =
  | { kind: "confirm" }
  | { kind: "remove" }
  | { kind: "edit" }
  | { kind: "undo" }
  | { kind: "putBack" }
  /** `replacement` is the note's number; `text` is the line with it in place of the draft's. */
  | { kind: "use"; replacement: string; text: string }
  /** Two or more differing numbers: every replacement in one edit, `replacements` left to right. */
  | { kind: "useAll"; replacements: string[]; text: string };

/** The buttons the trace card shows for a line, the one that settles it first. */
export function actionsFor(line: DraftLine): LineAction[] {
  switch (line.review) {
    case "removed":
      return [{ kind: "putBack" }];
    case "confirmed":
    case "edited":
      return [{ kind: "undo" }, { kind: "edit" }];
    case "pending":
      break;
  }
  switch (line.status) {
    case "summary":
      return [{ kind: "confirm" }, { kind: "edit" }];
    case "number_mismatch": {
      const fixable = line.number_mismatches.flatMap((m) =>
        m.note_text === null ? [] : [{ span: m.draft_span, replacement: m.note_text }],
      );
      const [only, second] = fixable;
      if (only && !second) {
        const text = replaceAtSpan(line.text, only.span, only.replacement);
        return [{ kind: "use", replacement: only.replacement, text }, { kind: "edit" }];
      }
      if (only && second) {
        // Right to left, so a replacement of another length can't move the spans still to come.
        const text = [...fixable]
          .sort((a, b) => b.span.start - a.span.start)
          .reduce((soFar, f) => replaceAtSpan(soFar, f.span, f.replacement), line.text);
        const replacements = [...fixable]
          .sort((a, b) => a.span.start - b.span.start)
          .map((f) => f.replacement);
        return [{ kind: "useAll", replacements, text }, { kind: "edit" }];
      }
      return [{ kind: "edit" }];
    }
    case "no_source":
      // A Focus line is the heading of its entry: it can be reworded, not removed.
      return line.section === "focus" ? [{ kind: "edit" }] : [{ kind: "remove" }];
    case "source_found":
      return [{ kind: "edit" }];
  }
}

/** The draft as the record has it once signed: the lines the nurse removed are not in it. */
export function withoutRemoved(draft: Draft): Draft {
  const kept = (lines: DraftLine[]) => lines.filter((l) => l.review !== "removed");
  return {
    ...draft,
    entries: draft.entries.map((entry) => ({
      ...entry,
      data: kept(entry.data),
      action: kept(entry.action),
      response: kept(entry.response),
    })),
  };
}
