from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, TestCase, override_settings

from .railkit import (
    RailKitAPIError,
    RailKitConfigurationError,
    RailKitUnavailableError,
    RailKitValidationError,
    check_pnr_status,
    get_train_info,
)
from yatra_registration.models import RailwayTrainInfo


@override_settings(
    RAILKIT_API_KEY="test-key",
    RAILKIT_API_BASE_URL="https://railkit.test/",
    RAILKIT_API_TIMEOUT=7,
)
class RailKitPNRStatusTests(SimpleTestCase):
    @patch("helpers.railkit.requests.get")
    def test_checks_pnr_and_returns_successful_payload(self, get):
        response = Mock(ok=True, status_code=200)
        response.json.return_value = {
            "success": True,
            "data": {"pnr": "1234567890", "passengers": []},
        }
        get.return_value = response

        result = check_pnr_status(" 1234567890 ")

        self.assertEqual(result["data"]["pnr"], "1234567890")
        get.assert_called_once_with(
            "https://railkit.test/api/v1/pnr/1234567890",
            headers={"x-api-key": "test-key", "accept": "application/json"},
            timeout=7,
        )

    def test_rejects_invalid_pnr_without_calling_api(self):
        with self.assertRaises(RailKitValidationError):
            check_pnr_status("12345")

    @override_settings(RAILKIT_API_KEY="")
    def test_requires_api_key(self):
        with self.assertRaises(RailKitConfigurationError):
            check_pnr_status("1234567890")

    @patch("helpers.railkit.requests.get")
    def test_maps_http_errors(self, get):
        response = Mock(ok=False, status_code=404)
        response.json.return_value = {"message": "PNR not found"}
        get.return_value = response

        with self.assertRaisesRegex(RailKitAPIError, "PNR not found") as caught:
            check_pnr_status("1234567890")
        self.assertEqual(caught.exception.status_code, 404)

    @patch("helpers.railkit.requests.get", side_effect=requests.Timeout())
    def test_maps_request_failures(self, get):
        with self.assertRaises(RailKitUnavailableError):
            check_pnr_status("1234567890")


@override_settings(RAILKIT_API_KEY="test-key", RAILKIT_API_BASE_URL="https://railkit.test")
class RailKitTrainInfoCacheTests(TestCase):
    @patch("helpers.railkit.requests.get")
    def test_stores_response_and_reuses_it_without_an_api_key(self, get):
        payload = {"success": True, "data": {"trainInfo": {"train_no": "11019"}, "route": [{"stnCode": "LNL"}]}}
        get.return_value = Mock(ok=True, status_code=200, json=Mock(return_value=payload))
        self.assertEqual(get_train_info("11019"), payload)
        with override_settings(RAILKIT_API_KEY=""):
            self.assertEqual(get_train_info("11019"), payload)
        get.assert_called_once()
        self.assertEqual(RailwayTrainInfo.objects.get(pk="11019").response, payload)

    @patch("helpers.railkit.requests.get")
    def test_invalid_responses_are_not_cached_and_can_be_retried(self, get):
        invalid = {"success": True, "data": {"route": []}}
        valid = {"success": True, "data": {"trainInfo": {"train_no": "11019"}, "route": [{"stnCode": "LNL"}]}}
        get.side_effect = [Mock(ok=True, status_code=200, json=Mock(return_value=invalid)), Mock(ok=True, status_code=200, json=Mock(return_value=valid))]
        with self.assertRaises(RailKitAPIError):
            get_train_info("11019")
        self.assertFalse(RailwayTrainInfo.objects.exists())
        self.assertEqual(get_train_info("11019"), valid)
        self.assertEqual(get.call_count, 2)
