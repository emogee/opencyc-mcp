# Getting started

Run OpenCyc on your own machine and connect it to Claude in about 10 minutes.

## What you need

- **Docker:** Docker Desktop on Mac or Windows, or Docker Engine on Linux.
  Give Docker at least **6 GB of memory**, because Cyc keeps its whole
  knowledge base in RAM. In Docker Desktop, use Settings → Resources.
- **Python 3.8 or newer,** with no packages to install.
- **About 2 GB of free disk** for the image.
- **Apple silicon Macs** work. The image is Intel-only, and Docker Desktop runs
  it through Rosetta, which starts in about 30 seconds. If Docker asks, allow
  Rosetta, or turn on "Use Rosetta for x86/amd64 emulation" in Docker's settings.

## 1. Get the code

```sh
git clone https://github.com/emogee/opencyc-mcp.git
cd opencyc-mcp
```

## 2. Start Cyc

```sh
scripts/start-cyc.sh
```

The first run downloads the `bovlb/opencyc` image (about 600 MB) and creates
a container named `opencyc`. Later runs just start it. When it prints
`ready`, Cyc is up. Re-run the same command after a reboot.

On Windows, run the `docker run` command from the script in a terminal, then
continue at step 3.

## 3. Look around (optional)

- **Cyc browser:** <http://localhost:3602/cgi-bin/cg?cb-start>
- **SubL Interactor**, Cyc's Lisp console in the browser:
  <http://localhost:3602/cgi-bin/cg?cb-handle-interactor>
- **Command-line prompt:** run `docker attach opencyc`. The screen stays blank
  until you type something, such as `(+ 1 2)`, and press Return. Leave with
  **Ctrl-P, then Ctrl-Q**. Ctrl-C may shut Cyc down.

- **SubL from your shell:** `scripts/cyc` sends one expression and prints
  the result. Use single quotes so the shell leaves `#$` alone:

  ```sh
  scripts/cyc '(genls #$Dog)'
  scripts/cyc ask '(#$genls #$Dog #$Mammal)' BaseKB    # True
  scripts/cyc ask '(#$genls #$Dog ?X)' BaseKB          # ?X = #$CanisGenus ...
  scripts/cyc why '(#$isa #$Snoopy #$Dog)'             # answer + justification
  ```

  `ask` and `why` take a formula and an optional mt (default `InferencePSC`).
  They use rules one level deep. Plain `new-cyc-query` uses none unless you
  pass `:max-transformation-depth`.

  Set `CYC_CYCLIST=Lenat` (or another existing constant) to run as that user
  instead of `Guest`. Edits are then signed with that name, and the queued
  `ke-assert`/`ke-create` work. Guest only gets the `ke-*-now` versions.

  To call it from anywhere, link it into a folder on your `PATH`, e.g.
  `ln -s "$PWD/scripts/cyc" ~/bin/cyc`. It sends raw SubL, which can also
  edit or halt Cyc, so it's for your own local copy.

## 4. Check that everything works

```sh
python3 -m unittest -v
```

You should see `Ran 28 tests ... OK`. If Cyc isn't running, the 16 integration
tests are skipped rather than failed. Some of them create constants whose names
start with `Zz` or `zz`, then kill them again.

## 5. Connect Claude

**Claude Code:** open Claude Code in this folder. It reads `.mcp.json` and asks
you to approve the `cyc` server. To use it from any folder instead:

```sh
claude mcp add cyc -- python3 /full/path/to/opencyc-mcp/cyc_mcp.py
```

**Claude Desktop:** add this to `claude_desktop_config.json` (on a Mac,
`~/Library/Application Support/Claude/`), then restart Claude Desktop:

```json
{
  "mcpServers": {
    "cyc": {
      "command": "python3",
      "args": ["/full/path/to/opencyc-mcp/cyc_mcp.py"]
    }
  }
}
```

**Other MCP clients:** run `python3 cyc_mcp.py` as a stdio server.

## 6. Try it

Ask Claude things like:

