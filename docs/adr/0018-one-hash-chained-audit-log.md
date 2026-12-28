# 18. One audit log, with each row linked to the one before it

Date: 2026-12-14

## Status

Accepted

## Context

The app has to be able to answer who opened a patient's chart, who changed a note and what a
program read on a person's behalf. Three kinds of caller leave a trace: the web app's API, an
outside program reading the chart through a tool server, and the model while it writes a handoff.

A plain table of events answers those questions only as long as nobody has edited the table. The
signed record already refuses changes with a database trigger, but a trigger can be switched off by
whoever owns the database, and afterwards nothing shows that it was.

The log also must not become a second place where private text lives. It can't be edited, so a name
or a line of a note written into it by mistake would stay there.

## Decision

### One chain

- **Each row holds the hash of the row before it, and its own SHA-256 covers every field,** that
  link included. Changing, removing or inserting a row breaks the chain at a row a check can name.
- **There is one chain for the whole database,** not one per patient or per person. One chain means
  one lock and one check, and a row can't be moved from one chain to another.
- **The trigger that protects the signed record protects this table too:** `UPDATE`, `DELETE` and
  `TRUNCATE` are refused. The trigger stops accidents; the chain shows what got past it.

### How a row is added

- **A change and its row are saved in one transaction,** so there is no change without a row and no
  row for a change that was rolled back.
- **The append takes one advisory lock, reads the last row and adds the next number.** The number is
  counted, not taken from a database sequence: a sequence leaves a gap when a transaction is rolled
  back, and then a gap would no longer mean that a row is missing.
- **The append is the last statement of its transaction.** It holds the lock for the whole log until
  that transaction ends, so nothing after it may wait for another row.
- **The ids have no foreign keys.** Checking a foreign key locks the row it names. A transaction
  that holds a person's row and waits for the chain, next to one that holds the chain and waits for
  that person's row, would be a deadlock.
- **The append reads only the last row's number, hash and time.** A row someone has tampered with
  may no longer be a valid event, and that must not stop the log. A writer that read the clock before
  another one but got the lock after it takes that row's time, so times never run backwards.
- **A row that is no longer a valid event is a break, not an error.** A detail no event may hold, or
  a kind that doesn't exist, can only be there because someone changed the row after it was written,
  so the check names that row like any other change.

### What a row may say

- A row holds ids, a kind, a source, a time and **a few details from a fixed list for that kind**. A
  text detail is at most 64 characters with no spaces, so a sentence can't get in. Callers pass only
  their own constants, ids, counts and hashes, never a word a person or a model wrote.
- **A view is recorded once in 15 minutes** for the same person, kind and subject. The patient page
  asks again every few seconds while a draft is being written; that is one view. Every other event
  is recorded each time.

## Consequences

- **Appends wait for each other.** The lock is held for the end of one short transaction. That is
  fine for a ward's worth of writes, and would not be for thousands a second.
- **Someone with full rights on the database can still rebuild the chain:** switch off the trigger,
  change a row and recompute every hash after it. Rows cut from the end leave the rest intact, too.
  Both show only against a copy of the last row's number and hash kept somewhere else, so those two
  values are worth noting outside the database from time to time.
- **The check is `python -m nursing_core.storage.audit verify [--expect SEQ:HASH]`**
  (`make verify-audit-chain EXPECT=SEQ:HASH` on a local database, the `verify-audit-chain` ops task
  on AWS). It prints `ok: N rows, last SEQ:HASH`, or `broken at row SEQ` and exits 1. Note that
  `SEQ:HASH` outside the database after each check, and at least before a deploy, a restore or a
  change in who has full rights; the next check passes the latest one back with `--expect`
  (`"expect"` in the ops task). Each deploy ends with this check and prints that row, so its output
  is one such copy.
- **The log names no one by itself.** Reading it means looking the ids up, and a row can outlive
  what its id pointed to, because no foreign key protects it.
- **A new kind of event, or a new detail, is a code change and a migration** (the kinds are also a
  check in the database). That is deliberate: it is the moment to ask whether the detail is safe to
  keep for good.
- **A new field on the row is more than that.** The hash covers every field, so hashing a new one
  would change the hash of every row already written, and the check would then fail at the first
  row. A new field needs a new version of the chain, with the rows before it checked the old way.
  A test fails as soon as a field is added, to force that decision.
- Views inside the 15 minutes aren't counted, so the log says who looked and about when, not how
  many times.
