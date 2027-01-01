"""Deciding each draft line's status from its quotes, numbers and units.

Numbers are read from the note as typed, never from the normalised matching text, so a character
the matcher folds (a typed "½", say) can't make a number appear that the nurse didn't write. A
number counts for a quote when it overlaps the quote and is compared whole; labels are read only
inside the quote, and a unit is read right after the number even past the quote's end. A line
number written with no unit is read as the facility's default volume, mL, as a note number
written with no unit is: "PO intake 8." is flagged for the note's "8 oz", "IVF 1." for "IVF 1 L"
and "Paracetamol 2." for "2 tabs", while "PO intake 8 mL." is flagged for its unit. It passes
when a note number of its value (one that writes a unit, else any) has no unit ("UO 200"), a unit
that is no dose, volume, drop or count unit ("T 37.8 C", "HR 88 bpm", "Wt 60 kg"), a
concentration ("K 3.5 mmol/L", "Hgb 12 g/dL"), or mL with the line number's own rate
("IVF 100 mL/hr" for "IVF 100/hr."). A line number with no unit inside a frequency of the line
(the "2" of "2 times a day", "2x/d" or "x2/day") is that frequency's count, never a dose, so its
unit is not checked: "Folic acid 2 mg 2 times a day." passes for "folic acid 2 mg PO twice daily",
and the frequency is checked by meaning, below. The same goes for the number of an hours interval
("every 6 hours", "q 6 hrs", "q2 hours", "every 4-6 hours"): it is the frequency's own, owns no
frequency, and its unit and time word are not checked, and a word with a number that lies inside
one ("q6h", "q6hrs") is checked as that frequency by meaning, not as a whole word. A time word
right after a number outside any frequency ("NPO for 8 hours", "x 3 days") is still checked, below.
A word whose number can't be compared by value ("D5W", "SpO2", "two") must appear whole in a
found quote. A frequency ("daily", "every day", "twice a day", "BID", "b.i.d.", "q6h", "every 6
hours") is read by meaning and needs a frequency of the same meaning in a found quote, and a
frequency belongs to the number nearest before it in its clause (else the nearest after it; a clause
ends at a comma, a semicolon, any line break, a lone carriage return too, or a sentence's period;
the stop of a dotted route ("p.o.", "i.v.", "s.c.", "s.q.", "i.m.", "s.l.", "p.r.", in any case)
is none unless the next word is written as a sentence's first word, so "Metformin 500 mg PO BID."
passes for "metformin 500 mg p.o. b.i.d." and "p.o. BID" goes on (as it does before a lowercase
word, a digit, a "(" or anything else); when the next word is a capital letter then a lowercase
letter the stop ends the clause, so "MTX 15 mg daily." is flagged for "MTX 15 mg p.o. Daily folic
acid 1 mg." (and "MTX 15 mg weekly." for "MTX 15 mg p.o. Weekly. Folic acid 1 mg p.o. Daily.", and
"Metformin 500 mg daily." for "Metformin 500 mg P.O. Daily": a cost accepted). Any other stop ends
it: after a whole word, a lone initial ("Vitamin K."), another dotted run ("d.c.", "a.m.", "e.g.")
or a dotted frequency ("q.d.")),
so "MTX 15 mg daily." is flagged for the note "MTX 15 mg weekly, folic acid 1 mg daily": the quoted
"daily" belongs to the 1, not the 15, and "Paracetamol 500 mg q8h." is flagged for the note
"paracetamol 500 mg q6h, ibuprofen 400 mg q8h": the quoted "q8h" belongs to the 400. A number inside
a frequency (the "2" of "2 times a day") never owns any frequency, a comma or point inside a number
("5,000", "2.5") is no clause end, and owners are compared by value ("5,000" is "5000"). An "and"
right before a medicine and its dose ends a clause too: in "paracetamol 15, 1x/d and heparin 2
units later 4 units paracetamol" the "1x/d" is no heparin's, so "Heparin 2 units a day." is
flagged, whether a route, "the", "also" or the dose itself comes between the "and" and the
medicine ("and SC heparin 2 units", "and 2 units heparin"). A frequency written right before a
medicine and its dose belongs to that dose when "then", "and", "&", "+", "now", "later", an arrow
or a clause end stands between it and the number before it: "NS 1,000 mL then daily KCl 20 mEq"
and "NS 1,000 mL then daily PO KCl 20 mEq" give "daily" to the 20, so "NS 1,000 mL daily." is
flagged and "KCl 20 mEq daily." passes. The stop of a dotted route between them is no clause
end, as anywhere else: "NS 1,000 mL then daily p.o. KCl 20 mEq" reads as the one with "PO", and
"furosemide 40 mg IV, daily and p.o. KCl 20 mEq" gives its "daily" to no KCl, so "KCl 20 mEq
daily." is flagged (as is the same note with "BID", or with "s.c. insulin 4 units" for "Insulin 4
units once a day."). Any other word between ("with meals", "for pain", "as
needed") keeps the frequency with the number before it: "metformin 500 mg with meals BID insulin 4
units" gives the BID to the 500, so "Insulin 4 units BID." is flagged; so does nothing between
("paracetamol 500 mg daily then ibuprofen 400 mg": the daily is the 500's). A known limit: "q6h
paracetamol 500 mg q8h ibuprofen 400 mg" gives the "q8h" to the 500, so "Paracetamol 500 mg q8h."
passes. "every week and every week" is two
frequencies (two medicines), not one ("every morning and evening" is still one). The note's
owner is found in the note as typed, even past the quote's edges. In the line, a frequency with no
number in its clause takes the nearest number before it in the line, else the nearest after it ("MTX
15 mg PO, daily."); in the note it takes none, so a drug written with no dose ("folic acid daily")
can't lend its "daily" to the dose before it. A line with no number at all ("Given weekly.") needs
only a quoted frequency of its meaning. A line copied as it is passes, though: "T 38.5 C,
paracetamol given PRN" keeps its "PRN" because the note's "PRN" has no number in its clause either,
the same nearest number, the 38.5, on the same side, and the same words between that number and the
end of the clause; with that number after the frequency, the same words from the start of the text
to that number. A line that leaves a drug out is no copy: "MTX 15 mg, daily." is flagged for the
note "MTX 15 mg weekly, folic acid PO, daily", whose "daily" has "folic acid PO" between the 15 and
itself, and "BID; Furosemide 40 mg IV." for "KCl PO, BID; Furosemide 40 mg IV", whose "BID" has "KCl
PO" before it. So a copy of only part of the note is no copy either: "PRN, Furosemide 2.5 mg IV." is
flagged for "Pt alert. PRN, Furosemide 2.5 mg IV".
"a" or "an" and a period after a dose ("15 mg a day") is read in the line only, never in the note,
which never reads a count-less "a day": "MTX 15 mg a day." is flagged for a weekly note, and a
note's "15 mg a day" stands for no frequency. The frequencies the quotes give are the note's, read
as typed, that a found quote overlaps, each read whole even past the quote's edge, as a number is:
the quote "MTX 15 mg once" gives the note's "once weekly". The note is read one line at a time, so
a note frequency never runs across a line break: the quote "Furosemide 40 mg IV given once" takes
no "Daily" from the next note line. A single quote that holds both halves of a frequency the note
wraps gives none of it: a single quote that runs from "MTX 15 mg twice" on to "daily" on the next
note line gives no frequency, so "Given daily." is flagged. One that no quote gives is flagged
whole, as typed ("3 times a day"), in place of every finding it overlaps (a number, a number word or
a unit), so a one-click fix of a number can't keep a wrong period; one the quotes give leaves those
findings as they are, and a finding it doesn't overlap stays either way ("15 g" in "MTX 15 g
daily."). A time word right after a line's number ("NPO for 8 hours") needs the same time, by
meaning, right after a note number of that value ("NPO x 8 hrs"): the line's number is sourced by
a note number of its value, comparator and time together, and its unit is compared with those
numbers only, so "NPO for 2 hours." passes for "paracetamol 2 mg PO, NPO x 2 hrs" (the 2 hrs
sources it) and is flagged for "NPO x 2 mg". An hours interval is no such
number: "turned every 2 hours" is checked as a frequency, and the note's "q2 hrs" gives it by
meaning. The same holds in the note: the number of its hours interval is the interval's own, never
a count, a dose or a time to find, so "Turned for 2 hours." is flagged for "turned every 2 hours",
"Paracetamol 500 mg for 6 hours." for "paracetamol 500 mg every 6 hours", "BP checked 6 times." for
"paracetamol 500 mg q 6 hrs", and "UO 6 L." for a note whose only 6 is in "every 6 hours". A range
reads low to high whichever way it is written: "q6-4h" is "q4-6h".

A number's label is the word right before it, or a two-word label from the table of measures
("heart rate", "pulse rate") as a whole, read past one ":" or "=", one "~" or "(" and a comparator
("HR: ~88", "HR (>100)"), and past one or two joining words ("is", "was", "at", "of" or a trend word
below: "HR is 88", "HR is now 88", "HR now is 88"). "At" is read past only when the number after it
is a value: for a clock time ("0600", "2400", "10:30", "2pm") or a setting, a number with a dose
(not a count), volume, drop or oxygen-flow unit ("2L"; a count unit such as "tabs" is never a
setting, so "at 2 tabs" is the dose given at that point and its "at" is read past), and for a
joining word with no label before it ("at 0800"), the word is itself the label. Labels are read only
in the quotes, from the last few characters before the number; the one thing read past a quote's
end is the medicine written right after a dose (below), as a unit and an owner are.

"PR" and "P.R." right before a clock time (four digits that make a time, "0000" to "2359", or
digits with ":" or am/pm) label no number: "Paracetamol 1 g PR 1400." is a route and a time, no
pulse of 1400, while "PR 88." still reads 88 as a pulse.

A number with a dose, volume or oxygen-flow unit has its label read past what only joins it to
the label: "@", "given", "gave", "administered", "x", "at", and "via" or "per" with the device or
route after it, one or two words that are no joining word ("via NC", "per NRB"), up to two of
them. "O2 @ 5L", "O2 at 5L", "O2 via NC 5L", "O2 x 5L" and "O2 per NRB 15L" give the litres the
label O2, so "UO 5 L." and "UO 15 L." are flagged for them, while "O2 5 L." passes. A number with
no such unit is never read past a bridge: "paracetamol 500 mg q6h x 3 days" gives the 3 the label
"x" and "morphine 2 mg given @ 0800" gives the 0800 none, so "Paracetamol x 3 days." and
"Morphine given @ 0800." pass; nor are the labels of the table other than a gas name ("Sat at 2L
95%": the 2L is a setting, not the saturation) or a stop word such as a fluid ("D5LR @ 125
mL/hr"), a unit or a joining word.

A dose, a number with a dose unit (mg, mcg, g, units, a count unit such as tabs), is labelled with
the medicine it belongs to, never with the word right before it: "Morphine sulfate 2 mg IV" and
"Paracetamol PO 500 mg" are morphine's and paracetamol's, "2 tabs of paracetamol" and "400 mg
ibuprofen" paracetamol's and ibuprofen's (the reading of a medicine's word is below). A dose with
no medicine word, and any other number, takes the word right before it. When the quotes hold a
number under a medicine, the line's dose of that medicine must be one of them: "Paracetamol 400
mg." is flagged for "paracetamol 500 mg, ibuprofen 400 mg", and "HR 100" is no paracetamol's 100
("Given 100 mg paracetamol." for "T 38, given paracetamol 500mg, HR 100" is a swap, not a unit
finding). A medicine the quotes name another way owns the numbers under that name, as a measure
spelled another way does: "Morphine 500 mg IV." is flagged for "MS 2 mg IV, paracetamol 500 mg PO"
and "Morphine 2 mg IV." passes (a glossary link or a close misspelling, as for any medicine
below). For a dose, the numbers under that name count beside the ones under the line's own name,
so "Morphine 2 mg IV." passes for "morphine level 3.1, MS 2 mg IV".

A dose that follows another number, with a medicine word right after its unit, belongs to that
word, not to the word read back past the other number: "Paracetamol 500 mg p.o. 400 mg ibuprofen."
is "Not in your note" for "paracetamol 500 mg p.o. 400 mg naproxen", and so is "Metformin 500 mg
-> 1000 mg glipizide." for "metformin 500 mg -> 1000 mg". When the quotes hold no number under the
line's medicine (the line's label is one of its medicines and no note number carries that label or
its alias), the numbers written under another medicine are not its dose: "Ceftriaxone 750 mg IV
given." is flagged for "ceftriaxone held, cefuroxime 750 mg IV given" and "Paracetamol 400 mg PO
given." for "Paracetamol given for fever. Ibuprofen 400 mg PO given.", while "Paracetamol 500 mg PO
given." still passes for "Paracetamol for fever. 500mg PO given" (a number under no medicine is
anyone's).

A number written right after an arrow or a trend word (below) that has a medicine word right after
its unit takes that medicine, before the arrow carries a label onto it: "MTX 2 tabs -> 1 tabs
folic acid" gives the 1 the label folic, so "MTX 1 tabs." (and "MTX 1 mg." for "MTX 2 mg -> 1 mg
folic acid") is flagged, while "Folic acid 1 tabs." and "MTX 2 tabs." pass, and "MTX 1 mg." passes
for "MTX 2 mg -> 1 mg" (a dose that changed). Otherwise a number with no label of its own, written
right after an arrow ("HR 88->110", with only spaces, the arrow and its own comparator after the
previous number and its unit), takes that number's label when both are written alike: both "/"
groups or neither, and the same written right after each, compared in any case and without
spaces, and read even past the quote's end. What is written right after a number is the unit (one
the code reads or only knows) or the rate read there, as typed
("°C", "bpm", "/hr"). With neither, a run of punctuation only right after the number is skipped
and what follows it is read in its place: dashes (a hyphen, an en or an em dash), ":", "(", "!",
"?" and ellipses ("..." or the one character for it), glued to the number or after spaces and
ending where a run ends (below), as in "HR 88->110 - MD notified" and "HR 88->110: improving".
Then a label of the table of measures (one word or two, read as any label is) that the joiners
above and a number follow starts the next reading and is nothing ("HR 88->110 RR 20", "HR 88->110
resp rate 20", "HR 88->110 - RR 20"), unless it is glued to that number (a letter right before
it: "RR20", "O2L") or that number is a setting, written with a dose (not a count), volume, drop or
oxygen-flow unit ("sat 2L"; after the label of an intake, an output, a weight or a glucose only a
litre or "lpm" is a setting, so "UO 200 mL" and "CBG 120 mg/dL" start the next reading). Anything
else is the run of characters glued there or after spaces (of any kind but a line break), up to a
space, a line break, ",", ";", ")", an arrow or a "." that ends a sentence (one followed by a space,
a line break or the end): "°" for "38.5°", "*C" for "38.5*C", "i.u" for "4 i.u.", "o2" for "94 O2",
"MD" for "110 - MD notified". An arrow, the end of the text or that punctuation there is nothing
("HR 88->110!", "HR 88->110 -"). A run longer than 64 characters is alike to none. So "HR 88 bpm ->
110 bpm", "SpO2 88%->95%", "HR 88->110, RR 20" and "HR 88->110 - RR 20" take the label; "Pain 8/10
-> 2 mg", "HR 88 -> 20 cpm", "HR 88 -> 38.5°", "HR 120 -> 94 sats", "HR 88->110 - MD notified" and
"Pain 8 -> 2 - tabs" do not.

"now", "then" and "later" (whole words, in any case, with an optional "," before them and spaces
around) join two numbers as an arrow does, wherever an arrow is read between numbers, but they
carry only a label of the table of measures, never a drug's name or any other label: "HR 88, now
110" and "HR 88 then 110" give the 110 the label HR, when the two are written alike, while
in "paracetamol 500 mg then 400 mg ibuprofen" the "then" carries no "paracetamol" onto the 400,
which is labelled by the medicine right after it, so "Paracetamol 400 mg." is flagged and
"Ibuprofen 400 mg." passes. So "Pain 2/10." is flagged for "Pain 8/10, now 2/10", whose 2/10 has no
label, though it passes for "Pain 8/10 -> 2/10". What is written after the first number is not the
trend word ("now" is no run of characters). A trend word is never a number's own label, so "RR
110." is a swap for "HR 88, now 110", and "HR 88, now 2 tabs" gives the 2 no label (a unit after
one number and nothing after the other is not alike). After a number and its unit, the word before
a trend word is no label either: "HR 88 bpm then 110 bpm" gives the 110 the label HR, never "bpm",
so "RR 110 bpm." is a swap. Between a label and its number a trend word is read past like "is" ("RR
now 88" is an RR reading, "HR now 110" an HR reading); right after a number or another word it is no
label at all.

A label the quotes use says which of their numbers the line's number must be: under that label
the line's value must be one of theirs. A measure spelled another way is the same measure ("Temp"
for "T", "heart rate" for "HR"), so when the quotes give that measure numbers, a value that is not
one of them is a swap. When they give a measure of the table no number at all, a value they give
only under other measures of the table is a swap too ("Temp 88." for "HR 88 RR 20"). A gas name
that measures something ("O2", "FiO2", "PaO2") is a measure of its own, so "UO 5 L." is flagged
for "O2 5L" and for "O2 @ 5L" (a label is read past "@" and the like, above), and "O2 95%." for
"O2 sat 95%" (a saturation, not the oxygen given). A wrong
value offers the note number of its label, else of its measure, when there is one, but none when
a quoted number of the line's value has no label of the table ("HR 110." for "HR 88 at rest, 110
walking"): the line may mean that reading, and a one-click fix would write an older one over it. A
comparator (">", "<", ">=", "<=", "=<", "≥", "≤") right before a number belongs to it, even when
it stands before the quote starts, and is compared by meaning (">=" is "≥", "=<" is "≤"); an
arrow ("->", "-->", "=>") and "~" are not comparators, and nor is an "=<" glued to a "-", "=", "<"
or ">" before it ("HR -=<100", "HR >=<100"). A line number whose value matches must
carry the comparator, or none, of a note number of that value: "HR 100" for "HR >100" is
flagged, naming ">100". It is one note number that must match the line number on value, label,
comparator and unit together, not one for each: "Paracetamol 500 mg." is flagged for "paracetamol
500 tabs, paracetamol >500 mg", as the 500 tabs has no mg and the >500 mg a comparator. A
comparator word is read like the symbol, by meaning, in any case
("Above", "AT LEAST"), wherever a symbol is read: before a number, after an arrow ("HR 88 ->
above 100") and between a label and its number ("HR is above 100"), where it is never taken
for a label. "above", "over", "greater than" and "more than" are ">"; "below", "under" and
"less than" are "<"; "at least" and "greater than or equal to" are "≥"; "at most" and "less than or
equal to" are "≤". "no" or "not" right before one turns it round ("no more than 100" is "≤100").
Only "over" has an exception: right after a number, or a number and the unit read after it, it is no
comparator ("120 over 80", "1 L over 8 hrs"); after a label or any other word it is one ("RR 20 HR
over 100"). A finding names the note's comparator as typed ("above 100"). A wrong value's finding
starts at the line number's own comparator and names the note number with its comparator too ("HR
<20." for "HR >100, RR 20" names ">100"), so replacing one with the other writes "HR >100.". A
finding that names a note number with a comparator starts at an "over" right before the line's
number that is no comparator, so the fix writes the note's comparator in its place: "NS 1 L over 8
hrs." for "NS 1 L in more than 8 hrs" names "more than 8" for "over 8", and "BP 120 over 80." for
"BP 120 above 80" names "above 80" for "over 80". A
comparator finding names no note number when another quoted number of the line's value has no label
of the table ("HR 100." for "HR >100 at rest, 100 walking"), as a value finding does not either.

A comma or point inside a number ("5,000", "2.5") is no clause end for a medicine's read either,
so "Given 5,000 units enoxaparin SC." is "Not in your note" for "heparin 5,000 units SC given"
(and "Heparin 5,000 units SC given." passes).

A medicine the quotes never name is "Not in your note", checked before any number: "Ibuprofen 500
mg PO given." is flagged for "paracetamol 500 mg PO given", and so is "Given ibuprofen.". A line's
medicine is the word a dose belongs to ("Morphine sulfate 2 mg IV" gives "morphine"; a volume, a
concentration or a reading has none) and the object of "given", "gave", "administered", "held" or
"refused" ("Metoclopramide given.", "Metoprolol held for HR 52"), read back no further than an
"of" ("Tolerance of medication given." has none). Right after the verb, how often and when are
read past, so the medicine before the verb is still read: "Ibuprofen given stat.", "given PRN.",
"given q6h.", "Insulin held this morning.", "Amlodipine held tonight.", "Metformin held NPO." and
"Ibuprofen given w/ water." are "Not in your note" for the paracetamol, metformin, metoprolol and
insulin the nurse wrote, and "Paracetamol 500 mg PO given q6h." passes for "paracetamol 500 mg PO
every 6 hours given". "PR" and "P.R." are a route there as much as "PO" ("Ibuprofen given PR.",
"Given PR ibuprofen.", "Senna given PR." for bisacodyl). A possessive stays with its word, in
any case, and is dropped to compare it: "Given pt's ibuprofen." is flagged for "given pt's
paracetamol", and "Given pt's paracetamol." and "GIVEN PT'S PARACETAMOL." pass for "paracetamol
given". A dotted abbreviation right before a dose is the dose's word ("M.S. 2 mg IV given." is
flagged for "hydromorphone 2 mg IV given" and "P.C.M. 500 mg given." passes for "PCM 500 mg
PO"), though its stop ends the clause: "M.S. 500 mg IV." is flagged for "MS 2 mg IV, paracetamol
500 mg PO", the 500 being no morphine's; whatever follows the dose, "M.S. 2 mg slow IV push."
keeps "M.S.". A dotted word that is plainly no medicine is not taken: a time ("a.m.", "p.m."), a
frequency ("h.s.", "s.o.s.", "a.s.a.p.") or, dotted only, "a.c.", "p.c.", "e.g.", "i.e.", "d.c."
(undotted "AC 50 g PO given." is activated charcoal, and is flagged for sorbitol). So "Given at 8
a.m. 500 mg ibuprofen.", "PRN meds e.g. 500 mg ibuprofen.", "Insulin a.c. 4 units glargine." and
"Heparin d.c. 5000 units dalteparin started." are flagged for the paracetamol, lispro and
enoxaparin the nurse wrote. "am" and "pm", dotted or not, are read past before a dose or a verb,
and "SOS" and "asap" are frequencies in any spelling: "Given at 8 AM 500 mg ibuprofen.",
"Ibuprofen am dose given." and "Ibuprofen SOS given." are flagged for paracetamol. Food,
fluids and care are never one ("Given 200 mL of water.", "Refused breakfast.", "Sponge bath
given."). A quote names it by the same word in any case, by a glossary entry linking the two ("SSI
4 units SC" names "Insulin 4 units SC", "MS 2 mg IV" names "Morphine 2 mg IV", and the other way
round), or by a close misspelling ("metoclopromide" names "metoclopramide"; one edit at most, so
"prednisone" never names "prednisolone"). Every meaning of a glossary entry links, whatever region
it is tagged for: "CR" names "comfort" though that meaning holds in one region only. "SSI" is
insulin, so "Insulin 10 units." is read as the sliding-scale insulin and is flagged for "SSI 4
units, glargine 10 units", whose 10 is the glargine's (an ambiguous line is read the cautious way).
A medicine the line says was given, held, refused or not given is "Not in your note" too when
the quoted verbs say something else of it: "Paracetamol given." for "paracetamol held". A verb
that opens its clause with no medicine ("Metoprolol 50 mg PO, held for HR 52") is said of the
medicine written before it in the same source, as is a verb written right after a quote that stops
short of it. Medicines joined by "and" share their verb, and "all meds given except metoprolol"
says metoprolol was not. "Held" and "refused" are each borne out by "not given", and "not given"
by all three. A reading or a reason beside the verb is no medicine ("held BP 88/50", "CBG 62 so
held"), and of two medicines with no punctuation between ("metoprolol 25 mg held losartan 50 mg
given") each keeps its own verb. A quote with no such verb, or with one the code can't read,
changes nothing.

A salt written beside a medicine word is compared too, "KCl" counting as potassium chloride and
"NaCl" as sodium chloride: "Potassium phosphate" is "Not in your note" for "potassium chloride" or
"KCl". A side that writes no salt changes nothing. A medicine of two words that shares its second
with another is compared by its first ("Potassium gluconate" for "calcium gluconate", "Insulin
lispro" for "insulin glargine") when both sides write one.

A summary line and the nurse's own edit are checked the same way; a summary line with no quotes
names nothing. When both medicines are named, the numbers decide: "Paracetamol 400 mg." for
"paracetamol 500 mg, ibuprofen 400 mg" is a number mismatch.
"per" is a route only right before a route word ("per orem", "per NGT"), and is read past as
one; anywhere else it is a function word ("Held per protocol." has no medicine). Words that only
modify a dose or a medicine are read past, not taken for it: "Metformin last dose held." and
"Metformin dose held." give "metformin", while "First dose given." and "Single dose given." give
none. "medication", "meds" and "medicine" are no medicine and end the read, so "Pain medication
given." and "Sleeping medication refused." give none. A function word ends the object after a verb
("Given as ordered."), and so does an adverb in "-ly" that is no route: "Ibuprofen given
promptly." reads the word before the verb instead, "ibuprofen". Both read-backs, the one before a
dose and the one before a verb, stop at "of" or a function word.

A clock time or a date is read as one, so "0100" is "01:00" and "6 PM" is "18:00", and a wrong one
is a single finding over all of it: "given at 10:00 PM." for "given at 10:00 AM". The line may
give a time or date that the quoted text writes in any spelling, that the title of a cited note
gives, or that a quoted chart row does; four digits count as a time only where they can't be a
dose or a reading (`clock_times`). A title's time does not date what its note gives another time
for: in a note of 18:00 that says "ROD informed 1805", "ROD notified at 18:00." is flagged, while
"BP 106/64 at 18:00." passes (`event_times`). Nor does it date a medicine as given when that
note says it was refused, whatever another note says. No chart row says anything was given:
"Enoxaparin given at 09:00." is flagged when the chart only has it due then, and "Enoxaparin to be
given at 09:00." passes. A reading a chart row holds must be at that row's
time, even beside the time of a cited note: "BP 84/50 at 01:00." is flagged when the chart has
84/50 at 05:00. So must a medicine due and a test sent: "Enoxaparin due 06:00." is flagged when
the chart has enoxaparin at 09:00 and omeprazole at 06:00, and "CT abdomen sent at 14:00." when
the chart has no sent time for it.

Known limits of the times:
- A reading or a dose moved to another time inside a nurse's own note ("BP 84/50 at 0100" for
  "0100 BP 94/58, 0500 BP 84/50", "Morphine 4 mg IV at 0800." for "morphine 2 mg IV at 0800, MS 4
  mg IV at 1200") is not caught: only chart rows tie a number or a medicine to its time.
- A time of one cited note's title may stand beside a reading of another cited note.
- Two readings before two times in the wrong order pass: "BP rose from 98/58 to 132/80 at 20:30
  and 06:00." for 98/58 at 06:00. A reading may be at any time of the stretch beside it.
- A line that writes some times before their readings and some after them may leave a reading
  with no time, which is then not compared.
- A time written with no AM or PM ("at 8:00") may be either half of the day, and a note's "at 8 in
  the morning" or "alas 3 ng hapon" is read as one of those.
- A reading after a time takes no label from before it ("CBG 0600 110, 1200 145", "BP 90/60 1600,
  110/70 now"), so a correct "CBG 145 at 12:00." or "BP 110/70 now." is flagged.
- A title's time is flagged only for an event the line and the note call by words the code can
  match ("informed" and "notified"); told in other words, it passes. So does the time of one
  event of a note beside another event of it: "Ketorolac given at 21:30." for "ketorolac given
  2145. IVF changed 2130".
- Two due dates swapped between two medicines due at the same hour pass, and so does one
  medicine's due time with another's date.
- A dose or a rate written with no unit where a time would stand, and equal to the title's time,
  is read as that time: "Heparin at 1800." passes for "heparin 1200 units/hr" under a note titled
  18:00.

Known limits of the medicines:
- The route is not compared, so "PO" passes for a note or a chart that says "IV".
- A first word that only the line writes passes: "Fluticasone salmeterol" for "salmeterol".
- Of two medicines in one tablet, one named by both sides is enough: "Sacubitril valsartan" passes
  for "amlodipine valsartan".

Known limits of held and not given. Each of these passes against what the note says:
- A list joined by commas only gives its verb to the last medicine: "Metoprolol given." for
  "Metoprolol, losartan, amlodipine held".
- "hold", "on hold" and "omitted" are not read: "Metoprolol given." for "hold metoprolol".
- Nor are Taglish verbs: "Metoprolol given." for "hindi binigay ang metoprolol".
- Nor are "received" and "took": "Received metoprolol." for "metoprolol held".
- A condition is no deed, but is not told from one: "Metoprolol held." for "metoprolol to be held
  if HR <60".
- A medicine given at one time and held at another is both: "Metoprolol given at 20:00." for
  "metoprolol given at 0800. Held at 2000".

Known limits of that read, stated as they are:
- Two medicines with no dose: "Given paracetamol and ibuprofen." reads only the first.
- "Paracetamol for pain given." and "Ibuprofen for pain given." have no medicine word: the read
  stops at "for".
- A medicine with neither a dose nor one of the verbs ("Ibuprofen PRN.", "Started on
  ceftriaxone.") is not compared.
- After a dotted route a Title-case medicine is cut off ("Gave 500 mg p.o. Ibuprofen." has no
  medicine word), as the stop is read as a sentence's end.
- A frequency written before a medicine that has no dose still goes back to the dose before it:
  "Paracetamol 500 mg daily." passes for "paracetamol 500 mg then daily folic acid".
- A time word other than "am" or "pm" between a medicine and its verb hides the medicine:
  "Metoprolol morning dose held." passes for "metformin morning dose held".
- After a dotted frequency, a medicine cut off from its dose by a comma is not read: "Insulin a.c.
  4 units, glargine." passes for "insulin a.c. 4 units lispro".
"""

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from functools import partial
from typing import Self

