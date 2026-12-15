"""OmnitronCommandInterface.run() hata detayını yakalıyor mu (OMNI-3896).

send() bir AppException (ör. OrderException) fırlattığında run() bunu yutup
`[]` döner; ama Omnitron ham yanıtını `last_error_response`'a yazmalı ki
çağıran (create_order) generic mesaj yerine gerçek sebebi loglayabilsin.
"""
import unittest
from unittest.mock import MagicMock

from channel_app.core.commands import OmnitronCommandInterface
from channel_app.omnitron.exceptions import OrderException


class _FailingCommand(OmnitronCommandInterface):
    def get_data(self):
        return {}

    def validated_data(self, data):
        return data

    def send(self, validated_data):
        raise OrderException(params="Omnitron 400: order.amount is required")

    def normalize_response(self, data, response):
        return response


class TestCommandErrorCapture(unittest.TestCase):
    def _make(self):
        cmd = _FailingCommand(integration=MagicMock())
        # finally'deki rapor gönderimini ve batch_service güncellemesini izole et
        # (omnisdk client/batch_request gerektirmesin) — test hata yakalamaya odaklı.
        cmd.send_error_report = MagicMock()
        cmd.check_run = MagicMock(return_value=False)
        return cmd

    def test_run_stores_last_error_response(self):
        cmd = self._make()
        result = cmd.run()
        # run() hatayı yutar, boş döner
        self.assertEqual(result, [])
        # ama Omnitron ham yanıtı komut üzerinde saklanır
        self.assertEqual(
            cmd.last_error_response, "Omnitron 400: order.amount is required"
        )

    def test_unset_before_run(self):
        cmd = self._make()
        self.assertIsNone(getattr(cmd, "last_error_response", None))


if __name__ == "__main__":
    unittest.main()
