"""FailedIntegrationService.list sayfalama/total testleri.

Iki bug'in regresyon korumasi:
  - Toplam sayi Omnitron'un gercek `count`'undan gelir (200'de takili degil).
  - Tek-kaynak (Tip filtresiz / order) icin server-side `page` sayfalama;
    offset -> page cevrimi (Omnitron page-based; `offset` calismaz).
  - Cok-kaynak (Tip: Urun = 3 content_type) icin total = kaynak count toplami.

run: python -m unittest channel_app.app.failed_integration.tests.test_service_pagination
"""
import os
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("OMNITRON_MODULE", "channel_app.omnitron.integration")
os.environ.setdefault("CHANNEL_MODULE", "channel_app.channel.integration")
os.environ.setdefault("OMNITRON_CHANNEL_ID", "200")

from channel_app.app.failed_integration import service as fi_service
from channel_app.app.failed_integration.service import FailedIntegrationService


def _resp(payload):
    r = MagicMock()
    r.raise_for_status.return_value = None
    r.ok = True
    r.json.return_value = payload
    return r


class ListPaginationTests(unittest.TestCase):
    def _svc(self):
        # __init__ OMNITRON_CHANNEL_ID okuyor; testte channel_id'yi elle veriyoruz.
        svc = FailedIntegrationService.__new__(FailedIntegrationService)
        svc.channel_id = 200
        return svc

    def _omnitron_cm(self, get_mock):
        api = MagicMock()
        api.base_url = "http://x/api/v1/"
        api.session.get = get_mock
        omni = MagicMock()
        omni.api = api
        omni.channel_id = 200
        cm = MagicMock()
        cm.__enter__.return_value = omni
        cm.__exit__.return_value = False
        return cm

    def test_single_source_uses_page_and_real_count(self):
        svc = self._svc()
        captured = {}

        def fake_get(url, params=None):
            if "failed_integrations" in url:
                captured["params"] = params
                return _resp({"count": 12964, "results": []})
            return _resp({"count": 0, "results": []})

        with patch.object(
            fi_service, "OmnitronIntegration",
            return_value=self._omnitron_cm(fake_get),
        ), patch.object(
            FailedIntegrationService, "_content_types", return_value={}
        ):
            out = svc.list(
                filters={"content_type": None, "is_active": True,
                         "reason_type": None, "q": None},
                limit=250, offset=500,
            )

        # Gercek count (200 degil)
        self.assertEqual(out["total"], 12964)
        # offset 500 / limit 250 -> page 3 (Omnitron page-based)
        self.assertEqual(captured["params"].get("page"), 3)
        self.assertEqual(captured["params"].get("limit"), 250)
        # offset gonderilmemeli (Omnitron'da calismiyor)
        self.assertNotIn("offset", captured["params"])

    def test_single_source_first_page(self):
        svc = self._svc()
        captured = {}

        def fake_get(url, params=None):
            if "failed_integrations" in url:
                captured["params"] = params
                return _resp({"count": 7, "results": []})
            return _resp({"count": 0, "results": []})

        with patch.object(
            fi_service, "OmnitronIntegration",
            return_value=self._omnitron_cm(fake_get),
        ), patch.object(
            FailedIntegrationService, "_content_types", return_value={}
        ):
            out = svc.list(
                filters={"content_type": None, "is_active": True,
                         "reason_type": None, "q": None},
                limit=50, offset=0,
            )

        self.assertEqual(out["total"], 7)
        self.assertEqual(captured["params"].get("page"), 1)

    def test_product_group_total_sums_source_counts(self):
        svc = self._svc()
        counts = iter([5000, 3000, 1000])

        def fake_get(url, params=None):
            if "failed_integrations" in url:
                return _resp({"count": next(counts), "results": []})
            return _resp({"count": 0, "results": []})

        with patch.object(
            fi_service, "OmnitronIntegration",
            return_value=self._omnitron_cm(fake_get),
        ), patch.object(
            FailedIntegrationService, "_content_types",
            return_value={1: "product", 2: "productprice", 3: "productstock"},
        ):
            out = svc.list(
                filters={"content_type": "product", "is_active": True,
                         "reason_type": None, "q": None},
                limit=50, offset=0,
            )

        # 3 kaynagin gercek count toplami
        self.assertEqual(out["total"], 9000)


if __name__ == "__main__":
    unittest.main()
