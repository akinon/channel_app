"""The log screen must show real work: what was sent to the marketplace and which
rows it rejected. Before this, no service called `record_outbound` or
`record_failed_rows`, so the "meaningful flow" filter dropped every successful
or partially failed run.
"""
import ast
import os
import pathlib
import sys
import types
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# --- settings bootstrap (before importing channel_app modules) ---
_stub = types.ModuleType("channel_app_test_integration_stub")
_stub.OmnitronIntegration = object
_stub.ChannelIntegration = object
sys.modules.setdefault("channel_app_test_integration_stub", _stub)
os.environ.setdefault("OMNITRON_MODULE", "channel_app_test_integration_stub")
os.environ.setdefault("CHANNEL_MODULE", "channel_app_test_integration_stub")
os.environ.setdefault("USE_LOCAL_STORAGE", "true")
os.environ.setdefault("LOCAL_STORAGE_PATH", "/tmp/channel_app_test_logs")
for _k in ("DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME"):
    os.environ.setdefault(_k, "test")

from omnisdk.omnitron.models import Order, Product  # noqa: E402

from channel_app.core.data import (  # noqa: E402
    BatchRequestResponseDto,
    ErrorReportDto,
    OrderBatchRequestResponseDto,
    ProductBatchRequestResponseDto,
)
from channel_app.logs.services import LogService, rejected_rows  # noqa: E402
from channel_app.omnitron.constants import ContentType, ResponseStatus  # noqa: E402

APP_DIR = pathlib.Path(__file__).resolve().parents[2] / "app"


class HarnessLogService(LogService):
    """LogService without DB engine / storage; captures what save() persists."""

    def __init__(self):
        self.flow = {}
        self.steps = []
        self.exceptions = []
        self.sample_evolution = {}
        self.s3_client = MagicMock()
        self.db_engine = MagicMock()
        self._save_to_db = MagicMock()
        HarnessLogService.last = self

    def persisted(self):
        self._save_to_db.assert_called_once()
        return self._save_to_db.call_args[0]


def _products(n):
    return [Product(pk=i, sku=f"SKU-{i}") for i in range(1, n + 1)]


def _responses(products, rejected_sku=None, message="Barkod hatalı"):
    return [
        ProductBatchRequestResponseDto(
            status=ResponseStatus.fail if p.sku == rejected_sku else ResponseStatus.success,
            sku=p.sku,
            remote_id=None if p.sku == rejected_sku else f"R-{p.pk}",
            message=message if p.sku == rejected_sku else "",
        )
        for p in products
    ]


class TestRejectedRows(unittest.TestCase):
    """Marketplace rejections become failed rows with the reason."""

    def test_product_stock_and_price_rows_use_sku(self):
        rows = rejected_rows(
            [
                BatchRequestResponseDto(status=ResponseStatus.fail, sku="S1", message="x"),
                BatchRequestResponseDto(status=ResponseStatus.success, sku="S2"),
            ],
            ContentType.product_stock.value,
        )
        self.assertEqual(
            rows, [{"sku": "S1", "content_type": "productstock", "reason": "x"}]
        )

    def test_order_rows_use_order_number(self):
        rows = rejected_rows(
            [OrderBatchRequestResponseDto(status=ResponseStatus.fail, remote_id="", number="N-1")],
            ContentType.order.value,
        )
        self.assertEqual(
            rows,
            [{"pk": "N-1", "content_type": "order", "reason": "rejected_by_channel"}],
        )

    def test_tolerates_garbage(self):
        for value in (None, {}, "x", [None, 1, object()], [{"status": "FAIL"}]):
            rejected_rows(value, "product")  # must not raise


