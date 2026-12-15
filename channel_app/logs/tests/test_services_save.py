"""LogService.save() no-op filtreleme + heartbeat davranışı testleri.

`channel_app.core.settings` import-time `OMNITRON_MODULE`/`CHANNEL_MODULE`
env'leriyle entegrasyon modülü import ettiği için, standalone test ortamında
bunları hafif bir stub'a yönlendiriyoruz. DB'ye/S3'e gerçekten dokunmamak için
`_save_to_db` ve `s3_client` mock'lanır; `save()`'in karar mantığı (no-op mu,
meaningful mı) ve heartbeat üretimi izole şekilde doğrulanır.
"""
import os
import sys
import types
import unittest
from unittest.mock import MagicMock

# --- settings bootstrap (import'tan ÖNCE) ---
_stub = types.ModuleType("channel_app_test_integration_stub")
_stub.OmnitronIntegration = object
_stub.ChannelIntegration = object
sys.modules["channel_app_test_integration_stub"] = _stub
os.environ.setdefault("OMNITRON_MODULE", "channel_app_test_integration_stub")
os.environ.setdefault("CHANNEL_MODULE", "channel_app_test_integration_stub")
os.environ.setdefault("USE_LOCAL_STORAGE", "true")
os.environ.setdefault("LOCAL_STORAGE_PATH", "/tmp/channel_app_test_logs")
for _k in ("DB_USER", "DB_PASSWORD", "DB_HOST", "DB_PORT", "DB_NAME"):
    os.environ.setdefault(_k, "test")

from channel_app.logs.services import LogService  # noqa: E402


class SaveNoOpFilterTest(unittest.TestCase):
    def _service(self) -> LogService:
        # __init__'i atlayarak gerçek engine/S3 client kurulmasını engelliyoruz.
        svc = LogService.__new__(LogService)
        svc.flow = {}
        svc.steps = []
        svc.exceptions = []
        svc.sample_evolution = {}
        svc.s3_client = MagicMock()
        svc.db_engine = MagicMock()
        svc._save_to_db = MagicMock()
        return svc

    def _saved_args(self, svc):
        svc._save_to_db.assert_called_once()
        flow_obj, steps, excs, events, heartbeat = svc._save_to_db.call_args[0]
        return flow_obj, steps, excs, events, heartbeat

    def test_noop_flow_not_persisted_but_heartbeat_written(self):
        """Sıkıcı başarılı tek step -> log_flows'a yazılmaz, heartbeat yazılır."""
        svc = self._service()
        svc.create_flow(name="Fetch Orders")
        with svc.step("get_orders"):
            pass  # remote_io yok, failed yok, exception yok

        svc.save()

        flow_obj, steps, excs, events, heartbeat = self._saved_args(svc)
        self.assertIsNone(flow_obj, "no-op flow log_flows'a yazılmamalı")
        self.assertEqual(steps, [])
        self.assertEqual(events, [])
        self.assertIsNotNone(heartbeat, "heartbeat her koşuda yazılmalı")
        self.assertEqual(heartbeat.flow_name, "Fetch Orders")
        self.assertFalse(heartbeat.persisted)
        # no-op -> S3'e de yazmıyoruz
        svc.s3_client.upload_object.assert_not_called()

    def test_flow_with_exception_is_persisted(self):
        svc = self._service()
        svc.create_flow(name="Fetch Orders")
        try:
            with svc.step("boom"):
                raise ValueError("patladi")
        except ValueError:
            pass

        svc.save()

        flow_obj, steps, excs, events, heartbeat = self._saved_args(svc)
        self.assertIsNotNone(flow_obj, "exception içeren flow yazılmalı")
        self.assertTrue(heartbeat.persisted)
        svc.s3_client.upload_object.assert_called_once()

    def test_flow_with_failed_rows_is_persisted(self):
        svc = self._service()
        svc.create_flow(name="Fetch Orders")
        with svc.step("process_order"):
            svc.record_failed_rows(
                [{"pk": "ORD-1", "content_type": "order", "reason": "x"}],
                step_name="process_order",
            )

        svc.save()

        flow_obj, steps, excs, events, heartbeat = self._saved_args(svc)
        self.assertIsNotNone(flow_obj, "failed row içeren flow yazılmalı")
        self.assertTrue(heartbeat.persisted)
        self.assertEqual(heartbeat.last_failed_rows_count, 1)
        # failed row -> entity event üretilmeli
        self.assertTrue(len(events) >= 1)

    def test_bare_remote_io_without_rows_not_persisted(self):
        """Çıplak remote_io (gönderilen/başarısız satır yok) -> no-op, yazılmaz.

        Polling/report adımları (Check Products, result_report) remote_io olsa da
        gerçek iş yapmadıysa flow loglanmamalı.
        """
        svc = self._service()
        svc.create_flow(name="Check Products")
        with svc.step("check_products", remote_io=True):
            pass

        svc.save()

        flow_obj, steps, excs, events, heartbeat = self._saved_args(svc)
        self.assertIsNone(flow_obj, "satırsız remote_io flow log_flows'a yazılmamalı")
        self.assertFalse(heartbeat.persisted)
        svc.s3_client.upload_object.assert_not_called()

    def test_flow_with_outbound_rows_is_persisted(self):
        """Gönderilen satır (outbound_payload) olan flow yazılır."""
        svc = self._service()
        svc.create_flow(name="Fetch Orders")
        with svc.step("process_order", remote_io=True):
            svc.record_outbound(
                [type("O", (), {"number": "ORD-1", "status": "approved"})()],
                step_name="process_order",
            )

        svc.save()

        flow_obj, steps, excs, events, heartbeat = self._saved_args(svc)
        self.assertIsNotNone(flow_obj, "gönderilen satır içeren flow yazılmalı")
        self.assertTrue(heartbeat.persisted)
        self.assertTrue(len(events) >= 1)


if __name__ == "__main__":
    unittest.main()
