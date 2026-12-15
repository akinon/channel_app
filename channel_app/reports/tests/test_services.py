"""Dashboard and report screens must only read from Omnitron: no batch request,
no IntegrationAction, no error report. These tests pin that contract.
"""
import os
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# --- settings bootstrap (before importing channel_app.reports) ---
# `channel_app.core.settings` imports the integration modules named in env at
# import time; point them at a stub like logs/tests/test_services_save.py does.
_stub = types.ModuleType("channel_app_test_integration_stub")
_stub.OmnitronIntegration = object
_stub.ChannelIntegration = object
sys.modules.setdefault("channel_app_test_integration_stub", _stub)
os.environ.setdefault("OMNITRON_MODULE", "channel_app_test_integration_stub")
os.environ.setdefault("CHANNEL_MODULE", "channel_app_test_integration_stub")
for _k in ("DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME"):
    os.environ.setdefault(_k, "test")

from omnisdk.omnitron.models import Product, ProductPrice, ProductStock

from channel_app.omnitron.batch_request import ClientBatchRequest
from channel_app.omnitron.commands.products import (
    GetInsertedProductsReadOnly,
    GetProductPricesReadOnly,
    GetProductStocksReadOnly,
)
from channel_app.omnitron.exceptions import OmnitronReadError
from channel_app.reports import services as report_services
from channel_app.reports.services import DashboardService, ReportService

READ_ONLY_KEYS = {
    "get_inserted_products_read_only",
    "get_product_prices_read_only",
    "get_product_stocks_read_only",
}


def _product(pk, sku, **kwargs):
    # Like the marketplace rows the report API builds: no modified_date.
    product = Product(pk=pk, sku=sku)
    for key, value in kwargs.items():
        setattr(product, key, value)
    return product


def _integration_without_batch():
    """An integration opened with create_batch=False has no batch_request."""
    integration = SimpleNamespace(
        channel_id=1098,
        catalog=SimpleNamespace(price_list=7, stock_list=9),
    )
    integration.do_action = MagicMock(
        side_effect=AssertionError("read-only command must not call do_action")
    )
    return integration