from nursing_core.domain.handoff import SourceSpan
from nursing_core.domain.model_output import ModelLine
from nursing_core.domain.notes import (
    DraftLine,
    FdarSection,
    LineReview,
    LineStatus,
    MismatchKind,
    NumberMismatch,
    SourceQuote,
    Span,
)
from nursing_core.domain.units import (
    TEMPERATURE_UNITS,
    VOLUME_UNITS,
    WEIGHT_UNITS,
    Ucum,
    UnitDefaults,
)
from nursing_core.pipeline.clock_times import (
    DEED,
    CalendarDate,
    ClockTime,
    LineNumber,
    as_charted,
    calendar_dates,
    clock_times,
    possible_times,
    same_time,
    sentence_of,
    stretches_of,
    times_of_reading,
)
from nursing_core.pipeline.drug_words import (
    GIVEN,
    HELD,
    NOT_GIVEN,
    REFUSED,
    STOP_WORDS,
    DoseReading,
    another_first_word,
    clause_ends,
    dose_after,
    dose_readings,
    drug_words,
    ends_between_medicines,
    names,
    salts_written,
    same_partner,
    unnamed_drug_word,
    verb_statuses,
)
from nursing_core.pipeline.event_times import (
    DueRow,
    beside,
    dated_otherwise,
    due_row,
    given_at,
    moved_from_their_rows,
)
from nursing_core.pipeline.text import MatchText, find_span
from nursing_core.pipeline.unit_check import (
    COUNT_UNITS,
    LINE_BREAK_CHARACTERS,
    FrequencyMeaning,
    NumberValue,
    WrittenFrequency,
    WrittenUnit,
    bare_rate_end_after,
    frequencies_in,
    is_unit_spelling,
    number_value,
    numbers_in,
    time_after,
    words_with_numbers,
    written_unit,
)

