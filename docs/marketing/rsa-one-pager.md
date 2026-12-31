# relational-schema-analyzer (RSA)

**Enterprise databases hide ontologies in plain sight.** Every primary key, foreign key and link table is a statement about the business: what the entities are and how they relate. RSA extracts that ontology from a relational database and maps it to the tables, columns and joins behind each entity and relationship. Agents reason over the ontology and query through the mapping.

Open source (Apache 2.0) · Python · `pip install relational-schema-analyzer`

## What it extracts

- **The ontology:** entities, their properties, and relationships marked one-to-one, one-to-many or many-to-many. It has no SQL in it and is small enough for a prompt. Exports to OWL.
- **The mapping:** each entity and relationship tied to its table, columns and join path. Exports to R2RML.
- **An account of the gaps:** a confidence score, a review flag and plain-language assumptions. Where a key isn't declared, RSA infers it from column names and marks it as inferred.
- **An overlay file** for keys the source doesn't declare (a CSV export, BigQuery). RSA uses them and marks them as yours, not the database's.

**Deterministic and LLM-optional.** The extraction is rule-based, so the same schema always gives the same ontology, and nothing about it is sent to a model provider. Your agent brings the model; RSA brings the ontology. An optional LLM pass in Python improves names, with OpenAI, Anthropic, OpenRouter, or any model you plug in through a provider object.

## Kept in step with the database

Every extraction is bitemporal: dated by when RSA read the schema and when the schema took its current shape. A fingerprint of the structure shows whether anything really changed since the last run, and each run records its predecessor's fingerprint, so versions form a chain. RSA keeps no history itself. A downstream store keeps the versions of the ontology and mapping.

## What it's for

- **Agents:** an MCP server lets an agent extract a database's ontology before it queries it.
- **Semantic integration:** each source gets an ontology mapped to its own tables, the foundation for federating queries across sources.
- **Graph virtualization:** the R2RML mapping is written for engines such as Ontop, which answer graph queries against the live database with no data copied.
- **Graph materialization:** r2g uses RSA to load a relational database into ArangoDB as a graph.

Sources: PostgreSQL, MySQL, SQL Server, Snowflake, DuckDB, SQLite, Databricks, CSV, plus dbt project files and OSI model files.

## Where it's used

| Project | What it uses RSA for | Direct or indirect |
|---|---|---|
| r2g | Extracts the source's ontology before copying the data into ArangoDB as a graph | Direct |
| arango-sparql | Translates SPARQL for ArangoDB. Can read a mapping file r2g writes from RSA's extraction | Indirect, through r2g |
| arango-cypher | Translates Cypher for ArangoDB, on data r2g has loaded | Indirect, through r2g |
| arango-schema-analyzer | RSA's counterpart for ArangoDB. Shares RSA's key detection and output format | Shared code |
| Internal ArangoDB projects | An ontology store that versions every term with RSA's dates (direct), and queries across databases (through r2g) | Both |

## Limits today

`analyze` finds an undeclared key only when the column's name points at the target table, and doesn't yet pass comments or CHECK lists to its output (issues #114 and #41). RSA doesn't merge ontologies from different sources. Pre-1.0: pin a version.

## Get started

```bash
pip install "relational-schema-analyzer[postgres]"
relational-schema-analyzer analyze --source postgresql --url "$DSN" --pretty   # $DSN: your connection string
relational-schema-analyzer-mcp     # after: pip install "relational-schema-analyzer[mcp]"
```

## Links

- Code: github.com/arango-solutions-org/relational-schema-analyzer
- Package: pypi.org/project/relational-schema-analyzer
- r2g: github.com/arango-solutions-org/r2g-arango
