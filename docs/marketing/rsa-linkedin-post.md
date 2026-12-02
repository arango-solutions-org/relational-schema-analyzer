Enterprise databases hide ontologies in plain sight.

Every primary key, foreign key and link table is a statement about the business: what the entities are and how they relate. relational-schema-analyzer (RSA) extracts that ontology from a relational database and maps it to the tables, columns and joins behind each entity and relationship.

Deterministic and LLM-optional: your agent brings the model, RSA brings the ontology. The same schema always gives the same ontology, and nothing about it is sent to a model provider.

The ontology and its mapping are a building block for agents:
→ Reasoning and querying: an agent reasons over Customers, Orders and Products, not 200 table definitions, and writes correct SQL from the mapping.
→ Semantic integration: each source gets an ontology mapped to its own tables, the foundation for federating queries across sources.
→ Graph virtualization: the R2RML mapping is written for engines such as Ontop, which answer graph queries against the live database with no data copied.
→ Graph materialization: r2g uses it to load a relational database into ArangoDB as a graph.

Schemas change, so ontologies drift. Every extraction is bitemporal: dated by when RSA read the schema and when the schema took that shape, with a fingerprint that shows whether anything really changed. A downstream store can keep versions of the ontology and mapping in step with the live database.

It reads PostgreSQL, MySQL, SQL Server, Snowflake, DuckDB, SQLite, Databricks, CSV, dbt and OSI, exports OWL and R2RML, and runs as an MCP server so agents can call it directly. Where a key isn't declared, RSA infers it, marks it as inferred, and says how sure it is.

Open source, Apache 2.0: pip install relational-schema-analyzer
github.com/arango-solutions-org/relational-schema-analyzer

#AgenticAI #Ontology #KnowledgeGraph #SemanticLayer #AIAgents #ArangoDB
