"""``analyze`` can check inferred foreign keys against the data (#42).

Before this, ``analyze`` (CLI, Python and the tool contract the MCP server wraps) proposed
undeclared foreign keys from names only, although every live source has a value sampler.
The issue's reproduction is the fixture here: a CSV shop plus a decoy ``reviews.csv``
whose ``product_id`` values (900, 901, 902) match no product. By name it is a perfect
foreign key; by its values it is nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from relational_schema_analyzer import RelationalSchemaAnalyzer, create_connector
from relational_schema_analyzer.cli import main
from relational_schema_analyzer.fk_inference import create_value_sampler
from relational_schema_analyzer.mcp_server import _typed_request
from relational_schema_analyzer.tool import run_tool

_CONTRACT = Path(__file__).resolve().parent.parent / "docs" / "tool-contract" / "v1"

SHOP = {
    "customers.csv": "customer_id,name\n1,a\n2,b\n3,c\n",
    "products.csv": "product_id,title\n10,x\n11,y\n12,z\n",
    "orders.csv": "order_id,customer_id\n100,1\n101,2\n102,3\n",
    "order_items.csv": "item_id,order_id,product_id\n1,100,10\n2,101,11\n3,102,12\n",
    # The decoy: named like a key into products, holding values products never had.
    "reviews.csv": "review_id,product_id\n1,900\n2,901\n3,902\n",
}

DECOY = ("reviews", "products")


@pytest.fixture
def shop(tmp_path: Path) -> str:
    for name, content in SHOP.items():
        (tmp_path / name).write_text(content)
    return str(tmp_path)


def _inferred(bundle: dict) -> dict[tuple[str, str], dict]:
    return {
        (m["fromTable"], m["toTable"]): m
        for m in bundle["physicalMapping"]["relationships"].values()
        if m.get("inferred")
    }


class TestPython:
    def test_without_a_sampler_the_decoy_is_proposed_on_its_name(self, shop):
        physical = create_connector("csv", shop).get_schema()
        bundle = RelationalSchemaAnalyzer().analyze(physical).to_bundle()
        inferred = _inferred(bundle)
        assert DECOY in inferred
        assert inferred[DECOY]["method"] == "name_suffix"
        assert any("without checking the data" in a for a in bundle["metadata"]["assumptions"])

    def test_with_a_sampler_the_decoy_is_dropped_and_real_keys_carry_the_overlap(self, shop):
        physical = create_connector("csv", shop).get_schema()
        sampler = create_value_sampler("csv", shop)
        bundle = RelationalSchemaAnalyzer(value_sampler=sampler).analyze(physical).to_bundle()
        inferred = _inferred(bundle)
        assert DECOY not in inferred
        assert {("orders", "customers"), ("order_items", "orders"), ("order_items", "products")} <= set(inferred)
        for mapping in inferred.values():
            assert any(e.startswith("value overlap avg=1.00") for e in mapping["evidence"])
        assert any(
            "checked against sampled values" in a for a in bundle["metadata"]["assumptions"]
        )


class TestToolContract:
    def _request(self, shop: str, **options) -> dict:
        return {
            "contractVersion": "1",
            "operation": "analyze",
            "source": {"type": "csv", "url": shop},
            "analysisOptions": options,
        }

    def test_the_option_drops_the_decoy(self, shop):
        resp = run_tool(self._request(shop, sampleForeignKeyOverlap=True))
        assert resp["ok"], resp
        assert DECOY not in _inferred(resp["result"]["analysis"])

    def test_off_by_default(self, shop):
        resp = run_tool(self._request(shop))
        assert DECOY in _inferred(resp["result"]["analysis"])

    def test_a_captured_snapshot_cannot_be_sampled(self, shop):
        physical = create_connector("csv", shop).get_schema().model_dump(mode="json")
        req = self._request(shop, sampleForeignKeyOverlap=True)
        req["input"] = {"physical": physical}
        resp = run_tool(req)
        assert not resp["ok"] and resp["error"]["code"] == "INVALID_REQUEST"
        assert "no rows" in resp["error"]["message"]

    def test_only_a_boolean_is_accepted(self, shop):
        resp = run_tool(self._request(shop, sampleForeignKeyOverlap="yes"))
        assert not resp["ok"] and resp["error"]["code"] == "INVALID_REQUEST"

    def test_a_source_without_a_sampler_says_so(self, tmp_path):
        manifest = Path(__file__).parent / "fixtures" / "dbt" / "manifest.json"
        req = {
            "contractVersion": "1",
            "operation": "analyze",
            "source": {"type": "dbt", "url": str(manifest)},
            "analysisOptions": {"sampleForeignKeyOverlap": True},
        }
        resp = run_tool(req)
        assert not resp["ok"] and resp["error"]["code"] == "INVALID_REQUEST"
        assert "no value sampler" in resp["error"]["message"]

    def test_the_request_schema_accepts_the_option(self, shop):
        schema = json.loads((_CONTRACT / "request.schema.json").read_text())
        Draft202012Validator(schema).validate(self._request(shop, sampleForeignKeyOverlap=True))

    def test_the_mcp_tool_sends_it_as_the_contract_field(self):
        req = _typed_request("analyze", source={"type": "csv", "url": "x"},
                             sample_foreign_key_overlap=True)
        assert req["analysisOptions"] == {"sampleForeignKeyOverlap": True}
        assert "analysisOptions" not in _typed_request("analyze", source={"type": "csv", "url": "x"})


class TestCli:
    def test_sample_overlap_drops_the_decoy(self, shop, tmp_path):
        out = tmp_path / "bundle.json"
        assert main(["analyze", "--source", "csv", "--url", shop, "--sample-overlap",
                     "-o", str(out)]) == 0
        assert DECOY not in _inferred(json.loads(out.read_text()))

    def test_sample_overlap_needs_a_live_source(self, shop, tmp_path):
        snap = tmp_path / "physical.json"
        assert main(["snapshot", "--source", "csv", "--url", shop, "-o", str(snap)]) == 0
        with pytest.raises(SystemExit, match="needs --source and --url"):
            main(["analyze", "--from-snapshot", str(snap), "--sample-overlap"])