- "Using Cyc, is a dog a kind of animal? What kinds of dog does it know?"
- "Look up GoldenRetriever in Cyc and explain where it sits in the hierarchy."
- "Which individuals does Cyc know are dogs?"

## Editing the KB

The server is read-only unless you start it with `CYC_ALLOW_EDITS=1`. Then it
also offers `create_constant`, `assert_fact`, `unassert_fact`, and
`kill_constant`. For Claude Code:

```sh
claude mcp add cyc -e CYC_ALLOW_EDITS=1 -- python3 /full/path/to/opencyc-mcp/cyc_mcp.py
```

or add `"env": {"CYC_ALLOW_EDITS": "1"}` next to `"args"` in `.mcp.json` or
`claude_desktop_config.json`. Set `CYC_CYCLIST=YourConstant` (an existing
constant, e.g. `CycAdministrator`) to record edits under that name instead of
`Guest`.

Things to know:

- **Every edit needs an mt**, e.g. `BaseKB` or a microtheory you made. Cyc may
  store a fact in a more general one, e.g. `isa ... Collection` lands in
  `UniversalVocabularyMt`. `unassert_fact` with the mt you used still finds it.
- **Cyc checks facts before storing them.** `genls MyDogBreed Plant` is refused
  because `Dog` and `Plant` are disjoint, and the tool returns Cyc's reason.
- **Strings** go in as `{"string": "..."}`, e.g. for `comment`.
- **Rules and nested terms:** pass `formula` as CycL text, e.g.
  `"(#$implies (#$isa ?X #$Dog) (#$isa ?X #$Pet))"`. You can also nest lists in
  `args`, e.g. `["CollectionUnionFn", ["TheSet", "Dog", "Cat"]]`.
- **`queued=true`** uses `ke-assert`, which Cyc's agenda applies a moment
  later. It needs `CYC_CYCLIST` set, because Guest may not queue edits.
- **`unassert_fact` removes only asserted facts.** Inferred facts go away when
  you unassert what they were inferred from.
- **Edits last until Cyc restarts.** `docker stop` or a reboot reverts the KB
  to the image's original state. Cyc logs each edit to a transcript file inside
  the container, one file per run. To replay one after a restart:

  ```sh
  docker exec opencyc ls /opencyc-4.0/server/cyc/run/transcripts/5022/
  scripts/cyc '(load-transcript-file "transcripts/5022/FILE.ts")'
  ```

  The operations are applied a few seconds later. `docker rm` deletes the
  transcripts, so copy out any you want to keep with `docker cp`.

## Stopping and starting

```sh
docker stop -t 30 opencyc     # stop
scripts/start-cyc.sh          # start again
docker logs --tail 40 opencyc # see what Cyc printed
docker rm -f opencyc          # delete the container (the next start recreates it)
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Cannot reach Cyc at 127.0.0.1:3601` | Run `scripts/start-cyc.sh`. If the container predates port 3601, it prints the fix. |
| Container exits during startup | Give Docker more memory (6 GB or more). |
| Port 3602 is already in use | Another program uses it. Stop that program, or change the left side of `-p` in the script. |
| A query says NOT PROVEN | Cyc found no proof within the time limit. That isn't the same as false. Try `max_seconds` up to 30. |

## Configuration

`cyc_mcp.py` reads `CYC_HOST` (default `127.0.0.1`), `CYC_PORT` (default
`3601`), `CYC_TIMEOUT` (default `60` seconds), `CYC_ALLOW_EDITS` (default off),
and `CYC_CYCLIST` (default: Cyc's current user, `Guest`).

## Security

The script binds every Cyc port to `127.0.0.1`, so only your own machine can
reach it. Keep it that way. Cyc's default web login is an administrator
account, and port 3601 runs any SubL code it receives. This MCP server is safe
to use because it only sends fixed templates filled with validated values, and
is read-only unless you set `CYC_ALLOW_EDITS=1`. Don't put Cyc's
ports on the internet without a proxy that blocks the Interactor and editing
pages.
