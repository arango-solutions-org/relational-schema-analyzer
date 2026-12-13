"""Programmatic v1 tool-contract entrypoint: ``run_tool(request) -> response``.

A single dict-in / dict-out function that drives the ``snapshot`` / ``analyze`` /
``owl`` / ``r2rml`` operations. It is the substrate the MCP server (and any
non-interactive tool caller) wraps, and it is fully testable without the ``mcp``
package.

Request shape (relational variant of the shared tool contract):

    {
      "contractVersion": "1",
      "requestId": "opt-id",
      "operation": "snapshot" | "analyze" | "owl" | "r2rml",
      "source": {                       # a live source to introspect ...
        "type": "postgresql|mysql|sqlserver|snowflake|duckdb|sqlite|databricks|csv",
        "url": "<connection string / DSN / path>",
        "schema": "public",             # optional namespace
        "params": { ... }               # optional source_params (e.g. csv delimiter)
      },
      "input": {
        "physical": { ... },            # ... OR a previously captured PhysicalSchema
        "previousAnalysis": { ... }     # optional: a previous run's bundle, enabling
                                        # bitemporal fingerprint-continuity (see below)
      },
      "analysisOptions": {
        "keyOverlay": { ... },          # optional: human-declared keys (see below)
        "sampleForeignKeyOverlap": true # optional: check inferred keys against the data
      },
      "owl": { "format": "turtle"|"jsonld", "iriBase": "...", "physIriBase": "..." },
      "r2rml": { "iriBase": "...", "dataIriBase": "...", "mappingIriBase": "..." }
    }

``r2rml`` always emits Turtle (R2RML has no other standard serialization); its
``iriBase`` should match the ``owl`` operation's so the mapping populates the
ontology that export declares.

``input.previousAnalysis`` is the contract-level equivalent of the CLI's ``--prior-run``,
and it matters more than it looks: RSA is stateless, so without a prior observation the
bitemporal resolver can only report ``observed`` or an ungated catalog date — the
``fingerprint-continuity`` half of DESIGN-ADDENDUM-bitemporal is unreachable. The consumers
that commissioned bitemporal stamping (AOE, the fabric's catalog builder) call RSA through
*this* entrypoint rather than the CLI, so leaving it out would have shipped the feature
working only for the one caller that did not ask for it.

The field name is deliberately **not** a new one: ``input.previousAnalysis`` is already
declared in the shared request contract (and ``input`` is ``additionalProperties: false``,
so a minted ``priorRun`` would have been rejected outright by any validating consumer).
Reusing it keeps RSA and ``arango-schema-analyzer`` converged on a field that predates both.

``analysisOptions.keyOverlay`` is the contract-level equivalent of the CLI's ``--overlay``:
an overlay document (the format in :mod:`.overlay`) supplying primary, foreign and unique
keys for a source whose catalog declares none. It is applied the same way to a live source
and to ``input.physical``. A bad overlay (an unknown table or column, an unknown key) fails
the request with ``INVALID_REQUEST``, never silently does nothing. It sits in
``analysisOptions`` because that is where arango-schema-analyzer's contract carries its own
curator declarations (``declaredReferences``); a different name, because ASA verifies those
against the database while an overlay is asserted, not verified (#71).

``analysisOptions.sampleForeignKeyOverlap`` checks each inferred foreign key against the
data with the source's value sampler (#42): overlap raises or lowers its confidence, and a
key whose values match nothing is dropped. Off by default, because it queries the source
(Snowflake's sampler is governed by a query budget). It needs a live ``source``: a captured
``input.physical`` has no rows to sample, so asking for both fails with ``INVALID_REQUEST``.
The name is arango-schema-analyzer's, for the same option.

Response envelope (aligned with the shared response contract):

    { "contractVersion": "1", "requestId": ..., "operation": ..., "ok": bool,
      "result": { ... } | "error": { "code": str, "message": str } }
"""

from __future__ import annotations

from typing import Any

from .analyzer import RelationalSchemaAnalyzer
from .fk_inference import create_value_sampler
from .bitemporal import PriorRun
from .owl_export import export_owl_jsonld, export_owl_turtle
from .pipeline import load_physical
from .r2rml_export import export_r2rml_turtle
from .types import PhysicalSchema

CONTRACT_VERSION = "1"
_OPERATIONS = ("snapshot", "analyze", "owl", "r2rml")


def _response(request: dict[str, Any], *, ok: bool, **extra: Any) -> dict[str, Any]:
    resp: dict[str, Any] = {
        "contractVersion": CONTRACT_VERSION,
        "operation": request.get("operation") if isinstance(request, dict) else None,
        "ok": ok,
    }
    if isinstance(request, dict) and request.get("requestId"):
        resp["requestId"] = request["requestId"]
    resp.update(extra)
    return resp


def _error(request: Any, code: str, message: str) -> dict[str, Any]:
    return _response(
        request if isinstance(request, dict) else {}, ok=False,
        error={"code": code, "message": message},
    )