class TestRecordChannelResponse(unittest.TestCase):
    def test_sent_and_rejected_rows_make_flow_persisted(self):
        """8 sent, 1 rejected."""
        products = _products(8)
        svc = HarnessLogService()
        svc.create_flow(name="Insert Products")
        with svc.step("send_inserted_products"):
            svc.record_channel_response(
                sent=products,
                responses=_responses(products, rejected_sku="SKU-7"),
                content_type=ContentType.product.value,
            )
        svc.save()

        flow_obj, _steps, _excs, events, heartbeat = svc.persisted()
        self.assertIsNotNone(flow_obj)
        self.assertEqual(flow_obj.failed_rows_count, 1)
        sent = [e for e in events if e.event_kind == "sent"]
        failed = [e for e in events if e.event_kind == "failed"]
        self.assertEqual(len(sent), 8)
        self.assertEqual([(e.entity_id, e.summary) for e in failed],
                         [("SKU-7", {"reason": "Barkod hatalı"})])
        self.assertTrue(heartbeat.persisted)

    def test_empty_run_is_not_persisted(self):
        """A run that sent nothing is not persisted (heartbeat only)."""
        svc = HarnessLogService()
        svc.create_flow(name="Insert Products")
        with svc.step("send_inserted_products"):
            svc.record_channel_response(sent=[], responses=[], content_type="product")
        svc.save()
        flow_obj, *_rest, heartbeat = svc.persisted()
        self.assertIsNone(flow_obj)
        self.assertFalse(heartbeat.persisted)

    def test_recording_never_breaks_the_flow(self):
        """A logging failure never breaks the integration flow."""
        svc = HarnessLogService()
        svc.create_flow(name="Insert Products")
        with svc.step("send_inserted_products"):
            with patch.object(LogService, "record_outbound", side_effect=RuntimeError("boom")):
                svc.record_channel_response(sent=_products(1), responses=None,
                                            content_type="product")
        self.assertEqual(svc.exceptions, [])

    def test_stocks_and_prices_with_product_pk_are_recorded(self):
        """Default stock/price flows send ProductStock/ProductPrice whose
        `product` is a pk, not a Product object (E2E finding)."""
        from omnisdk.omnitron.models import ProductPrice, ProductStock

        for step, obj in (
            ("send_inserted_stocks", ProductStock(pk=1, product=550, stock=5)),
            ("send_updated_prices", ProductPrice(pk=2, product=551, price="9.99")),
        ):
            with self.subTest(step=step):
                svc = HarnessLogService()
                svc.create_flow(name=step)
                with svc.step(step):
                    svc.record_channel_response(sent=[obj], responses=None,
                                                content_type="productstock")
                svc.save()
                flow_obj, _steps, _excs, events, _hb = svc.persisted()
                self.assertIsNotNone(flow_obj, f"{step} with sent rows must be logged")
                self.assertEqual([(e.entity_type, e.entity_id) for e in events],
                                 [("product", str(obj.product))])

    def test_deleted_products_have_a_summary_builder(self):
        svc = HarnessLogService()
        svc.create_flow(name="Delete Products")
        ia = SimpleNamespace(remote_id="R-1", object_id=1,
                             content_object=SimpleNamespace(sku="SKU-1"))
        with svc.step("send_deleted_products"):
            svc.record_channel_response(sent=[ia], responses=None, content_type="product")
        svc.save()
        flow_obj, *_rest = svc.persisted()
        self.assertIsNotNone(flow_obj)


def _channel_calls(tree):
    """Yields (call, enclosing body, index) for ChannelIntegration().do_action(key=send_*/check_*)."""
    for node in ast.walk(tree):
        for field in ("body", "orelse", "finalbody"):
            body = getattr(node, field, None)
            if not isinstance(body, list):
                continue
            for index, stmt in enumerate(body):
                call = getattr(stmt, "value", None)
                if not (isinstance(stmt, ast.Assign) and isinstance(call, ast.Call)):
                    continue
                func = call.func
                if not (isinstance(func, ast.Attribute) and func.attr == "do_action"
                        and isinstance(func.value, ast.Call)
                        and getattr(func.value.func, "id", None) == "ChannelIntegration"):
                    continue
                key = next((k.value.value for k in call.keywords
                            if k.arg == "key" and isinstance(k.value, ast.Constant)), None)
                if key and key.startswith(("send_", "check_")):
                    yield key, body, index


