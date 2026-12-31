# Enterprise databases hide ontologies in plain sight

### relational-schema-analyzer extracts the ontology a relational database already declares, maps it to the tables behind it, and records when it changed. Agents can reason over the ontology and query through the mapping.

Every primary key, foreign key and link table in a relational database is a statement about the business: what the entities are, how each one is identified, and how they relate. Taken together, those statements are an ontology. Nobody wrote it down as one, but it's there, enforced by the database.

relational-schema-analyzer (RSA) extracts it. It reads a database's keys and constraints and returns two things: a conceptual schema of the business entities and their relationships, and a mapping from each entity and relationship to the tables, columns and joins that hold it. An agent reasons over the first and writes queries from the second.

RSA is LLM-optional. The extraction is rule-based, so the same schema always gives the same ontology, and nothing about the schema is sent to a model provider. Your agent brings the model; RSA brings the ontology.

Without that, an agent working from raw table definitions has to rediscover the ontology every time. On a 200-table database it has to decide which tables are business things and which only link two others, and which columns join. A wrong join still runs and returns rows, so nothing tells it the answer was wrong.

## Where the ontology is

Whoever designed the database put these in on purpose, and each one says something about the business:

- A primary key says how a thing is identified.
- A foreign key says one thing refers to another, and in which direction.
- A unique constraint on a foreign key turns a one-to-many relationship into a one-to-one.
- A table whose primary key is made of two foreign keys is a link table. `order_items(order_id, product_id)` records which products are in which orders. It's a many-to-many relationship, not a business thing of its own.
- A CHECK list such as `status IN ('pending', 'shipped', 'cancelled')` gives the allowed values of a property.
- A comment on a table or column is a definition the designer wrote down.

