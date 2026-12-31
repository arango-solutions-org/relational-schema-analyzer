# relational-schema-analyzer

Analyze a **relational database schema** and produce a canonical **conceptual model**
(entities / relationships / properties), a **conceptual → physical mapping** back to the
source relational schema, and **metadata** (confidence, fingerprints, patterns). Optional
exports include **OWL** (Turtle / JSON-LD) for ontology pipelines and **R2RML** for
virtual knowledge graphs.

This library is the relational analogue of
[`arangodb-schema-analyzer`](https://pypi.org/project/arangodb-schema-analyzer/) and
emits the **same tool-contract bundle shape** so that downstream consumers
(`arango-ontoextract`, transpilers, and ETL tools such as `r2g`) can treat relational and
ArangoDB sources interchangeably.

```mermaid
flowchart TD
    live["Live / file sources<br/>PostgreSQL · MySQL · SQL Server · Snowflake · DuckDB · SQLite · Databricks · CSV"]
    catalog["Data-catalog sources<br/>dbt manifest.json · OSI *.osi.yaml"]
    phys["Physical Schema<br/>tables · columns · PKs · FKs · types"]
    bundle["Canonical JSON bundle<br/>conceptualSchema · physicalMapping · metadata"]
    owl["OWL Turtle / JSON-LD<br/>arango-ontoextract, ontology tooling"]
    r2rml["R2RML mapping<br/>Ontop · Morph-KGC · virtual KG over live SQL"]
    view["Relational physical view<br/>SQL-native query tooling (future)"]
    r2g["Consumed by r2g<br/>drives ArangoDB MappingConfig generation"]

    live -->|"introspect (live catalog views, not DDL parsing)"| phys
    catalog -->|"parse catalog artifact"| phys
    phys -->|"infer (deterministic baseline + optional LLM refinement)"| bundle
    bundle --> owl
    bundle --> r2rml
    bundle --> view
    bundle --> r2g
```

## Status

Active development — **v0.20.1 on [PyPI](https://pypi.org/project/relational-schema-analyzer/)**
(`pip install relational-schema-analyzer`). All core phases (0–5) are implemented: the
physical core (connectors, types, FK inference) extracted from `r2g`; a deterministic
conceptual baseline that emits a contract-valid `{conceptualSchema, physicalMapping, metadata}`
bundle with no LLM; OWL (Turtle / JSON-LD) and R2RML exports and a CLI; class-abstraction
discovery (type discriminators + taxonomy) via the shared `conceptual-taxonomy`
library; optional, additive LLM refinement; and the v1 tool-contract entrypoint +
MCP server. Two data-catalog sources
(`dbt`, `osi`) ship alongside the seven live/file sources. Remaining work is the live Docker
introspection corpus and the downstream `r2g` / `arango-ontoextract` integration PRs.

**Production boundary.** RSA is the production-grade core for relational schema
analysis in ArangoDB Solutions: downstream systems — the
[`r2g`](https://github.com/ArthurKeen/r2g-arango) reference application and the
contextual-data-fabric building blocks — depend on RSA's **versioned PyPI
releases** and its stable `{conceptualSchema, physicalMapping, metadata}` **tool
contract**, not on r2g internals. RSA is pre-1.0 and under active development,
so consumers should **pin a version**; the tool-contract bundle shape is the
stability surface.

## Keys, catalogs, and enterprise scale

Three questions every serious deployment asks, answered at the library level:

**"Our warehouse doesn't define primary/foreign keys — do you infer them?"**
Yes, in two layers. Cloud warehouses (Snowflake among them) accept PK/FK/UNIQUE
*declarations* without enforcing them — and many schemas declare nothing at
all. RSA reads **declared** constraints from the source catalog wherever they
exist (on Snowflake via `SHOW PRIMARY KEYS` and the declared FK/unique views —
documentation-grade metadata even when unenforced). Where nothing is declared,
`infer_foreign_keys` proposes candidates by **name-convention heuristics**
(`account_id` ↔ `accounts`) and confirms them with **bounded value-overlap
sampling** — the fraction of a child column's distinct values present in the
candidate parent, computed on samples, never bulk reads. Inferred keys carry a
confidence score so downstream review can accept or reject them. Every live
source has a value sampler: PostgreSQL, MySQL, SQL Server, Snowflake (cost-governed),
Databricks, DuckDB, SQLite and CSV. dbt manifests and OSI documents hold no rows, so
they have none. `analyze` proposes by name only unless asked to check: pass
`--sample-overlap` on the CLI, `analysisOptions.sampleForeignKeyOverlap` in a tool
request (the MCP `analyze` tool's `sample_foreign_key_overlap`), or
`RelationalSchemaAnalyzer(value_sampler=create_value_sampler(...))` in Python. A key
whose values match nothing is then dropped, and each inferred relationship records its
`method` and `evidence`, value overlap included (#42). Names read past role words too
(`original_language_id` ↔ `language`, `OwnerUserId` ↔ `users`). A key whose name says
nothing about its target (`support_rep`, `link_to_member`) can be found from the values
alone with `InferenceOptions(search_by_values=True)` and a sampler: it is proposed only
when exactly one key holds the column's values, at confidence 0.5, and labelled "found by
values, not by name". It is off by default and not yet in `analyze` (#80).

**"Do you use the source's own catalog?"** Yes — introspection *is* catalog
reading: `INFORMATION_SCHEMA`/`SHOW` surfaces for tables, columns, types, and
declared constraints, plus dbt manifests and OSI documents as first-class
catalog sources. The principle: **never ask anyone to re-describe what their
catalog already knows.** Planned extensions read the richer surfaces — object
comments, governance tags, and access/query history — as inputs to relevance
scoping (below).

**"We have thousands of tables — how do you decide which ones matter?"**
By the integration's declared **purpose**, not by introspecting everything. A
purpose statement plus competency questions (e.g. "a Customer 360 view") ranks
tables by relevance before extraction: purpose-term similarity against
table/column names and comments, FK-neighborhood expansion from seed tables,
the warehouse's own **access/query history** (the tables an organization
actually queries are the relevant ones), and governance tags as
include/exclude policy — with a human confirming the ranked candidate set
rather than hand-listing tables. This is tracked as the purpose-scoped
relevance stage of the consuming fabric's extraction pipeline.

See:

- [`docs/DESIGN.md`](docs/DESIGN.md) — architecture, data model, tool contract, OWL mapping
- [`docs/IMPLEMENTATION-PLAN.md`](docs/IMPLEMENTATION-PLAN.md) — phased delivery plan & extraction inventory
- [`docs/DESIGN-ADDENDUM-taxonomy.md`](docs/DESIGN-ADDENDUM-taxonomy.md) — class-abstraction discovery
- [`docs/DESIGN-ADDENDUM-bitemporal.md`](docs/DESIGN-ADDENDUM-bitemporal.md) — bitemporal stamping of physical schemas

**Class abstractions (0.6.0).** Beyond the baseline's shared-PK `subClassOf`
inference, RSA discovers type-discriminator columns and hands the assembled
inputs to [`conceptual-taxonomy`](https://pypi.org/project/conceptual-taxonomy/) —
the same library the ArangoDB analyzer uses, so both paradigms yield the same
taxonomy. Discriminators come from declared `CHECK (col IN (…))` constraints
(exact, no database access; read from Postgres, MySQL — including `ENUM`
columns — SQL Server and dbt `accepted_values`) or, opt-in behind an injected
enumerator, from bounded sampling of name-affine columns. Relationally, class-table inheritance
is *declared* rather than measured — a child table whose primary key is also a
foreign key to its parent says so in the constraint — so containment needs no
probe budget. The library's edges arrive as `subClassOfProposals` carrying
mechanism, confidence, and evidence alongside the baseline's scalar
`subClassOf`, so consumers arbitrate instead of being handed a verdict. Both
OWL serializations emit every discovered parent. Needs the extra:
`pip install 'relational-schema-analyzer[taxonomy]'`.

```python
from relational_schema_analyzer import (
    create_connector, RelationalSchemaAnalyzer, export_owl_turtle,
)

physical = create_connector("postgresql", url, schema_name="public").get_schema()
analysis = RelationalSchemaAnalyzer().analyze(physical)   # baseline, no LLM
bundle = analysis.to_bundle()    # {conceptualSchema, physicalMapping, metadata}
ttl = export_owl_turtle(analysis)

# Optional LLM refinement (additive; falls back to baseline on any error):
refined = RelationalSchemaAnalyzer(
    llm_provider="openai",           # or "anthropic" / "openrouter" / a provider object
).analyze(physical)                  # better names + embed/n-ary hints
```

```bash
relational-schema-analyzer snapshot --source postgresql --url "$DSN" -o physical.json
relational-schema-analyzer analyze  --from-snapshot physical.json --pretty
relational-schema-analyzer owl      --from-snapshot physical.json --format turtle -o schema.ttl
relational-schema-analyzer r2rml    --from-snapshot physical.json -o mapping.ttl
```

**R2RML export.** `owl` emits the ontology (what the concepts *are*); `r2rml` emits a
[W3C R2RML](https://www.w3.org/TR/r2rml/) mapping (how to reach them in SQL). The class
and property IRIs are identical in both, so feeding the pair to an R2RML processor
(Ontop, Morph-KGC, db2triples) gives you a virtual knowledge graph over the live
database with no hand-written mapping:

```bash
relational-schema-analyzer owl   --source postgresql --url "$DSN" -o ontology.ttl
relational-schema-analyzer r2rml --source postgresql --url "$DSN" -o mapping.ttl
```

Each entity becomes an `rr:TriplesMap` over a schema-qualified `rr:logicalTable`, with an
IRI `rr:template` built from the primary key (tables without one fall back to blank-node
subjects and are flagged). Foreign keys become referencing object maps with a full
`rr:joinCondition`, and N:M join tables get their own TriplesMap. R2RML cannot attach
properties to a relationship, so a join table's non-key attribute columns are reported in
a comment rather than silently dropped — reify the association if you need them.

**OWL import (curated ontologies).** The inverse of the OWL export. When a partner has
curated an ontology by hand — their own concept names, each pointed at the table, column
and foreign key that holds it — `import_owl_bundle` reads it into the same
`{conceptualSchema, physicalMapping, metadata}` bundle the analyzer produces, so a consumer
reconciles it against a schema snapshot exactly as it would an inferred analysis. Every
entity, property and relationship also carries `term`, the IRI it came from. Needs the
`owl` extra (rdflib).

```python
from relational_schema_analyzer import import_owl_bundle, OwlImportError

result = import_owl_bundle("crm.ttl", local_imports=["core.owl"])
bundle = result.analysis.to_bundle()       # metadata.source == "owl-import"
result.provenance["canonicalGraphDigest"]  # "sha256:…", same for Turtle and RDF/XML
```

`provenance` also gives `rootOntologyIri`, `ontologyVersion` (root `owl:versionInfo`, else
its `owl:versionIRI`, else `""`), `profileVersion` (`"1"`) and `documents`
(`[{filename, ontologyIri, sha256}]`, root first). Turtle is read from `.ttl`, RDF/XML from
`.owl` / `.rdf` / `.xml`. The importer treats the documents as untrusted:

- **Nothing is fetched.** Each `owl:imports` must be satisfied by a supplied local document
  whose ontology IRI or `owl:versionIRI` matches; otherwise it is an `OwlImportError` naming
  the IRI. A supplied document the imports never reach is refused rather than merged.
- **RDF/XML with a `DOCTYPE` / `ENTITY` declaration is refused** (no XXE, no entity bombs),
  whatever the document's encoding.
- **Column order is never guessed.** RDF triples are unordered, so a composite key is read
  from a JSON-array literal; several `phys:fromColumns` (or `phys:joinFromColumns`, …) values
  with no matching `…Order` literal is an error. A single column needs no order literal.
- **Deterministic.** The same closure gives a byte-identical bundle; a Turtle closure and its
  RDF/XML equivalent give the same bundle and the same `canonicalGraphDigest` (blank nodes
  canonicalized, sorted N-Triples, SHA-256).

Names are the `rdfs:label` (an untagged one, else English), else the IRI's local name, and
must be unique per kind. A class with no `phys:tableName` is conceptual only: it is in
`conceptualSchema` and absent from `physicalMapping`; a datatype property with no named
`rdfs:domain` is listed under `conceptualSchema.properties`. Elements that cannot be placed (an
object property without exactly one named domain and range) are listed in
`metadata.warnings`, or refused if they carry a physical mapping. The bundle has no
`metadata.timestamp`: it describes documents, not an observation of a database, and must
not change between runs.

*Curated-ontology vocabulary* (`phys:` = `http://arangodb.com/schema/physical#`, overridable
with `phys_iri=`). The Turtle export writes all of these, so export → import round-trips; each is
declared an `owl:AnnotationProperty`. The ordered-key predicates and `phys:attributeColumns`
are additive: the unordered ones are still written for existing readers such as
`arango-ontoextract`.

| Predicate | Subject | Value | Read as |
|---|---|---|---|
| `phys:tableName` | `owl:Class` | literal | `tableName`; absent ⇒ conceptual only |
| `phys:mappingStyle` | `owl:Class` | `"TABLE"` (default) or `"VIEW"` | `style` |
| `phys:schemaName` | `owl:Class` | literal | `schema` |
| `phys:primaryKey` | `owl:Class` | JSON array, key order: `"[\"ACCOUNT_ID\"]"` | `primaryKey` |
| `phys:columnName` | `owl:DatatypeProperty` | literal | `properties[name].field` (and `columnName`) |
| `phys:tableName` | `owl:DatatypeProperty` | literal | which domain class's table the column is in |
| `phys:mappingStyle` | `owl:ObjectProperty` | `"FOREIGN_KEY"` (default) or `"JOIN_TABLE"` | `style` |
| `phys:tableName` | `owl:ObjectProperty` | literal | `fromTable`; default: the domain class's table |
| `phys:toTableName` | `owl:ObjectProperty` | literal | `toTable`; default: the range class's table |
| `phys:fromColumnOrder` / `phys:toColumnOrder` | `owl:ObjectProperty` | JSON array, in order | `fromColumns` / `toColumns` |
| `phys:fromColumns` / `phys:toColumns` | `owl:ObjectProperty` | one literal per column (unordered) | used alone only for a single column |
| `phys:schemaName` | `owl:ObjectProperty` | literal | `schema` |
| `phys:observedCardinality` | `owl:ObjectProperty` | `"1:1"`, `"1:N"`, `"N:1"`, `"N:M"` | conceptual `cardinality` |
| `phys:joinTable` | `owl:ObjectProperty` | literal | `joinTable` (JOIN_TABLE) |
| `phys:joinFromColumnOrder`, `phys:joinFromParentColumnOrder`, `phys:joinToColumnOrder`, `phys:joinToParentColumnOrder` | `owl:ObjectProperty` | JSON array, in order | `joinFromColumns`, `joinFromParentColumns`, `joinToColumns`, `joinToParentColumns` (JOIN_TABLE) |
| `phys:joinFromColumns`, `phys:joinFromParentColumns`, `phys:joinToColumns`, `phys:joinToParentColumns` | `owl:ObjectProperty` | one literal per column (unordered) | used alone only for a single column |
| `phys:attributeColumns` | `owl:ObjectProperty` | JSON array | `attributeColumns`: the join table's non-key columns (JOIN_TABLE) |

Conceptual properties take `type` from `rdfs:range` (XSD integer types → `integer`,
`xsd:decimal` / `double` / `float` → `float`, `xsd:boolean` → `boolean`, anything else →
`string`) and `unique` from `owl:FunctionalProperty` + `owl:InverseFunctionalProperty`.
An N:M relationship's own properties (a join table's non-key columns) come back as
`attributeColumns` in the physical mapping only: OWL has no place for their conceptual
types, so the imported relationship's `properties` is empty.

Sources: `postgresql`, `mysql`, `sqlserver`, `snowflake`, `duckdb`, `sqlite`, `databricks`, `csv`,
plus two **data-catalog** sources (see `docs/DESIGN.md` §9.3.1): `dbt` (a dbt
`manifest.json` — tests/contracts → constraints + FKs) and `osi` (an Open Semantic
Interchange / Apache Ossie model, current or older layout — datasets/fields/primary_key/
unique_keys → tables + constraints, `relationships` → FKs; tables and columns take their
**physical** names from `source` and field expressions, keeping the model's business names
in `extra['osiName']`; Ossie's logical `datatype` maps to a type, and without one types
degrade to `temporal` for `is_time` fields and `string` otherwise). The `osi` source needs
PyYAML: `pip install 'relational-schema-analyzer[osi]'`.

**CSV NULL markers and type inference (next minor release).** For CSV sources the
default `\N` marker is interpreted as NULL during introspection, row reads and
foreign-key sampling. To replace it, repeat `--null-value MARKER` on the CLI or
provide `source_params.null_values` (string or list, with an empty list keeping
`\N` literal). Type inference now scans the whole file, rather than just the
first rows; this costs additional reading and can change inferred types and
schema fingerprints. Key and enum detection still uses a bounded sample. A
column of zero-padded numbers (e.g. `00123`) and NULL can now be inferred as
integer, as it already could with empty fields; typed streams return `123`.
An `id` containing a NULL marker in the key sample is no longer considered
unique and non-null for primary-key inference. CSV exports normalize configured
markers to empty fields while preserving the original non-NULL text.

**SQL Server permissions.** `SELECT` is enough for tables, columns, keys and indexes. To read
`CHECK` constraints and column defaults too, the login needs `VIEW DEFINITION`, which shows
definitions and gives no access to rows:

```sql
GRANT VIEW DEFINITION ON SCHEMA::dbo TO <user>;
```

Without it those constraints come back with an empty expression and no value list, those
defaults are missing, and the schema fingerprint differs from the one a fuller login gets. A
`mssql_definitions_hidden` warning in the log says when this happens.

**Declared-key overlay.** Some sources describe their tables faithfully and their *keys* not
at all — BigQuery's public datasets declare no primary or foreign keys, and AWS Glue, Hive
Metastore and Iceberg have no constraint vocabulary to declare them with. That is fatal
downstream, because FK inference anchors its candidate targets on declared primary keys: no
PKs means no relationships, and a conceptual schema of isolated entities. An overlay is where
the human who knows the keys writes them down:

```bash
relational-schema-analyzer analyze --source bigquery --url "$DSN" --overlay keys.overlay.json
```

```json
{
  "version": 1,
  "tables": {
    "events": { "primaryKey": ["GLOBALEVENTID"] },
    "eventmentions": {
      "foreignKeys": [
        { "columns": ["GLOBALEVENTID"],
          "references": { "table": "events", "columns": ["GLOBALEVENTID"] },
          "comment": "GDELT codebook: mentions reference their event" }
      ]
    }
  }
}
```

Three rules make it an artifact rather than a hack. **The catalog always wins** — an overlay
fills gaps and never overrides a constraint the source declared. **Overlay keys are labelled,
not laundered** — every FK carries `enforced=False` and an `overlay:`-prefixed constraint name,
and the bundle reports an `overlay_declared_keys` pattern, so a consumer can always tell
catalog-declared from human-declared from inferred. **A typo fails loudly** — unknown tables,
unknown columns and misspelled keys are errors, because an overlay that silently does nothing
is worse than none at all. `--overlay` works on every subcommand, with a live source or
`--from-snapshot`; YAML overlays need PyYAML. Tool-contract callers pass the same document
as `analysisOptions.keyOverlay`, and the MCP tools take it as `key_overlay`.

**Consumer metadata passthrough (0.2.0).** `Column` and `Table` carry an optional
`extra: dict` that the analyzer never reads or interprets — it only guarantees the
data survives serialization round-trips. This lets a consumer (e.g. `r2g`'s Phase-9
governance `classification`) adopt these types without losing its own per-column /
per-table metadata. `extra` is omitted from serialization when empty, so schema
dumps and `physicalSchemaFingerprint` values are byte-identical for schemas that
don't use it.

**MCP server** (optional, `pip install 'relational-schema-analyzer[mcp]'`) exposes the same
`snapshot` / `analyze` / `owl` / `r2rml` operations over the v1 tool contract:

```bash
relational-schema-analyzer-mcp                                   # stdio (local IDE)
relational-schema-analyzer-mcp --transport sse --host 0.0.0.0 --port 8000   # remote (set RSA_MCP_TOKEN)
```

## Why this exists

Most of the relational **introspection** layer already exists and is battle-tested inside
the `r2g` (relational-to-graph) project, but it is welded to ArangoDB ETL and cannot be
reused elsewhere. This repo extracts that core into a paradigm-neutral library and adds the
**conceptual / OWL layer** that `r2g` never had, conforming to the contract the ArangoDB
analyzer already publishes.

## License

Apache-2.0 — matching the surrounding Arango ecosystem libraries
(`arangodb-schema-analyzer`, `r2g`). See [`LICENSE`](LICENSE).
