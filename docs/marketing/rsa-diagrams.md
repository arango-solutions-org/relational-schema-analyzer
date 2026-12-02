# Diagram specs for the RSA article and one-pager

One diagram serves both pieces. In the article it goes at the "[Diagram 1 goes here]" marker in "What the ontology is for". The one-pager uses the cut-down version below it.

## Diagram 1

**Title:** One extraction feeds agents, graphs and a versioned ontology

**Arrow key:** arrows show which way the ontology and mapping flow.
- Solid arrow `A --> B`: B gets it from A directly.
- Dashed arrow `A -.-> B`: B reads a file that A wrote.

```mermaid
flowchart LR
    subgraph src["Relational sources"]
        SQL[("PostgreSQL · MySQL · SQL Server<br/>Snowflake · DuckDB · SQLite<br/>Databricks · CSV")]
        CAT["dbt manifest · OSI file"]
    end

    RSA["relational-schema-analyzer<br/>reads keys and constraints<br/>rule-based, no LLM"]

    subgraph ext["What RSA extracts"]
        ONT["Ontology<br/>entities and relationships<br/>JSON · OWL"]
        MAP["Mapping<br/>tables, columns, joins<br/>JSON · R2RML"]
        TIME["Bitemporal stamps<br/>dates and fingerprint chain<br/>JSON"]
    end

    AGENT["AI agents<br/>bring their own model<br/>via MCP server or Python"]
    STORE["Ontology store (internal)<br/>versions every term<br/>with RSA's dates"]
    R2G["r2g<br/>materializes the graph"]
    ADB[("ArangoDB")]
    QUERY["arango-sparql · arango-cypher<br/>graph queries"]
    XDB["Cross-database queries<br/>(internal)"]
    ONTOP["Ontop<br/>graph queries over live SQL"]

    SQL --> RSA
    CAT --> RSA
    RSA --> ONT
    RSA --> MAP
    RSA --> TIME

    ext --> AGENT
    AGENT -->|"writes SQL from the mapping"| SQL

    ext --> STORE

    ext --> R2G
    R2G -->|loads data| ADB
    ADB --> QUERY
    R2G --> XDB

    MAP -.->|"R2RML file: intended use, not tested"| ONTOP
    ONTOP -->|queries| SQL
```

**Caption:** RSA extracts a database's ontology, its mapping and their dates once, by rules with no LLM, and each use starts from that: agents, a versioned ontology store, a materialized graph, and a virtual one.

**Must stay true if you redraw it:**
1. Only three things get RSA's output directly: agents (through the MCP server or Python), the ontology store, and r2g. Their arrows are solid.
2. arango-sparql and arango-cypher have **no** arrow from RSA or its outputs. They query the graph r2g loaded. Their own mapping comes from arango-schema-analyzer reading ArangoDB, which this diagram leaves out.
3. The cross-database query project gets RSA's output through r2g, not directly.
4. The agent runs its own SQL. RSA only reads the database's catalog (and samples values when asked), and never runs the agent's queries.
5. RSA keeps no history. The ontology store keeps the versions: it versions every term it imports and stores RSA's dates on each one (arango-ontoextract, `source_time.py`).
6. The dates and fingerprints are only in the JSON output, not in the OWL or R2RML files. Keep "JSON" alone on the stamps box.
7. The Ontop path never touches ArangoDB. It's the use RSA's README describes, but nobody has run RSA's R2RML through Ontop. Keep it dashed and labelled, or drop it until it's tested.
8. CSI is left out. If you add it, r2g writes it, not RSA.
9. Every output in the diagram comes from rules, with no LLM, so keep "rule-based, no LLM" on the RSA box. The optional LLM naming pass is left out on purpose. If you add it, show it as optional and Python-only, never on the MCP or agent path, because the CLI and MCP server never call an LLM.

## Diagram 1, one-pager version

Same title and caption. It shows the four uses without the ArangoDB detail.

```mermaid
flowchart LR
    SQL[("Relational database")]
    RSA["relational-schema-analyzer<br/>rule-based, no LLM"]

    subgraph ext["What RSA extracts"]
        ONT["Ontology<br/>OWL"]
        MAP["Mapping<br/>R2RML"]
        TIME["Bitemporal stamps"]
    end

    AGENT["AI agents<br/>bring their own model"]
    STORE["Versioned ontology store"]
    R2G["Graph materialization<br/>r2g → ArangoDB"]
    ONTOP["Graph virtualization<br/>Ontop, not yet tested"]

    SQL --> RSA
    RSA --> ONT
    RSA --> MAP
    RSA --> TIME
    ext --> AGENT
    ext --> STORE
    ext --> R2G
    MAP -.-> ONTOP
```

The rules above still apply. Keep the Ontop arrow dashed and its "not yet tested" label.

## Optional diagram 2 (article only)

If you want a picture for the runs in "Extracting one": three columns, CSV / PostgreSQL with keys / CSV with a decoy and value checks. Each column shows the entities found, the relationships, the confidence and the review flag. Use the numbers from the article as they stand (0.64 + review / 0.9 + no review / three real keys at 1.00, decoy rejected). Don't add a column for an LLM run, because no LLM was run.
