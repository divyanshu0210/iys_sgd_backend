from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, override_settings

from .railkit import (
    RailKitAPIError,
    RailKitConfigurationError,
    RailKitUnavailableError,
    RailKitValidationError,
    check_pnr_status,
)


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
