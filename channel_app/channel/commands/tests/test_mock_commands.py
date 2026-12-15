"""The library's mock channel commands for products, prices and stocks.

They stand in for a marketplace so the template runs end to end. Sync mode
used to crash (sent objects read as dicts, products answered asynchronously),
the service's `is_sync` flag was ignored, and the async check mocks read a SKU
that ProductPrice / ProductStock objects do not have.
"""
import os
import sys
import types
import unittest
from types import SimpleNamespace

# --- settings bootstrap (before importing channel_app modules) ---
_stub = types.ModuleType("channel_app_test_integration_stub")
_stub.OmnitronIntegration = object
_stub.ChannelIntegration = object
sys.modules.setdefault("channel_app_test_integration_stub", _stub)
os.environ.setdefault("OMNITRON_MODULE", "channel_app_test_integration_stub")
os.environ.setdefault("CHANNEL_MODULE", "channel_app_test_integration_stub")

from omnisdk.omnitron.models import Product, ProductPrice, ProductStock  # noqa: E402

from channel_app.channel.commands import product_prices, product_stocks, products  # noqa: E402
from channel_app.core.data import (  # noqa: E402
    BatchRequestResponseDto,
    ProductBatchRequestResponseDto,
)
from channel_app.omnitron.constants import ResponseStatus  # noqa: E402

SKUS = ["SKU-1", "SKU-2", "SKU-3"]


def _integration():
    return SimpleNamespace(_session=None, _sent_data={})


def _batch_request():
    return SimpleNamespace(pk=1, local_batch_id="L1", remote_batch_id=None)


def _products():
    return [Product(pk=i, sku=sku) for i, sku in enumerate(SKUS, start=1)]


def _prices(with_products=True):
    return [ProductPrice(pk=i, price="9.99",
                         product=p if with_products else p.pk)
            for i, p in enumerate(_products(), start=1)]


def _stocks(with_products=True):
    return [ProductStock(pk=i, stock=5,
                         product=p if with_products else p.pk)
            for i, p in enumerate(_products(), start=1)]


def run(command_cls, objects, integration=None, batch_request=None, **kwargs):
    command = command_cls(integration=integration or _integration(),
                          objects=objects,
                          batch_request=batch_request or _batch_request(),
                          **kwargs)
    return command.run()


SEND_COMMANDS = {
    "products": (products.SendInsertedProducts, products.CheckProducts,
                 _products, ProductBatchRequestResponseDto),
    "prices": (product_prices.SendInsertedPrices, product_prices.CheckPrices,
               _prices, BatchRequestResponseDto),
    "stocks": (product_stocks.SendInsertedStocks, product_stocks.CheckStocks,
               _stocks, BatchRequestResponseDto),
}


class TestSyncMode(unittest.TestCase):
    def test_one_successful_response_per_sent_object(self):
        for name, (send_cls, _check, make, dto) in SEND_COMMANDS.items():
            with self.subTest(name):
                response_data, reports, data = run(send_cls, make(), is_sync=True)
                self.assertEqual([r.sku for r in response_data], SKUS)
                self.assertTrue(all(isinstance(r, dto) for r in response_data))
                self.assertTrue(all(r.status == ResponseStatus.success for r in response_data))
                self.assertTrue(all(r.remote_id for r in response_data))
                self.assertEqual(len({r.remote_id for r in response_data}), len(SKUS))
                self.assertEqual(len(data), len(SKUS))
                self.assertTrue(reports and reports[0].is_ok is not None)

    def test_sync_is_the_default_without_is_sync(self):
        for name, (send_cls, _check, make, _dto) in SEND_COMMANDS.items():
            with self.subTest(name):
                response_data, _reports, _data = run(send_cls, make())
                self.assertEqual([r.sku for r in response_data], SKUS)

    def test_prices_and_stocks_need_product_objects_for_the_sku(self):
        for name, make in (("prices", _prices), ("stocks", _stocks)):
            send_cls = SEND_COMMANDS[name][0]
            with self.subTest(name):
                with self.assertRaises(ValueError) as ctx:
                    run(send_cls, make(with_products=False), is_sync=True)
                self.assertIn("add_product_objects=True", str(ctx.exception))


class TestAsyncMode(unittest.TestCase):
    def test_send_queues_and_check_answers_per_sent_object(self):
        for name, (send_cls, check_cls, make, dto) in SEND_COMMANDS.items():
            with self.subTest(name):
                integration = _integration()
                batch_request = _batch_request()
                response_data, reports, data = run(
                    send_cls, make(), integration=integration,
                    batch_request=batch_request, is_sync=False)

                self.assertFalse(response_data)
                self.assertTrue(batch_request.remote_batch_id)
                self.assertIn(batch_request.remote_batch_id, integration._sent_data)

                checked, _reports, _data = run(
                    check_cls, batch_request, integration=integration,
                    batch_request=batch_request)
                self.assertEqual([r.sku for r in checked], SKUS)
                self.assertTrue(all(isinstance(r, dto) for r in checked))
                self.assertTrue(all(r.status in (ResponseStatus.success, ResponseStatus.fail)
                                    for r in checked))


if __name__ == "__main__":
    unittest.main()