class TestServicesAreWired(unittest.TestCase):
    """Every send_*/check_* channel call records its result."""

    def test_every_channel_send_and_check_records_response(self):
        found = 0
        for path in sorted(APP_DIR.glob("*/service.py")):
            tree = ast.parse(path.read_text())
            for key, body, index in _channel_calls(tree):
                found += 1
                nxt = body[index + 1] if index + 1 < len(body) else None
                call = getattr(nxt, "value", None)
                ok = (isinstance(call, ast.Call)
                      and getattr(call.func, "attr", None) == "record_channel_response")
                self.assertTrue(ok, f"{path.parent.name}/service.py: {key} is not followed "
                                    f"by log_service.record_channel_response(...)")
        self.assertGreaterEqual(found, 18)


class FakeOmnitron:
    def __init__(self, products):
        self.products = products
        self.channel_id = 1
        self.batch_request = SimpleNamespace(objects=None, local_batch_id="L1", pk=1)

    def __call__(self, *args, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def do_action(self, key, **kwargs):
        if key == "get_inserted_products":
            return self.products
        return kwargs.get("objects")


class TestInsertProductsEndToEnd(unittest.TestCase):
    """Sent and rejected rows through ProductService.insert_products with fakes."""

    def test_insert_products_logs_sent_and_rejected(self):
        from channel_app.app.product import service as product_service

        products = _products(8)
        channel = MagicMock()
        channel.return_value.do_action.return_value = (
            _responses(products, rejected_sku="SKU-3"),
            [ErrorReportDto(action_content_type="product", action_object_id=1,
                            modified_date="", is_ok=True)],
            products,
        )
        with patch.object(product_service, "OmnitronIntegration", FakeOmnitron(products)), \
                patch.object(product_service, "ChannelIntegration", channel), \
                patch.object(product_service, "LogService", HarnessLogService):
            product_service.ProductService().insert_products(is_sync=True)

        flow_obj, _steps, _excs, events, _hb = HarnessLogService.last.persisted()
        self.assertIsNotNone(flow_obj, "Insert Products with real work must be logged")
        self.assertEqual(flow_obj.failed_rows_count, 1)
        self.assertEqual(sum(e.event_kind == "sent" for e in events), 8)


class TestFetchAndCreateOrder(unittest.TestCase):
    """create_order returns (order, reason); both outcomes are logged."""

    def test_success_and_failure_are_recorded(self):
        from channel_app.app.order import service as order_service

        def channel_orders():
            for number in ("N-1", "N-2"):
                dto = SimpleNamespace(order=SimpleNamespace(number=number))
                yield dto, [], None

        channel = MagicMock()
        channel.return_value.do_action.return_value = channel_orders()
        omnitron = FakeOmnitron([])
        created = Order(pk=10, number="N-1")

        def create_order(*, omnitron_integration, channel_order, log_service=None):
            self.assertIsNotNone(log_service, "steps must go to the OrderSync flow")
            if channel_order.order.number == "N-1":
                omnitron_integration.batch_request.objects = [{"pk": 10}]
                return created, None
            omnitron_integration.batch_request.objects = [{"pk": "stale"}]
            return None, "city_mapping_missing: 34_ISTANBUL"

        svc = order_service.OrderService()
        with patch.object(order_service, "OmnitronIntegration", omnitron), \
                patch.object(order_service, "ChannelIntegration", channel), \
                patch.object(order_service, "LogService", HarnessLogService), \
                patch.object(order_service.OrderService, "batch_service"), \
                patch.object(order_service.OrderService, "create_order",
                             side_effect=create_order):
            svc.fetch_and_create_order()

        self.assertEqual(omnitron.batch_request.objects, [{"pk": 10}],
                         "failed orders must not add batch objects")
        flow_obj, _steps, _excs, events, _hb = HarnessLogService.last.persisted()
        self.assertIsNotNone(flow_obj)
        self.assertEqual(flow_obj.failed_rows_count, 1)
        kinds = sorted((e.event_kind, e.entity_id) for e in events)
        self.assertEqual(kinds, [("failed", "N-2"), ("sent", "N-1")])
        failed = next(e for e in events if e.event_kind == "failed")
        self.assertEqual(failed.entity_type, "order_number")
        self.assertIn("city_mapping_missing", failed.summary["reason"])


if __name__ == "__main__":
    unittest.main()
