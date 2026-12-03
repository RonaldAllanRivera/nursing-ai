// SYNTHETIC. A draft whose lines carry glossary refs, for the trace view's specs: one plain
// explanation, one line with a term of two meanings, and one that differs in a number AND has
// such a term. The mock serves it when the nurse saves exactly GLOSSARY_ROUGH_NOTE.
import type { components } from "../../api/schema";

type Schemas = components["schemas"];
type Line = Schemas["DraftLine"];
type Ref = NonNullable<Line["glossary_refs"]>[number];

export const GLOSSARY_ROUGH_NOTE = "pt c/o hilo since 2am. HR 112, BP 90/60. MS reviewed with MD.";

export const GLOSSARY_NOTE_ID = "00000000-0000-4000-8000-000000000705";
export const GLOSSARY_JOB_ID = "00000000-0000-4000-8000-000000000704";
export const GLOSSARY_ROUGH_NOTE_ID = "00000000-0000-4000-8000-000000000703";

const HILO: Ref = {
  entry_id: "G002",
  term: "hilo",
  meanings: ["dizziness"],
  entry_version: 1,
  ambiguous: false,
};
const MS: Ref = {
  entry_id: "G001",
  term: "MS",
  meanings: ["morphine sulfate", "magnesium sulfate", "mental status (how alert she is)"],
  entry_version: 1,
  ambiguous: true,
};

/** The span of `phrase` in the rough note, in code points. */
function quote(phrase: string) {
  const at = Array.from(GLOSSARY_ROUGH_NOTE.slice(0, GLOSSARY_ROUGH_NOTE.indexOf(phrase))).length;
  return { text: phrase, span: { start: at, end: at + Array.from(phrase).length } };
}

function line(id: string, section: Line["section"], over: Partial<Line>): Line {
  const text = over.text ?? "";
  return {
    id,
    section,
    text,
    ai_text: text,
    status: "source_found",
    review: "pending",
    source_quotes: [],
    number_mismatches: [],
    glossary_refs: [],
    ambiguous_terms: [],
    ...over,
  };
}

const HR = quote("HR 112");

/** The glossary draft, made from the shape of an existing mock note (`base`). */
export function glossaryNote(base: Schemas["NoteOut"]): Schemas["NoteOut"] {
  const note = structuredClone(base);
  note.id = GLOSSARY_NOTE_ID;
  note.rough_note_id = GLOSSARY_ROUGH_NOTE_ID;
  note.status = "draft";
  note.version = 1;
  note.signature = null;
  note.discard = null;
  note.checklist = [];
  note.rough_note.id = GLOSSARY_ROUGH_NOTE_ID;
  note.rough_note.text = GLOSSARY_ROUGH_NOTE;
  note.draft = {
    entries: [
      {
        focus: line("g1-F", "focus", {
          text: "Dizziness with low blood pressure",
          status: "summary",
          source_quotes: [quote("c/o hilo since 2am"), quote("BP 90/60")],
          glossary_refs: [HILO],
        }),
        data: [
          line("g1-D1", "data", {
            text: "Reports dizziness since 2 AM.",
            source_quotes: [quote("c/o hilo since 2am")],
            glossary_refs: [HILO],
          }),
          line("g1-D2", "data", {
            text: "HR 121 bpm after MS.",
            status: "number_mismatch",
            source_quotes: [HR, quote("MS reviewed with MD")],
            number_mismatches: [
              {
                kind: "value",
                draft_text: "121",
                draft_span: { start: 3, end: 6 },
                note_text: "112",
                note_span: { start: HR.span.end - 3, end: HR.span.end },
              },
            ],
            glossary_refs: [MS],
            ambiguous_terms: ["MS"],
          }),
          line("g1-D3", "data", {
            text: "MS reviewed with the physician.",
            source_quotes: [quote("MS reviewed with MD")],
            glossary_refs: [MS],
            ambiguous_terms: ["MS"],
          }),
        ],
        action: [],
        response: [],
      },
    ],
  };
  return note;
}

/** The draft job that finishes with that note. */
export function glossaryJob(base: Schemas["DraftJobOut"]): Schemas["DraftJobOut"] {
  return {
    ...base,
    id: GLOSSARY_JOB_ID,
    rough_note_id: GLOSSARY_ROUGH_NOTE_ID,
    status: "succeeded",
    failure: null,
    note_id: GLOSSARY_NOTE_ID,
    retryable: false,
  };
}
