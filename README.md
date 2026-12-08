# opencyc-mcp

An [MCP](https://modelcontextprotocol.io) server that lets AI assistants such as
Claude query **OpenCyc 4.0**, the open release of Cyc, a large hand-built
common-sense knowledge base (about 188,000 concepts and 2 million assertions).

Ask Claude "Is a dog a kind of animal, according to Cyc?" and it calls Cyc's
inference engine instead of guessing:

```
ask(predicate="genls", args=["Dog", "Animal"])
→ TRUE: Cyc proved it.
```

**New here? Start with [GETTING_STARTED.md](GETTING_STARTED.md).** It takes
about 10 minutes, most of it a one-time 600 MB download.

## Tools

| Tool | What it does | Example |
|---|---|---|
| `find_constant` | Find Cyc's exact name for a concept | `text="Retriever", mode="contains"` |
| `describe` | English comment, isa, and genls of a concept | `concept="Dog"` |
| `get_specs` | Direct subtypes of a collection | `concept="Dog"` |
| `ask` | Run an inference query, with `?X` variables, nested terms, an optional context (`mt`), and optional justification | `predicate="genls", args=["Dog","?X"], mt="BaseKB"` or `formula="(#$genls #$Dog #$Mammal)", justify=true` |

**Optional KB editing** (off unless you set `CYC_ALLOW_EDITS=1`, see
[GETTING_STARTED.md](GETTING_STARTED.md#editing-the-kb)):

| Tool | What it does | Example |
|---|---|---|
| `create_constant` | Create a new, empty constant | `name="MyDogBreed"` |
| `assert_fact` | Add a fact or rule in a microtheory; Cyc explains if it's ill-formed | `predicate="genls", args=["MyDogBreed","Dog"], mt="BaseKB"` or `formula="(#$implies ...)"` |
| `unassert_fact` | Remove an asserted fact | same arguments |
| `kill_constant` | Delete a constant and every assertion about it | `name="MyDogBreed"` |

## Python library

[`cyc.py`](cyc.py) is a small client you can use directly. It turns Cyc's Lisp
replies into Python values:

```python
import cyc
cyc.ask("(#$genls #$Dog #$Mammal)", "BaseKB")     # True
cyc.ask("(#$genls #$Dog ?X)", "BaseKB")[:2]       # [{'?X': #$Dog}, {'?X': #$CanisGenus}]
print(cyc.justification_text(cyc.why("(#$isa #$Snoopy #$Dog)")))
#   (#$isa #$Snoopy #$Dog) in #$InferencePSC  [:ISA]
#       (#$isa #$Snoopy #$Beagle) in #$ThePeanutsCartoonMt
#       (#$genls #$Beagle #$Hound) in #$AmericanKennelClubMt
#       (#$genls #$Hound #$Dog) in #$UniversalVocabularyMt
cyc.assert_fact("(#$implies (#$isa ?X #$Dog) (#$isa ?X #$Pet))", "MyMt")
```

From the shell: `scripts/cyc ask '(#$genls #$Dog ?X)' BaseKB` or `scripts/cyc why ...`.

## Design

- **Zero dependencies:** [`cyc_mcp.py`](cyc_mcp.py) (the MCP server, over
  stdio) and [`cyc.py`](cyc.py) (the client), using only the Python standard
  library.
- **Read-only by default, injection-safe always:** clients pass values (names,
  `?X` variables, numbers, strings, nested lists) or CycL formula text, never
  code. Formula text is parsed and re-written as pure data before it is sent. Each value is validated, and each tool builds
  its query from a fixed template. Cyc's raw API can run arbitrary code, so it is
  bound to localhost and never exposed.
- **Bounded:** every query has a result limit and an inference time limit.
- **Tested:** `python3 -m unittest -v` runs unit tests plus end-to-end tests
  against a live Cyc, including a code-injection attempt.

## Layout

```
cyc_mcp.py             the MCP server
cyc.py                 Python client: ask, why, assert_fact, CycL reader/writer
scripts/start-cyc.sh   starts OpenCyc in Docker from any state
scripts/cyc            SubL, ask, and why from your shell
tests/                 unit + integration tests
.mcp.json              Claude Code config (picked up automatically)
docs/dev-log.org       build notes
```

## License and citation

MIT, see [LICENSE](LICENSE). If you use opencyc-mcp in a paper, talk, or other
publication, please cite it. GitHub's "Cite this repository" button (from
[CITATION.cff](CITATION.cff)) gives the reference in APA and BibTeX. This is a
request, not a license condition.

## Credits

OpenCyc was released by Cycorp. The Docker image `bovlb/opencyc` was made by
Gavin Matthews. OpenCyc itself is not included in this repository; it is
downloaded as that image and remains under Cycorp's OpenCyc license.
