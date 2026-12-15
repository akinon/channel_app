"""Tests for the diff query builder, focused on the sellable-only filter.

`sellable_only` restricts price/stock diffs to products that are actually
sellable (in stock on both sides + approved/onsale on the marketplace) so the
diff counts are not inflated by catalog products that are never sold. It must
NOT affect product-only diffs (single-sided joins).
"""
import unittest

from channel_app.snapshots.query import _SELLABLE_PREDICATE, _build_query


class SellableOnlyTests(unittest.TestCase):
    def test_price_adds_predicate_when_sellable_only(self):
        _, where, _ = _build_query("price", None, None, sellable_only=True)
        self.assertIn(_SELLABLE_PREDICATE, where)

    def test_stock_adds_predicate_when_sellable_only(self):
        _, where, _ = _build_query("stock", None, None, sellable_only=True)
        self.assertIn(_SELLABLE_PREDICATE, where)

    def test_price_no_predicate_by_default(self):
        _, where, _ = _build_query("price", None, None)
        self.assertNotIn(_SELLABLE_PREDICATE, where)

    def test_stock_no_predicate_by_default(self):
        _, where, _ = _build_query("stock", None, None)
        self.assertNotIn(_SELLABLE_PREDICATE, where)

    def test_product_diffs_ignore_sellable_only(self):
        for diff_type in ("product_only_in_omnitron", "product_only_in_marketplace"):
            _, where, _ = _build_query(diff_type, None, None, sellable_only=True)
            self.assertNotIn(_SELLABLE_PREDICATE, where)

    def test_min_diff_and_sellable_combine(self):
        _, where, params = _build_query("price", None, 100.0, sellable_only=True)
        self.assertIn(_SELLABLE_PREDICATE, where)
        self.assertIn(100.0, params)


if __name__ == "__main__":
    unittest.main()