# A comparator symbol; the "-" and "=" keep "->", "-->" and "=>" arrows out. "=<" is a symbol of
# its own, written the other way round from "<=", but not right after a "-", "=", "<" or ">", as
# the other symbols are not after a "-" or "=": "-=<", "==<" and ">=<" are runs of marks that are
# no one comparator, so none is read there.
_COMPARATOR_SYMBOL = r"(?:(?<![-=<>])=<|(?<![-=])(?:>=|<=|≥|≤|>|<))"
# A comparator word, in any case, whole and with spaces or tabs inside it, "no" or "not" right
# before it turning it round ("no more than"). The longer words come first.
_COMPARATOR_WORD = (
    r"(?i:(?<!\w)(?:(?:no|not)[ \t]+)?(?:greater[ \t]+than[ \t]+or[ \t]+equal[ \t]+to"
    r"|less[ \t]+than[ \t]+or[ \t]+equal[ \t]+to|greater[ \t]+than|less[ \t]+than"
    r"|more[ \t]+than|at[ \t]+least|at[ \t]+most|above|over|below|under)(?![^\W_]))"
)
# A comparator written right before a number, as a symbol or as words.
_COMPARATOR = rf"(?:{_COMPARATOR_SYMBOL}|{_COMPARATOR_WORD})"
# What each comparator word means, before a "no" or "not" turns it round.
_WORD_MEANING = {
    **dict.fromkeys(("above", "over", "greater than", "more than"), ">"),
    **dict.fromkeys(("below", "under", "less than"), "<"),
    **dict.fromkeys(("at least", "greater than or equal to"), "≥"),
    **dict.fromkeys(("at most", "less than or equal to"), "≤"),
}
# What "no" or "not" before a comparator word turns each meaning into.
_TURNED_ROUND = {">": "≤", "<": "≥", "≥": "<", "≤": ">"}
# The trend words ("HR 88, now 110"), for telling that a label word is one, and as a pattern.
_TREND_WORDS = ("now", "then", "later")
_TREND_WORD = "|".join(_TREND_WORDS)
# The joining words that may stand between a label and its number, up to two of them ("HR is 88",
# "HR now 88", "HR is now 88"), with and without "at", which is read past only when its number is
# a value, not a time or a setting.
_JOINING_WORD = tuple(
    rf"(?:[ \t]+(?:{words}|{_TREND_WORD})(?![^\W_])){{0,2}}"
    for words in ("is|was|of", "is|was|at|of")
)
# What else may stand there, each part optional and in this order: one ":" or "=" (an "=" that
# starts "=<" is the comparator's), one "~" or "(", a comparator, with spaces or tabs between any
# of them. No part starts with what another part or a space starts with, so the parts are read
# once, whole ("(?>"), and a long run of spaces that is not followed by the number fails at once.
_JOINERS = (
    r"(?>"
    r"[ \t]*(?::|=(?!<))?"  # "HR: 88"
    r"[ \t]*[~(]?"  # "HR ~88", "HR (88)"
    rf"[ \t]*(?:{_COMPARATOR})?"  # "HR >100"
    r"[ \t]*)$"
)
# The word right before a number, and the two words right before it ("heart rate").
_ONE_WORD = r"(?<!\w)([^\W\d_][^\W_]*)"
_TWO_WORDS = r"(?<!\w)([^\W\d_][^\W_]*[ \t]+[^\W\d_][^\W_]*)"
# The label patterns, indexed by whether "at" is read past.
_LABEL = tuple(re.compile(_ONE_WORD + word + _JOINERS, re.IGNORECASE) for word in _JOINING_WORD)
_TWO_WORD_LABEL = tuple(
    re.compile(_TWO_WORDS + word + _JOINERS, re.IGNORECASE) for word in _JOINING_WORD
)
# A clock time written after a number: "10:30", "2pm", "10 am".
_CLOCK_AFTER = re.compile(r"(?::\d\d|[ \t]*[ap]\.?m(?![^\W_]))", re.IGNORECASE)
# A clock time as four digits that make a time, "0000" to "2359".
_TIME_DIGITS = re.compile(r"(?:[01]\d|2[0-3])[0-5]\d")
# A clock time written as four digits: "0600", "2400".
_CLOCK_DIGITS = re.compile(rf"{_TIME_DIGITS.pattern}|2400")
# "PR" or "P.R." as the last word before a number, a route ("per rectum") as much as a pulse.
_PR_BEFORE = re.compile(r"(?<![^\W_])p\.?r\.?[ \t]*[:=]?[ \t]*$", re.IGNORECASE)
# A trend word, whole and not glued to what comes before it: "now", "then" or "later", after
# spaces and an optional ",". It joins two numbers as an arrow does and is never a number's own
# label; between a label and its number it is read past like "is" ("HR now 110"). It has no case
# flag of its own: every pattern that embeds it is compiled IGNORECASE.
_TREND = rf"[ \t]*,?[ \t]*(?<![^\W_])(?:{_TREND_WORD})(?![^\W_])"
# Only an arrow or a trend word between two numbers, and the second one's own comparator:
# "HR 88 -> >110", "HR 88, now 110". The "trend" group is set when a trend word joins them, as
# a trend word carries only a label of the measures table.
_ARROW = re.compile(
    rf"(?:[ \t]*(?:-{{1,2}}>|=>)|(?P<trend>{_TREND}))[ \t]*(?:{_COMPARATOR}[ \t]*)?",
    re.IGNORECASE,
)
# A space: any whitespace but a line break.
_SPACE = rf"[^\S{LINE_BREAK_CHARACTERS}]"
# A run of line breaks, as between two note lines ("\r\n").
_LINE_BREAKS = re.compile(rf"[{LINE_BREAK_CHARACTERS}]+")
# One character of what is written right after a number: not a space, a line break, ",", ";" or
# ")"; a "." only when more follows it ("i.u."), and a "-" or "=" only when no arrow starts there.
_RUN_CHARACTER = r"(?:[^\s,;).=-]|\.(?=\S)|-(?!-?>)|=(?!>))"
# How many characters of what is written right after a number are read.
_READ_AFTER = 64
# What is written right after a number, glued to it or after spaces: up to `_READ_AFTER`
# characters of it, then one more when it goes on past them.
_RUN_AFTER = re.compile(
    rf"(?!{_TREND}){_SPACE}*({_RUN_CHARACTER}{{1,{_READ_AFTER}}})({_RUN_CHARACTER})?",
    re.IGNORECASE,
)
# A mark of punctuation only: a dash (a hyphen where no arrow starts, an en or an em dash), ":",
# "(", "!", "?" or an ellipsis ("..." or the one character for it).
_MARK = r"(?:-(?!-?>)|[\u2013\u2014:(!?\u2026]|\.\.\.)"
# A run of marks only right after a number, glued to it or after spaces, to where the run ends:
# the " -" of "110 - MD notified", the ":" of "110: improving", the "!" of "110!". It is skipped.
_MARKS_AFTER = re.compile(rf"{_SPACE}*{_MARK}+(?!{_RUN_CHARACTER})")
# Spaces after a number, a label of one word or two, then the joiners before the next number
# ("110 RR 20"), indexed by whether "at" is read past.
_LABEL_AFTER = tuple(
    re.compile(f"{_SPACE}*{_ONE_WORD}{word}{_JOINERS}", re.IGNORECASE) for word in _JOINING_WORD
)
_TWO_WORD_LABEL_AFTER = tuple(
    re.compile(f"{_SPACE}*{_TWO_WORDS}{word}{_JOINERS}", re.IGNORECASE) for word in _JOINING_WORD
)
# How far back from a number its label, joiners and comparator are looked for.
_LOOK_BACK = 64
# A comparator right before a number, and the spaces between them.
_COMPARATOR_BEFORE = re.compile(rf"({_COMPARATOR})[ \t]*$")
# What a label measures, in the spellings a ward or the model uses, so "Temp 88, heart rate 37.8"
# can't take its values from "T 37.8 HR 88".
_GAS_NAMES = (
    "o2",
    "fio2",
    "pao2",
    "paco2",
    "sao2",
    "svo2",
    "scvo2",
    "etco2",
    "co2",
    "po2",
    "pco2",
    "pvo2",
    "petco2",
)
_MEASURES = {
    **dict.fromkeys(("t", "temp", "temperature", "bt"), "temp"),
    **dict.fromkeys(("hr", "pr", "pulse", "pulse rate", "heart rate"), "pulse"),
    **dict.fromkeys(
        (
            "rr",
            "resp",
            "resps",
            "resp rate",
            "respiratory rate",
            "respiration rate",
            "respirations",
            "respiration",
        ),
        "resp",
    ),
    **dict.fromkeys(("bp", "blood pressure"), "bp"),
    **dict.fromkeys(("spo2", "sat", "sats", "o2 sat", "oxygen saturation"), "spo2"),
    **dict.fromkeys(("i", "in", "intake"), "intake"),
    **dict.fromkeys(("o", "out", "output", "uo", "urine output"), "output"),
    **dict.fromkeys(("wt", "weight"), "weight"),
    # A gas name that measures something is a measure of its own, so a value the quotes give
    # only under "O2 2L" is never "UO 2".
    **{gas: gas for gas in _GAS_NAMES},
    **dict.fromkeys(("cbg", "rbs", "fbs", "glucose", "blood sugar"), "glucose"),
}

