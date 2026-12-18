from __future__ import annotations

from pathlib import Path

import pytest

from relational_schema_analyzer.fk_inference import (
    CsvValueSampler,
    DatabricksValueSampler,
    InferenceOptions,
    InferredForeignKey,
    MySQLValueSampler,
    PostgresValueSampler,
    SQLServerValueSampler,
    create_value_sampler,
    infer_foreign_keys,
)
from relational_schema_analyzer.types import Column, ForeignKey, Schema, Table

_FIXTURES = Path(__file__).resolve().parent / "fixtures"

# ── Helpers ─────────────────────────────────────────────────────────


def _tbl(name: str, cols: list[tuple[str, str, bool, bool]], pk: list[str] | None = None,
         fks: list[ForeignKey] | None = None) -> Table:
    """`cols` entries: (name, data_type, is_nullable, is_primary_key)."""
    return Table(
        name=name,
        columns=[
            Column(name=n, data_type=t, is_nullable=nul, is_primary_key=pkf)
            for (n, t, nul, pkf) in cols
        ],
        primary_key=pk or [],
        foreign_keys=fks or [],
    )


def _schema(*tables: Table) -> Schema:
    return Schema(tables={t.name: t for t in tables})


# ── Name-based inference ────────────────────────────────────────────


class TestNameHeuristic:
    def test_single_column_user_id_points_to_users_id(self):
        s = _schema(
            _tbl("users", [("id", "integer", False, True), ("name", "text", True, False)], pk=["id"]),
            _tbl("orders", [("id", "integer", False, True), ("user_id", "integer", False, False)], pk=["id"]),
        )
        out = infer_foreign_keys(s)
        assert len(out) == 1
        c = out[0]
        assert c.table == "orders"
        assert c.columns == ["user_id"]
        assert c.foreign_table == "users"
        assert c.foreign_columns == ["id"]
        assert c.method == "name_suffix"
        assert c.confidence >= 0.75

    def test_plural_and_singular_table_names_both_match(self):
        s_plural = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl("orders", [("id", "integer", False, True), ("user_id", "integer", False, False)], pk=["id"]),
        )
        s_singular = _schema(
            _tbl("user", [("id", "integer", False, True)], pk=["id"]),
            _tbl("orders", [("id", "integer", False, True), ("user_id", "integer", False, False)], pk=["id"]),
        )
        out1 = infer_foreign_keys(s_plural)
        out2 = infer_foreign_keys(s_singular)
        assert any(c.foreign_table == "users" for c in out1)
        assert any(c.foreign_table == "user" for c in out2)

    def test_declared_fk_suppresses_suggestion_for_that_column(self):
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "orders",
                [("id", "integer", False, True), ("user_id", "integer", False, False)],
                pk=["id"],
                fks=[ForeignKey(columns=["user_id"], foreign_table="users", foreign_columns=["id"])],
            ),
        )
        out = infer_foreign_keys(s)
        assert out == []

    def test_type_incompatibility_rejects_candidate(self):
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "flags",
                [("id", "integer", False, True), ("user_id", "boolean", False, False)],
                pk=["id"],
            ),
        )
        out = infer_foreign_keys(s)
        assert out == []

    def test_integer_and_float_are_considered_compatible(self):
        # Snowflake NUMBER(38,0) ends up as "number" → float in the map,
        # but joining against integer PKs is a very real workflow.
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "orders",
                [("id", "integer", False, True), ("user_id", "number", False, False)],
                pk=["id"],
            ),
        )
        out = infer_foreign_keys(s)
        assert any(c.columns == ["user_id"] for c in out)

    def test_bare_id_column_does_not_match_random_pks(self):
        # Direct pk_name_match should skip generic names like `id`.
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl("sessions", [("id", "integer", False, True)], pk=["id"]),
        )
        out = infer_foreign_keys(s)
        assert out == []

    def test_non_generic_pk_name_triggers_direct_match(self):
        s = _schema(
            _tbl("products", [("sku", "text", False, True), ("name", "text", True, False)], pk=["sku"]),
            _tbl(
                "line_items",
                [("id", "integer", False, True), ("sku", "text", False, False)],
                pk=["id"],
            ),
        )
        out = infer_foreign_keys(s)
        match = [c for c in out if c.foreign_table == "products" and c.columns == ["sku"]]
        assert len(match) == 1
        assert match[0].method in ("pk_name_match", "name_suffix")

    def test_no_underscore_id_gets_lower_confidence(self):
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "orders",
                [("id", "integer", False, True), ("userid", "integer", False, False)],
                pk=["id"],
            ),
        )
        out = infer_foreign_keys(s, options=InferenceOptions(min_confidence=0.3))
        # The "userid" → "users.id" suggestion should exist but be scored
        # below the clean "_id" form.
        assert any(c.columns == ["userid"] for c in out)
        conf = next(c for c in out if c.columns == ["userid"]).confidence
        assert conf < 0.6

    def test_min_confidence_filters_weak_candidates(self):
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "orders",
                [("id", "integer", False, True), ("userid", "integer", False, False)],
                pk=["id"],
            ),
        )
        strict = infer_foreign_keys(s, options=InferenceOptions(min_confidence=0.9))
        assert strict == []

    def test_nullable_target_with_non_nullable_source_is_penalized(self):
        s = _schema(
            _tbl("users", [("id", "integer", True, True)], pk=["id"]),  # nullable PK (weird!)
            _tbl(
                "orders",
                [("id", "integer", False, True), ("user_id", "integer", False, False)],
                pk=["id"],
            ),
        )
        out = infer_foreign_keys(s)
        conf = next(c for c in out if c.columns == ["user_id"]).confidence
        assert conf < 0.8

    def test_results_are_sorted_by_confidence_desc(self):
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl("customers", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "orders",
                [
                    ("id", "integer", False, True),
                    ("user_id", "integer", False, False),
                    ("customerid", "integer", False, False),
                ],
                pk=["id"],
            ),
        )
        out = infer_foreign_keys(s, options=InferenceOptions(min_confidence=0.3))
        confs = [c.confidence for c in out]
        assert confs == sorted(confs, reverse=True)


# ── Candidate-key targets (surrogate PK + natural key) ─────────────


def _pairs(out: list[InferredForeignKey]) -> set[tuple[str, str, str, str]]:
    return {(c.table, c.columns[0], c.foreign_table, c.foreign_columns[0]) for c in out}


_INT_PK = ("id", "integer", False, True)