class _ForbidBatchWrites:
    """Fails the test if anything touches the batch request service."""

    def setUp(self):
        super().setUp()
        patcher = patch.object(
            ClientBatchRequest,
            "__init__",
            side_effect=AssertionError("batch request service used"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)


class TestReadOnlyCommands(_ForbidBatchWrites, unittest.TestCase):
    """Read-only command variants."""

    def test_inserted_products_read_only_returns_products_without_commit(self):
        products = [_product(1, "A"), _product(2, "B")]
        cmd = GetInsertedProductsReadOnly(
            integration=_integration_without_batch(),
            objects={"limit": 5},
            params={"catalogitem__isnull": True},
        )
        endpoint = MagicMock()
        endpoint.list.return_value = products
        with patch.object(
            GetInsertedProductsReadOnly, "endpoint", return_value=endpoint
        ):
            result = cmd.run()

        self.assertEqual([p.sku for p in result], ["A", "B"])
        params = endpoint.list.call_args.kwargs["params"]
        self.assertEqual(params["limit"], 5)
        self.assertIs(params["catalogitem__isnull"], True)

    def test_prices_read_only_skips_missing_and_writes_nothing(self):
        products = [_product(1, "A"), _product(2, "B")]
        cmd = GetProductPricesReadOnly(
            integration=_integration_without_batch(), objects=products
        )
        price = ProductPrice(product=1, price="9.99")
        with patch.object(
            GetProductPricesReadOnly, "get_prices", return_value=[price]
        ), patch.object(GetProductPricesReadOnly, "endpoint"):
            result = cmd.run()

        # B has no price -> excluded, and no error report / batch update.
        self.assertEqual([p.sku for p in result], ["A"])
        self.assertEqual(result[0].productprice.price, "9.99")

    def test_stocks_read_only_skips_missing_and_writes_nothing(self):
        products = [_product(1, "A"), _product(2, "B")]
        cmd = GetProductStocksReadOnly(
            integration=_integration_without_batch(), objects=products
        )
        stock = ProductStock(product=2, stock=5)
        with patch.object(
            GetProductStocksReadOnly, "get_stocks", return_value=[stock]
        ), patch.object(GetProductStocksReadOnly, "endpoint"):
            result = cmd.run()

        self.assertEqual([p.sku for p in result], ["B"])
        self.assertEqual(result[0].productstock.stock, 5)

    def test_read_error_is_raised_not_swallowed(self):
        """An Omnitron failure must not look like an empty report."""
        integration = _integration_without_batch()
        integration.catalog = SimpleNamespace(price_list=None, stock_list=None)
        cmd = GetProductPricesReadOnly(
            integration=integration, objects=[_product(1, "A")]
        )
        with self.assertRaises(OmnitronReadError) as ctx:
            cmd.run()
        self.assertIn("PriceListNotConfigured", str(ctx.exception))


class FakeIntegration:
    """Records how report/dashboard services open Omnitron and what they call."""

    instances = []

    def __init__(self, create_batch=True, content_type=None):
        self.create_batch = create_batch
        self.content_type = content_type
        self.channel_id = 1098
        self.catalog = SimpleNamespace(price_list=7, stock_list=9)
        self.calls = []
        FakeIntegration.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def do_action(self, key, **kwargs):
        self.calls.append(key)
        objects = kwargs.get("objects")
        if key == "get_product_prices_read_only":
            for product in objects:
                product.productprice = ProductPrice(price="9.99", modified_date="d")
            return objects
        if key == "get_product_stocks_read_only":
            for product in objects:
                product.productstock = ProductStock(stock=2000, modified_date="d")
            return objects
        if key == "get_inserted_products_read_only":
            return [_product(1, "A")]
        raise AssertionError(f"unexpected action {key}")


class _ServiceTestBase(unittest.TestCase):
    def setUp(self):
        FakeIntegration.instances = []
        for target in ("OmnitronIntegration", "LogService"):
            replacement = FakeIntegration if target == "OmnitronIntegration" else MagicMock
            patcher = patch.object(report_services, target, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def assert_read_only(self):
        self.assertTrue(FakeIntegration.instances, "Omnitron was never opened")
        for integration in FakeIntegration.instances:
            self.assertFalse(integration.create_batch)
            self.assertTrue(set(integration.calls) <= READ_ONLY_KEYS, integration.calls)


class TestReportServiceReadOnly(_ServiceTestBase):
    """Report services open Omnitron read-only and are repeatable."""

    def test_not_for_sale_products(self):
        result = ReportService.get_not_for_sale_products(limit=10)
        self.assertEqual([p.sku for p in result], ["A"])
        self.assert_read_only()

    def test_price_differences(self):
        marketplace = [Product(pk=1, sku="A", price="1")]
        result = ReportService.get_price_differences_from_products(marketplace)
        self.assertEqual(str(result[0]["price_difference"]), "8.99")
        self.assert_read_only()

    def test_stock_differences_are_idempotent(self):
        def run():
            marketplace = [Product(pk=1, sku="A", stock=1)]
            return ReportService.get_stock_differences_from_products(marketplace)

        first, second = run(), run()
        self.assertEqual(first, second)
        self.assertEqual(first[0]["stock_difference"], 1999)
        self.assert_read_only()


class TestDashboardSummary(_ServiceTestBase):
    """Dashboard summary from read-only counts."""

    def test_summary_reads_counts_without_batch(self):
        counts = {
            "ChannelProductEndpoint": 8,
            "ChannelIntegrationActionEndpoint": 7,
            "ChannelProductStockEndpoint": 8,
        }
        seen = {}

        def fake_count(endpoint_cls, channel_id, params):
            name = endpoint_cls.__name__
            seen[name] = (channel_id, params)
            return counts[name]

        with patch.object(report_services, "count_objects", side_effect=fake_count):
            summary = DashboardService.get_summary()

        self.assertEqual(
            summary,
            {"total_sku": 8, "total_sku_on_sale": 7, "total_product_stocks": 8},
        )
        self.assertEqual(
            seen["ChannelProductEndpoint"], (1098, {"product_type": 0})
        )
        self.assertEqual(
            seen["ChannelIntegrationActionEndpoint"],
            (1098, {"content_type_name": "product", "status": "success"}),
        )
        self.assertEqual(
            seen["ChannelProductStockEndpoint"], (1098, {"stock_list": 9})
        )
        self.assert_read_only()


class TestCountObjects(unittest.TestCase):
    """Counts come from the paginated `count`, one row requested."""

    def test_reads_count_with_limit_one(self):
        endpoint = MagicMock()
        endpoint.list.return_value = {"count": 42, "results": [{}]}
        endpoint_cls = MagicMock(return_value=endpoint)

        self.assertEqual(
            report_services.count_objects(endpoint_cls, 5, {"a": 1}), 42
        )
        endpoint_cls.assert_called_once_with(channel_id=5, raw=True)
        params = endpoint.list.call_args.kwargs["params"]
        self.assertEqual(params, {"a": 1, "limit": 1})

    def test_unpaginated_list_falls_back_to_length(self):
        endpoint = MagicMock()
        endpoint.list.return_value = [{}, {}, {}]
        self.assertEqual(
            report_services.count_objects(MagicMock(return_value=endpoint), 5, {}),
            3,
        )


if __name__ == "__main__":
    unittest.main()
