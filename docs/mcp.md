# Chart tools over MCP

The `mcp/` package is a Model Context Protocol server. It lets an AI client such as Claude Code,
the MCP Inspector or Claude Desktop read **one patient's chart** for **one shift**, through eight
read-only tools. It writes nothing to the chart. All the data in the demo database is synthetic.

## The tools

No tool takes a patient: the grant (below) decides which one.

| Tool | What it returns |
| --- | --- |
| `patient_summary` | The patient's age, sex, ward and bed, code status, lines and tubes, and fall-risk score, as the chart holds them. |
| `shift_notes` | The rough notes nurses typed for this patient on this shift, oldest first, each with its time and source id. Never an AI draft. |
| `vitals_trend` | The charted vital signs, oldest first, each reading with its time. It lists readings and doesn't interpret them. |
| `meds_due` | The medicines the chart lists as due, each with the dose, route and due time written there. |
| `pending_tests` | The tests the chart lists as pending, each with the time it was sent, if there is one. |
| `allergies` | The allergies in the chart. It says when the chart records that there are none known, and when it holds no allergy record at all. |
| `latest_handoff_draft` | The newest handoff draft, if there is one. It is an **unsigned draft written by an AI**, not part of the record. This tool only reads it and never starts a new draft. |
| `lookup_term` | What a ward abbreviation or a Taglish word means, from the app's own word list. Takes one argument, `term`: one word or abbreviation, at most 80 characters. It explains words only. |

Answers come as `<source …>` blocks, one per piece of the chart, so a client can say where a fact
came from.

**What is replaced.** The tools replace what the record itself holds: the patient's name and
nicknames, the relatives the record lists, and identifiers such as the record number, birth date,
address, phone numbers and emails. They become tokens such as `[PATIENT_1]`, and the same name has
the same token in every answer of one conversation (one grant). **A name that someone typed into a note and
that the record doesn't hold** (another patient, a doctor, a visitor) **is not replaced** and comes
back as typed. Another patient's record number is replaced when it is written like this patient's own
(the same pattern of letters, digits and dashes) and that pattern can't be mistaken for a reading: at
least one letter, four digits and eight characters. Where record numbers are digits only, another
patient's number passes as typed. When a text can't be made safe to send, the server answers that the chart holds text
that can't be sent safely, and shows nothing of it.

Every call made with a live grant writes one row to the audit log, whatever the tool answered. A
call with no grant, an ended one, or a grant other than the one the conversation began with, or
one the database fails, writes none (see
[ADR 0019](adr/0019-ssh-now-and-https-after-go-live-with-grants-per-person.md)).

## Grants

A **grant** is the permission to read one patient's chart. It names one person, one patient and one
shift, lasts at most 12 hours, and can be revoked at any time. Making a grant creates a token. Only
a hash of the token is stored; the token itself goes into a file and is never printed.

Run these from the repository root, with `DATABASE_URL` set to the app database
(`postgresql+asyncpg://…`):

```bash
export DATABASE_URL='postgresql+asyncpg://app:<password>@127.0.0.1:<port>/app'

uv run --package nursing-mcp python -m nursing_mcp grant --as <email or persona initials> --patient <record number>
uv run --package nursing-mcp python -m nursing_mcp grant --as <email or persona initials> --patient <record number> --shift <CODE> --hours 8
uv run --package nursing-mcp python -m nursing_mcp grants
uv run --package nursing-mcp python -m nursing_mcp revoke <ID>
```

For the local Compose database there is a short form that needs no `DATABASE_URL`:
`make mcp-grant AS=<email or persona initials> PATIENT=<record number>` (optional `SHIFT=`, `HOURS=`
and `PORT_OFFSET=`), `make mcp-grants` and `make mcp-revoke ID=<ID>`.

- `--shift` takes a shift code and matches only the previous, current or next shift; without it the
  current shift is used, or the next one if it starts within 30 minutes.
- `--hours` is from 1 to 12 and defaults to 12.
- `grants` lists every grant with its state; `revoke` ends one at once.
- The token is saved to `$NURSING_MCP_TOKEN_FILE`, or to `~/.config/nursing-ai/mcp-token` (the
  file is mode 0600; the command makes a missing folder 0700 but leaves an existing folder's mode
  as it is). A new grant replaces the file, but a running
  standard-input server keeps the grant it began with: reconnect it to use the new one (Claude
  Code: `/mcp`, then reconnect, or restart it; Claude Desktop: restart the app).
- The person must be a **staff nurse or a head nurse** to read the chart. A grant for any other
  role, for example an admin, answers only `lookup_term`; every other tool refuses it with
  "This access doesn't allow that tool."

## What a refusal looks like

Refusals are plain sentences, returned as an error result:

- "There is no grant on this computer; run the grant command." (no token file)
- "The grant has ended or was revoked; run the grant command again."
- "This conversation began with another grant; reconnect the server to use the new one." (standard
  input only: a different grant is now in the token file)
- "The chart could not be read just now. Nothing was changed."
- From the tools themselves: "There is no tool with that name.", "This tool doesn't take those
  arguments.", "This access doesn't allow that tool.", "There is no patient record to read for
  this access." and "The chart holds text that can't be sent safely, so nothing is shown."

## Connect Claude Code (standard input)