class TestPrefixedTableNames:
    """Targets whose table name carries a role or copy prefix (#79).

    Before this, ``fact_sales.customer_id`` found nothing in a schema whose customer
    table is ``dim_customer``: name matching required the whole table name.
    """

    def test_star_schema_dimension_is_found(self):
        s = _schema(
            _tbl("dim_customer", [("customer_key", "integer", False, True)], pk=["customer_key"]),
            _tbl("fact_sales", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        )
        out = infer_foreign_keys(s)
        assert _pairs(out) == {("fact_sales", "customer_id", "dim_customer", "customer_key")}
        assert "table-name prefix 'dim_'" in out[0].evidence[0]

    def test_prefix_match_scores_below_the_same_exact_match(self):
        exact = infer_foreign_keys(_schema(
            _tbl("customers", [_INT_PK], pk=["id"]),
            _tbl("orders", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        ))
        prefixed = infer_foreign_keys(_schema(
            _tbl("dim_customers", [_INT_PK], pk=["id"]),
            _tbl("orders", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        ))
        assert prefixed[0].confidence == pytest.approx(exact[0].confidence - 0.1)

    def test_a_copy_refers_within_itself(self):
        # OLD_ROOMS.hotel_id means OLD_HOTELS, never NEW_HOTELS. Upper case on purpose:
        # migrated warehouses are where these copies live.
        s = _schema(
            _tbl("OLD_HOTELS", [_INT_PK], pk=["id"]),
            _tbl("NEW_HOTELS", [_INT_PK], pk=["id"]),
            _tbl("OLD_ROOMS", [_INT_PK, ("hotel_id", "integer", False, False)], pk=["id"]),
            _tbl("NEW_ROOMS", [_INT_PK, ("hotel_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {
            ("OLD_ROOMS", "hotel_id", "OLD_HOTELS", "id"),
            ("NEW_ROOMS", "hotel_id", "NEW_HOTELS", "id"),
        }

    def test_numbered_copies_are_prefixes_too(self):
        s = _schema(
            _tbl("v1_hotels", [_INT_PK], pk=["id"]),
            _tbl("v2_hotels", [_INT_PK], pk=["id"]),
            _tbl("v2_rooms", [_INT_PK, ("hotel_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("v2_rooms", "hotel_id", "v2_hotels", "id")}

    def test_an_unprefixed_source_gets_every_copy_since_nothing_says_which(self):
        s = _schema(
            _tbl("old_hotels", [_INT_PK], pk=["id"]),
            _tbl("new_hotels", [_INT_PK], pk=["id"]),
            _tbl("bookings", [_INT_PK, ("hotel_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {
            ("bookings", "hotel_id", "old_hotels", "id"),
            ("bookings", "hotel_id", "new_hotels", "id"),
        }

    def test_a_fact_table_means_the_dimension_not_the_staging_copy(self):
        # dbt's default layout: staging and mart models in one schema. A staging model
        # still refers within its own layer.
        s = _schema(
            _tbl("dim_customer", [_INT_PK], pk=["id"]),
            _tbl("stg_customer", [_INT_PK], pk=["id"]),
            _tbl("fact_sales", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
            _tbl("stg_orders", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {
            ("fact_sales", "customer_id", "dim_customer", "id"),
            ("stg_orders", "customer_id", "stg_customer", "id"),
        }

    def test_a_copy_without_its_own_twin_uses_the_one_there_is(self):
        # old_rooms has no old_hotels, so new_hotels is the only hotels table.
        s = _schema(
            _tbl("new_hotels", [_INT_PK], pk=["id"]),
            _tbl("old_rooms", [_INT_PK, ("hotel_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("old_rooms", "hotel_id", "new_hotels", "id")}

    def test_an_exact_name_still_wins_over_a_prefixed_one(self):
        # Existing answers must not change: with `customers` present, `stg_customers`
        # is not proposed at all.
        s = _schema(
            _tbl("customers", [_INT_PK], pk=["id"]),
            _tbl("stg_customers", [_INT_PK], pk=["id"]),
            _tbl("orders", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("orders", "customer_id", "customers", "id")}

    def test_an_ordinary_first_word_is_not_a_prefix(self):
        # `order_products` is not an `order_` copy of `products`.
        s = _schema(
            _tbl("order_products", [_INT_PK], pk=["id"]),
            _tbl("order_items", [_INT_PK, ("product_id", "integer", False, False)], pk=["id"]),
        )
        assert infer_foreign_keys(s) == []

    def test_type_check_still_applies_to_a_prefixed_target(self):
        s = _schema(
            _tbl("dim_customer", [("customer_key", "text", False, True)], pk=["customer_key"]),
            _tbl("fact_sales", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        )
        assert infer_foreign_keys(s) == []

    # camelCase / PascalCase prefixes, as legacy SQL Server and Access schemas write them (#83).

    @pytest.mark.parametrize(
        "target, source, column",
        [
            ("tblCustomer", "tblOrders", "customer_id"),
            ("dimCustomer", "factSales", "customer_id"),
            ("DimCustomer", "FactSales", "customer_id"),
            # Split after `dim`, not at the last capital.
            ("dimCustomerAccount", "factSales", "customer_account_id"),
        ],
    )
    def test_camel_case_prefixes_are_recognised(self, target, source, column):
        s = _schema(
            _tbl(target, [_INT_PK], pk=["id"]),
            _tbl(source, [_INT_PK, (column, "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {(source, column, target, "id")}

    def test_a_pascal_case_version_prefix_splits_at_its_digit(self):
        # `V2` holds no lower-case letter, but the digit already ends it.
        s = _schema(
            _tbl("V1Hotels", [_INT_PK], pk=["id"]),
            _tbl("V2Hotels", [_INT_PK], pk=["id"]),
            _tbl("V2Rooms", [_INT_PK, ("hotel_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("V2Rooms", "hotel_id", "V2Hotels", "id")}

    @pytest.mark.parametrize("name", ["newsItems", "NEWSLETTERS", "dimension", "Newcomers", "OLDHotels", "tblx"])
    def test_names_that_only_start_like_a_prefix_are_not_split(self, name):
        from relational_schema_analyzer.fk_inference import _table_name_prefix

        assert _table_name_prefix(name) is None

    def test_camel_case_copies_stay_in_their_own_copy(self):
        # The copy rule (#81) reads the same prefixes, so camelCase copies count there too.
        s = _schema(
            _keyed("oldRental", "rental_id"),
            _keyed("newRental", "rental_id"),
            _tbl("oldPayment", [_INT_PK, ("rental_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("oldPayment", "rental_id", "oldRental", "rental_id")}


class TestPascalCaseExactNames:
    """A multi-word PascalCase table matches a snake_case column by exact name (#88).

    `customer_account` used to be compared only with `customeraccount`, so SQL Server,
    MySQL and quoted Snowflake tables such as `CustomerAccount` were never found.
    """

    @pytest.mark.parametrize(
        "table, column",
        [
            ("CustomerAccount", "customer_account_id"),
            ("OrderLine", "order_line_id"),
            ("customerAccount", "customer_account_id"),
            ("OrderLines", "order_line_id"),  # plural, as for snake_case names
        ],
    )
    def test_a_multi_word_pascal_case_table_is_found(self, table, column):
        s = _schema(
            _tbl(table, [_INT_PK], pk=["id"]),
            _tbl("Orders", [_INT_PK, (column, "integer", False, False)], pk=["id"]),
        )
        out = infer_foreign_keys(s)
        assert _pairs(out) == {("Orders", column, table, "id")}
        assert "prefix" not in out[0].evidence[0]  # an exact match: no penalty

    @pytest.mark.parametrize("table", ["customers", "CUSTOMERS", "Customers"])
    def test_names_without_a_case_boundary_match_as_before(self, table):
        s = _schema(
            _tbl(table, [_INT_PK], pk=["id"]),
            _tbl("orders", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("orders", "customer_id", table, "id")}

    def test_a_pascal_case_column_still_matches_through_the_lower_cased_name(self):
        # `CustomerAccountID` is lower-cased before it is split, so it needs the table's
        # `customeraccount` form; the snake_case form alone would lose this match.
        s = _schema(
            _tbl("CustomerAccount", [_INT_PK], pk=["id"]),
            _tbl("Orders", [_INT_PK, ("CustomerAccountID", "integer", False, False)], pk=["id"]),
        )
        assert ("Orders", "CustomerAccountID", "CustomerAccount", "id") in _pairs(infer_foreign_keys(s))

    def test_the_exact_pascal_case_table_outranks_a_prefixed_one(self):
        # The one answer #88 changes: before, `dim_customer_account` was the only match.
        s = _schema(
            _tbl("CustomerAccount", [_INT_PK], pk=["id"]),
            _tbl("dim_customer_account", [_INT_PK], pk=["id"]),
            _tbl("Orders", [_INT_PK, ("customer_account_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("Orders", "customer_account_id", "CustomerAccount", "id")}

    def test_an_acronym_stays_one_word(self):
        # `SKUItem` has no lower-case letter before `I`, so it reads as `skuitem`, not
        # `sku_item`. The same known limit as #83's prefixes.
        from relational_schema_analyzer.fk_inference import _exact_name_forms

        assert _exact_name_forms("SKUItem") == frozenset({"skuitem"})


class TestPascalCaseColumns:
    """A camelCase or PascalCase column is read with its case boundaries as underscores (#91).

    `CustomerAccountID` lower-cased is `customeraccountid`, whose prefix never equals
    `customer_account`, so the SQL Server norm missed snake_case tables. It now reads as
    `customer_account_id` and scores like it, as arango-schema-analyzer scores them.
    """

    @pytest.mark.parametrize(
        "table, column",
        [
            ("customer_account", "CustomerAccountID"),
            ("order_line", "OrderLineId"),
            ("customer_account", "customerAccountId"),
            ("CustomerAccount", "CustomerAccountID"),
        ],
    )
    def test_a_multi_word_pascal_case_column_finds_its_table(self, table, column):
        s = _schema(
            _tbl(table, [_INT_PK], pk=["id"]),
            _tbl("orders", [_INT_PK, (column, "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("orders", column, table, "id")}

    def test_a_pascal_case_column_scores_like_its_snake_case_twin(self):
        def score(column: str) -> tuple[str, float]:
            s = _schema(
                _tbl("customer", [_INT_PK], pk=["id"]),
                _tbl("orders", [_INT_PK, (column, "integer", False, False)], pk=["id"]),
            )
            (c,) = infer_foreign_keys(s)
            return c.method, c.confidence

        assert score("CustomerID") == score("customer_id") == ("name_suffix", pytest.approx(0.85))

    def test_a_table_named_without_separators_is_still_found(self):
        # The lower-cased reading still runs, at its old weak score.
        s = _schema(
            _tbl("customeraccount", [_INT_PK], pk=["id"]),
            _tbl("orders", [_INT_PK, ("CustomerAccountID", "integer", False, False)], pk=["id"]),
        )
        (c,) = infer_foreign_keys(s)
        assert (c.foreign_table, c.method) == ("customeraccount", "name_no_underscore")

    def test_one_target_never_takes_two_of_the_columns_slots(self):
        # Both readings find `CustomerAccount`; only the lower-cased one finds
        # `customeraccount`. Its score ties with the lower-cased duplicate, so without
        # the guard the duplicate would take the last slot and push it out.
        s = _schema(
            _tbl("CustomerAccount", [_INT_PK], pk=["id"]),
            _tbl("customeraccount", [_INT_PK], pk=["id"]),
            _tbl("orders", [_INT_PK, ("CustomerAccountID", "integer", False, False)], pk=["id"]),
        )
        out = infer_foreign_keys(s, options=InferenceOptions(max_candidates_per_column=2))
        assert {c.foreign_table for c in out} == {"CustomerAccount", "customeraccount"}

    def test_a_pascal_case_column_matches_a_named_key(self):
        # The `{prefix}_{key}` pattern now applies too: `StatusCode` reads as
        # `status_code` and finds `status.code`, as `status_code` does (PR #92 review).
        # Columns that only look like it (`OrderDate`, `CreatedBy`, `IsActive`) need a
        # table and key of those names, so they still find nothing here.
        s = _schema(
            _tbl("status", [("code", "text", False, True)], pk=["code"]),
            _tbl(
                "orders",
                [_INT_PK, ("StatusCode", "text", False, False), ("OrderDate", "date", True, False),
                 ("CreatedBy", "text", True, False), ("IsActive", "boolean", True, False)],
                pk=["id"],
            ),
        )
        assert _pairs(infer_foreign_keys(s)) == {("orders", "StatusCode", "status", "code")}

    def test_a_snake_case_column_is_matched_exactly_as_before(self):
        s = _schema(
            _tbl("customers", [_INT_PK], pk=["id"]),
            _tbl("orders", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        )
        (c,) = infer_foreign_keys(s)
        assert (c.foreign_table, c.method, c.confidence) == ("customers", "name_suffix", pytest.approx(0.85))


def _text_keyed(name: str, key: str) -> Table:
    return _tbl(name, [(key, "text", False, True)], pk=[key])


def _with_text_column(name: str, column: str) -> Table:
    return _tbl(name, [_INT_PK, (column, "text", False, False)], pk=["id"])


class TestKeyNameCaseForms:
    """Matching a column to another table's key by name ignores camelCase (#93).

    `ProductSku` was compared as `productsku` with `product_sku`, so a PascalCase column
    and a snake_case key (or the reverse) never matched. arango-schema-analyzer, which
    strips separators before comparing, matched both.
    """

    @pytest.mark.parametrize(
        "key, column",
        [
            ("product_sku", "ProductSku"),
            ("ProductSku", "product_sku"),
            ("customer_code", "customerCode"),
        ],
    )
    def test_a_key_matches_across_case_styles(self, key, column):
        s = _schema(_text_keyed("products", key), _with_text_column("order_items", column))
        (c,) = infer_foreign_keys(s)
        assert (c.foreign_table, c.foreign_columns[0], c.method) == ("products", key, "pk_name_match")

    @pytest.mark.parametrize(
        "key, column",
        [("product_sku", "product_sku"), ("ProductSku", "ProductSku"), ("ProductSku", "productsku")],
    )
    def test_matches_that_already_worked_are_unchanged(self, key, column):
        s = _schema(_text_keyed("products", key), _with_text_column("order_items", column))
        (c,) = infer_foreign_keys(s)
        assert (c.foreign_table, c.method, c.confidence) == ("products", "pk_name_match", pytest.approx(0.65))

    def test_one_key_never_takes_two_of_the_columns_slots(self):
        # `ProductSku` finds `products.ProductSku` by both lookups and `skus.product_sku`
        # by the snake_case one only. Without the de-duplication, the repeat would take
        # the second slot and push `skus` out.
        s = _schema(
            _text_keyed("products", "ProductSku"),
            _text_keyed("skus", "product_sku"),
            _with_text_column("order_items", "ProductSku"),
        )
        out = infer_foreign_keys(s, options=InferenceOptions(max_candidates_per_column=2))
        assert {c.foreign_table for c in out} == {"products", "skus"}

    def test_a_new_form_never_repeats_a_name_match_and_pushes_out_another(self):
        # `user_id` finds `Users.UserId` by name; through the new `user_id` form it
        # would find it again by key name, tie `user_profile.user_id` at 0.65 and take
        # the column's third slot (PR #94 review). Main showed all three.
        s = _schema(
            _tbl("Users", [("UserId", "integer", False, True)], pk=["UserId"]),
            _tbl("user", [_INT_PK], pk=["id"]),
            _tbl("user_profile", [("user_id", "integer", False, True)], pk=["user_id"]),
            _tbl("orders", [_INT_PK, ("user_id", "integer", False, False)], pk=["id"]),
        )
        found = {(c.foreign_table, c.foreign_columns[0]) for c in infer_foreign_keys(s) if c.table == "orders"}
        assert found == {("Users", "UserId"), ("user", "id"), ("user_profile", "user_id")}

    def test_a_target_found_by_name_and_by_key_name_takes_one_slot(self):
        # #95: `customers.customer_id` is found by name (0.85) and again by key name
        # (0.65). The repeat used to take the third slot and push out `customer_stats`,
        # then was merged away, so the column showed two suggestions, not three.
        s = _schema(
            _tbl("customers", [("customer_id", "integer", False, True)], pk=["customer_id"]),
            _tbl("customer_profile", [("customer_id", "integer", False, True)], pk=["customer_id"]),
            _tbl("customer_stats", [("customer_id", "integer", False, True)], pk=["customer_id"]),
            _tbl("orders", [_INT_PK, ("customer_id", "integer", False, False)], pk=["id"]),
        )
        found = {c.foreign_table for c in infer_foreign_keys(s) if c.table == "orders"}
        assert found == {"customers", "customer_profile", "customer_stats"}

    def test_merging_a_repeat_keeps_the_higher_score(self):
        # `customerid` is found by the no-underscore pattern (base 0.45) and by key name
        # (0.55). The key-name repeat is the stronger one, and the merge must keep it,
        # as the final dedupe always did.
        s = _schema(
            _tbl("customer", [("customerid", "integer", False, True)], pk=["customerid"]),
            _tbl("orders", [_INT_PK, ("customerid", "integer", False, False)], pk=["id"]),
        )
        (only,) = [c for c in infer_foreign_keys(s) if c.table == "orders"]
        assert only.foreign_table == "customer"
        assert only.method == "pk_name_match"
        assert only.confidence == pytest.approx(0.65)

    def test_the_copy_rule_applies_to_the_combined_matches(self):
        s = _schema(
            _text_keyed("old_rental", "RentalCode"),
            _text_keyed("new_rental", "RentalCode"),
            _with_text_column("old_payment", "rental_code"),
        )
        assert {c.foreign_table for c in infer_foreign_keys(s)} == {"old_rental"}


def _film_actor(name: str) -> Table:
    """A junction table with a composite primary key, Pagila's `film_actor` shape."""
    return _tbl(
        name,
        [("actor_id", "integer", False, True), ("film_id", "integer", False, True)],
        pk=["actor_id", "film_id"],
    )


def _keyed(name: str, key: str) -> Table:
    return _tbl(name, [(key, "integer", False, True)], pk=[key])


class TestCopyTwins:
    """A copy of a schema refers within itself (#81).

    With an `old_` and a `new_` copy in one schema, the passes that ignore table names
    linked each table to its own twin in the other copy: 136 such links on a two-copy
    Pagila, every one wrong.
    """

    def test_a_composite_key_is_not_matched_against_its_twin(self):
        s = _schema(_film_actor("old_film_actor"), _film_actor("new_film_actor"))
        assert not any(c.method == "composite" for c in infer_foreign_keys(s))

    def test_a_key_name_match_stays_in_its_own_copy(self):
        # `old_payment.rental_id` matches the key of both rental tables by name.
        s = _schema(
            _keyed("old_rental", "rental_id"),
            _keyed("new_rental", "rental_id"),
            _tbl("old_payment", [_INT_PK, ("rental_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("old_payment", "rental_id", "old_rental", "rental_id")}

    def test_a_shared_table_stays_open_to_every_copy(self):
        s = _schema(
            _keyed("store", "store_id"),
            _tbl("old_staff", [_INT_PK, ("store_id", "integer", False, False)], pk=["id"]),
            _tbl("new_staff", [_INT_PK, ("store_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {
            ("old_staff", "store_id", "store", "store_id"),
            ("new_staff", "store_id", "store", "store_id"),
        }

    def test_the_other_copys_table_is_used_when_this_copy_has_none(self):
        s = _schema(
            _keyed("new_rental", "rental_id"),
            _tbl("old_payment", [_INT_PK, ("rental_id", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("old_payment", "rental_id", "new_rental", "rental_id")}

    def test_a_role_prefix_is_not_a_copy(self):
        # `fact_order` existing says nothing against `fact_order.order_key → dim_order`:
        # a fact pointing at its dimension, not a twin.
        s = _schema(
            _keyed("dim_order", "order_key"),
            _tbl("fact_order", [_INT_PK, ("order_key", "integer", False, False)], pk=["id"]),
        )
        assert _pairs(infer_foreign_keys(s)) == {("fact_order", "order_key", "dim_order", "order_key")}

    def test_role_prefixes_never_filter_each_other(self):
        # Were `fact_` a copy, `fact_customer` holding the key would push out
        # `dim_customer` (#85).
        s = _schema(
            _keyed("dim_customer", "customer_code"),
            _keyed("fact_customer", "customer_code"),
            _tbl("fact_sales", [_INT_PK, ("customer_code", "integer", False, False)], pk=["id"]),
        )
        assert ("fact_sales", "customer_code", "dim_customer", "customer_code") in _pairs(infer_foreign_keys(s))

    def test_a_shared_table_survives_beside_the_own_copy_match(self):
        # Only the *other copy's* match is dropped; a table outside every copy stays (#85).
        s = _schema(
            _keyed("old_rental", "rental_id"),
            _keyed("new_rental", "rental_id"),
            _keyed("rental_archive", "rental_id"),
            _tbl("old_payment", [_INT_PK, ("rental_id", "integer", False, False)], pk=["id"]),
        )
        found = {foreign for _, _, foreign, _ in _pairs(infer_foreign_keys(s))}
        assert {"old_rental", "rental_archive"} <= found
        assert "new_rental" not in found

    def test_pipeline_layers_are_copies(self):
        # `stg_` is a copy of `raw_`: their composite twins must not link either.
        s = _schema(_film_actor("raw_film_actor"), _film_actor("stg_film_actor"))
        assert not any(c.method == "composite" for c in infer_foreign_keys(s))

    # A migration mapping table names the other copy on purpose (PR #84 review). Refusing
    # every cross-copy link dropped these, which main finds.

    def test_a_column_naming_the_other_copys_table_keeps_its_link(self):
        s = _schema(
            _keyed("old_hotels", "id"),
            _keyed("new_hotels", "id"),
            _tbl(
                "new_hotel_xref",
                [_INT_PK, ("old_hotel_id", "integer", False, False), ("new_hotel_id", "integer", False, False)],
                pk=["id"],
            ),
        )
        assert _pairs(infer_foreign_keys(s)) == {
            ("new_hotel_xref", "old_hotel_id", "old_hotels", "id"),
            ("new_hotel_xref", "new_hotel_id", "new_hotels", "id"),
        }

    def test_a_key_only_the_other_copy_has_keeps_its_link(self):
        s = _schema(
            _keyed("old_hotels", "old_hotel_code"),
            _keyed("new_hotels", "new_hotel_code"),
            _tbl(
                "new_hotel_xref",
                [_INT_PK, ("old_hotel_code", "integer", False, False), ("new_hotel_code", "integer", False, False)],
                pk=["id"],
            ),
        )
        assert _pairs(infer_foreign_keys(s)) == {
            ("new_hotel_xref", "old_hotel_code", "old_hotels", "old_hotel_code"),
            ("new_hotel_xref", "new_hotel_code", "new_hotels", "new_hotel_code"),
        }

    def test_a_composite_reference_within_one_copy_is_kept(self):
        # The `new_` copy holds the same key, but `old_rental → old_inventory` stays in its
        # own copy: nothing is crossed.
        pair = [("film_id", "integer", False, True), ("store_id", "integer", False, True)]
        rental_cols = [_INT_PK] + [(n, t, nul, False) for n, t, nul, _ in pair]
        s = _schema(
            _tbl("old_inventory", pair, pk=["film_id", "store_id"]),
            _tbl("new_inventory", pair, pk=["film_id", "store_id"]),
            _tbl("old_rental", rental_cols, pk=["id"]),
        )
        composite = {(c.table, c.foreign_table) for c in infer_foreign_keys(s) if c.method == "composite"}
        assert ("old_rental", "old_inventory") in composite
        assert ("old_rental", "new_inventory") not in composite

    def test_a_composite_key_only_the_other_copy_has_keeps_its_link(self):
        # `old_booking`'s key is not one the `new_` copy holds, so this is a reference.
        pair = [("hotel_ref", "integer", False, True), ("room_ref", "integer", False, True)]
        s = _schema(
            _tbl("old_booking", pair, pk=["hotel_ref", "room_ref"]),
            _tbl("new_booking_map", [_INT_PK] + [(n, t, nul, False) for n, t, nul, _ in pair], pk=["id"]),
        )
        assert any(
            c.method == "composite" and c.table == "new_booking_map" and c.foreign_table == "old_booking"
            for c in infer_foreign_keys(s)
        )


def test_every_table_name_prefix_is_either_a_copy_or_a_role():
    # A prefix added later must be classified on purpose: counting it as a copy removes
    # suggestions, so it must not happen by default (PR #84 review).
    from relational_schema_analyzer import fk_inference as fk

    assert fk._COPY_PREFIXES | fk._ROLE_PREFIXES == fk._TABLE_NAME_PREFIXES
    assert not fk._COPY_PREFIXES & fk._ROLE_PREFIXES


def _keyed_tbl(
    name: str,
    cols: list[tuple[str, str, bool, bool]],
    pk: list[str] | None = None,
    uniques: list[list[str]] | None = None,
    *,
    flag_unique: bool = True,
) -> Table:
    """`_tbl` plus UNIQUE constraints.

    ``flag_unique`` mirrors what the enriched connectors do — set both the declared
    constraint and the per-column flag — and can be turned off to prove each channel
    works on its own.
    """
    t = _tbl(name, cols, pk)
    t.unique_constraints = [list(u) for u in (uniques or [])]
    if flag_unique:
        single = {u[0] for u in t.unique_constraints if len(u) == 1}
        for c in t.columns:
            if c.name in single:
                c.is_unique = True
    return t


class TestCandidateKeyTargets:
    """A foreign key references a *candidate key*, not specifically the primary key.

    Warehouse-landed schemas routinely carry a surrogate integer PK beside the natural
    business key everything actually joins on. Targeting only the PK made the real
    referent invisible and the engine returned nothing on exactly the schemas it exists
    to serve.
    """

    def _crm(self) -> Schema:
        # accounts: surrogate bigint PK `id`, natural text key `account_id` UNIQUE.
        return _schema(
            _keyed_tbl(
                "accounts",
                [("id", "bigint", False, True), ("account_id", "text", False, False)],
                ["id"],
                [["account_id"]],
            ),
            _keyed_tbl(
                "contracts",
                [
                    ("id", "bigint", False, True),
                    ("contract_id", "text", False, False),
                    ("account_id", "text", False, False),
                ],
                ["id"],
                [["contract_id"]],
            ),
            _tbl(
                "opportunities",
                [
                    ("id", "bigint", False, True),
                    ("account_id", "text", False, False),
                    ("contract_id", "text", False, False),
                ],
                ["id"],
            ),
        )

    def test_unique_natural_key_is_a_valid_target(self):
        out = infer_foreign_keys(self._crm())
        found = {(c.table, c.columns[0], c.foreign_table, c.foreign_columns[0]) for c in out}
        assert ("contracts", "account_id", "accounts", "account_id") in found
        assert ("opportunities", "account_id", "accounts", "account_id") in found
        assert ("opportunities", "contract_id", "contracts", "contract_id") in found

    def test_surrogate_pk_is_not_proposed_for_a_mismatched_type(self):
        """The type check still does its job — `text -> bigint` is not a foreign key."""
        out = infer_foreign_keys(self._crm())
        assert not [c for c in out if c.foreign_columns == ["id"]]

    def test_primary_key_target_outranks_a_unique_target(self):
        """Ranking, not replacement: nothing regresses where the PK *is* the referent."""
        surrogate = infer_foreign_keys(self._crm())
        natural = self._crm()
        natural.tables["accounts"].primary_key = ["account_id"]
        natural.tables["contracts"].primary_key = ["contract_id"]

        def conf(out):
            return next(
                c.confidence for c in out
                if (c.table, c.foreign_table) == ("contracts", "accounts")
            )

        assert conf(infer_foreign_keys(natural)) > conf(surrogate)

    def test_evidence_names_the_unique_target(self):
        out = infer_foreign_keys(self._crm())
        cand = next(c for c in out if (c.table, c.foreign_table) == ("contracts", "accounts"))
        assert any("UNIQUE" in e for e in cand.evidence)

    def test_column_is_unique_flag_alone_is_enough(self):
        """Sources that populate the flag but not a constraint list still work."""
        s = self._crm()
        for t in s.tables.values():
            t.unique_constraints = []
        assert any(c.foreign_columns == ["account_id"] for c in infer_foreign_keys(s))

    def test_declared_unique_constraint_alone_is_enough(self):
        """...and vice versa."""
        s = _schema(
            _keyed_tbl(
                "accounts",
                [("id", "bigint", False, True), ("account_id", "text", False, False)],
                ["id"],
                [["account_id"]],
                flag_unique=False,
            ),
            _tbl(
                "contracts",
                [("id", "bigint", False, True), ("account_id", "text", False, False)],
                ["id"],
            ),
        )
        assert any(c.foreign_columns == ["account_id"] for c in infer_foreign_keys(s))

    def test_non_unique_column_is_never_a_target(self):
        """Uniqueness supplies direction; containment alone cannot.

        Without this, a schema where every table carries `account_id` proposes a
        relationship between every pair in both directions — the low-cardinality
        containment trap. Only the side that is unique may be the referent.
        """
        s = _schema(
            _tbl("contracts", [("id", "bigint", False, True),
                               ("account_id", "text", False, False)], ["id"]),
            _tbl("opportunities", [("id", "bigint", False, True),
                                   ("account_id", "text", False, False)], ["id"]),
        )
        # Neither `account_id` is unique, and there is no `accounts` table to target.
        out = infer_foreign_keys(s)
        assert not [c for c in out if c.foreign_columns == ["account_id"]]

    def test_composite_unique_is_not_a_single_column_target(self):
        s = _schema(
            _keyed_tbl(
                "accounts",
                [
                    ("id", "bigint", False, True),
                    ("tenant", "text", False, False),
                    ("account_id", "text", False, False),
                ],
                ["id"],
                [["tenant", "account_id"]],
            ),
            _tbl("contracts", [("id", "bigint", False, True),
                               ("account_id", "text", False, False)], ["id"]),
        )
        assert not [c for c in infer_foreign_keys(s) if c.foreign_columns == ["account_id"]]


class TestCompositeCandidateKeyTargets:
    """The composite half of the candidate-key fix.

    A composite business key is as often a UNIQUE constraint beside a surrogate ``id``
    as it is the primary key, and the composite pass scanned only ``primary_key``.
    """

    def _schema(self, composite_as_pk: bool) -> Schema:
        pk = ["tenant", "account_id"] if composite_as_pk else ["id"]
        uniques = [] if composite_as_pk else [["tenant", "account_id"]]
        return _schema(
            _keyed_tbl(
                "accounts",
                [
                    ("id", "bigint", False, not composite_as_pk),
                    ("tenant", "text", False, composite_as_pk),
                    ("account_id", "text", False, composite_as_pk),
                ],
                pk,
                uniques,
            ),
            _tbl(
                "contracts",
                [
                    ("id", "bigint", False, True),
                    ("tenant", "text", False, False),
                    ("account_id", "text", False, False),
                ],
                ["id"],
            ),
        )

    def _composite(self, schema: Schema) -> list[InferredForeignKey]:
        return [c for c in infer_foreign_keys(schema) if c.method == "composite"]

    def test_composite_unique_is_a_valid_target(self):
        out = self._composite(self._schema(composite_as_pk=False))
        assert len(out) == 1
        assert out[0].columns == ["tenant", "account_id"]
        assert out[0].foreign_table == "accounts"
        assert out[0].foreign_columns == ["tenant", "account_id"]

    def test_composite_pk_target_outranks_a_composite_unique_target(self):
        unique_conf = self._composite(self._schema(composite_as_pk=False))[0].confidence
        pk_conf = self._composite(self._schema(composite_as_pk=True))[0].confidence
        assert pk_conf > unique_conf

    def test_evidence_names_the_unique_constraint(self):
        out = self._composite(self._schema(composite_as_pk=False))
        assert any("UNIQUE constraint" in e for e in out[0].evidence)

    def test_single_column_unique_does_not_produce_a_composite(self):
        """Single-column keys belong to the single-column pass, not this one."""
        s = _schema(
            _keyed_tbl(
                "accounts",
                [("id", "bigint", False, True), ("account_id", "text", False, False)],
                ["id"],
                [["account_id"]],
            ),
            _tbl("contracts", [("id", "bigint", False, True),
                               ("account_id", "text", False, False)], ["id"]),
        )
        assert self._composite(s) == []

    def test_composite_unique_identical_to_the_pk_is_not_duplicated(self):
        s = _schema(
            _keyed_tbl(
                "accounts",
                [("tenant", "text", False, True), ("account_id", "text", False, True)],
                ["tenant", "account_id"],
                [["tenant", "account_id"]],
            ),
            _tbl(
                "contracts",
                [("id", "bigint", False, True), ("tenant", "text", False, False),
                 ("account_id", "text", False, False)],
                ["id"],
            ),
        )
        assert len(self._composite(s)) == 1


# ── Composite inference ────────────────────────────────────────────


class TestCompositeInference:
    def test_composite_pk_gets_grouped_suggestion(self):
        s = _schema(
            _tbl(
                "order_products",
                [("order_id", "integer", False, True), ("product_id", "integer", False, True)],
                pk=["order_id", "product_id"],
            ),
            _tbl(
                "order_lines",
                [
                    ("id", "integer", False, True),
                    ("order_id", "integer", False, False),
                    ("product_id", "integer", False, False),
                ],
                pk=["id"],
            ),
        )
        out = infer_foreign_keys(s)
        composite = [c for c in out if c.method == "composite"]
        assert len(composite) == 1
        c = composite[0]
        assert c.table == "order_lines"
        assert c.foreign_table == "order_products"
        assert c.columns == ["order_id", "product_id"]
        assert c.foreign_columns == ["order_id", "product_id"]

    def test_composite_disabled_returns_only_singles(self):
        s = _schema(
            _tbl(
                "order_products",
                [("order_id", "integer", False, True), ("product_id", "integer", False, True)],
                pk=["order_id", "product_id"],
            ),
            _tbl(
                "order_lines",
                [
                    ("id", "integer", False, True),
                    ("order_id", "integer", False, False),
                    ("product_id", "integer", False, False),
                ],
                pk=["id"],
            ),
        )
        out = infer_foreign_keys(
            s,
            options=InferenceOptions(allow_composite=False, min_confidence=0.0),
        )
        assert all(c.method != "composite" for c in out)


# ── Sampler integration ────────────────────────────────────────────


class TestSamplerIntegration:
    def _schema(self) -> Schema:
        return _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "orders",
                [("id", "integer", False, True), ("user_id", "integer", False, False)],
                pk=["id"],
            ),
        )

    def test_high_overlap_boosts_confidence(self):
        s = self._schema()

        def sampler(lt, lc, ft, fc):
            return 1.0

        out_no = infer_foreign_keys(s)
        out_yes = infer_foreign_keys(
            s,
            options=InferenceOptions(sample_overlap=True),
            sampler=sampler,
        )
        assert out_yes[0].confidence > out_no[0].confidence

    def test_zero_overlap_vetoes_when_enabled(self):
        s = self._schema()
        out = infer_foreign_keys(
            s,
            options=InferenceOptions(sample_overlap=True, overlap_veto_on_zero=True),
            sampler=lambda *args: 0.0,
        )
        assert out == []

    def test_zero_overlap_without_veto_still_lowers_score(self):
        s = self._schema()
        out = infer_foreign_keys(
            s,
            options=InferenceOptions(sample_overlap=True, overlap_veto_on_zero=False),
            sampler=lambda *args: 0.0,
        )
        assert len(out) == 1
        # 0.85 base minus 0.25 penalty, rounded = 0.6 — still above the default floor.
        assert out[0].confidence < 0.85

    def test_sampler_exception_keeps_candidate(self):
        s = self._schema()

        def angry(*args):
            raise RuntimeError("boom")

        out = infer_foreign_keys(
            s,
            options=InferenceOptions(sample_overlap=True),
            sampler=angry,
        )
        assert len(out) == 1

    def test_a_sampler_on_its_own_is_used(self):
        # It used to be ignored unless sample_overlap=True was also passed (#60), so a
        # caller handing over a sampler got name-only scores and no sign of why.
        out = infer_foreign_keys(self._schema(), sampler=lambda *args: 0.0)
        assert out == []  # the zero overlap vetoed the only candidate

    def test_sample_overlap_false_still_turns_a_sampler_off(self):
        s = self._schema()
        out = infer_foreign_keys(
            s, options=InferenceOptions(sample_overlap=False), sampler=lambda *args: 0.0
        )
        assert [c.confidence for c in out] == [c.confidence for c in infer_foreign_keys(s)]

    def test_sample_overlap_without_a_sampler_changes_nothing(self):
        s = self._schema()
        out = infer_foreign_keys(s, options=InferenceOptions(sample_overlap=True))
        assert out == infer_foreign_keys(s)

    def test_sampler_none_is_neutral(self):
        s = self._schema()
        out_no = infer_foreign_keys(s)
        out_neutral = infer_foreign_keys(
            s,
            options=InferenceOptions(sample_overlap=True),
            sampler=lambda *args: None,
        )
        assert out_neutral[0].confidence == out_no[0].confidence


# ── to_foreign_key ─────────────────────────────────────────────────


class TestForeignKeyConversion:
    def test_single_column_foreign_key_round_trip(self):
        c = InferredForeignKey(
            table="orders",
            columns=["user_id"],
            foreign_table="users",
            foreign_columns=["id"],
            confidence=0.85,
            method="name_suffix",
        )
        fk = c.to_foreign_key()
        assert isinstance(fk, ForeignKey)
        assert fk.columns == ["user_id"]
        assert fk.foreign_table == "users"
        assert fk.foreign_columns == ["id"]
        assert fk.is_composite is False
        # Labelled, not laundered: an accepted guess is never an enforced constraint.
        assert fk.constraint_name == "inferred:orders_user_id_fk"
        assert fk.enforced is False
        assert '"enforced":false' in fk.model_dump_json()

    def test_composite_foreign_key_keeps_column_order(self):
        c = InferredForeignKey(
            table="order_lines",
            columns=["order_id", "product_id"],
            foreign_table="order_products",
            foreign_columns=["order_id", "product_id"],
            confidence=0.82,
            method="composite",
        )
        fk = c.to_foreign_key(constraint_name="lines_to_order_products")
        assert fk.constraint_name == "lines_to_order_products"
        assert fk.enforced is False  # an explicit name does not make it declared
        assert fk.columns == ["order_id", "product_id"]
        assert fk.foreign_columns == ["order_id", "product_id"]
        assert fk.is_composite is True


# ── PostgresValueSampler plumbing ──────────────────────────────────


class TestPostgresValueSampler:
    def test_query_failure_is_swallowed_and_returns_none(self, monkeypatch):
        sampler = PostgresValueSampler("postgresql://bogus@localhost/none")

        class _FakeCur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def execute(self, *a, **kw):
                raise RuntimeError("boom")

            def fetchone(self):
                return None

        class _FakeConn:
            def cursor(self):
                return _FakeCur()

            def rollback(self):
                self.rolled_back = True

            def close(self):
                pass

        sampler._conn = _FakeConn()
        res = sampler("orders", "user_id", "users", "id")
        assert res is None
        assert sampler._conn.rolled_back is True

    def test_empty_result_returns_none(self):
        sampler = PostgresValueSampler("postgresql://bogus/none")

        class _FakeCur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def execute(self, *a, **kw):
                pass

            def fetchone(self):
                return None

        class _FakeConn:
            def cursor(self):
                return _FakeCur()

            def close(self):
                pass

        sampler._conn = _FakeConn()
        assert sampler("a", "b", "c", "d") is None

    def test_successful_result_is_coerced_to_float(self):
        sampler = PostgresValueSampler("postgresql://bogus/none")

        class _FakeCur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def execute(self, *a, **kw):
                pass

            def fetchone(self):
                return (0.75,)

        class _FakeConn:
            def cursor(self):
                return _FakeCur()

            def close(self):
                pass

        sampler._conn = _FakeConn()
        assert sampler("a", "b", "c", "d") == 0.75

    def test_limit_is_clamped_to_minimum(self):
        sampler = PostgresValueSampler("postgresql://x/y", limit=10)
        assert sampler.limit >= 100


# ── Parametric coverage ────────────────────────────────────────────


@pytest.mark.parametrize(
    "col_name,expected_prefix",
    [
        ("user_id", "user"),
        ("customer_id", "customer"),
        ("customerid", "customer"),
        ("uuid", None),  # generic UUID column should not auto-match
    ],
)
def test_prefix_extraction_produces_expected_tables(col_name, expected_prefix):
    parent = _tbl(
        expected_prefix or "unrelated",
        [("id", "integer", False, True)],
        pk=["id"],
    ) if expected_prefix else _tbl("foo", [("id", "integer", False, True)], pk=["id"])
    s = _schema(
        parent,
        _tbl(
            "child",
            [("id", "integer", False, True), (col_name, "integer", False, False)],
            pk=["id"],
        ),
    )
    out = infer_foreign_keys(s, options=InferenceOptions(min_confidence=0.3))
    if expected_prefix:
        assert any(c.foreign_table == expected_prefix for c in out)
    else:
        assert all(c.columns != [col_name] for c in out)


# ── CsvValueSampler ─────────────────────────────────────────────────


class TestCsvValueSampler:
    def _make_dir(self, tmp_path, files: dict[str, str]):
        for name, content in files.items():
            (tmp_path / name).write_text(content)
        return CsvValueSampler(str(tmp_path), limit=1000)

    def test_full_overlap_returns_one(self, tmp_path):
        sampler = self._make_dir(
            tmp_path,
            {
                "users.csv": "id,name\n1,a\n2,b\n3,c\n",
                "orders.csv": "id,user_id\n10,1\n11,2\n12,3\n",
            },
        )
        # Every distinct orders.user_id (1,2,3) exists in users.id.
        assert sampler("orders", "user_id", "users", "id") == 1.0

    def test_partial_overlap_is_fraction(self, tmp_path):
        sampler = self._make_dir(
            tmp_path,
            {
                "users.csv": "id\n1\n2\n",
                "orders.csv": "id,user_id\n10,1\n11,2\n12,99\n",
            },
        )
        # Distinct local values {1,2,99}; {1,2} present in foreign → 2/3.
        assert sampler("orders", "user_id", "users", "id") == pytest.approx(2 / 3)

    def test_zero_overlap_returns_zero(self, tmp_path):
        sampler = self._make_dir(
            tmp_path,
            {
                "users.csv": "id\n1\n2\n3\n",
                "orders.csv": "id,user_id\n10,7\n11,8\n",
            },
        )
        assert sampler("orders", "user_id", "users", "id") == 0.0

    def test_int_vs_float_tokens_compared_as_text(self, tmp_path):
        # Raw text comparison: "1" matches "1", "2.5" matches "2.5".
        sampler = self._make_dir(
            tmp_path,
            {
                "parent.csv": "key\n1\n2.5\n",
                "child.csv": "id,key\n10,1\n11,2.5\n",
            },
        )
        assert sampler("child", "key", "parent", "key") == 1.0

    def test_missing_file_returns_none(self, tmp_path):
        sampler = self._make_dir(tmp_path, {"users.csv": "id\n1\n"})
        assert sampler("orders", "user_id", "users", "id") is None
        assert sampler("users", "id", "ghost", "id") is None

    def test_empty_local_column_returns_none(self, tmp_path):
        sampler = self._make_dir(
            tmp_path,
            {
                "users.csv": "id\n1\n",
                "orders.csv": "id,user_id\n",  # header only, no rows
            },
        )
        assert sampler("orders", "user_id", "users", "id") is None

    def test_limit_is_clamped_to_minimum(self, tmp_path):
        sampler = CsvValueSampler(str(tmp_path), limit=10)
        assert sampler.limit >= 100

    def test_integration_vetoes_bad_candidate(self, tmp_path):
        (tmp_path / "users.csv").write_text("id\n1\n2\n3\n")
        (tmp_path / "orders.csv").write_text("id,user_id\n10,7\n11,8\n12,9\n")
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "orders",
                [("id", "integer", False, True), ("user_id", "integer", False, False)],
                pk=["id"],
            ),
        )
        sampler = CsvValueSampler(str(tmp_path), limit=1000)
        out = infer_foreign_keys(
            s,
            options=InferenceOptions(sample_overlap=True, overlap_veto_on_zero=True),
            sampler=sampler,
        )
        # orders.user_id values never appear in users.id → vetoed.
        assert out == []

    def test_integration_boosts_good_candidate(self, tmp_path):
        (tmp_path / "users.csv").write_text("id\n1\n2\n3\n")
        (tmp_path / "orders.csv").write_text("id,user_id\n10,1\n11,2\n12,3\n")
        s = _schema(
            _tbl("users", [("id", "integer", False, True)], pk=["id"]),
            _tbl(
                "orders",
                [("id", "integer", False, True), ("user_id", "integer", False, False)],
                pk=["id"],
            ),
        )
        sampler = CsvValueSampler(str(tmp_path), limit=1000)
        out_no = infer_foreign_keys(s)
        out_yes = infer_foreign_keys(
            s,
            options=InferenceOptions(sample_overlap=True),
            sampler=sampler,
        )
        assert out_yes[0].confidence > out_no[0].confidence


# ── MySQLValueSampler + create_value_sampler dispatch ────────────────


class TestCsvNullMarker:
    """Issue #47: ``\\N`` (Postgres ``COPY``, Snowflake unload) is NULL, not a key."""

    FILES = {
        "account.csv": "id,name\n1,a\n2,b\n",
        "orders.csv": "id,account_id\n10,\\N\n11,\\N\n",
        "orders_empty.csv": "id,account_id\n10,\n11,\n",
        "orders_mixed.csv": "id,account_id\n10,1\n11,\\N\n12,2\n",
    }

    def _dir(self, tmp_path):
        for name, content in self.FILES.items():
            (tmp_path / name).write_text(content)
        return tmp_path

    def test_a_column_of_null_markers_is_no_evidence_like_an_empty_one(self, tmp_path):
        s = CsvValueSampler(str(self._dir(tmp_path)))
        assert s("orders_empty", "account_id", "account", "id") is None
        # Before the fix this was Overlap(0.0): a veto of a valid, merely empty, key.
        assert s("orders", "account_id", "account", "id") is None

    def test_null_markers_do_not_dilute_a_real_overlap(self, tmp_path):
        s = CsvValueSampler(str(self._dir(tmp_path)))
        # Before the fix: 2/3, with \\N counted as a third, unmatched value.
        assert s("orders_mixed", "account_id", "account", "id") == 1.0

    def test_denormalisation_probes_skip_null_markers_too(self, tmp_path):
        s = CsvValueSampler(str(self._dir(tmp_path)))
        assert s.distinct_ratio("orders", "account_id") is None
        assert s.distinct_ratio("orders_mixed", "account_id") == 1.0

    def test_an_empty_list_keeps_the_marker_as_text(self, tmp_path):
        s = CsvValueSampler(str(self._dir(tmp_path)), null_values=())
        assert s("orders", "account_id", "account", "id") == 0.0

    def test_the_factory_passes_the_source_param_through(self, tmp_path):
        d = str(self._dir(tmp_path))
        assert create_value_sampler("csv", d).null_values == ("\\N",)
        assert create_value_sampler("csv", d, source_params={"null_values": "NULL"}).null_values == ("NULL",)
        assert create_value_sampler("csv", d, source_params={"null_values": []}).null_values == ()


class TestMySQLValueSampler:
    def test_database_taken_from_url(self):
        s = MySQLValueSampler("mysql://u:p@h/shop")
        assert s.schema_name == "shop"

    def test_explicit_schema_overrides_url_database(self):
        s = MySQLValueSampler("mysql://u:p@h/shop", schema_name="analytics")
        assert s.schema_name == "analytics"
        assert s._connect_params["database"] == "analytics"

    def test_public_sentinel_falls_back_to_url_database(self):
        # `infer-fks` forwards snap.pg_schema, which defaults to "public".
        s = MySQLValueSampler("mysql://u:p@h/shop", schema_name="public")
        assert s.schema_name == "shop"

    def test_connect_failure_returns_none(self):
        # Bogus host: the sampler swallows the driver error and yields None
        # so name-based scoring still wins. pymysql may be absent; either the
        # ImportError or a connection error is caught.
        s = MySQLValueSampler("mysql://nobody@127.0.0.1:1/none")
        assert s("orders", "user_id", "users", "id") is None
        s.close()


class TestSQLServerValueSampler:
    def test_schema_defaults_to_dbo(self):
        assert SQLServerValueSampler("mssql://u:p@h/shop").schema_name == "dbo"

    def test_public_sentinel_folds_to_dbo(self):
        assert SQLServerValueSampler("mssql://u:p@h/shop", schema_name="public").schema_name == "dbo"

    def test_explicit_schema_kept(self):
        assert SQLServerValueSampler("mssql://u:p@h/shop", schema_name="sales").schema_name == "sales"

    def test_connect_failure_returns_none(self):
        s = SQLServerValueSampler("mssql://nobody@127.0.0.1:1/none")
        assert s("orders", "user_id", "users", "id") is None
        s.close()


class TestDatabricksValueSampler:
    """Value overlap is the only FK evidence Unity Catalog can't fake — it never
    enforces constraints, so these queries are the verification step."""

    DSN = "databricks://:tok@host/sql/1.0/warehouses/x?catalog=main&schema=sales"

    @staticmethod
    def _fake_driver(monkeypatch, rows, captured):
        import sys
        import types

        class _Cur:
            def execute(self, sql, params=None):
                captured.append((" ".join(sql.split()), params))

            def fetchone(self):
                return rows

            def close(self):
                pass

        class _Conn:
            def cursor(self):
                return _Cur()

            def close(self):
                pass

        sql_mod = types.ModuleType("databricks.sql")
        sql_mod.connect = lambda **k: _Conn()  # type: ignore[attr-defined]
        dbx = types.ModuleType("databricks")
        dbx.sql = sql_mod  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "databricks", dbx)
        monkeypatch.setitem(sys.modules, "databricks.sql", sql_mod)

    def test_catalog_and_schema_from_url(self):
        s = DatabricksValueSampler(self.DSN)
        assert s.catalog == "main"
        assert s.schema_name == "sales"

    def test_public_sentinel_falls_back_to_url_schema(self):
        # `infer-fks` forwards snap.pg_schema, which defaults to "public".
        assert DatabricksValueSampler(self.DSN, schema_name="public").schema_name == "sales"

    def test_explicit_schema_overrides_url(self):
        s = DatabricksValueSampler(self.DSN, schema_name="analytics")
        assert s.schema_name == "analytics"

    def test_overlap_ratio_returned(self, monkeypatch):
        captured: list = []
        self._fake_driver(monkeypatch, (0.75,), captured)
        s = DatabricksValueSampler(self.DSN)
        assert s("orders", "user_id", "users", "id") == 0.75

    def test_query_uses_three_level_names_and_inlined_limit(self, monkeypatch):
        # Spark SQL requires a constant in LIMIT, so it must not be bound.
        captured: list = []
        self._fake_driver(monkeypatch, (1.0,), captured)
        DatabricksValueSampler(self.DSN, limit=500)("orders", "user_id", "users", "id")
        sql, params = captured[0]
        assert "`main`.`sales`.`orders`" in sql
        assert "`main`.`sales`.`users`" in sql
        assert "LIMIT 500" in sql
        assert not params

    def test_null_result_is_none(self, monkeypatch):
        self._fake_driver(monkeypatch, (None,), [])
        s = DatabricksValueSampler(self.DSN)
        assert s("orders", "user_id", "users", "id") is None

    def test_connect_failure_returns_none(self):
        # No driver installed / bogus host: the sampler swallows the error so
        # name-based scoring still wins.
        s = DatabricksValueSampler("databricks://:tok@127.0.0.1:1/sql/1.0/warehouses/x")
        assert s("orders", "user_id", "users", "id") is None
        s.close()

    def test_denormalization_probes_are_available(self, monkeypatch):
        captured: list = []
        self._fake_driver(monkeypatch, (0.5,), captured)
        s = DatabricksValueSampler(self.DSN)
        assert s.distinct_ratio("orders", "user_id") == 0.5
        assert s.group_single_valued("orders", ["user_id"], "city") == 0.5
        assert s.delimiter_rate("orders", "tags", ",") == 0.5
        assert captured[-1][1] == (",",)


class TestDenormalizationProbesAgainstRealData:
    """The three denormalization probes, run against actual rows.

    These probes existed in all five samplers with **no caller anywhere** and one
    mock test that asserted only "the method exists and returns the fake value".
    Consequently the Polars implementations had never executed, and two of the three
    raised ``TypeError`` on first contact with real data — ``Series.filter`` wants a
    boolean mask while the code handed it an expression.

    The CSV sampler is the one that runs with no database, so it is where the
    measurement half gets exercised for real. The fixture encodes each pattern by
    construction: ``zip`` determines ``city``/``state`` (an embedded lookup),
    ``plan`` is low-cardinality (redundant reference data), and ``tags`` holds
    comma-delimited multi-values in 3 of its 6 rows.
    """

    FIXTURE = str(_FIXTURES / "denorm_csv")

    @pytest.fixture
    def sampler(self) -> CsvValueSampler:
        return CsvValueSampler(self.FIXTURE)

    def test_functional_dependency_is_detected(self, sampler):
        """zip -> city holds for every group: the signature of an embedded lookup."""
        assert sampler.group_single_valued("customers", ["zip"], "city") == 1.0
        assert sampler.group_single_valued("customers", ["zip"], "state") == 1.0

    def test_non_dependency_scores_zero(self, sampler):
        """Every zip group has several names, so nothing is determined."""
        assert sampler.group_single_valued("customers", ["zip"], "name") == 0.0

    def test_distinct_ratio_flags_low_cardinality(self, sampler):
        assert sampler.distinct_ratio("customers", "plan") == 0.5   # 3 of 6
        assert sampler.distinct_ratio("customers", "id") == 1.0     # a key

    def test_delimiter_rate_finds_multi_valued_columns(self, sampler):
        assert sampler.delimiter_rate("customers", "tags", ",") == 0.5  # 3 of 6
        assert sampler.delimiter_rate("customers", "city", ",") == 0.0

    def test_missing_table_degrades_to_none(self, sampler):
        """A probe that cannot measure returns None — never a wrong number."""
        assert sampler.distinct_ratio("nosuchtable", "plan") is None
        assert sampler.delimiter_rate("nosuchtable", "tags", ",") is None
        assert sampler.group_single_valued("nosuchtable", ["zip"], "city") is None


class TestCreateValueSamplerDispatch:
    def test_postgres(self):
        s = create_value_sampler("postgresql", "postgresql://u:p@h/db")
        assert isinstance(s, PostgresValueSampler)

    def test_mysql(self):
        s = create_value_sampler("mysql", "mysql://u:p@h/shop")
        assert isinstance(s, MySQLValueSampler)

    def test_mariadb_alias(self):
        s = create_value_sampler("mariadb", "mariadb://u:p@h/shop")
        assert isinstance(s, MySQLValueSampler)

    def test_sqlserver(self):
        s = create_value_sampler("sqlserver", "mssql://u:p@h/shop")
        assert isinstance(s, SQLServerValueSampler)

    def test_mssql_alias(self):
        s = create_value_sampler("mssql", "mssql://u:p@h/shop")
        assert isinstance(s, SQLServerValueSampler)

    def test_csv(self, tmp_path):
        s = create_value_sampler("csv", str(tmp_path))
        assert isinstance(s, CsvValueSampler)

    def test_databricks(self):
        s = create_value_sampler(
            "databricks", "databricks://:tok@h/sql/1.0/warehouses/x?catalog=c&schema=s"
        )
        assert isinstance(s, DatabricksValueSampler)

    def test_unsupported_returns_none(self):
        # Snowflake used to be the example here; it now has a governed sampler
        # (see tests/test_snowflake_sampler.py). BigQuery stays metadata-only
        # until its own governor lands (DESIGN-ADDENDUM-bigquery D3).
        assert create_value_sampler("bigquery", "bigquery://project/dataset") is None
        assert create_value_sampler("oracle", "oracle://u:p@h/db") is None


# ── PostgresValueSampler cost governance (opt-in) ──────────────────


class _RecordingPgConn:
    """A psycopg-shaped connection: records every statement, answers a fixed row."""

    def __init__(self, row=(1.0,)):
        self.statements: list[tuple] = []
        self.commits = 0
        self.row = row

    def cursor(self):
        conn = self

        class _Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

            def execute(self, query, params=None):
                conn.statements.append((query, params))

            def fetchone(self):
                return conn.row

        return _Cur()

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class TestPostgresSamplerGovernance:
    def _patch_connect(self, monkeypatch, factory):
        psycopg = pytest.importorskip("psycopg")
        monkeypatch.setattr(psycopg, "connect", factory)

    def test_ungoverned_by_default_and_touches_no_session_setting(self, monkeypatch):
        conn = _RecordingPgConn()
        self._patch_connect(monkeypatch, lambda *a, **k: conn)
        s = PostgresValueSampler("postgresql://x/y")
        for _ in range(5):
            s.distinct_ratio("t", "c")
        assert s.stats == {
            "queries_run": 5,
            "max_queries": None,
            "cache_hits": 0,
            "budget_exhausted": False,
            "connect_failed": False,
        }
        assert not any("set_config" in q for q, _ in conn.statements)

    def test_the_budget_caps_every_kind_of_probe(self, monkeypatch):
        conn = _RecordingPgConn(row=(5, 5, 5))  # rows, non-null, distinct
        self._patch_connect(monkeypatch, lambda *a, **k: conn)
        s = PostgresValueSampler("postgresql://x/y", max_queries=2)
        assert s.distinct_ratio("t", "c") is not None
        assert s.column_stats("t", ["c"], sample=True) is not None
        assert s.combo_stats("t", ["a", "b"], sample=True) is None  # third query: refused
        assert s("t", "c", "u", "c") is None
        assert s.stats["queries_run"] == 2 and s.stats["budget_exhausted"] is True
        assert len(conn.statements) == 2

    def test_a_failed_connection_is_attempted_once(self, monkeypatch):
        attempts = []

        def refuse(*a, **k):
            attempts.append(1)
            raise RuntimeError("password authentication failed")

        self._patch_connect(monkeypatch, refuse)
        s = PostgresValueSampler("postgresql://x/y", max_queries=50)
        for _ in range(5):
            assert s("t", "c", "u", "c") is None
            assert s.column_stats("t", ["c"], sample=True) is None
        assert len(attempts) == 1
        assert s.stats["connect_failed"] is True and s.stats["queries_run"] == 0

    def test_timeout_and_tag_are_set_once_and_committed(self, monkeypatch):
        conn = _RecordingPgConn()
        self._patch_connect(monkeypatch, lambda *a, **k: conn)
        s = PostgresValueSampler(
            "postgresql://x/y", statement_timeout_s=7, query_tag="r2g-suggest-keys:crm"
        )
        s.distinct_ratio("t", "c")
        s.distinct_ratio("t", "c")
        settings = [p for q, p in conn.statements if "set_config" in q]
        assert settings == [("statement_timeout", "7000"), ("application_name", "r2g-suggest-keys:crm")]
        # Committed: Postgres would otherwise undo them at the first rollback.
        assert conn.commits == 1

    def test_settings_are_reapplied_after_close(self, monkeypatch):
        opened = []

        def connect(*a, **k):
            opened.append(_RecordingPgConn())
            return opened[-1]

        self._patch_connect(monkeypatch, connect)
        s = PostgresValueSampler("postgresql://x/y", statement_timeout_s=5)
        s.distinct_ratio("t", "c")
        s.close()
        s.distinct_ratio("t", "c")
        assert len(opened) == 2
        assert all(any("set_config" in q for q, _ in c.statements) for c in opened)

    @pytest.mark.parametrize("kwargs", [{"max_queries": 0}, {"statement_timeout_s": 0}])
    def test_unusable_settings_are_refused(self, kwargs):
        with pytest.raises(ValueError):
            PostgresValueSampler("postgresql://x/y", **kwargs)

    def test_the_factory_passes_governance_through(self):
        from relational_schema_analyzer.fk_inference import create_value_sampler

        governed = create_value_sampler(
            "postgresql", "postgresql://x/y", max_queries=9, statement_timeout_s=3, query_tag="t"
        )
        assert (governed.max_queries, governed.statement_timeout_s, governed.query_tag) == (9, 3, "t")
        plain = create_value_sampler("postgresql", "postgresql://x/y")
        assert (plain.max_queries, plain.statement_timeout_s, plain.query_tag) == (None, None, None)



class TestSharedSamplerPlumbing:
    """MySQL, SQL Server and Databricks now share one connection path and one two-pass
    decision with DuckDB (#59), so they behave alike where they used to differ."""

    class _Conn:
        def __init__(self, results):
            self.results, self.sql = list(results), []

        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

        def execute(self, sql, params=()):
            self.sql.append(sql)
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            self._row = result

        def fetchone(self):
            return self._row

        def close(self):
            pass

    @staticmethod
    def _sampler(cls, conn):
        sampler = cls.__new__(cls)
        sampler.limit, sampler.schema_name, sampler.catalog, sampler._conn = 100, "s", "c", conn
        return sampler

    @pytest.mark.parametrize(
        "cls", [MySQLValueSampler, SQLServerValueSampler, DatabricksValueSampler]
    )
    def test_a_failed_normalized_pass_keeps_the_strict_score(self, cls):
        """MySQL and SQL Server used to discard a good strict score when the second,
        normalized query failed; Postgres, Databricks and DuckDB kept it."""
        conn = self._Conn([(0.5,), RuntimeError("normalized query failed")])
        assert self._sampler(cls, conn)("child", "pid", "parent", "id") == pytest.approx(0.5)

    @pytest.mark.parametrize(
        "cls", [MySQLValueSampler, SQLServerValueSampler, DatabricksValueSampler]
    )
    def test_an_empty_sample_spends_one_query_not_two(self, cls):
        conn = self._Conn([(None,)])
        assert self._sampler(cls, conn)("child", "pid", "parent", "id") is None
        assert len(conn.sql) == 1, "nothing to compare, so no normalized pass"


class TestSelfReferences:
    """A row pointing at another row of its own table, accepted on its name only (#46).

    The corpus missed exactly two of these: ``employee.reports_to`` (Chinook) and
    ``employees.reports_to`` (Northwind).
    """

    @staticmethod
    def _people(name: str, col: str, pk: str = "employee_id") -> Table:
        return _tbl(
            name,
            [(pk, "integer", False, True), (col, "integer", True, False)],
            pk=[pk],
        )

    @staticmethod
    def _refs(schema: Schema) -> set[tuple[str, str, str, str]]:
        return {
            (c.table, c.columns[0], c.foreign_table, c.foreign_columns[0])
            for c in infer_foreign_keys(schema)
        }

    def test_reports_to_points_at_its_own_table(self):
        (fk,) = infer_foreign_keys(_schema(self._people("employees", "reports_to")))
        assert (fk.table, fk.foreign_table, fk.foreign_columns) == (
            "employees",
            "employees",
            ["employee_id"],
        )
        assert fk.method == "self_reference"
        assert fk.confidence == pytest.approx(0.8)  # 0.7, plus identical types
        assert "reports_to" in fk.evidence[0]

    def test_camel_case_reports_to(self):
        refs = self._refs(_schema(self._people("Employee", "ReportsTo", pk="EmployeeId")))
        assert refs == {("Employee", "ReportsTo", "Employee", "EmployeeId")}

    def test_a_parent_in_any_table(self):
        s = _schema(
            _tbl("category", [("category_id", "integer", False, True),
                              ("parent_category_id", "integer", True, False)],
                 pk=["category_id"]),
            _tbl("nodes", [_INT_PK, ("parent_id", "integer", True, False)], pk=["id"]),
        )
        assert self._refs(s) == {
            ("category", "parent_category_id", "category", "category_id"),
            ("nodes", "parent_id", "nodes", "id"),
        }

    def test_a_manager_only_in_a_table_of_people(self):
        # departments.manager_id names an employee, not another department.
        s = _schema(
            self._people("employees", "manager_id"),
            _tbl("departments", [_INT_PK, ("manager_id", "integer", True, False)], pk=["id"]),
        )
        assert self._refs(s) == {("employees", "manager_id", "employees", "employee_id")}

    def test_a_role_word_that_names_another_table_is_not_a_self_reference(self):
        s = _schema(self._people("employee", "parent_company_id"))
        assert self._refs(s) == set()

    def test_a_description_is_not_a_self_reference(self):
        s = _schema(
            _tbl("employees", [("employee_id", "integer", False, True),
                               ("manager_name", "text", True, False)],
                 pk=["employee_id"])
        )
        assert self._refs(s) == set()

    def test_types_must_still_agree(self):
        s = _schema(
            _tbl("employees", [("employee_id", "integer", False, True),
                               ("reports_to", "boolean", True, False)],
                 pk=["employee_id"])
        )
        assert self._refs(s) == set()

    def test_never_the_column_itself(self):
        s = _schema(_tbl("nodes", [("parent_id", "integer", False, True)], pk=["parent_id"]))
        assert self._refs(s) == set()

    def test_a_partition_still_never_points_at_its_parent(self):
        parent = _tbl("payment", [_INT_PK, ("rental_id", "integer", True, False)], pk=["id"])
        child = _tbl("payment_p1", [_INT_PK, ("payment_id", "integer", True, False)], pk=["id"])
        child.partition_of = "payment"
        assert self._refs(_schema(parent, child)) == set()


class TestDescriptiveNamesNeedValues:
    """A ``url`` or ``name`` column that shares its name with another table's unique
    column is not a reference on that evidence alone (#27 step 3).

    On the BIRD benchmark's 11 databases these were 19 of the 22 wrong proposals made
    from names alone (``circuits.url -> races.url``, ``Country.name -> League.name``),
    and value overlap rejected every one. So: names alone do not propose them, and a
    value check decides when one runs.
    """

    @staticmethod
    def _two(col: str, data_type: str = "text") -> Schema:
        def table(name: str) -> Table:
            t = _tbl(
                name,
                [("id", "integer", False, True), (col, data_type, False, False)],
                pk=["id"],
            )
            t.unique_constraints = [[col]]
            return t

        return _schema(table("circuits"), table("races"))

    def test_a_shared_url_is_not_proposed_from_names_alone(self):
        assert infer_foreign_keys(self._two("url")) == []

    @pytest.mark.parametrize("col", ["name", "email", "title", "phone", "home_address"])
    def test_other_descriptive_names_are_not_either(self, col):
        assert infer_foreign_keys(self._two(col)) == []

    def test_an_identifier_shaped_name_is_still_matched(self):
        # `player_api_id` matched `Player.player_api_id` (UNIQUE) on BIRD, and was right.
        out = infer_foreign_keys(self._two("player_api_id", "integer"))
        assert {(c.table, c.foreign_table, c.method) for c in out} == {
            ("circuits", "races", "pk_name_match"),
            ("races", "circuits", "pk_name_match"),
        }

    def test_a_descriptive_word_inside_an_identifier_is_still_matched(self):
        # `_DESCRIPTIVE` finds "name" in `name_code`, but the name is an identifier.
        assert len(infer_foreign_keys(self._two("name_code"))) == 2

    def test_with_a_value_check_the_overlap_decides(self):
        # A natural key such as `subscriptions.email -> users.email` overlaps and is kept.
        overlapping = infer_foreign_keys(
            self._two("email"),
            options=InferenceOptions(sample_overlap=True),
            sampler=lambda *a: 1.0,
        )
        assert {(c.table, c.foreign_table) for c in overlapping} == {
            ("circuits", "races"),
            ("races", "circuits"),
        }
        # An accidental one does not overlap, and zero overlap vetoes it.
        disjoint = infer_foreign_keys(
            self._two("url"),
            options=InferenceOptions(sample_overlap=True),
            sampler=lambda *a: 0.0,
        )
        assert disjoint == []

    def test_a_sampler_switched_off_counts_as_no_value_check(self):
        out = infer_foreign_keys(
            self._two("url"),
            options=InferenceOptions(sample_overlap=False),
            sampler=lambda *a: 1.0,
        )
        assert out == []


class TestRoleNamedKeys:
    """A key named for its role before the thing it points at (#80)."""

    @staticmethod
    def _keyed(name: str, key: str = "id", *, unique: str | None = None) -> Table:
        cols = [(key, "integer", False, True)]
        if unique:
            cols.append((unique, "integer", False, False))
        t = _tbl(name, cols, pk=[key])
        if unique:
            t.unique_constraints = [[unique]]
        return t

    @staticmethod
    def _with(table: str, col: str) -> Table:
        return _tbl(table, [("id", "integer", False, True), (col, "integer", True, False)], pk=["id"])

    def test_a_role_word_before_the_table_name(self):
        (fk,) = infer_foreign_keys(
            _schema(self._keyed("language", "language_id"), self._with("film", "original_language_id"))
        )
        assert (fk.foreign_table, fk.foreign_columns, fk.method) == ("language", ["language_id"], "role_name")
        assert fk.confidence == pytest.approx(0.7)  # 0.6, plus identical types
        assert "removing role word(s) 'original_'" in fk.evidence[0]

    def test_camel_case_and_several_role_words(self):
        (fk,) = infer_foreign_keys(_schema(self._keyed("users"), self._with("posts", "LastEditorUserId")))
        assert (fk.foreign_table, fk.method) == ("users", "role_name")
        assert "'last_editor_'" in fk.evidence[0]

    def test_a_name_ending_in_another_tables_key(self):
        (fk,) = infer_foreign_keys(
            _schema(self._keyed("Team", unique="team_api_id"), self._with("Match", "home_team_api_id"))
        )
        assert (fk.foreign_table, fk.foreign_columns, fk.method) == ("Team", ["team_api_id"], "role_name")
        assert "UNIQUE column 'team_api_id'" in fk.evidence[0]

    def test_a_descriptive_key_name_is_not_read_as_a_role(self):
        league = _tbl("League", [("id", "integer", False, True), ("name", "text", False, False)], pk=["id"])
        league.unique_constraints = [["name"]]
        player = _tbl("Player", [("id", "integer", False, True), ("player_name", "text", True, False)], pk=["id"])
        assert infer_foreign_keys(_schema(league, player)) == []

    def test_an_ordinal_is_a_role(self):
        (fk,) = infer_foreign_keys(_schema(self._keyed("atom", "atom_id"), self._with("connected", "atom_id2")))
        assert (fk.foreign_table, fk.method) == ("atom", "role_name")
        assert "ordinal '2'" in fk.evidence[0]

    def test_an_exact_name_still_wins_and_is_not_relabelled(self):
        (fk,) = infer_foreign_keys(_schema(self._keyed("customer"), self._with("orders", "customer_id")))
        assert fk.method == "name_suffix"

    def test_a_name_with_no_table_in_it_finds_nothing(self):
        assert infer_foreign_keys(_schema(self._keyed("users"), self._with("posts", "origin_planet_id"))) == []

    def test_its_own_table_is_never_the_target(self):
        assert infer_foreign_keys(_schema(self._with("employees", "backup_employees_id"))) == []


class TestTableNamed:
    @staticmethod
    def _keyed(name: str, key: str = "code") -> Table:
        return _tbl(name, [(key, "text", False, True)], pk=[key])

    @staticmethod
    def _with(table: str, *cols: str) -> Table:
        return _tbl(table, [("id", "integer", False, True), *((c, "text", True, False) for c in cols)], pk=["id"])

    def test_a_column_named_for_a_table(self):
        (fk,) = infer_foreign_keys(_schema(self._keyed("country"), self._with("city", "Country")))
        assert (fk.foreign_table, fk.foreign_columns, fk.method) == ("country", ["code"], "table_name")
        assert fk.confidence == pytest.approx(0.6)  # 0.5, plus identical types
        assert "named for table 'country'" in fk.evidence[0]

    def test_a_plural_table_and_numbered_columns(self):
        fks = infer_foreign_keys(_schema(self._keyed("teams", "id"), self._with("match", "team_1", "team_2")))
        assert sorted((fk.columns[0], fk.foreign_table, fk.method) for fk in fks) == [
            ("team_1", "teams", "table_name"),
            ("team_2", "teams", "table_name"),
        ]

    def test_any_other_rule_wins(self):
        # `economy` is keyed by `country`, so the key-name rule matches `city.country` first
        # and `country` itself is never proposed: the known limit of running last.
        fks = infer_foreign_keys(
            _schema(self._keyed("country"), self._keyed("economy", "country"), self._with("city", "country"))
        )
        assert [(fk.foreign_table, fk.method) for fk in fks if fk.table == "city"] == [("economy", "pk_name_match")]

    def test_a_plural_name_is_a_count_not_a_key(self):
        hotels = _tbl("hotels", [("id", "integer", False, True), ("rooms", "integer", True, False)], pk=["id"])
        rooms = _tbl("rooms", [("id", "integer", False, True)], pk=["id"])
        assert infer_foreign_keys(_schema(hotels, rooms)) == []

    def test_a_name_that_names_no_table_finds_nothing(self):
        assert infer_foreign_keys(_schema(self._keyed("country"), self._with("city", "region"))) == []

    def test_its_own_table_is_never_the_target(self):
        # Same type on both sides, so only the self-table check can refuse it.
        country = _tbl("country", [("code", "text", False, True), ("country", "text", True, False)], pk=["code"])
        assert infer_foreign_keys(_schema(country)) == []


class _Overlaps:
    """A sampler answering from a table of overlaps; anything unlisted overlaps 0.0."""

    def __init__(self, overlaps: dict[tuple[str, str, str, str], float | None] | None = None):
        self.overlaps = overlaps or {}
        self.calls: list[tuple[str, str, str, str]] = []

    def __call__(self, t, c, ft, fc):
        self.calls.append((t, c, ft, fc))
        return self.overlaps.get((t, c, ft, fc), 0.0)


class TestValueSearch:
    """Keys the name says nothing about, found by which key holds the values (#80)."""

    SEARCH = InferenceOptions(sample_overlap=True, search_by_values=True)

    @staticmethod
    def _crm(col: str = "support_rep", data_type: str = "integer") -> Schema:
        return _schema(
            _tbl("employee", [("employee_id", "integer", False, True)], pk=["employee_id"]),
            _tbl("invoice", [("invoice_id", "integer", False, True)], pk=["invoice_id"]),
            _tbl("customer", [("customer_id", "integer", False, True), (col, data_type, True, False)],
                 pk=["customer_id"]),
        )

    def test_one_key_holding_the_values_is_proposed(self):
        sampler = _Overlaps({("customer", "support_rep", "employee", "employee_id"): 1.0})
        (fk,) = infer_foreign_keys(self._crm(), options=self.SEARCH, sampler=sampler)
        assert (fk.table, fk.columns, fk.foreign_table, fk.foreign_columns) == (
            "customer", ["support_rep"], "employee", ["employee_id"])
        assert (fk.method, fk.confidence) == ("value_overlap", 0.5)
        assert fk.evidence[0].startswith("found by values, not by name: 1.00 of sampled values")

    def test_two_keys_holding_the_values_propose_nothing(self):
        sampler = _Overlaps({
            ("customer", "support_rep", "employee", "employee_id"): 1.0,
            ("customer", "support_rep", "invoice", "invoice_id"): 0.95,
        })
        assert infer_foreign_keys(self._crm(), options=self.SEARCH, sampler=sampler) == []

    def test_below_ninety_percent_is_not_holding_them(self):
        sampler = _Overlaps({("customer", "support_rep", "employee", "employee_id"): 0.85})
        assert infer_foreign_keys(self._crm(), options=self.SEARCH, sampler=sampler) == []

    def test_off_by_default(self):
        sampler = _Overlaps({("customer", "support_rep", "employee", "employee_id"): 1.0})
        assert infer_foreign_keys(self._crm(), options=InferenceOptions(sample_overlap=True), sampler=sampler) == []
        assert sampler.calls == []

    def test_without_a_sampler_nothing_is_searched(self):
        assert infer_foreign_keys(self._crm(), options=self.SEARCH) == []

    def test_a_column_a_name_rule_reached_is_not_searched(self):
        schema = self._crm("employee_id")
        sampler = _Overlaps({("customer", "employee_id", "employee", "employee_id"): 1.0})
        (fk,) = infer_foreign_keys(schema, options=self.SEARCH, sampler=sampler)
        assert fk.method == "name_suffix"
        assert sampler.calls == [("customer", "employee_id", "employee", "employee_id")]

    @pytest.mark.parametrize("col, data_type", [
        ("view_count", "integer"),     # a measure
        ("amount", "integer"),
        ("homepage_url", "text"),      # descriptive
        ("label", "text"),             # a label
        ("support_rep", "real"),       # floating point
        ("support_rep", "date"),
        ("support_rep", "boolean"),
    ])
    def test_columns_that_are_not_references_are_left_alone(self, col, data_type):
        sampler = _Overlaps({("customer", col, "employee", "employee_id"): 1.0})
        assert infer_foreign_keys(self._crm(col, data_type), options=self.SEARCH, sampler=sampler) == []
        assert sampler.calls == []

    def test_a_column_named_for_its_own_table_is_its_own_identifier(self):
        # `Team.team_fifa_api_id` sat inside `Player_Attributes.id` by coincidence.
        sampler = _Overlaps({("customer", "customer_fifa_code", "employee", "employee_id"): 1.0})
        assert infer_foreign_keys(self._crm("customer_fifa_code"), options=self.SEARCH, sampler=sampler) == []

    def test_a_target_the_name_contradicts_is_not_proposed(self):
        # `home_invoice_1` names `invoice`; its values landing in `employee` are chance.
        sampler = _Overlaps({("customer", "home_invoice_1", "employee", "employee_id"): 1.0})
        assert infer_foreign_keys(self._crm("home_invoice_1"), options=self.SEARCH, sampler=sampler) == []

    def test_a_target_the_name_agrees_with_is_proposed(self):
        sampler = _Overlaps({("customer", "home_employee_1", "employee", "employee_id"): 1.0})
        (fk,) = infer_foreign_keys(self._crm("home_employee_1"), options=self.SEARCH, sampler=sampler)
        assert fk.foreign_table == "employee"

    def test_a_view_is_not_searched(self):
        schema = self._crm()
        schema.tables["customer"].is_view = True
        sampler = _Overlaps({("customer", "support_rep", "employee", "employee_id"): 1.0})
        assert infer_foreign_keys(schema, options=self.SEARCH, sampler=sampler) == []

    def test_a_spent_budget_skips_a_column_whole_and_says_so(self, monkeypatch):
        # Two keys to compare and one call left: searching half would read "one key" for
        # what might be two, so the column is not searched at all.
        import relational_schema_analyzer.fk_inference as fk_mod

        warned: list[tuple[str, dict]] = []

        class Recorder:
            def warning(self, event, **fields):
                warned.append((event, fields))

        monkeypatch.setattr(fk_mod, "logger", Recorder())
        sampler = _Overlaps({("customer", "support_rep", "employee", "employee_id"): 1.0})
        opts = InferenceOptions(sample_overlap=True, search_by_values=True, max_value_probes=1)
        assert infer_foreign_keys(self._crm(), options=opts, sampler=sampler) == []
        assert sampler.calls == []
        assert warned == [
            ("fk_value_search_budget_spent", {"columns_not_searched": 1, "max_value_probes": 1})
        ]

    def test_a_key_that_could_not_be_checked_blocks_the_proposal(self):
        def sampler(t, c, ft, fc):
            if ft == "invoice":
                raise RuntimeError("permission denied")
            return 1.0

        assert infer_foreign_keys(self._crm(), options=self.SEARCH, sampler=sampler) == []

    def test_a_key_not_evaluated_blocks_the_proposal_too(self):
        # "Could not check" is not "does not hold them": that key might be a second holder.
        sampler = _Overlaps({
            ("customer", "support_rep", "employee", "employee_id"): 1.0,
            ("customer", "support_rep", "invoice", "invoice_id"): None,
        })
        assert infer_foreign_keys(self._crm(), options=self.SEARCH, sampler=sampler) == []