def _load_physical(request: dict[str, Any]) -> PhysicalSchema:
    """Introspect a live source, or load a previously captured PhysicalSchema.

    Runs the pipeline the CLI runs too (``pipeline.py``), so a contract caller gets the
    same bitemporal stamp as a CLI caller. ``input.previousAnalysis`` gates it.
    """
    given = request.get("input") or {}
    previous = given.get("previousAnalysis") if isinstance(given, dict) else None
    prior = PriorRun.from_metadata(previous) if isinstance(previous, dict) else None
    options = request.get("analysisOptions")
    overlay = options.get("keyOverlay") if isinstance(options, dict) else None

    if isinstance(given, dict) and given.get("physical") is not None:
        captured = PhysicalSchema.model_validate(given["physical"])
        return load_physical(captured=captured, overlay=overlay, prior=prior)

    source = request.get("source")
    if not isinstance(source, dict) or not source.get("type") or not source.get("url"):
        raise ValueError("request needs 'input.physical' or 'source' with 'type' and 'url'")
    return load_physical(
        source_type=source["type"],
        url=source["url"],
        schema_name=source.get("schema", "public"),
        source_params=source.get("params"),
        overlay=overlay,
        prior=prior,
    )


def run_tool(request: dict[str, Any]) -> dict[str, Any]:
    """Execute one tool-contract operation and return the response envelope."""
    if not isinstance(request, dict):
        return _error(None, "INVALID_REQUEST", "request must be a JSON object")

    operation = request.get("operation")
    if operation not in _OPERATIONS:
        return _error(
            request, "INVALID_REQUEST",
            f"operation must be one of {', '.join(_OPERATIONS)}",
        )

    try:
        physical = _load_physical(request)
        sampler = _value_sampler(request) if operation != "snapshot" else None
    except ValueError as err:
        return _error(request, "INVALID_REQUEST", str(err))
    except Exception as err:  # noqa: BLE001 - surface source/connection failures cleanly
        return _error(request, "SOURCE_ERROR", str(err))

    try:
        return _run(request, operation, physical, sampler)
    finally:
        close = getattr(sampler, "close", None)
        if close is not None:
            close()


def _value_sampler(request: dict[str, Any]) -> Any:
    """The source's value sampler when ``analysisOptions.sampleForeignKeyOverlap`` asks."""
    options = request.get("analysisOptions")
    wanted = options.get("sampleForeignKeyOverlap") if isinstance(options, dict) else None
    if wanted is None or wanted is False:
        return None
    if wanted is not True:
        raise ValueError("analysisOptions.sampleForeignKeyOverlap must be true or false")
    given = request.get("input")
    source = request.get("source")
    if (isinstance(given, dict) and given.get("physical") is not None) or not isinstance(
        source, dict
    ):
        raise ValueError(
            "analysisOptions.sampleForeignKeyOverlap needs a live 'source' to sample; "
            "a captured input.physical has no rows"
        )
    sampler = create_value_sampler(
        source["type"],
        source["url"],
        pg_schema=source.get("schema", "public"),
        source_params=source.get("params"),
    )
    if sampler is None:
        raise ValueError(f"source type {source['type']!r} has no value sampler")
    return sampler


def _run(
    request: dict[str, Any], operation: str, physical: PhysicalSchema, sampler: Any
) -> dict[str, Any]:
    try:
        if operation == "snapshot":
            return _response(
                request, ok=True, result={"physical": physical.model_dump(mode="json")}
            )

        analysis = RelationalSchemaAnalyzer(value_sampler=sampler).analyze(physical)

        if operation == "analyze":
            return _response(request, ok=True, result={"analysis": analysis.to_bundle()})

        if operation == "r2rml":
            r2rml_opts = request.get("r2rml") or {}
            r2rml_kwargs = {}
            if r2rml_opts.get("iriBase"):
                r2rml_kwargs["base_iri"] = r2rml_opts["iriBase"]
            if r2rml_opts.get("dataIriBase"):
                r2rml_kwargs["data_iri"] = r2rml_opts["dataIriBase"]
            if r2rml_opts.get("mappingIriBase"):
                r2rml_kwargs["mapping_iri"] = r2rml_opts["mappingIriBase"]
            return _response(
                request,
                ok=True,
                result={
                    "r2rml": {
                        "format": "turtle",
                        "content": export_r2rml_turtle(analysis, **r2rml_kwargs),
                    }
                },
            )

        # operation == "owl"
        owl_opts = request.get("owl") or {}
        fmt = owl_opts.get("format", "turtle")
        kwargs = {}
        if owl_opts.get("iriBase"):
            kwargs["base_iri"] = owl_opts["iriBase"]
        if owl_opts.get("physIriBase"):
            kwargs["phys_iri"] = owl_opts["physIriBase"]
        content: Any
        if fmt == "jsonld":
            content = export_owl_jsonld(analysis, **kwargs)
        elif fmt == "turtle":
            content = export_owl_turtle(analysis, **kwargs)
        else:
            return _error(request, "INVALID_REQUEST", "owl.format must be turtle or jsonld")
        return _response(request, ok=True, result={"owl": {"format": fmt, "content": content}})
    except Exception as err:  # noqa: BLE001 - never let an operation crash the server
        return _error(request, "ANALYSIS_ERROR", str(err))