The server runs as a child of the client and talks over standard input and output. Standard output
carries protocol messages only; logs go to standard error at the level in `LOG_LEVEL`. The server
reads the token file on every call, so a revoked grant stops the next call. It serves the first
grant it opens for as long as it runs: after a new grant, reconnect the server to use it.

`scripts/mcp-stdio.sh` starts it. It finds the repository from its own path, asks Docker Compose
(`docker compose -p nursing-ai-${PORT_OFFSET:-0} port db 5432`) where the database is, takes the
password from `POSTGRES_PASSWORD`, else from the `.env` line, else `localdev` (and never prints
it), and then runs the stdio server through `uv`. The local database must be running (`make up`).

```bash
# run this in the folder where you use Claude Code; the path is your checkout's
claude mcp add --transport stdio nursing-chart -- /path/to/repo/scripts/mcp-stdio.sh
```

By default the server is added at local scope: it loads only in the folder where you ran the
command. Add `--scope user` to have it in every folder.

If your local database runs with a port offset, add it before the name, for example
`claude mcp add --env PORT_OFFSET=2 --transport stdio nursing-chart -- …`. Then make a grant and
ask Claude Code to use the `nursing-chart` tools.

To start the server by hand: `uv run --package nursing-mcp python -m nursing_mcp stdio`, with
`DATABASE_URL` set.

## Connect the MCP Inspector (on this computer)

The HTTP server listens on `127.0.0.1` only (there is no option to change that) and serves
streamable HTTP at `http://127.0.0.1:8765/mcp`:

```bash
uv run --package nursing-mcp python -m nursing_mcp http --port 8765
```

`--port` defaults to 8765, and `DATABASE_URL` comes from the environment. Every request needs
`Authorization: Bearer <grant token>`. A missing, wrong, ended or revoked token gets 401, and a
request with a Host header that isn't this computer's own gets 421.

Start the Inspector in a second terminal (it needs Node.js):

```bash
npx @modelcontextprotocol/inspector
```

Choose the Streamable HTTP transport, enter `http://127.0.0.1:8765/mcp`, add the header
`Authorization` with the value `Bearer ` followed by the token from the token file, and connect.
The Inspector can also start the stdio script directly:
`npx @modelcontextprotocol/inspector /path/to/repo/scripts/mcp-stdio.sh`.
The Inspector doesn't pass your shell's environment to a stdio server. With a port offset, give it
after the script path, and the token file too if it isn't the default one:

```bash
npx @modelcontextprotocol/inspector /path/to/repo/scripts/mcp-stdio.sh \
  -e PORT_OFFSET=1 -e NURSING_MCP_TOKEN_FILE=/path/to/token
```

## Connect Claude Desktop on another computer, over SSH

Claude Desktop starts the server on the PC that holds the database, through SSH, so the database is
never opened to the network. You need `openssh-server` on that PC, and a key that can run only the
stdio script.

1. On the laptop, make a key: `ssh-keygen -t ed25519 -f ~/.ssh/nursing-chart` (on Windows, in
   PowerShell, the folder is `C:\Users\you\.ssh\`). A key with a passphrase works with `BatchMode=yes` only once it is loaded in `ssh-agent`;
   without a passphrase the key needs no agent, and it can run one script only.
2. On the PC, add the public key to `~/.ssh/authorized_keys` as a single line that limits it to
   the script:

   ```text
   restrict,command="/path/to/repo/scripts/mcp-stdio.sh" ssh-ed25519 AAAA… you@your-laptop
   ```

   `restrict` switches off forwarding, terminals and everything else, and `command=` runs the
   script whatever the client asks for. Turn password logins off in a drop-in file such as
   `/etc/ssh/sshd_config.d/10-keys-only.conf` (`PasswordAuthentication no`), because a drop-in that
   sets `yes` would win over the main file. Check with
   `sudo sshd -T | grep passwordauthentication`.
   If the forced command needs a port offset for the database, write it in:
   `command="env PORT_OFFSET=2 /path/to/repo/scripts/mcp-stdio.sh"`.
3. Make a grant on the PC (see above). The token file stays there.
4. Test the key in a terminal first (add `-T`, since `restrict` gives no terminal):
   `ssh -T -i C:\Users\you\.ssh\nursing-chart you@your-linux-pc`. The first time, it asks you to
   accept the PC's host key; answer yes, which records it (Claude Desktop, with `BatchMode=yes`,
   fails on an unknown host key). It should then give no shell and print nothing; the server waits
   for protocol messages (press Ctrl+C).
5. On the laptop, open the Claude Desktop config (`%APPDATA%\Claude\claude_desktop_config.json` on
   Windows; in the app, Settings, Developer, Edit Config) and add the server, then restart Claude
   Desktop (quit it fully, then start it again):

   ```json
   {
     "mcpServers": {
       "nursing-chart": {
         "command": "ssh",
         "args": [
           "-i", "C:\\Users\\you\\.ssh\\nursing-chart",
           "-o", "BatchMode=yes",
           "you@your-linux-pc"
         ]
       }
     }
   }
   ```

   No command is given after the host: the `command=` in `authorized_keys` decides what runs.

To undo it: delete the key line from `authorized_keys`, remove the entry from the Claude Desktop
config, and `revoke` the grant.

HTTPS, for use outside a trusted network, is planned for after go-live; see the ADR.