RSA reads these by querying each database's own system tables, the ones that describe its tables, columns and constraints. It then applies rules for what each pattern means. No LLM is involved in that pass. One gap in the current release: RSA reads comments and CHECK lists but doesn't yet pass them through to its output ([issue #41](https://github.com/arango-solutions-org/relational-schema-analyzer/issues/41)).

It reads PostgreSQL, MySQL, SQL Server, Snowflake, DuckDB, SQLite, Databricks and directories of CSV files. It can also read a dbt project's `manifest.json`, or a model file in the OSI (Open Semantic Interchange) format, in place of a live database. It's an Apache 2.0 Python package on PyPI.

## Extracting one: a small example, three ways

Here is a four-table shop: `customers`, `products`, `orders` and `order_items`. Everything below was run with RSA 0.20.0 installed from PyPI, and the CSV examples again on 0.20.1, with the same results.

The first run uses CSV files, the worst case. A CSV file has headers and rows, and declares no keys or constraints.

```bash
pip install "relational-schema-analyzer[csv]"
relational-schema-analyzer analyze --source csv --url ./shop --pretty
```

For CSV, RSA guesses a single-column primary key from the column name and from whether its values are unique, so `customers` gets `customer_id`. It then matched column names across tables (`orders.customer_id` to `customers.customer_id`, and so on) and found four entities and three relationships. It also scored its own answer:

```json
"confidence": 0.64,
"reviewRequired": true,
"assumptions": [
  "Table 'order_items' has no primary key; entity identity is unresolved.",
  "No foreign keys were declared; 3 relationship(s) were inferred from naming heuristics without checking the data (review)."
]
```

Each guessed relationship is marked `"inferred": true` and `"enforced": false`, meaning the database doesn't guarantee it. The key of `order_items` is two columns together, which the CSV guess doesn't look for. So RSA couldn't tell that `order_items` is a link table, reported `OrderItems` as an entity, and said why.

If you know keys that the source doesn't declare, you can write them down in an overlay file:

```json
{ "version": 1, "tables": { "order_items": {
    "primaryKey": ["order_id", "product_id"],
    "foreignKeys": [
      { "columns": ["order_id"],   "references": { "table": "orders",   "columns": ["order_id"] } },
      { "columns": ["product_id"], "references": { "table": "products", "columns": ["product_id"] } }
] } } }
```

```bash
relational-schema-analyzer analyze --source csv --url ./shop --overlay keys.overlay.json --pretty
```

With the overlay, `order_items` becomes the many-to-many relationship shown in the next run. The foreign keys matter here: with only the primary key in the overlay, RSA still reports `OrderItems` as an entity. RSA doesn't treat your keys as the database's own. They come back with `"enforced": false`, the assumptions say an overlay supplied them, and `reviewRequired` stays true. The same file works for sources such as BigQuery, which describe their tables but declare no keys.

The second run uses the same data in PostgreSQL, with the keys declared. `$DSN` below is your database connection string.

```bash
relational-schema-analyzer analyze --source postgresql --url "$DSN" --pretty
```

Now `order_items` stops being an entity and becomes a many-to-many relationship between orders and products, with `quantity` kept as a property of that relationship:

```json
"Orders_Products": {
  "style": "JOIN_TABLE",
  "joinTable": "order_items",
  "joinFromColumns": ["order_id"],
  "joinToColumns": ["product_id"],
  "attributeColumns": ["quantity"]
}
```

Confidence went to 0.9, `reviewRequired` to false, and the list of assumptions came back empty.

For the third run, I wanted to show how matching on names alone goes wrong. I added a `reviews.csv` to the CSV shop whose `product_id` column holds 900, 901 and 902, none of which are real products. On names alone, RSA accepts `reviews.product_id → products` at the same 0.85 as the real keys. Ask it to test each guess against the data, by measuring how many of the column's values exist in the table it points at:

```bash
relational-schema-analyzer analyze --source csv --url ./shop --sample-overlap --pretty
```

The decoy is gone, and the three real keys rose to 1.00. Each one now records what the data showed:

```json
"Orders_Customers": {
  "style": "FOREIGN_KEY",
  "inferred": true,
  "enforced": false,
  "method": "name_suffix",
  "evidence": [
    "name pattern 'customer_id' → customers.customer_id",
    "identical data_type 'integer'",
    "value overlap avg=1.00 (1 cols sampled)"
  ]
}
```

Overall confidence rose from 0.64 to 0.7, and the assumption now says the relationships were "checked against sampled values". The check takes up to 10,000 distinct values from the column being tested and compares them with the full key column of the table it points at. The code calls the result a statistical signal, not a proof. It's off by default because it queries the data, and every live source supports it. In Python, pass `value_sampler=create_value_sampler(...)` to `RelationalSchemaAnalyzer`. The MCP `analyze` tool takes `sample_foreign_key_overlap`.

## The ontology and its mapping

Each `analyze` run returns one JSON document in three parts:

- `conceptualSchema` is the ontology: the entities, their properties, and the relationships between them. It holds names and types, and no SQL, so it's small enough to give an agent.
- `physicalMapping` ties each entity and relationship to the exact table, columns and join path in the source database. This is what turns "orders for this customer" into correct SQL.
- `metadata`: confidence, `reviewRequired`, the patterns RSA detected, its assumptions, and the fingerprint and dates described in the next section.

Each relationship carries a cardinality: `1:1` (one to one), `1:N` (one to many) or `N:M` (many to many). RSA writes a relationship in the direction of the foreign key, from the table holding the key. So it writes `Orders → Customers` with `1:N`, because `orders.customer_id` points at a customer. Read that as one customer to many orders.

The same result exports to the two W3C standards for this. OWL carries the ontology, so tools that work with ontologies and knowledge graphs can read it. R2RML carries the mapping: it describes how SQL tables map onto a graph.

OWL also works in the other direction. If someone has curated an ontology by hand, with their own names for the concepts and each one pointed at the table and column that holds it, `import_owl_bundle` reads it into the same JSON as an extraction. It needs the `owl` extra: `pip install "relational-schema-analyzer[owl]"`. Exporting the shop to OWL and importing it back gives the same entities and relationships.

The rule-based pass doesn't rename anything. Table `orders` becomes entity `Orders`, and the relationship is called `Orders_Products`. Better names are a job for the optional LLM pass, which you turn on from Python with `llm_provider="openai"`, `"anthropic"` or `"openrouter"`, and a model of your choice. You can also pass your own provider object, which needs only a `generate()` method, so any model can do the naming, including one you host. The CLI and the MCP server never call an LLM. According to the README, it adds to the baseline (better names, extra hints) and falls back to the baseline if it fails. I didn't run it for this article, so I'm not showing its output.

## Keeping the ontology in step with the database

Schemas change, so an extracted ontology drifts. RSA dates every extraction on two clocks, which makes it bitemporal: when RSA read the schema (transaction time), and when the schema took its current shape (valid time). It also records a fingerprint of the structure, so two runs can be compared without diffing them.

Give a run the previous run's output and RSA links the two. Here it is on a SQLite copy of the shop, run three times: once, again with nothing changed, and again after adding a `phone` column to `customers`:

```bash
relational-schema-analyzer analyze --source sqlite --url shop.db -o run1.json
relational-schema-analyzer analyze --source sqlite --url shop.db --prior-run run1.json -o run2.json
# ALTER TABLE customers ADD COLUMN phone TEXT;
relational-schema-analyzer analyze --source sqlite --url shop.db --prior-run run2.json -o run3.json
```

The first run has nothing to compare with, so its valid time is the moment it looked, labelled `"observed"`. The second run's `metadata`, with the fingerprints shortened:

```json
"physicalSchemaFingerprint": "sha256-a38c0fba…",
"transactionTime": "2026-12-26T15:15:06.633487+00:00",
"validTime": { "from": "2026-12-26T15:15:04.504559+00:00" },
"validTimeSource": "fingerprint-continuity",
"predecessorFingerprint": "sha256-a38c0fba…"
```

It found the same fingerprint, so it carried the first run's date forward and said why. The third run, after the `ALTER`:

```json
"physicalSchemaFingerprint": "sha256-bb27e0a2…",
"transactionTime": "2026-12-26T15:15:08.762027+00:00",
"validTime": { "from": "2026-12-26T15:15:08.762027+00:00" },
"validTimeSource": "observed",
"predecessorFingerprint": "sha256-a38c0fba…"
```

A new fingerprint starts a new version. SQLite keeps no date for schema changes, so the version is dated when RSA saw it. Each run records its predecessor's fingerprint, so the versions form a chain.

The fingerprint does more than detect changes. The databases disagree about what "last altered" means. Snowflake's date also moves when rows are inserted, MySQL's doesn't move on `ALTER`, and PostgreSQL keeps no such date at all, though RSA can read one from a log of schema changes if you install a trigger that writes it. RSA believes a database's date only when the fingerprint shows the structure really changed, and every date comes with its source so it can be audited.

RSA itself keeps no history. It records the dates and fingerprints, and a downstream store keeps the versions of the ontology and mapping. The dates and fingerprint are in the JSON output's `metadata`, not in the OWL or R2RML files.

## What the ontology is for

The ontology and its mapping are a building block. Here is where they go.

[Diagram 1 goes here: "One extraction feeds agents, graphs and a versioned ontology". See the diagram notes.]

**Versioned ontologies.** An internal ArangoDB ontology store calls RSA directly. It versions every term it imports, and keeps RSA's dates on each one, so it can say both when the store recorded a term and when that design took effect in the database.

**Agents.** RSA runs as an MCP server, so an agent can extract the ontology of a database before it queries it, then reason over entities and relationships and write SQL from the mapping.

**Graph materialization.** RSA started inside r2g, a tool that copies a relational database into ArangoDB as a graph. If you haven't come across ArangoDB, it stores JSON documents and the links between them, so you can query your data as a graph. In r2g, entities become collections of documents, and foreign keys and link tables become links between them. The extraction was useful outside ArangoDB, so it moved into its own library, and r2g now depends on RSA to connect to the source, read its schema and infer its keys. It also uses RSA's OWL importer to start from a curated ontology.

**Graph query languages.** arango-sparql and arango-cypher translate SPARQL and Cypher, two standard graph query languages, into ArangoDB's own query language. Neither imports RSA, because they query ArangoDB and RSA describes SQL databases. Both get their picture of the data from arango-schema-analyzer, RSA's counterpart for ArangoDB:

- arango-sparql can also read a mapping file that r2g writes when it copies the data, and r2g builds that file starting from the ontology RSA extracted.
- arango-cypher works on data already in ArangoDB. After r2g has loaded it, arango-schema-analyzer reads the graph and gives arango-cypher its mapping.

RSA and arango-schema-analyzer share code. arango-schema-analyzer copied RSA's foreign-key detection and its dictionary of English nouns, and both produce the same `conceptualSchema` shape, so a tool that reads one can read the other.

**Graph virtualization.** RSA's R2RML export is meant for engines such as Ontop, an open-source engine that answers SPARQL by translating it into SQL against the live database, with no data copied. RSA's README describes that use, but I haven't run RSA's R2RML through Ontop for this article.

**Semantic integration across sources.** Each source gets its own ontology, mapped to its own tables, which is what a federated query layer builds on. RSA doesn't merge ontologies from different sources itself. An internal ArangoDB project that runs queries across several databases at once uses it this way, through r2g.

## Using it

For a first look, capture the schema once and work from the file:

```bash
pip install "relational-schema-analyzer[postgres,owl]"
relational-schema-analyzer snapshot --source postgresql --url "$DSN" -o physical.json
relational-schema-analyzer analyze  --from-snapshot physical.json --pretty
relational-schema-analyzer owl      --from-snapshot physical.json -o schema.ttl
relational-schema-analyzer r2rml    --from-snapshot physical.json -o mapping.ttl
```

The snapshot is plain JSON listing tables, columns, keys, constraints and comments. With it in a file you can re-run the extraction, compare two versions, or share it without touching the database again.

From Python:

```python
from relational_schema_analyzer import create_connector, RelationalSchemaAnalyzer

physical = create_connector("postgresql", dsn, schema_name="public").get_schema()
bundle = RelationalSchemaAnalyzer().analyze(physical).to_bundle()   # rules only, no LLM

for rel in bundle["conceptualSchema"]["relationships"]:
    print(rel["fromEntity"], rel["cardinality"], rel["toEntity"])
```

On the shop database that prints `Orders N:M Products` and `Orders 1:N Customers`, in the foreign-key direction described above.

For an agent, there's an MCP server:

```bash
pip install "relational-schema-analyzer[mcp]"
relational-schema-analyzer-mcp     # talks over standard input/output, for a local agent or IDE
```

Register that command with your MCP client. The agent gets `snapshot`, `analyze`, `owl` and `r2rml` as tools (named `relational_schema_analyzer_analyze` and so on), plus a general `run` tool that takes a full request. The `analyze` tool also takes an overlay (`key_overlay`) and the data check (`sample_foreign_key_overlap`). The server can also run over HTTP. The README covers the access token to set before you expose it.

## Limits

- `analyze` leaves out comments and CHECK lists ([issue #41](https://github.com/arango-solutions-org/relational-schema-analyzer/issues/41)).
- `analyze` finds undeclared foreign keys only when the column's name points at the target, as `customer_id` points at `customers`. A key named for its role, like `support_rep`, can be found from the values alone, but only by calling `infer_foreign_keys` from Python with `InferenceOptions(search_by_values=True)`, not through `analyze` yet ([issue #114](https://github.com/arango-solutions-org/relational-schema-analyzer/issues/114)).
- Names from the rule-based pass are mechanical.
- It's pre-1.0, so pin a version. The JSON contract is what the other projects depend on not to change.

## Try it

Run `relational-schema-analyzer analyze` against a database you know well. Compare the ontology with the data model you'd have drawn yourself, and look at what it marked for review.

- Code and docs: [github.com/arango-solutions-org/relational-schema-analyzer](https://github.com/arango-solutions-org/relational-schema-analyzer)
- Package: [pypi.org/project/relational-schema-analyzer](https://pypi.org/project/relational-schema-analyzer/)
- r2g: [github.com/arango-solutions-org/r2g-arango](https://github.com/arango-solutions-org/r2g-arango)
- arango-schema-analyzer: [github.com/arango-solutions-org/arango-schema-analyzer](https://github.com/arango-solutions-org/arango-schema-analyzer)

If RSA misreads your schema, please open an issue showing the shape of the tables.
