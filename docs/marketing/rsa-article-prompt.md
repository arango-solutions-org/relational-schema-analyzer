# Prompt: RSA Medium article + one-pager

Paste everything below the line into a fresh Claude Code session started in
`~/code/relational-schema-analyzer`, with `~/code/r2g`, `~/code/arango-sparql-py`,
`~/code/arango-cypher-py`, `~/code/arango-schema-analyzer` and
`~/code/arango-ontoextract` added as working directories.

---

## Task

Write two pieces about **relational-schema-analyzer (RSA)**:

1. **A Medium article**, 1,400 to 1,900 words → `docs/marketing/rsa-medium-article.md`
2. **A one-pager** that fits on one printed page, 350 to 450 words →
   `docs/marketing/rsa-one-pager.md`

Both explain why RSA exists, what problem it solves, and how it is used in the
projects around it. I will edit both by hand and redraw every diagram myself, so give
me clean prose and diagram *specifications*, not polished artwork.

## Reader

AI builders: people building agents, RAG over structured data, text-to-SQL, knowledge
graphs or chat-with-your-data features. They know Python, SQL and LLM APIs.

They do **not** know ArangoDB, AQL, OWL, R2RML, ontologies or "conceptual schemas".
Explain each idea in ordinary words before you name it, and only name it if the reader
needs the name to use the library or search for it. One plain sentence on what
ArangoDB is (a database that stores both JSON documents and the links between them, so
you can query it as a graph) is enough. Don't sell ArangoDB.

The question they arrive with is: "My agent has to work with a relational database it
has never seen. What does this give me, and how do I use it?"

## Read before writing

Get every fact from these files or from commands you run, not from memory:

