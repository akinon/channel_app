import os
import unittest
from unittest.mock import MagicMock

# service.py yüklenirken channel_app.core.settings çözülüyor; bu da
# OMNITRON_MODULE/CHANNEL_MODULE gerektiriyor. Test ortamında framework'ün
# kendi integration modüllerini işaret ederek import'u mümkün kılıyoruz.
os.environ.setdefault("OMNITRON_MODULE", "channel_app.omnitron.integration")
os.environ.setdefault("CHANNEL_MODULE", "channel_app.channel.integration")

from channel_app.app.order.service import (
    OrderService,
    _address_lookup_reason,
    _format_address_exception,
)
from channel_app.omnitron.exceptions import (
    CityException,
    CountryException,
    TownshipException,
)


class TestFormatAddressException(unittest.TestCase):
    """
    run: python -m unittest channel_app.app.order.tests.test_service.TestFormatAddressException
    """

    def test_city_exception_includes_field_and_value(self):
        exc = CityException(params={"remote_code": "5_ISTANBUL", "name": "ISTANBUL"})
        message = _format_address_exception(exc)

        self.assertIn("city_mapping_missing", message)
        self.assertIn("5_ISTANBUL", message)
        self.assertIn("il", message)

    def test_country_exception_includes_field_and_value(self):
        exc = CountryException(params={"remote_code": "1_TR", "name": "TR"})
        message = _format_address_exception(exc)

        self.assertIn("country_mapping_missing", message)
        self.assertIn("1_TR", message)
        self.assertIn("ülke", message)

    def test_falls_back_to_name_when_no_remote_code(self):
        exc = TownshipException(params={"name": "KADIKOY"})
        message = _format_address_exception(exc)

        self.assertIn("township_mapping_missing", message)
        self.assertIn("KADIKOY", message)
        self.assertIn("ilçe", message)


class TestAddressLookupReason(unittest.TestCase):
    """
    run: python -m unittest channel_app.app.order.tests.test_service.TestAddressLookupReason
    """

    def test_prefers_mapping_exception(self):
        command = MagicMock()
        command.mapping_exception = CityException(
            params={"remote_code": "5_ISTANBUL"}
        )

        reason = _address_lookup_reason("Teslimat adresi", command)

        self.assertIn("Teslimat adresi", reason)
        self.assertIn("city_mapping_missing", reason)
        self.assertIn("5_ISTANBUL", reason)

    def test_falls_back_to_last_error_response(self):
        command = MagicMock()
        command.mapping_exception = None
        command.last_error_response = "Omnitron 400: address is not valid"

        reason = _address_lookup_reason("Fatura adresi", command)

        self.assertIn("address_lookup_failed", reason)
        self.assertIn("Fatura adresi", reason)
        self.assertIn("Omnitron 400", reason)

    def test_falls_back_to_generic_message(self):
        command = MagicMock()
        command.mapping_exception = None
        command.last_error_response = None

        reason = _address_lookup_reason("Teslimat adresi", command)

        self.assertIn("address_lookup_failed", reason)
        self.assertIn("Teslimat adresi", reason)
        self.assertIn("Mapping ekranından", reason)


class TestCreateOrderAddressResolution(unittest.TestCase):
    """
    run: python -m unittest channel_app.app.order.tests.test_service.TestCreateOrderAddressResolution
    """

    def setUp(self):
        self.service = OrderService()
        self.log_service = MagicMock()

        order = MagicMock()
        order.status = "400"
        order.number = "TESTORDER1"
        order.customer = MagicMock()
        order.shipping_address = MagicMock()
        order.billing_address = MagicMock()

        self.channel_order = MagicMock()
        self.channel_order.order = order

        self.customer = MagicMock(pk=1)

    def _integration(self, address_side_effect):
        integration = MagicMock()
        # get_or_create_customer -> do_action -> [customer]
        integration.do_action.return_value = [self.customer]
        integration.do_action_with_command.side_effect = address_side_effect
        return integration

    def test_shipping_mapping_missing_returns_specific_reason(self):
        failed_cmd = MagicMock()
        failed_cmd.mapping_exception = CityException(
            params={"remote_code": "5_ISTANBUL", "name": "ISTANBUL"}
        )
        integration = self._integration([([], failed_cmd)])

        order, reason = self.service.create_order(
            integration, self.channel_order, log_service=self.log_service
        )

        self.assertIsNone(order)
        self.assertIn("Teslimat adresi", reason)
        self.assertIn("city_mapping_missing", reason)
        self.assertIn("5_ISTANBUL", reason)

    def test_billing_mapping_missing_returns_specific_reason(self):
        ok_cmd = MagicMock()
        shipping_address = MagicMock(pk=10)

        failed_cmd = MagicMock()
        failed_cmd.mapping_exception = TownshipException(
            params={"remote_code": "372_KADIKOY", "name": "KADIKOY"}
        )
        integration = self._integration(
            [([shipping_address], ok_cmd), ([], failed_cmd)]
        )

        order, reason = self.service.create_order(
            integration, self.channel_order, log_service=self.log_service
        )

        self.assertIsNone(order)
        self.assertIn("Fatura adresi", reason)
        self.assertIn("township_mapping_missing", reason)
        self.assertIn("372_KADIKOY", reason)


if __name__ == "__main__":
    unittest.main()
