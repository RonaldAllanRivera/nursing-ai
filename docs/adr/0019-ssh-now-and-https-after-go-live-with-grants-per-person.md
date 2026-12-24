# 19. SSH now and https after go-live, with a grant for each person, patient and shift

Date: 2026-12-23

## Status

Accepted

## Context

An AI client such as Claude Code or Claude Desktop can read a patient's chart through an MCP server
that gives it eight read-only tools. The server needs to decide who is asking and for which chart,
and the answer has to be something a later reader of the audit log can check.

A server that simply trusts its environment, for example a patient number in a variable or whoever
started the process, can't show that roles were checked: every caller looks the same. And the
client is far from the database: Claude Desktop on a laptop, the database on another computer.

## Decision

### How a client reaches the server

- **For now, SSH.** The client starts the server on the computer that holds the database, through
  an SSH key that may run only one script (`restrict,command=…` in `authorized_keys`). The database
  is never opened to the network, and the key can't give a shell. Passwords are off; only keys work.
- **After go-live, https** with a certificate on a real address, once there is one to protect. Until
  then the HTTP server listens on `127.0.0.1` only and has no option to listen elsewhere.

### A grant for each person, patient and shift

- **A grant names one person, one patient and one shift,** lasts at most 12 hours (the database
  checks it) and can be revoked at once. No tool takes a patient: the grant decides.
- **Only a hash of the token is stored.** The token is written to a file only its owner can read
  and is never printed. The server reads the file on every call, so a revoked grant stops the
  next call. A running standard-input server keeps the first grant it opened, so a new grant needs a
  reconnect and one conversation never changes patient. Over HTTP the token comes with each request and is checked each
  time.
- **The person's role is checked on every call.** Only a staff nurse or a head nurse reads the
  chart; any other role can read only the word list. A grant is not a way around the roles.

### What the audit log holds

- **Every call made with a live grant writes one row,** whatever the tool answered: the tool, the
  outcome, a SHA-256 of the arguments and how many documents were returned. A call with no grant,
  an ended one or a grant other than the one the conversation began with (these are refused before
  the chart is opened), a call the database fails, and an HTTP request with a missing, wrong, ended or
  revoked token write no row. No note text, name, email or search term is
  stored (see [ADR 0018](0018-one-hash-chained-audit-log.md)).
- **The SHA-256 of a short search term can be guessed** by someone who can try words: they hash a
  list of likely words and compare. The hash shows that two calls used the same term; it doesn't
  hide a one-word term.
- **Only those who can read the chart can read the log.** That is why the hash is acceptable: the
  people who could guess a term can already read the chart it came from.

## Consequences

- **Someone with a shell on the PC can still do a lot.** They can read the token file and use the
  grant, read the database directly, or run the grant command for any patient. The grant limits
  what an AI client can do, not what the owner of the computer can do. The key is limited for the
  same reason: it must not give a shell.
- **The server's database login is not read-only yet.** A separate database role that can only read
  would add a second wall behind the tools' own rule that they never write. It is not done yet.
- **A token on the PC is a secret to look after.** It lasts at most 12 hours and can be revoked,
  which limits the loss when it leaks.
- **Moving to https later is a new transport, not a new rule.** The grant, the role check and the
  audit row stay as they are.