- `README.md`, `docs/DESIGN.md` (especially "The architectural fact that shapes the
  contract"), `docs/IMPLEMENTATION-PLAN.md`, `CHANGELOG.md`, `pyproject.toml`
- `relational_schema_analyzer/__init__.py` (public API), `cli.py`, `mcp_server.py`,
  `connectors/`
- `~/code/r2g/README.md` (the status note and the "Federation" section) and
  `~/code/r2g/pyproject.toml`
- `~/code/arango-sparql-py/arango_sparql/translate/csi.py` (module docstring)
- `~/code/arango-schema-analyzer/schema_analyzer/fk_inference.py` (module docstring)
- `~/code/arango-ontoextract/backend/pyproject.toml` (the `relational` extra)
- `docs/marketing/medium-article-draft.md`: an earlier draft for a different reader
  (ontology people). Use it as a **fact source only**. Its style is the opposite of
  what I want. See "Patterns to avoid".

## How RSA is actually used (checked 2026-10-28; re-verify)

I asked for r2g, arango-cypher and arango-sparql. Only r2g uses RSA directly. Say so
accurately in both pieces, and draw direct and indirect use differently in the diagram.

| Project | How it relates to RSA | Direct? |
|---|---|---|
| **r2g** | Pins `relational-schema-analyzer` as a dependency. RSA's introspection and analysis core was *extracted from* r2g. r2g uses it to read the relational source, then turns tables into ArangoDB collections, foreign keys and join tables into edges, and loads the data. r2g can also export CSI and R2RML mappings without moving any data. | Yes |
| **arango-sparql** | Never imports RSA. It reads the **CSI** document that r2g exports (CSI → MappingBundle → SPARQL-to-AQL). On the relational side, R2RML (which RSA and r2g both export) lets Ontop answer SPARQL over the live SQL database. | Indirect, through r2g |
| **arango-cypher** | Never imports RSA. After r2g has loaded the data into ArangoDB, arango-schema-analyzer reads the graph and arango-cypher uses its mapping. | Indirect, through r2g and ASA |
| **arango-ontoextract (AOE)** | Optional direct dependency (`relational` extra) for turning a SQL schema into an ontology. | Yes |
| **contextual-data-fabric** | Uses RSA through the pinned r2g build, for federated queries across PostgreSQL, ClickHouse and ArangoDB. | Indirect, through r2g |
| **arango-schema-analyzer (ASA)** | The ArangoDB-side sibling. It ported RSA's foreign-key inference, reuses RSA's noun dictionary, and emits the same conceptual-schema shape, so one consumer can handle both kinds of source. | Shared code |

`conceptual-taxonomy` is a library RSA *uses*, not a consumer. Leave out
`gdelt-market-impact`: it only has an experiment script.

If anything here no longer matches the code, trust the code and tell me what changed.

## Facts you will probably need (verify each one)

- PyPI `relational-schema-analyzer`, version 0.16.1 in `pyproject.toml`, Apache 2.0,
  Python package `relational_schema_analyzer`.
- Sources: PostgreSQL, MySQL, SQL Server, Snowflake, DuckDB, SQLite, Databricks, CSV, plus dbt
  manifests and OSI files as catalog sources.
- Output: a JSON bundle `{conceptualSchema, physicalMapping, metadata}`. The
  `conceptualSchema` has the same shape as arango-schema-analyzer's. Exports: OWL
  (Turtle / JSON-LD), R2RML.
- The baseline is deterministic and needs no LLM. LLM refinement is optional and adds
  to it. Results carry confidence and `reviewRequired`.
- Undeclared foreign keys are inferred from naming conventions and confirmed with
  bounded value-overlap sampling, which samples the data rather than reading it all.
  Check which connectors have a sampler today.
- CLI subcommands: `snapshot`, `analyze`, `owl`, `r2rml`. There is also an MCP server.
- Non-goals, from DESIGN.md: RSA does not load data, does not design the ArangoDB
  layout, and does not parse DDL files.

## Code and output

- Every command and code sample must have been **run by you** in this session. Paste
  the real output, trimmed if needed, and never retyped from memory or "illustrative".
- Use a small CSV directory you create in the scratchpad (for example `customers`,
  `orders`, `products`, `order_items` with no declared keys) so a reader can reproduce
  it with no database. If you also show PostgreSQL, run it against a real one.
- Don't invent numbers, benchmarks, customers, time savings or quotes. If a claim needs a
  number you don't have, leave the claim out or add it to the open questions.

## Diagrams (I will redraw them)

At most two in the article and one in the one-pager. For each, give:

1. A one-sentence title that states the point, not the topic. For example "r2g is the
   only project that calls RSA directly", not "Architecture".
2. Mermaid source I can paste and redraw. Use solid arrows for "calls / depends on"
   and dashed arrows for "uses a file another tool produced".
3. One sentence for under the picture.
4. A short list of what must stay true if I redraw it, such as arrow directions and
   which links are direct.

Suggested diagram: relational sources → RSA → bundle → r2g / AOE / R2RML-to-Ontop;
r2g → ArangoDB → ASA → arango-cypher; r2g → CSI → arango-sparql.

## Structure

### Article

Use this as a guide, not a template:

- Open on a concrete situation the reader recognises, for example an agent pointed at a
  200-table Postgres database that writes joins on columns that aren't related. Show
  the problem in a few lines. Don't open with a thesis statement.
- Show what a relational schema already declares, and why reading it carefully gets you
  most of the model with no LLM: primary keys, foreign keys, unique constraints,
  CHECK lists, comments and junction tables.
- Run the CSV example and show what comes out, including where RSA says it isn't sure.
- Explain how it fits with the other projects, for a reader who has never seen
  ArangoDB. Put the diagram here.
- How to use it: install, CLI, Python, MCP, each with run output.
- Close with what to try first and the links. No summary of the article.

Headings should say what the section is about in plain words. Avoid "The Problem" /
"The Solution" pairs and clever headings.

### One-pager

Title and a two-sentence description, then:

- **Problem:** 3 bullets
- **What you get:** about 4 bullets
- **Where it's used:** a table with Project, What it uses RSA for and Direct/indirect
- **Get started:** 3 commands
- **Links**

No marketing adjectives. Don't use anything that isn't also in the article.

## Patterns to avoid

These patterns make writing read as machine-generated. Avoid all of them. The earlier
draft has several, quoted here so you can see what I mean.

**Sentence-level**

- **Contrast frames**, such as "Not X — Y", "It's not X, it's Y", "The failure mode is
  not that it is wrong — it is that…", or "X isn't just Y". State the positive claim
  directly.
  From the draft: *"Not 'what columns are there' — the catalog answers that."*
- **Throat-clearing set-ups**, such as "Here's the thing", "Here is the thing about…",
  "The truth is", "Let's be honest", "It turns out", "The key insight", "Spoiler:".
  From the draft: *"Here is the thing about a relational schema…"*
- **Teaser reveals**, such as "There is a third option…", "The answer? …", "Enter
  RSA.", or "That's where X comes in."
  From the draft: *"There is a third option that gets overlooked, and it is the one I
  want to argue for."*
- **Groups of three**: three adjectives in a row, or three parallel clauses for rhythm
  ("fluent, well-organized, and confidently wrong").
- **Dramatic one-line paragraphs** used for emphasis ("The whole baseline runs with no
  LLM in the loop.").
- **Rhetorical questions** used as transitions or section openers.
- **Em dashes**: use at most three in the whole article and none in the one-pager. Use
  a full stop, comma or parentheses instead.
- **Italic or bold for emphasis** in running prose. Bold is fine for the term a bullet
  defines, but not on every bullet.
- **Signposting**, such as "In this article we'll…", "Let's dive in", "Let's walk
  through", "Without further ado", "In conclusion", "Key takeaways", "To sum up".
- **Uplifting endings**, such as "The future of X is…", "unlock the power of…", or
  "your data has a story to tell".
- **Stacked hedges** ("can potentially help to") and **false modesty** ("I'll be
  honest").

**Banned words** (replace each with the plain word or cut it): delve, leverage, unlock,
seamless(ly), robust, powerful, game-changer, cutting-edge, landscape, navigate,
harness, elevate, supercharge, streamline, empower, revolutionize, crucial, pivotal,
myriad, plethora, tapestry, realm, embark, foster, holistic, synergy, paradigm,
"at its core", "in today's…", "when it comes to", "a testament to", "it's worth
noting", "deep dive", "best-in-class", "first-class" (unless quoting code docs),
"magic".

**Structure**

- Sections of different lengths, sized to what each needs. Don't build every section
  as intro + three bullets + wrap-up.
- No more than one bulleted list in a row. Write prose where the ideas connect.
- No emoji.

**Voice to aim for:** I'm writing as the person who built it, in plain English and
short sentences. Concrete example first, then the general point. Real numbers, and
"we don't know yet" where that's the truth. First person is fine in moderation. Write
the way an engineer explains their tool to a colleague over coffee, not the way a
press release does.

## Before you hand it back

1. **Self-check.** Grep both files for every banned word and pattern above, count the
   em dashes, and fix what you find. Report the counts.
2. **Reread as a sceptical reader.** Get a fresh-eyes review by a sub-agent that has
   not seen this prompt's reasoning. Give it the two files, the "Patterns to avoid"
   section and the reader description. Ask it to flag:
   - any sentence that sounds machine-written
   - any term a reader who doesn't know Arango wouldn't understand
   - any claim it can't trace to a source

   Fix what it finds.
3. **Hand back:**
   - The two files.
   - A **claims table** (in your reply, not in the files) with one row per factual
     claim: claim → source file:line or command run.
   - The diagram specs.
   - **Open questions**: anything you couldn't verify, numbers I'd need to supply, and
     places where the code disagreed with this prompt.

Do not publish, commit or post anything. I'll edit and redraw first.