# The measures as the chart tools spell them out (`agent.tool_text`).
_CHART_LABELS = frozenset(("temperature", "pulse", "respiratory rate", "blood pressure"))

# The labels of the table, as drug words must leave them out.
_LABELS = frozenset(_MEASURES)
# Every word of one ("heart", "rate").
_LABEL_WORDS = frozenset(word for label in _MEASURES for word in label.split())

_PRECEDENCE = (
    LineStatus.NO_SOURCE,
    LineStatus.NUMBER_MISMATCH,
    LineStatus.SUMMARY,
    LineStatus.SOURCE_FOUND,
)


@dataclass(frozen=True, slots=True)
class _NoteNumber:
    value: NumberValue
    text: str
    span: Span  # in the note as typed
    label: str | None  # the label right before it, folded ("hr", "heart rate")
    measure: str | None  # what its label measures ("temp" for "T" and "Temperature")
    unit: WrittenUnit | None  # the unit written after it, if any
    bare_rate: tuple[str, ...]  # a rate written right after it with no unit ("100/hr")
    with_unit: Span  # the number and the unit written after it, in the note as typed
    typed_with_unit: str
    time: str | None  # the time word written right after it, by meaning ("hour" for "hrs")
    typed_with_time: str  # the number and that time word, as typed ("8 hrs")
    with_time: Span
    comparator: str | None  # the comparator written right before it, by meaning ("≥" for ">=")
    typed_with_comparator: str  # that comparator and the number, as typed (">= 100")
    with_comparator: Span


def check_line(
    line_id: str, section: FdarSection, model_line: ModelLine, note: MatchText, units: UnitDefaults
) -> DraftLine:
    quotes = [SourceQuote(text=q, span=find_span(note, q)) for q in model_line.source_quotes]
    status, mismatches = assess_text(model_line.text, quotes, model_line.own_wording, note, units)
    return DraftLine(
        id=line_id,
        section=section,
        text=model_line.text,
        ai_text=model_line.text,
        status=status,
        review=LineReview.PENDING,
        source_quotes=quotes,
        number_mismatches=mismatches,
    )


def recheck_line(line: DraftLine, new_text: str, note: MatchText, units: UnitDefaults) -> DraftLine:
    """The nurse's edit is her own words, so it is never "AI wording"."""
    status, mismatches = assess_text(new_text, line.source_quotes, False, note, units)
    return line.model_copy(
        update={
            "text": new_text,
            "status": status,
            "number_mismatches": mismatches,
            "review": LineReview.EDITED,
        }
    )


def restore_line(line: DraftLine, note: MatchText, units: UnitDefaults) -> DraftLine:
    """Put the AI text back. Whether the model called it its own wording isn't kept, so take the
    more cautious of the two readings."""
    readings = [
        assess_text(line.ai_text, line.source_quotes, own_wording, note, units)
        for own_wording in (True, False)
    ]
    status, mismatches = min(readings, key=lambda reading: _PRECEDENCE.index(reading[0]))
    return line.model_copy(
        update={
            "text": line.ai_text,
            "status": status,
            "number_mismatches": mismatches,
            "review": LineReview.PENDING,
        }
    )


@dataclass(frozen=True, slots=True)
class _Text:
    """A text read once for where its frequencies belong: its numbers, its doses and where its
    clauses end, so no frequency reads the text again."""

    text: str
    doses: Collection[DoseReading]
    stops: list[int]  # `drug_words.clause_ends`: no stop inside a number ("5,000")
    tokens: list[tuple[str, Span]]  # `numbers_in(text)`
    ends: list[tuple[int, int]]  # the stops, and the "and" before a medicine and its dose

    @classmethod
    def read(cls, text: str, doses: Collection[DoseReading], stops: list[int]) -> Self:
        ends = [(stop, stop + 1) for stop in stops]
        ends += ends_between_medicines(text, doses, stops)
        return cls(text, doses, stops, numbers_in(text), ends)


# The note statuses that bear out a line's: "not given" says neither why.
_BORNE_OUT_BY = {
    GIVEN: frozenset({GIVEN}),
    HELD: frozenset({HELD, NOT_GIVEN}),
    REFUSED: frozenset({REFUSED, NOT_GIVEN}),
    NOT_GIVEN: frozenset({NOT_GIVEN, HELD, REFUSED}),
}


def _wrong_status(text: str, source: str, found: list[Span], sources: Sequence[SourceSpan]) -> bool:
    """Whether the line says a medicine was given, held, refused or not given and the quoted
    verbs say something else of that medicine. What they say of every medicine ("all meds held")
    counts for one they say nothing else of. When they say nothing of it, nothing is flagged."""
    written = [
        (said.medicine, said.status)
        for said in verb_statuses(text, _LABELS, medicines=drug_words(text, _LABELS))
        if said.medicine is not None
    ]
    if not written:
        return False
    quotes = [(span.start, span.end) for span in found]
    medicines = {medicine for medicine, _ in written}
    quoted = verb_statuses(source, _LABELS, quotes, medicines, [s.start for s in sources])
    every = {said.status for said in quoted if said.every}
    unattached = {said.status for said in quoted if said.medicine is None and not said.every}
    for medicine, status in written:
        of_it = {
            said.status
            for said in quoted
            if said.medicine is not None and names(medicine, [said.medicine])
        } or every
        if of_it and not (of_it | unattached) & _BORNE_OUT_BY[status]:
            return True
    return False


def _wrong_salt(text: str, source: str, found: list[Span]) -> bool:
    """Whether the line writes a salt beside a medicine word and the quotes write only other
    salts beside it. A side with no salt changes nothing."""
    written = salts_written(text)
    if not written:
        return False
    quoted = salts_written(source, [(span.start, span.end) for span in found])
    for medicine, _ in written:
        of_it = {salt for word, salt in quoted if names(medicine, [word])}
        # Every salt the line writes for it: "potassium chloride and potassium phosphate".
        if of_it and {salt for word, salt in written if word == medicine} - of_it:
            return True
    return False


@dataclass(frozen=True, slots=True)
class _Row:
    """One line of a chart source: its times, and each number with what it measures."""

    source_id: str
    cited: bool  # whether a found quote overlaps it
    span: Span
    times: list[ClockTime]  # placed in the whole source text
    numbers: list[tuple[NumberValue, str | None]]
    due: DueRow | None  # the medicine due or the test sent that it lists


def _chart_rows(source: str, chart: SourceSpan, found: list[Span]) -> list[_Row]:
    rows: list[_Row] = []
    start = chart.start
    for line in source[chart.start : chart.end].splitlines(keepends=True):
        span = Span(start=start, end=start + len(line))
        start = span.end
        times = clock_times(line)
        taken = [t.span for t in times] + [d.span for d in calendar_dates(line)]
        numbers: list[tuple[NumberValue, str | None]] = []
        for written, at in numbers_in(line):
            if any(_overlaps(at, other) for other in taken):
                continue
            label = _label_before(_look_back(line, 0, at.start), past_at=True)
            measure = None if label is None else _MEASURES.get(label)
            numbers.append((number_value(written), measure))
        placed = [
            replace(
                as_charted(t),
                span=Span(start=t.span.start + span.start, end=t.span.end + span.start),
            )
            for t in times
        ]
        rows.append(
            _Row(
                source_id=chart.id,
                cited=any(_overlaps(q, span) for q in found),
                span=span,
                times=placed,
                numbers=numbers,
                due=due_row(line, placed),
            )
        )
    return rows


def _same_date(written: CalendarDate, given: CalendarDate) -> bool:
    years = {written.year, given.year} - {None}
    return (written.day, written.month) == (given.day, given.month) and len(years) < 2


