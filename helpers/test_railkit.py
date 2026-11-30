from unittest.mock import Mock, patch

import requests
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .railkit import (
    RailKitAPIError,
    RailKitConfigurationError,
    RailKitUnavailableError,
    RailKitValidationError,
    check_pnr_status,
    get_train_info,
    refresh_pnr_record,
)
from yatra.models import Yatra, YatraJourney
from yatra_registration.models import RailwayPNR, RailwayPNRPassenger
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


@override_settings(RAILKIT_API_KEY="test-key", RAILKIT_API_BASE_URL="https://railkit.test")
class RailKitPNRRefreshTests(TestCase):
    def setUp(self):
        yatra = Yatra.objects.create(
            title="RailKit test", description="", location="Test",
            start_date="2026-11-01", end_date="2026-11-30", capacity=10,
        )
        journey = YatraJourney.objects.create(
            yatra=yatra, type="onward", from_location="Pune (PUNE)",
            to_location="Bhubaneswar (BBS)", start_datetime="2026-11-17T20:30:00+05:30",
            end_datetime="2026-11-19T00:10:00+05:30", mode_of_travel="Train",
            train_number="11019",
        )
        self.pnr = RailwayPNR.objects.create(
            journey=journey, pnr="1234567890", train_name="Old train",
        )
        RailwayPNRPassenger.objects.create(
            pnr_record=self.pnr, serial_number=1, ticket_name="FIRST PERSON",
        )
        RailwayPNRPassenger.objects.create(
            pnr_record=self.pnr, serial_number=2, ticket_name="SECOND PERSON",
        )

    @staticmethod
    def payload(status="RAC", serials=("1", "2")):
        return {
            "success": True,
            "data": {
                "journey": {
                    "source": {"name": "Pune (PUNE)"},
                    "destination": {"name": "Bhubaneswar (BBS)"},
                    "class": "SL", "quota": "GN",
                },
                "train": {"number": "11019", "name": "Konark Express"},
                "chart": {"status": "Prepared"},
                "passengers": [
                    {
                        "serialNumber": serial,
                        "booking": {"status": status, "details": status},
                        "current": {"status": status, "details": status},
                    }
                    for serial in serials
                ],
            },
        }

    @patch("helpers.railkit.check_pnr_status")
    def test_unlocked_pnr_refreshes_all_passengers_and_stays_unlocked(self, check):
        check.return_value = self.payload("RAC")

        refresh_pnr_record(self.pnr)

        self.assertEqual(check.call_count, 1)
        self.assertFalse(RailwayPNR.objects.get(pk=self.pnr.pk).status_locked)
        self.assertEqual(
            set(RailwayPNRPassenger.objects.filter(pnr_record=self.pnr).values_list("current_status", flat=True)),
            {"RAC"},
        )

    @patch("helpers.railkit.check_pnr_status")
    def test_refresh_keeps_each_api_passenger_on_its_serial_number(self, check):
        check.return_value = {
            "success": True,
            "data": {
                "passengers": [
                    {
                        "serialNumber": "1",
                        "booking": {"status": "CNF"},
                        "current": {"status": "CNF", "details": "S1/11", "berthNo": "11"},
                    },
                    {
                        "serialNumber": "2",
                        "booking": {"status": "RAC"},
                        "current": {"status": "RAC", "details": "S1/22", "berthNo": "22"},
                    },
                ],
            },
        }

        refresh_pnr_record(self.pnr)

        rows = {
            row.serial_number: row
            for row in RailwayPNRPassenger.objects.filter(pnr_record=self.pnr)
        }
        self.assertEqual(rows[1].current_status, "CNF")
        self.assertEqual(rows[1].berth_number, "11")
        self.assertEqual(rows[2].current_status, "RAC")
        self.assertEqual(rows[2].berth_number, "22")
        self.assertFalse(RailwayPNR.objects.get(pk=self.pnr.pk).status_locked)

    @patch("helpers.railkit.check_pnr_status")
    def test_fully_confirmed_pnr_locks_and_prevents_future_api_calls(self, check):
        check.return_value = self.payload("CNF")

        refresh_pnr_record(self.pnr)
        refresh_pnr_record(self.pnr)

        self.assertTrue(RailwayPNR.objects.get(pk=self.pnr.pk).status_locked)
        check.assert_called_once_with("1234567890")

    @patch("helpers.railkit.check_pnr_status")
    def test_locked_pnr_is_returned_without_calling_api_or_overwriting_data(self, check):
        self.pnr.status_locked = True
        self.pnr.train_name = "Trusted train"
        self.pnr.save(update_fields=["status_locked", "train_name"])
        check.return_value = self.payload("RAC")

        refresh_pnr_record(self.pnr)

        check.assert_not_called()
        self.pnr.refresh_from_db()
        self.assertEqual(self.pnr.train_name, "Trusted train")
        self.assertEqual(
            set(RailwayPNRPassenger.objects.filter(pnr_record=self.pnr).values_list("current_status", flat=True)),
            {""},
        )

    @patch("helpers.railkit.check_pnr_status")
    def test_different_serial_set_never_locks_pnr(self, check):
        check.return_value = self.payload("CNF", serials=("1", "3"))

        refresh_pnr_record(self.pnr)

        check.assert_called_once_with("1234567890")
        self.assertFalse(RailwayPNR.objects.get(pk=self.pnr.pk).status_locked)

    @patch("helpers.railkit.check_pnr_status")
    def test_recent_check_is_within_cooldown_and_skips_api(self, check):
        self.pnr.last_checked_at = timezone.now()
        self.pnr.save(update_fields=["last_checked_at"])

        refresh_pnr_record(self.pnr)

        check.assert_not_called()