def _times_written_as_years(
    line_dates: list[CalendarDate], dates: list[CalendarDate]
) -> tuple[list[CalendarDate], list[ClockTime]]:
    """The dates of a line, and the times among what was read as their years: "due 18 Nov 1930"
    is 19:30 when the sources write that day in no such year."""
    out: list[CalendarDate] = []
    times: list[ClockTime] = []
    for date in line_dates:
        known = [d for d in dates if (d.day, d.month) == (date.day, date.month)]
        year, end = date.year, date.span.end
        if year is None or year % 100 > 59 or not known or any(_same_date(date, d) for d in known):
            out.append(date)
            continue
        digits = Span(start=end - 4, end=end)
        out.append(replace(date, year=None, span=Span(start=date.span.start, end=end - 4)))
        times.append(ClockTime(digits, year // 100 * 60 + year % 100))
    return out, times


def _line_numbers(
    text: str, line_times: list[ClockTime], rows: list[_Row]
) -> tuple[list[LineNumber], list[tuple[NumberValue, list[_Row]]]]:
    """The numbers of a line that are no time or date, and for each its value and the chart rows
    that hold it."""
    reads = _reads(text, numbers_in(text))
    labels = _labels(text, reads, dose_readings(text, _LABELS))
    taken = [t.span for t in line_times] + [d.span for d in calendar_dates(text)]
    numbers: list[LineNumber] = []
    held: list[tuple[NumberValue, list[_Row]]] = []
    for read in reads:
        if any(_overlaps(read.span, other) for other in taken):
            continue
        value = number_value(read.written)
        label = labels.get(read.span.start)
        measure = None if label is None else _MEASURES.get(label)
        holding = [
            row
            for row in rows
            if any(
                number == value and (measure is None or of is None or of == measure)
                for number, of in row.numbers
            )
        ]
        # What it may be a reading of: its own label's measure and the chart's for its value.
        kinds = {of for row in holding for number, of in row.numbers if number == value and of}
        if measure is not None:
            kinds.add(measure)
        if not kinds and read.unit is not None:
            kinds.add("dose")  # or a volume, a rate: no measured reading
        numbers.append(LineNumber(read.span, frozenset(kinds)))
        held.append((value, holding))
    return numbers, held


def _wrong_time(
    text: str, source: str, wrong: Sequence[ClockTime], right: Sequence[ClockTime]
) -> NumberMismatch:
    """The finding for a time, or a stretch of them, offering the right one when it is the only
    one."""
    span = Span(start=wrong[0].span.start, end=wrong[-1].span.end)
    only = right[0].span if len(right) == 1 else None
    return NumberMismatch(
        kind=MismatchKind.VALUE,
        draft_text=text[span.start : span.end],
        draft_span=span,
        note_text=None if only is None else source[only.start : only.end],
        note_span=only,
    )


def _moved_readings(
    text: str, line_times: list[ClockTime], source: str, rows: list[_Row], noted: set[NumberValue]
) -> list[NumberMismatch]:
    """A finding for each time of the line that stands beside a reading of another time: the
    chart rows holding the number are at other times, and no time it may be written at
    (`times_of_reading`) is theirs. A time that no row of their source is at, such as a cited
    note's, must stand right beside the number, or open the sentence, and a time beside a deed
    ("ROD informed at 14:35 for BP 94/56") is the deed's. A number the quoted notes
    write too (`noted`) is left alone: the line may give the nurse's reading."""
    numbers, held = _line_numbers(text, line_times, rows)
    readings = [
        (index, [row for row in holding if row.cited])
        for index, (value, holding) in enumerate(held)
        if value not in noted and any(row.cited for row in holding)
    ]
    out: dict[int, NumberMismatch] = {}
    for index, holding in readings:
        written_at = times_of_reading(text, numbers, index, line_times)
        theirs = [t for row in holding for t in row.times]
        if not theirs or any(
            same_time(time, other) for at in written_at for time in at for other in theirs
        ):
            continue
        sources = {row.source_id for row in holding}
        charted = [t for row in rows if row.source_id in sources for t in row.times]
        at_span = numbers[index].span

        def belongs(
            at: tuple[ClockTime, ...], span: Span = at_span, charted: list[ClockTime] = charted
        ) -> bool:
            first, last = at[0].span, at[-1].span
            if any(same_time(t, other) for t in at for other in charted):
                return True
            if first.start >= span.end:
                return beside(text, span.end, first.start, _LABEL_WORDS)
            sentence = sentence_of(text, first).start
            told_of = _OF_IT.match(text, last.end) and DEED.search(text, sentence, first.start)
            if not told_of and beside(text, last.end, span.start, _LABEL_WORDS):
                return True
            if DEED.search(text, sentence, span.start):
                return False
            opens = not text[sentence : first.start].strip(" \t\n(")
            return opens or text[: first.start].rstrip().casefold().endswith(("at", "@", "by"))

        # A dose is at no time: a medicine due is compared by its name (`moved_from_their_rows`).
        measured = numbers[index].kinds != frozenset({"dose"})
        wrong = next((at for at in written_at if measured and belongs(at)), None)
        if wrong is None:
            wrong = next(
                (
                    at
                    for at in written_at
                    if any(same_time(t, other) for t in at for other in charted)
                ),
                None,
            )
        if wrong is not None:
            out[wrong[0].span.start] = _wrong_time(text, source, wrong, theirs)
    return list(out.values())


# "Informed at 14:35 of BP 94/56": the time is the deed's.
_OF_IT = re.compile(r"[ \t]*(?:of|for|re|about|regarding)(?![^\W_])", re.IGNORECASE)
_NOW = re.compile(r"(?<![^\W_])(?:now|currently|ngayon)(?![^\W_])", re.IGNORECASE)


def _is_written_at(note: str, reading: Span, at: tuple[ClockTime, ...]) -> bool:
    """Whether a note writes a reading right beside a time and of that time, not of a deed before
    it ("O2 started 1510, SpO2 96%") or of now ("given 1510, T now 37.6")."""
    first, last = at[0].span, at[-1].span
    if first.start >= reading.end:
        between = (reading.end, first.start)
    else:
        between = (last.end, reading.start)
        sentence = sentence_of(note, first).start
        if "," in note[slice(*between)] and DEED.search(note, sentence, first.start):
            return False
    after = note[reading.end : reading.end + 12]
    if _NOW.search(note, *between) or _NOW.match(after.lstrip(" \t%,")):
        return False
    return beside(note, *between, _LABEL_WORDS)


def _reading_has_another_time(
    text: str,
    time: ClockTime,
    line: tuple[list[LineNumber], list[NumberValue]],
    line_times: list[ClockTime],
    note: str,
    note_times: list[ClockTime],
) -> bool:
    """Whether a time of the line stands beside a number that the note writes beside another
    time, and never beside none: "BP 106/64 at 18:00" for "BP 106/64 @ 1730"."""
    numbers, values = line
    beside_it = {
        value
        for index, value in enumerate(values)
        if any(time in at for at in times_of_reading(text, numbers, index, line_times))
    }
    if not beside_it:
        return False
    theirs, held = _line_numbers(note, note_times, [])
    times: dict[NumberValue, list[bool]] = {}
    for index, (value, _) in enumerate(held):
        if value not in beside_it:
            continue
        span = theirs[index].span
        times.setdefault(value, []).append(
            any(
                _is_written_at(note, span, at)
                for at in times_of_reading(note, theirs, index, note_times)
            )
        )
    return any(all(timed) for timed in times.values())


def _with_times(
    text: str,
    mismatches: list[NumberMismatch],
    source: str,
    found: list[Span],
    sources: Sequence[SourceSpan],
) -> list[NumberMismatch]:
    """The findings with clock times and dates checked as such, never by their digits.

    A time of the line must be one the quoted text writes in any spelling, one a quoted chart
    row is at, or the one in a cited note's title, unless the note gives another time for what
    the line says happened then (`dated_otherwise`), or the line says something was given then,
    which no chart row does. A date must be one of theirs. One that is
    not is a single finding over all of it. Then each reading a chart row holds, and each row's
    medicine or test, must be at that row's time (`_moved_readings`, `moved_from_their_rows`).
    """
    line_times, line_dates = clock_times(text), calendar_dates(text)
    loose = [
        t for t in possible_times(text) if not any(_overlaps(t.span, o.span) for o in line_times)
    ]
    if not line_times and not line_dates and not loose:
        return mismatches
    cited = [s for s in sources if any(s.start <= q.start < s.end for q in found)]
    rows = [row for s in cited if s.kind == "chart" for row in _chart_rows(source, s, found)]
    charts = [Span(start=s.start, end=s.end) for s in sources if s.kind == "chart"]

    def noted_by_a_quote(span: Span) -> bool:
        return any(_overlaps(q, span) for q in found) and not any(
            _overlaps(chart, span) for chart in charts
        )

    quoted = [t for t in possible_times(source) if noted_by_a_quote(t.span)]
    charted = [t for row in rows if row.cited for t in row.times]
    dates = [
        d
        for d in calendar_dates(source, in_a_note=True)
        if any(_overlaps(q, d.span) for q in found)
    ]
    titles: list[tuple[list[ClockTime], str, list[ClockTime]]] = []
    for note in (s for s in cited if s.kind == "note"):
        dates += calendar_dates(note.title)
        own = [
            replace(t, span=Span(start=t.span.start - note.start, end=t.span.end - note.start))
            for t in quoted
            if note.start <= t.span.start < note.end
        ]
        title = [as_charted(t) for t in clock_times(note.title)]
        titles.append((title, source[note.start : note.end], own))
    for row in (row for row in rows if row.cited):
        dates += calendar_dates(source[row.span.start : row.span.end])

    line_dates, after_dates = _times_written_as_years(line_dates, dates)
    loose += after_dates
    numbers, held = _line_numbers(text, line_times + loose, [])
    values = [value for value, _ in held]

    written = line_times + loose

    def elsewhere_in(
        note: str, own: list[ClockTime], time: ClockTime, *, deeds_only: bool = False
    ) -> bool:
        return dated_otherwise(text, time, note, own, written, _LABEL_WORDS, deeds_only=deeds_only)

    def not_given_in(note: str, time: ClockTime) -> bool:
        """Whether the line says a medicine was given at this time and this note, of that time,
        says it was refused or held. Another note may say it was given, at its own time."""
        said = given_at(text, time, written)
        whole = Span(start=0, end=len(note))
        return said is not None and _wrong_status(said, note, [whole], ())

    def on_the_chart(time: ClockTime) -> bool:
        return (
            any(same_time(time, t) for t in charted)
            and given_at(text, time, written) is None
            and not any(elsewhere_in(note, own, time, deeds_only=True) for _, note, own in titles)
        )

    def titled(time: ClockTime) -> bool:
        return any(
            any(same_time(time, other) for other in title)
            and not elsewhere_in(note, own, time)
            and not not_given_in(note, time)
            and not _reading_has_another_time(
                text, time, (numbers, values), line_times + loose, note, own
            )
            for title, note, own in titles
        )

    # A time the quoted text spells as the line does is left to the number checks too, which
    # also see what it is written as ("CBG 0800").
    typed = {source[t.span.start : t.span.end].casefold() for t in quoted}
    dropped: list[Span] = []
    wrong: dict[int, NumberMismatch] = {}
    for time in line_times + loose:
        in_the_text = [t for t in quoted if same_time(time, t)]
        twelve_off = [t for t in quoted + charted if (t.minutes - time.minutes) % 720 == 0]
        if in_the_text or on_the_chart(time) or titled(time):
            if not in_the_text or text[time.span.start : time.span.end].casefold() not in typed:
                dropped.append(time.span)
        elif time in line_times or (
            # "After noon" for "after MN": a word is read as a time only beside its other half.
            text[time.span.start].isalpha() and twelve_off
        ):
            # The time offered is the one 12 hours off ("PM" for "AM"), else the one the number
            # checks pair it with, by the word before both ("at").
            paired = [m.note_span for m in mismatches if _overlaps(m.draft_span, time.span)]
            right = [t for t in twelve_off if t.minutes != time.minutes] or [
                t for t in quoted for span in paired if span and _overlaps(span, t.span)
            ]
            dropped.append(time.span)
            wrong[time.span.start] = _wrong_time(text, source, [time], right)
    for date in line_dates:
        dropped.append(date.span)
        if not any(_same_date(date, other) for other in dates):
            wrong[date.span.start] = NumberMismatch(
                kind=MismatchKind.VALUE,
                draft_text=text[date.span.start : date.span.end],
                draft_span=date.span,
                note_text=None,
                note_span=None,
            )
    kept = [m for m in mismatches if not any(_overlaps(m.draft_span, d) for d in dropped)]
    # Four digits that a quoted chart row is at are a time, whatever word stands before them
    # ("CBC sent 1630").
    placed = [t for t in loose if any(same_time(t, other) for other in charted)]
    line_times = sorted([*line_times, *placed], key=lambda t: t.span.start)
    if line_times:
        timed = [t.span for t in quoted]
        noted = {
            number_value(written)
            for written, at in numbers_in(source)
            if noted_by_a_quote(at) and not any(_overlaps(at, t) for t in timed)
        }
        moved = _moved_readings(text, line_times, source, rows, noted)
        due = [row.due for row in rows if row.due is not None]
        moved += [
            _wrong_time(text, source, at, row.times)
            for at, row in moved_from_their_rows(
                text,
                stretches_of(text, line_times),
                due,
                [*quoted, *(t for title, _, _ in titles for t in title)],
            )
        ]
        for finding in moved:
            at = finding.draft_span
            wrong = {k: m for k, m in wrong.items() if not _overlaps(m.draft_span, at)}
            wrong[at.start] = finding
    return sorted([*kept, *wrong.values()], key=lambda m: m.draft_span.start)


def assess_text(
    text: str,
    quotes: list[SourceQuote],
    own_wording: bool,
    source: MatchText,
    units: UnitDefaults,
    sources: Sequence[SourceSpan] = (),
) -> tuple[LineStatus, list[NumberMismatch]]:
    """A line's status and the numbers that differ, from its quotes' spans in `source`: one
    nurse's note, or every source of a handoff joined. `sources` says where each one of a
    handoff sits in it, for their titles and chart rows."""
    spans = [quote.span for quote in quotes]
    found = [span for span in spans if span is not None]
    if len(found) < len(spans) or (not own_wording and not quotes):
        return LineStatus.NO_SOURCE, []
    quote_texts = [source.raw[span.start : span.end] for span in found]
    if unnamed_drug_word(text, quote_texts, _LABELS) is not None:
        return LineStatus.NO_SOURCE, []
    if _wrong_status(text, source.raw, found, sources) or _wrong_salt(text, source.raw, found):
        return LineStatus.NO_SOURCE, []
    if another_first_word(text, source.raw, [(span.start, span.end) for span in found]):
        return LineStatus.NO_SOURCE, []
    note_stops = clause_ends(source.raw)
    note_doses = dose_readings(source.raw, _LABELS, note_stops)
    note_frequencies = _note_frequencies(source.raw)
    note_numbers = _note_numbers(source.raw, found, note_doses, note_frequencies)
    note = _Text.read(source.raw, note_doses, note_stops)
    mismatches = _mismatches(text, note_numbers, quote_texts, units, note, found, note_frequencies)
    mismatches = _with_times(text, mismatches, source.raw, found, sources)
    if mismatches:
        return LineStatus.NUMBER_MISMATCH, mismatches
    return (LineStatus.SUMMARY if own_wording else LineStatus.SOURCE_FOUND), []


def _look_back(text: str, start: int, end: int) -> str:
    """The last few characters of text[start:end], cut at a word boundary."""
    low = max(start, end - _LOOK_BACK)
    piece = text[low:end]
    if low > start and text[low - 1].isalnum():
        piece = re.sub(r"^\w+", "", piece)
    return piece


def _inside(start: int, end: int, outer: Span) -> bool:
    """Whether text[start:end] lies wholly inside `outer`."""
    return outer.start <= start and end <= outer.end


def _overlaps(a: Span, b: Span) -> bool:
    """Whether two spans share at least one character."""
    return a.start < b.end and b.start < a.end


@dataclass(frozen=True, slots=True)
class _Read:
    """What is written around one number of a text, read once."""

    written: str
    span: Span
    unit: WrittenUnit | None
    bare_rate: tuple[str, ...]  # a rate written right after it with no unit ("100/hr")
    bare_end: int  # where that rate ends (the number's end when there is none)
    end: int  # where the number ends, with its unit or rate and a "%" right after it
    # Whether it is a "/" group, and what is written after it, folded; None when that is too
    # long to read, so the number is written alike to no other.
    alike: tuple[bool, str] | None
    at_is_value: bool  # whether an "at" before it is read past ("HR at 88" but not "at 0600")
    bridgeable: bool  # whether it has a dose, volume or oxygen-flow unit ("5L"): see `_BRIDGE`


def _is_setting(unit: WrittenUnit) -> bool:
    """Whether a number with this unit is a setting ("2L"): a dose, volume or drop unit, but
    never a count ("at 2 tabs" is the dose given at that point)."""
    return unit.compared is not None and unit.compared not in COUNT_UNITS


def _at_is_value(text: str, written: str, span: Span, unit: WrittenUnit | None) -> bool:
    """Whether an "at" before a number is read past: not before a clock time ("0600", "10:30",
    "2pm") or a setting, a number with a dose, volume, drop or oxygen-flow unit ("2L"). A count
    unit is a dose but never a setting, so the "at" of "at 2 tabs" is read past."""
    return not (
        (unit is not None and _is_setting(unit))
        or _CLOCK_DIGITS.fullmatch(written)
        or _CLOCK_AFTER.match(text, span.end)
    )


def _label_after(text: str, start: int, end: int, past_at: bool) -> str | None:
    """The measure of the label when text[start:end] is spaces, a label of the measures table and
    the joiners, read as a label before a number is: two words from the table as a whole, else
    one word. None when it is anything else."""
    two = _TWO_WORD_LABEL_AFTER[past_at].fullmatch(text, start, end)
    if two is not None:
        words = " ".join(two.group(1).casefold().split())
        if words in _MEASURES:
            return _MEASURES[words]
    one = _LABEL_AFTER[past_at].fullmatch(text, start, end)
    return None if one is None else _MEASURES.get(one.group(1).casefold())


# The measures a number is written with a dose, volume or weight unit after ("UO 200 mL", "CBG 120
# mg/dL"), so a unit there is no setting; after any other measure a setting unit is one. A litre
# or "lpm" stays a setting after every label.
_MEASURES_WRITTEN_WITH_VOLUMES = frozenset(("intake", "output", "weight", "glucose"))


def _is_setting_after(unit: WrittenUnit, measure: str) -> bool:
    """Whether a number with this unit is a setting after a label of this measure: any oxygen-flow
    unit (litres, "lpm") after every label, any other setting only after a label that is not one a
    volume, a weight or a glucose is written after ("UO 200 mL", "CBG 120 mg/dL")."""
    if not _is_setting(unit):
        return False
    return unit.compared == "l" or measure not in _MEASURES_WRITTEN_WITH_VOLUMES


def _starts_the_next_reading(
    text: str, start: int, number: tuple[str, Span], unit: Callable[[], WrittenUnit | None]
) -> bool:
    """Whether all that is written from `start` to the next number is a label of the measures
    table and the joiners before that number ("HR 88->110 RR 20", "110 resp rate is 20").

    The label is looked for as far back as any label is, and is not glued to the number ("RR20",
    "O2L"). The number is no setting after that label (`_is_setting_after`: "sat 2L", but not
    "UO 200 mL"), and an "at" there is read past only when the number is a value. `unit` reads
    the number's unit, only once the label is found.
    """
    written, span = number
    if span.start - start > _LOOK_BACK or text[span.start - 1].isalpha():
        return False
    without_at = _label_after(text, start, span.start, past_at=False)
    measure = without_at or _label_after(text, start, span.start, past_at=True)
    if measure is None:
        return False
    read = unit()
    if read is not None and _is_setting_after(read, measure):
        return False
    return without_at is not None or _at_is_value(text, written, span, read)


def _written_after(text: str, span: Span, end: int, after: int, next_reading: bool) -> str | None:
    """What is written right after a number, folded, for telling whether two are written alike.

    A unit or a rate read after the number (up to `end`) is its typed spelling in any case and
    without spaces ("°C" is "°c", "/ hr" is "/hr"). Otherwise what is read starts at `after`, past
    a run of punctuation only right after the number ("-", ":", "!", "..."): a label of the
    measures table that the next number follows starts the next reading and is nothing
    (`next_reading`); and anything else is the run of characters glued to that place or after
    spaces, up to a space, a line break, ",", ";", ")", an arrow or a "." that ends a sentence
    ("°", "*c", "tabs", "i.u", "o2", the "md" of "110 - MD notified"). It is nothing when an
    arrow, the end of the text or that punctuation comes first, and None when it is longer than
    can be read.
    """
    if end > span.end:
        return "".join(text[span.end : end].split()).casefold()
    if next_reading:
        return ""
    run = _RUN_AFTER.match(text, after)
    if run is None:
        return ""
    return None if run.group(2) is not None else run.group(1).casefold()


def _reads(
    text: str, tokens: list[tuple[str, Span]], first: int = 0, stop: int | None = None
) -> list[_Read]:
    """The numbers tokens[first:stop] of the text with what is written around each, each read once.

    `tokens` are all the numbers of the text, so what follows the last one read is seen too, up
    to the next number. A label there is looked for only when the last one comes right after an
    arrow or trend word, the only case where what follows it is compared (`_labels`), and only
    then is the next number's unit read.
    """
    stop = len(tokens) if stop is None else stop
    units = [written_unit(text, span) for _, span in tokens[first:stop]]

    def unit_at(index: int) -> WrittenUnit | None:
        """The unit after tokens[index]: read above in the range, read here past it."""
        return units[index - first] if index < stop else written_unit(text, tokens[index][1])

    out: list[_Read] = []
    for index in range(first, stop):
        written, span = tokens[index]
        unit = units[index - first]
        bare_rate, bare_end = bare_rate_end_after(text, span)
        end = bare_end if unit is None else unit.end
        # With no unit or rate after it, a run of punctuation only right after the number is
        # skipped: what follows it is read in its place ("110 - RR 20", "110 - MD notified").
        marks = _MARKS_AFTER.match(text, span.end) if end == span.end else None
        after = span.end if marks is None else marks.end()
        after_arrow = bool(out) and _ARROW.fullmatch(text, out[-1].end, span.start) is not None
        next_reading = (
            end == span.end
            and index + 1 < len(tokens)
            and (index + 1 < stop or after_arrow)
            and _starts_the_next_reading(
                text, after, tokens[index + 1], partial(unit_at, index + 1)
            )
        )
        key = _written_after(text, span, end, after, next_reading)
        out.append(
            _Read(
                written=written,
                span=span,
                unit=unit,
                bare_rate=bare_rate,
                bare_end=bare_end,
                end=end + (unit is None and text.startswith("%", end)),
                alike=None if key is None else ("/" in written, key),
                at_is_value=_at_is_value(text, written, span, unit),
                bridgeable=unit is not None
                and _is_setting(unit)
                and not (_CLOCK_DIGITS.fullmatch(written) or _CLOCK_AFTER.match(text, span.end)),
            )
        )
    return out


# What may stand between a label and a number that has a dose, volume or oxygen-flow unit without
# being its label: "@", "given", "gave", "administered", "x", "at", and "via" or "per" with the
# device or route written after it, one or two words ("via NC", "per NRB", "via nasal cannula"),
# none of them a joining word. Up to two of them, as the joiners above are.
_JOINING_OR_BRIDGE = r"(?:given|gave|administered|x|at|is|was|of|now|then|later|via|per)"
_BRIDGE_DEVICE_WORD = rf"[ \t]+(?!{_JOINING_OR_BRIDGE}(?![^\W_]))[^\W\d_][^\W_]*"
_BRIDGE = (
    r"(?:[ \t]*@|[ \t]+(?:given|gave|administered|x|at)(?![^\W_])"
    rf"|[ \t]+(?:via|per)(?![^\W_])(?:{_BRIDGE_DEVICE_WORD}){{1,2}})"
)
_BRIDGED = re.compile(rf"{_BRIDGE}{{1,2}}{_JOINERS}", re.IGNORECASE)
# Words that are never the label a bridge is read past to.
_NOT_A_LABEL = frozenset(
    ("given", "gave", "administered", "x", "at", "via", "per", "is", "was", "of", *_TREND_WORDS)
)


def _is_vitals_label(label: str) -> bool:
    """Whether the label is one of the table's, a gas name apart ("sat 2L" is a setting, not the
    saturation; "O2 @ 5L" is the oxygen given)."""
    return label in _MEASURES and label not in _GAS_NAMES


def _plain_label(text: str, past_at: bool) -> str | None:
    """The label right before a number, given the text up to it, folded: the joining words
    ("is", "at" when `past_at`, a trend word) are read past, and nothing else."""
    # A comparator word is never a label, nor a piece of one: "HR 88 -> above 100" has no label
    # of its own for the 100.
    word = _comparator_before(text, len(text))
    cut = len(text) if word is None else word[1]
    two = _TWO_WORD_LABEL[past_at].search(text)
    if two is not None and two.start(1) < cut:
        words = " ".join(two.group(1).casefold().split())
        if words in _MEASURES:
            return words
    match = _LABEL[past_at].search(text)
    if match is None or match.start(1) >= cut:
        return None
    label = match.group(1).casefold()
    # A trend word is never a label: "HR 88, now 110" has no label of its own for the 110.
    return None if label in _TREND_WORDS else label


def _label_before(text: str, past_at: bool, bridgeable: bool = False) -> str | None:
    """The label right before a number, given the text up to it, folded.

    A two-word label from the measures table ("heart rate") is the label as a whole; any other
    label is the one word right before the number. A joining word is read past, "at" only when
    `past_at`: a clock time or a setting after "at" is not the value of the label before it.
    What a number is written past is read past too (`_BRIDGE`): "O2 @ 5L", "O2 via NC 5L",
    "O2 x 5L", "O2 at 5L" label their number O2, but only a number with a dose, volume or
    oxygen-flow unit (`bridgeable`) is read past a bridge, and only to a gas name or a word that
    is no stop word: "x 3 days", "@ 0800" and "x 2 doses" keep the word right before them, and so
    does a number after a fluid ("D5LR @ 125 mL/hr"). A unit, a joining word, a trend word or a
    label of the table before the bridge is no label, and the word right before the number is
    the label then.
    """
    bridged = _BRIDGED.search(text) if bridgeable else None
    if bridged is not None:
        label = _plain_label(text[: bridged.start()], past_at=True)
        if (
            label is not None
            and label not in _NOT_A_LABEL
            and (label in _GAS_NAMES or label not in STOP_WORDS)
            and not is_unit_spelling(label)
            and not _is_vitals_label(label)
        ):
            return label
    return _plain_label(text, past_at)


def _medicines(doses: Collection[DoseReading]) -> frozenset[str]:
    """The medicine words of the doses, before or after them: the only labels that are drugs."""
    return frozenset(
        word for dose in doses for word in (dose.word, dose.after_word) if word is not None
    )


def _inside_the_quote(reading: DoseReading, start: int) -> DoseReading:
    """The reading of a dose with the word before it dropped when that word lies before `start`
    (labels are read only inside the quote); the word right after the dose is read past the
    quote's end, as a unit is."""
    if reading.word_start >= start or not reading.before:
        return reading
    return replace(reading, word=None, word_start=-1, before=False)


def _labels(
    text: str, reads: list[_Read], doses: Collection[DoseReading], start: int = 0
) -> dict[int, str | None]:
    """The label of each number that starts at or after `start`, by where it starts, in one pass.

    Labels are read only after `start`. A dose (a number with a dose unit) is labelled with the
    word it belongs to, the drug word ("Morphine sulfate 2 mg" is morphine's, "2 tabs of
    paracetamol" paracetamol's: `drug_words.dose_readings`); any other number, and a dose with
    no drug word, with the word right before it, past what a number is written past (see
    `_label_before`).

    A number written right after an arrow or a trend word ("HR 88->110", "HR 88, now 110": only
    spaces, the arrow or the word with its "," before it, and its own comparator between the
    previous number with its unit and this one) has no label of its own, whatever is written
    before it ("HR 88 bpm then 110 bpm"), except the drug word written right after the dose and
    its unit ("MTX 2 tabs -> 1 tabs folic acid": the 1 is folic acid's). Else it takes the
    previous number's label when the two are written alike: both "/" groups or neither, and the
    same written right after each (see `_written_after`). A trend word carries only a label of the
    measures table ("HR 88, now 110"), never a drug's name or another word ("paracetamol 500 mg
    then 400 mg ibuprofen"); an arrow carries any label.
    """
    by_number = {
        reading.start: _inside_the_quote(reading, start)
        for reading in doses
        if reading.start >= start
    }
    labels: dict[int, str | None] = {}
    previous: tuple[str | None, _Read] | None = None
    for read in reads:
        if read.span.start < start:
            continue
        label: str | None = None
        dose = by_number.get(read.span.start)
        if previous is not None and (
            joined := _ARROW.fullmatch(text, previous[1].end, read.span.start)
        ):
            before, last = previous
            carried = joined.group("trend") is None or before in _MEASURES
            if dose is not None and dose.after_word is not None:
                label = dose.after_word
            elif carried and read.alike is not None and last.alike == read.alike:
                label = before
            elif dose is not None:
                label = dose.word
        elif dose is not None and dose.word is not None:
            label = dose.word
        else:
            before = _look_back(text, start, read.span.start)
            label = _label_before(before, read.at_is_value, read.bridgeable)
            if _PR_BEFORE.search(before) and (
                _TIME_DIGITS.fullmatch(read.written) or _CLOCK_AFTER.match(text, read.span.end)
            ):
                label = None  # "PR 1400" is a route and a time, not a pulse
        labels[read.span.start] = label
        previous = (label, read)
    return labels


def _number_before(text: str, end: int) -> bool:
    """Whether a number, with the unit read right after it, ends right before `end`.

    Only spaces or tabs may stand between them ("120 over 80", "1 L over 8 hrs").
    """
    low = max(0, end - _LOOK_BACK)
    window = text[low:end]
    tokens = numbers_in(window)
    if not tokens:
        return False
    span = tokens[-1][1]
    unit = written_unit(window, span)
    return not window[span.end if unit is None else unit.end :].strip(" \t")


def _comparator_before(text: str, end: int) -> tuple[str, int] | None:
    """The comparator right before a number that starts at `end`: its meaning and its start.

    ">=" means "≥", "<=" and "=<" mean "≤"; a word means what it says ("above" is ">", "at least"
    is "≥"), turned round by a "no" or "not" before it ("no more than" is "≤"). Only "over" has an
    exception: right after a number, or a number and its unit ("120 over 80", "1 L over 8 hrs"),
    it is no comparator (see `_exempt_over`).
    """
    low = max(0, end - _LOOK_BACK)
    match = _COMPARATOR_BEFORE.search(text[low:end])
    if match is None:
        return None
    start = low + match.start(1)
    typed = " ".join(match.group(1).casefold().split())
    if typed[0] in "<>≤≥=":
        return {">=": "≥", "<=": "≤", "=<": "≤"}.get(typed, typed), start
    if typed == "over" and _number_before(text, start):
        return None
    negated = typed.startswith(("no ", "not "))
    meaning = _WORD_MEANING[typed.split(maxsplit=1)[1] if negated else typed]
    return (_TURNED_ROUND[meaning] if negated else meaning), start


def _exempt_over(text: str, end: int) -> int | None:
    """Where an "over" that is no comparator starts, right before a number that starts at `end`:
    one right after a number, or a number and its unit ("120 over 80", "1 L over 8 hrs"). None
    when there is no such "over".

    A value finding whose note number carries a comparator starts there, so a one-click fix
    writes "1 L more than 8 hrs", not "1 L over more than 8 hrs".
    """
    low = max(0, end - _LOOK_BACK)
    match = _COMPARATOR_BEFORE.search(text[low:end])
    if match is None or match.group(1).casefold() != "over":
        return None
    start = low + match.start(1)
    return start if _number_before(text, start) else None


def _note_numbers(
    raw: str,
    quote_spans: list[Span],
    doses: Collection[DoseReading],
    frequencies: list[WrittenFrequency],
) -> list[_NoteNumber]:
    """The numbers of the typed note that overlap a found quote, each compared whole.

    A quote that stops inside a number or its unit still brings in all of it; labels are read
    only inside the quote, and a comparator right before a number even past the quote's start.
    """
    out: list[_NoteNumber] = []
    tokens = numbers_in(raw)
    intervals = [f.span for f in frequencies if f.interval]
    for quote in quote_spans:
        # The numbers that overlap the quote, which follow one another in `tokens`.
        first = bisect_right(tokens, quote.start, key=lambda token: token[1].end)
        stop = bisect_left(tokens, quote.end, key=lambda token: token[1].start)
        reads = _reads(raw, tokens, first, stop)
        labels = _labels(raw, reads, doses, quote.start)
        for read in reads:
            written, span, unit = read.written, read.span, read.unit
            if any(_inside(span.start, span.end, f) for f in intervals):
                continue  # an hours interval's number is the interval's own, no dose or count
            label = labels.get(span.start)
            with_unit = Span(start=span.start, end=read.bare_end if unit is None else unit.end)
            time = time_after(raw, span)
            with_time = Span(start=span.start, end=span.end if time is None else time[1])
            comparator = _comparator_before(raw, span.start)
            with_comparator = Span(
                start=span.start if comparator is None else comparator[1], end=span.end
            )
            out.append(
                _NoteNumber(
                    value=number_value(written),
                    text=written,
                    span=span,
                    label=label,
                    measure=None if label is None else _MEASURES.get(label, label),
                    unit=unit,
                    bare_rate=() if unit is not None else read.bare_rate,
                    with_unit=with_unit,
                    typed_with_unit=raw[with_unit.start : with_unit.end],
                    time=None if time is None else time[0],
                    typed_with_time=raw[with_time.start : with_time.end],
                    with_time=with_time,
                    comparator=None if comparator is None else comparator[0],
                    typed_with_comparator=raw[with_comparator.start : with_comparator.end],
                    with_comparator=with_comparator,
                )
            )
    return out


def default_unit(unit: Ucum, units: UnitDefaults) -> Ucum | None:
    if unit in TEMPERATURE_UNITS:
        return units.temperature
    if unit in WEIGHT_UNITS:
        return units.weight
    if unit in VOLUME_UNITS:
        return units.volume
    return None


def _same_unit(drafted: WrittenUnit, note: _NoteNumber, units: UnitDefaults) -> bool:
    """Whether the unit a note writes after a value agrees with the one the line writes after it.

    A unit the alias table reads must be the note's unit, or the facility's default when the note
    writes no unit at all. A dose or volume unit in the line must be the dose or volume unit the
    note writes after the value ("88 bpm" or "60 kg" can't source "88 units" or "60 mg"), and so
    must its rate: a bolus of 1000 units is not 1000 units per hour. A note number with no unit
    can only be the facility's default volume, mL ("IVF 100" is "100 mL", never "100 L", "100 mg"
    or "100 units"). A line's rate needs a rate in the note, whether after a unit or straight
    after the number ("100/hr"), and a rate the note writes straight after its number needs the
    same rate in a line that gives a dose or volume unit: "heparin 1000/hr" is not "1000 units".
    """
    written = note.unit
    if drafted.compared is not None:
        if written is None:
            if drafted.compared != "ml" or drafted.rate != note.bare_rate:
                return False
        elif written.compared != drafted.compared:
            return False
    if written is not None and written.rate != drafted.rate:
        return False
    if drafted.unit is not None:
        if written is None:
            if default_unit(drafted.unit, units) != drafted.unit:
                return False
        elif written.unit != drafted.unit:
            return False
    return True


def _unitless_fits(rate: tuple[str, ...], note: _NoteNumber) -> bool:
    """Whether a line number written with no unit, and this rate, can be this note number.

    A line number with no unit is read as the facility's default volume, mL, as a note's bare
    number is. It fits a note number that writes no unit, one whose unit is no dose, volume, drop
    or count unit ("37.8 C", "88 bpm", "60 kg"), a concentration (a unit per a volume: "12 g/dL",
    "3.5 mmol/L"), or mL with the same rate as the line number ("100 mL/hr" for "100/hr"). "1 L",
    "15 mg", "8 oz" and "2 tabs" are other units, so "1.", "15.", "8." and "2." don't fit them.
    """
    written = note.unit
    if written is None or written.compared is None:
        return True
    if written.rate in (("dl",), ("l",), ("ml",)):
        return True
    return written.compared == "ml" and written.rate == rate


def _note_rate(note: _NoteNumber) -> tuple[str, ...]:
    """The rate a note number is written with, after its unit or straight after the number."""
    return note.bare_rate if note.unit is None else note.unit.rate


def _in_a_quote(word: str, quote_texts: list[str]) -> bool:
    """Whether the word appears whole, in any case, in one of the quotes as typed."""
    pattern = re.compile(rf"(?<![^\W_]){re.escape(word.casefold())}(?![^\W_])")
    return any(pattern.search(quote.casefold()) for quote in quote_texts)


def _same_medicine(partner: str, other: str | None) -> bool:
    """Whether two doses written under one shared second word ("gluconate") can be of one
    medicine, by its first word. A dose with no first word can be any of them."""
    return other is None or same_partner(partner, other)


def _mismatches(
    text: str,
    note_numbers: list[_NoteNumber],
    quote_texts: list[str],
    units: UnitDefaults,
    note: _Text,
    found: list[Span],
    note_frequencies: list[WrittenFrequency],
) -> list[NumberMismatch]:
    # An hours interval ("q6h", "every 6 hours") owns its number and any word it is written in:
    # it is checked by meaning, so it is no number or word to find on its own.
    in_the_line = frequencies_in(text, after_a_unit=True)
    intervals = [f.span for f in in_the_line if f.interval]
    out = [
        NumberMismatch(
            kind=MismatchKind.VALUE,
            draft_text=word,
            draft_span=span,
            note_text=None,
            note_span=None,
        )
        for word, span in words_with_numbers(text)
        if not _in_a_quote(word, quote_texts)
        and not any(_inside(span.start, span.end, f) for f in intervals)
    ]
    reads = _reads(text, numbers_in(text))
    line_stops = clause_ends(text)
    line_doses = dose_readings(text, _LABELS, line_stops)
    line_medicines = _medicines(line_doses)
    note_medicines = _medicines(note.doses)
    labels = _labels(text, reads, line_doses)
    dosed = {reading.start for reading in line_doses}
    partners = {reading.start: reading.partner for reading in line_doses}
    note_partners = {reading.start: reading.partner for reading in note.doses}
    # The line's frequencies: a number with no unit inside one is its count ("2 times a day").
    counted = [f.span for f in in_the_line]
    for read in reads:
        written, span, drafted = read.written, read.span, read.unit
        if any(_inside(span.start, span.end, f) for f in intervals):
            continue
        label = labels[span.start]
        value = number_value(written)
        # A label the quotes use for some number says which of their numbers this one must be,
        # whether the line spells it as they do or names the same measure another way ("Temp" for
        # "T", "heart rate" for "HR"): a value they give that measure under another label is a
        # swap. The units are compared with the numbers of the label as spelled, as before.
        measure = None if label is None else _MEASURES.get(label, label)
        labelled = [n for n in note_numbers if label is not None and n.label == label]
        measured = [n for n in note_numbers if measure is not None and n.measure == measure]
        # A medicine the quotes give another name for ("MS" for "morphine", a glossary link or a
        # close misspelling) owns the numbers written under that name. For a dose they are pooled
        # with those under the line's own name: "potassium 3.1, KCl 20 mEq".
        dose = span.start in dosed
        if label in line_medicines and (dose or not labelled):
            other = [
                n
                for n in note_numbers
                if n.label != label and n.label in note_medicines and names(label, [n.label])
            ]
            if other:
                labelled = sorted(labelled + other, key=lambda n: n.unit is None)
                measured += other
        partner = partners.get(span.start)
        if partner is not None:
            # "Calcium gluconate 1 g, potassium gluconate 2 g": each has its own dose.
            own = [n for n in labelled if _same_medicine(partner, note_partners.get(n.span.start))]
            if own:
                labelled = own
                measured = [n for n in measured if n in own]
        pool = labelled or note_numbers
        if not labelled and label in line_medicines:
            # The quotes hold no number under this medicine, so a number written under another
            # medicine is not its dose ("Ceftriaxone 750 mg" for "cefuroxime 750 mg").
            pool = [n for n in note_numbers if n.label not in note_medicines]
        # "BP" in a note and "blood pressure" in a chart row are one measure: a value the line
        # writes under the note's spelling may be the chart's.
        same_value = [n for n in pool if n.value == value] or [
            n for n in measured if n.value == value and n.label in _CHART_LABELS
        ]
        if measured:
            swapped = all(n.value != value for n in measured)
        else:
            # A measure of the table that the quotes give no number: a value they give only under
            # other measures of the table is a swap too ("Temp 88." for "HR 88 RR 20").
            swapped = (
                label in _MEASURES
                and bool(same_value)
                and all(n.label in _MEASURES for n in same_value)
            )
        comparator = _comparator_before(text, span.start)
        start = span.start if comparator is None else comparator[1]
        # An "over" right after a number is no comparator, but a fix that writes a note number
        # with its comparator replaces it ("1 L over 8 hrs" for "1 L in more than 8 hrs").
        over = None if comparator is not None else _exempt_over(text, span.start)
        if not same_value or swapped:
            paired = labelled[0] if labelled and not same_value else next(iter(measured), None)
            if any(n.value == value and n.label not in _MEASURES for n in note_numbers):
                # A quoted number of this value with no label of the table may be the reading
                # the line means ("HR 110." for "HR 88 at rest, 110 walking"), so no note number is
                # offered: a one-click fix could write an older reading over it.
                paired = None
            if over is not None and paired is not None and paired.comparator is not None:
                start = over
            out.append(
                NumberMismatch(
                    kind=MismatchKind.VALUE,
                    draft_text=text[start : span.end],
                    draft_span=Span(start=start, end=span.end),
                    note_text=None if paired is None else paired.typed_with_comparator,
                    note_span=None if paired is None else paired.with_comparator,
                )
            )
            continue
        written_comparator = None if comparator is None else comparator[0]
        if all(n.comparator != written_comparator for n in same_value):
            # ">100" needs a 100 the note writes with ">", and "100" a 100 it writes with none.
            # No note number is offered when another quoted number of this value has no label
            # of the table ("HR 100." for "HR >100 at rest, 100 walking").
            named = same_value[0]
            if any(
                n is not named and n.value == value and n.label not in _MEASURES
                for n in note_numbers
            ):
                named = None
            if over is not None and named is not None and named.comparator is not None:
                start = over
            out.append(
                NumberMismatch(
                    kind=MismatchKind.VALUE,
                    draft_text=text[start : span.end],
                    draft_span=Span(start=start, end=span.end),
                    note_text=None if named is None else named.typed_with_comparator,
                    note_span=None if named is None else named.with_comparator,
                )
            )
            continue
        # From here on only a note number with the line number's own comparator can source it, so
        # its unit and time are compared with that number's, not with another of its value.
        same_value = [n for n in same_value if n.comparator == written_comparator]
        time = time_after(text, span) if drafted is None else None
        if time is not None and all(n.time != time[0] for n in same_value):
            # "for 2 hours" needs a 2 the note writes with hours: the 2 of "2mg" isn't one.
            timed = [n for n in same_value if n.time is not None]
            named = timed[0] if timed else same_value[0]
            out.append(
                NumberMismatch(
                    kind=MismatchKind.UNIT,
                    draft_text=text[span.start : time[1]],
                    draft_span=Span(start=span.start, end=time[1]),
                    note_text=named.typed_with_time if timed else named.typed_with_unit,
                    note_span=named.with_time if timed else named.with_unit,
                )
            )
            continue
        if time is not None:
            same_value = [n for n in same_value if n.time == time[0]]
        if drafted is None and any(_inside(span.start, span.end, f) for f in counted):
            # A count ("2 times a day", "2x/d", "x2/day") is no dose, so its unit is not checked:
            # the frequency it is in is checked by meaning.
            continue
        # A note number that writes a unit settles it: a bare same-valued number can't excuse a
        # unit the nurse wrote differently elsewhere.
        candidates = [n for n in same_value if n.unit is not None] or same_value
        # A rate the note writes for this value must come back in the line, whatever rate-less
        # same-valued number the note also has, but only when the line writes a rate or a dose or
        # volume unit: a rate-less number can't excuse a rate the line drops or changes.
        rated = [n for n in same_value if _note_rate(n)]
        rates = {_note_rate(n) for n in rated}
        if drafted is None:
            rate, end = read.bare_rate, read.bare_end
            dropped = bool(rate) and bool(rates) and rate not in rates
        else:
            end = drafted.end
            dropped = bool(rated) and drafted.compared is not None and not drafted.rate
        if not dropped and (
            any(_unitless_fits(read.bare_rate, n) for n in candidates)
            if drafted is None
            else any(_same_unit(drafted, n, units) for n in candidates)
        ):
            continue
        line_rate = read.bare_rate if drafted is None else drafted.rate
        # The note number named is the one that carries a rate when the line writes one.
        first = rated[0] if dropped or (line_rate and rated) else candidates[0]
        out.append(
            NumberMismatch(
                kind=MismatchKind.UNIT,
                draft_text=text[span.start : end],
                draft_span=Span(start=span.start, end=end),
                note_text=first.typed_with_unit,
                note_span=first.with_unit,
            )
        )
    return sorted(
        _with_frequencies(
            out,
            note,
            note_frequencies,
            found,
            _Text.read(text, line_doses, line_stops),
            in_the_line,
        ),
        key=lambda m: m.draft_span.start,
    )


# A word for comparing two stretches of text: a run of letters and digits, so punctuation is
# ignored.
_WORD = re.compile(r"[^\W_]+")


@dataclass(frozen=True, slots=True)
class _Owner:
    """The number a frequency belongs to: its value, and where it is in the text."""

    value: NumberValue
    span: Span


@dataclass(frozen=True, slots=True)
class _QuotedFrequency:
    """A note frequency a found quote overlaps, placed as typed, with the numbers it reaches."""

    meaning: FrequencyMeaning
    in_clause: NumberValue | None  # the number it belongs to in its own clause
    past_clause: _Owner | None  # that, else the nearest number before it or after it
    before: bool  # whether that number is before it
    words: tuple[str, ...]  # the words to that number and on its far side (`_stretch_words`)


def _clause_of(read: _Text, frequency: Span) -> tuple[int, int]:
    """Where the clause holding `frequency` starts and ends in the text.

    A comma or point inside a number ("5,000", "2.5") is no clause end. An "and" that stands
    right before a medicine and its dose is one ("paracetamol 15, 1x/d and heparin 2 units": the
    "1x/d" is no heparin's).
    """
    ends = read.ends
    start = max((end for _, end in ends if end <= frequency.start), default=0)
    # A full stop that ends the frequency itself ("b.i.d.") ends its clause; one inside it doesn't.
    end = min(
        (low for low, high in ends if low >= frequency.start and high >= frequency.end),
        default=len(read.text),
    )
    return start, end


def _owner(
    read: _Text,
    frequency: Span,
    frequencies: list[Span],
    *,
    past_the_clause: bool = False,
) -> _Owner | None:
    """The number a frequency belongs to in a text, or None when it has none.

    That is the number nearest before the frequency in its clause, else the one nearest after it.
    A number inside any frequency ("2" of "2 times a day") is never the one. With
    `past_the_clause`, a frequency with no number in its clause takes the nearest number before
    it anywhere in the text, else the nearest after it.
    """
    start, end = _clause_of(read, frequency)
    numbers = [
        (written, span)
        for written, span in read.tokens
        if not any(_overlaps(f, span) for f in frequencies)
    ]
    # A frequency written right before a dose's medicine ("then daily KCl 20 mEq") belongs to
    # that dose, unless it follows the number before it with nothing between ("500 mg daily
    # ibuprofen 400 mg": the daily is the 500's).
    dose = dose_after(read.text, frequency.end, read.doses, read.stops)
    if dose is not None and _is_apart_from_the_number_before(read, frequency, numbers):
        for written, span in numbers:
            if span.start == dose and span.end <= end:
                return _Owner(number_value(written), span)
    for bounded in (True, False):
        if not bounded and not past_the_clause:
            break
        near = [n for n in numbers if not bounded or (n[1].start >= start and n[1].end <= end)]
        before = [n for n in near if n[1].end <= frequency.start]
        after = [n for n in near if n[1].start >= frequency.end]
        if before:
            written, span = max(before, key=lambda n: n[1].end)
            return _Owner(number_value(written), span)
        if after:
            written, span = min(after, key=lambda n: n[1].start)
            return _Owner(number_value(written), span)
    return None


_SEPARATORS = frozenset(("then", "and", "now", "later"))
_ARROW_BETWEEN = re.compile(r"-{1,2}>|=>")


def _is_apart_from_the_number_before(
    read: _Text, frequency: Span, numbers: list[tuple[str, Span]]
) -> bool:
    """Whether one of these stands between the number nearest before a frequency (with its unit)
    and the frequency: a clause end, an arrow, "then", "and", "&", "+", "now" or "later". Any
    other word ("with meals", "for pain") belongs to the dose before. True when there is no
    number before it."""
    before = [span for _, span in numbers if span.end <= frequency.start]
    if not before:
        return True
    last = max(before, key=lambda span: span.end)
    unit = written_unit(read.text, last)
    after = last.end if unit is None else min(unit.end, frequency.start)
    between = read.text[after : frequency.start]
    # The clause ends of the whole text, so the stop of a dotted route sees the word after it.
    return (
        any(after <= stop < frequency.start for stop in read.stops)
        or _ARROW_BETWEEN.search(between) is not None
        or any(word in _SEPARATORS for word in _WORD.findall(between.casefold()))
        or "+" in between
        or "&" in between
    )


def _stretch_words(read: _Text, frequency: Span, owner: Span) -> tuple[str, ...]:
    """The words between a frequency and its number and on the frequency's far side, casefolded.

    With the number before the frequency, that is from the number's end to the end of the
    frequency's clause; with it after, from the start of the text to the number's start, so a
    line that leaves out what is written before the frequency is no copy ("BID; Furosemide 40 mg
    IV." for "KCl PO, BID; Furosemide 40 mg IV"). The frequency itself is left out.
    """
    if owner.end <= frequency.start:
        _, end = _clause_of(read, frequency)
        start, end = owner.end, max(end, frequency.end)
    else:
        start, end = 0, owner.start
    around = f"{read.text[start : frequency.start]} {read.text[frequency.end : end]}"
    return tuple(_WORD.findall(around.casefold()))


def _note_frequencies(raw: str) -> list[WrittenFrequency]:
    """The note's frequencies, read one note line at a time, placed in the whole note."""
    out: list[WrittenFrequency] = []
    start = 0
    for line in raw.splitlines(keepends=True):
        for f in frequencies_in(line, after_a_unit=False):
            out.append(replace(f, span=Span(start=f.span.start + start, end=f.span.end + start)))
        start += len(line)
    return out


def _wrapped_frequencies(raw: str) -> list[tuple[Span, Span, Span]]:
    """Each frequency the note wraps, read across its line break, with its two sides: the part
    before the line break and the part after it."""
    out: list[tuple[Span, Span, Span]] = []
    breaks = list(_LINE_BREAKS.finditer(raw))
    for f in frequencies_in(raw, after_a_unit=False):
        # A frequency starts with a letter or a digit, so a break inside it is past its start.
        inside = [m for m in breaks if _inside(m.start(), m.end(), f.span)]
        if inside:
            out.append(
                (
                    f.span,
                    Span(start=f.span.start, end=inside[0].start()),
                    Span(start=inside[-1].end(), end=f.span.end),
                )
            )
    return out


def _holds_both_sides(quote: Span, inside: Span, wrapped: list[tuple[Span, Span, Span]]) -> bool:
    """Whether `quote` overlaps both sides of a wrapped frequency that holds `inside`."""
    return any(
        _inside(inside.start, inside.end, whole)
        and _overlaps(quote, before)
        and _overlaps(quote, after)
        for whole, before, after in wrapped
    )


def _with_frequencies(
    found: list[NumberMismatch],
    note: _Text,
    in_the_note: list[WrittenFrequency],
    quote_spans: list[Span],
    line: _Text,
    in_the_line: list[WrittenFrequency],
) -> list[NumberMismatch]:
    """The line's findings, where a frequency no found quote gives replaces them.

    That frequency becomes one finding over the whole frequency as typed, in place of every
    finding it overlaps ("twice" missing from the quotes, the "3" of "3 times a day" with the
    note's "2" beside it), so no one-click fix to a number can keep a wrong period. A frequency
    the quotes do give leaves the findings as they are. The note is read without "a" or "an"
    and a period after a dose ("15 mg a day"): it never reads a count-less "a day".
    The quotes' frequencies are the note's, read as typed, that a found quote overlaps, each read
    whole even past the quote's edge, as a number is ("MTX 15 mg once" gives the note's "once
    weekly"). The note is read one line at a time, so a note frequency never runs across a line
    break: the quote "Furosemide 40 mg IV given once" takes no "Daily" from the next note line.
    A single quote that runs from "MTX 15 mg twice" on to "daily" on the next note line gives no
    frequency: it holds both halves of a frequency the note wraps (`_holds_both_sides`).
    A frequency belongs to one number, so it is given only by a quoted frequency of the same
    meaning that belongs to a note number of the same value; one that belongs to no number is
    given by any quoted frequency of its meaning. A line frequency whose clause has no number
    keeps the nearest number before it in the line, else after it, as its owner. It is also
    given by a quoted frequency of its meaning that has no number in its clause either, with
    the same nearest number past its clause on the same side, and the same words between that
    number and the end of the clause, or from the start of the text to that number when it comes
    after the frequency (`_stretch_words`): the line copies the note.
    """
    wrapped = _wrapped_frequencies(note.text)
    placed = [
        (f.meaning, f.span)
        for f in in_the_note
        if any(
            _overlaps(q, f.span) and not _holds_both_sides(q, f.span, wrapped) for q in quote_spans
        )
    ]
    note_spans = [f.span for f in in_the_note]
    quoted: list[_QuotedFrequency] = []
    for meaning, span in placed:
        in_clause = _owner(note, span, note_spans)
        past = _owner(note, span, note_spans, past_the_clause=True)
        before = past is not None and past.span.end <= span.start
        words = () if past is None else _stretch_words(note, span, past.span)
        quoted.append(
            _QuotedFrequency(
                meaning, None if in_clause is None else in_clause.value, past, before, words
            )
        )
    in_the_quotes = {q.meaning for q in quoted}
    owned = {(q.meaning, q.in_clause) for q in quoted}
    line_spans = [f.span for f in in_the_line]

    def given(f: WrittenFrequency) -> bool:
        """Whether the quotes give this line frequency: one of its meaning that belongs to a
        note number of its owner's value, any of its meaning when it has no owner at all, or,
        for one whose clause has no number, the note's frequency it copies (same meaning, no
        number in its clause, the same nearest number on the same side, the same words)."""
        in_clause = _owner(line, f.span, line_spans)
        if in_clause is not None:
            return (f.meaning, in_clause.value) in owned
        owner = _owner(line, f.span, line_spans, past_the_clause=True)
        if owner is None:
            return f.meaning in in_the_quotes
        if (f.meaning, owner.value) in owned:
            return True
        before = owner.span.end <= f.span.start
        words = _stretch_words(line, f.span, owner.span)
        return any(
            q.meaning == f.meaning
            and q.in_clause is None
            and q.past_clause is not None
            and q.past_clause.value == owner.value
            and q.before == before
            and q.words == words
            for q in quoted
        )

    wrong = [f for f in in_the_line if not given(f)]
    kept = [
        mismatch
        for mismatch in found
        if not any(_overlaps(f.span, mismatch.draft_span) for f in wrong)
    ]
    return kept + [
        NumberMismatch(
            kind=MismatchKind.VALUE,
            draft_text=f.text,
            draft_span=f.span,
            note_text=None,
            note_span=None,
        )
        for f in wrong
    ]
