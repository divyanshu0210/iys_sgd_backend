"""RailKit API client helpers."""

from typing import Any
import re

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone


DEFAULT_RAILKIT_API_BASE_URL = "https://api.railkit.in"

# Temporary development fixture for the route supplied during development.
# It is only used when RAILKIT_USE_STATIC_TRAIN_INFO=True.
STATIC_TRAIN_INFO = {
    "11019": {
        "success": True,
        "data": {
            "trainInfo": {
                "train_no": "11019",
                "train_name": "KONARK EXPRESS",
                "from_stn_code": "CSMT",
                "to_stn_code": "BBSN",
            },
            "route": [
                {"stnCode": code, "stnName": name}
                for code, name in [
                    ("CSMT", "C SHIVAJI MAH T"), ("DR", "DADAR"),
                    ("TNA", "THANE"), ("KYN", "KALYAN JN"),
                    ("KJT", "KARJAT"), ("LNL", "LONAVALA"),
                    ("PUNE", "PUNE JN"), ("DD", "DAUND JN"),
                    ("SUR", "SOLAPUR JN"), ("KLBG", "KALABURAGI"),
                    ("SDB", "SHAHABAD"), ("WADI", "WADI JN"),
                    ("SEM", "SEDAM"), ("TDU", "TANDUR"),
                    ("LPI", "LINGAMPALLI"), ("BMT", "BEGAMPET"),
                    ("SC", "SECUNDERABAD JN"), ("KZJ", "KAZIPET JN"),
                    ("WL", "WARANGAL"), ("MABD", "MAHBUBABAD"),
                    ("KMT", "KHAMMAM"), ("MDR", "MADHIRA"),
                    ("BZA", "VIJAYAWADA JN"), ("EE", "ELURU"),
                    ("TDD", "TADEPALLIGUDEM"), ("NDD", "NIDADAVOLU JN"),
                    ("RJY", "RAJAMUNDRY"), ("SLO", "SAMALKOT JN"),
                    ("PAP", "PITHAPURAM"), ("TUNI", "TUNI"),
                    ("AKP", "ANAKAPALLE"), ("VSKP", "VISAKHAPATNAM"),
                    ("VZM", "VIZIANAGRAM JN"), ("CHE", "SRIKAKULAM ROAD"),
                    ("PSA", "PALASA"), ("SPT", "SOMPETA"),
                    ("IPM", "ICHCHPURAM"), ("BAM", "BRAHMAPUR"),
                    ("CAP", "CHATRAPUR"), ("BALU", "BALUGAN"),
                    ("KUR", "KHURDA ROAD JN"), ("BBS", "BHUBANESWAR"),
                    ("MCS", "MANCHESWAR"), ("BBSN", "BHUBANESWAR NEW JN"),
                ]
            ],
        },
    }
}

# The pasted development response contains schedule data for these commonly
# used boarding/interchange stations. Other stations remain selectable but
# require manual date/time entry when using the static fixture.
_STATIC_TRAIN_TIMES = {
    "CSMT": {"arrival": "--", "departure": "14:00", "day": "1"},
    "LNL": {"arrival": "16:27", "departure": "16:30", "day": "1"},
    "PUNE": {"arrival": "17:55", "departure": "18:00", "day": "1"},
    "SC": {"arrival": "03:30", "departure": "03:40", "day": "2"},
    "BZA": {"arrival": "09:20", "departure": "09:35", "day": "2"},
    "VSKP": {"arrival": "15:40", "departure": "16:00", "day": "2"},
    "BBS": {"arrival": "23:35", "departure": "23:55", "day": "2"},
    "BBSN": {"arrival": "00:20", "departure": "--", "day": "3"},
}
for _code, _arrival, _departure, _day in [
    ("DR", "14:12", "14:15", 1), ("TNA", "14:33", "14:35", 1),
    ("KYN", "14:55", "14:58", 1), ("KJT", "15:36", "15:38", 1),
    ("DD", "19:10", "19:12", 1), ("SUR", "21:40", "21:45", 1),
    ("KLBG", "23:07", "23:10", 1), ("SDB", "23:38", "23:40", 1),
    ("WADI", "00:13", "00:15", 2), ("SEM", "00:49", "00:50", 2),
    ("TDU", "01:19", "01:20", 2), ("LPI", "02:39", "02:40", 2),
    ("BMT", "03:09", "03:10", 2), ("KZJ", "05:38", "05:40", 2),
    ("WL", "05:58", "06:00", 2), ("MABD", "06:49", "06:50", 2),
    ("KMT", "07:24", "07:25", 2), ("MDR", "07:59", "08:00", 2),
    ("EE", "10:18", "10:20", 2), ("TDD", "10:58", "11:00", 2),
    ("NDD", "11:18", "11:20", 2), ("RJY", "11:58", "12:00", 2),
    ("SLO", "12:48", "12:50", 2), ("PAP", "13:03", "13:05", 2),
    ("TUNI", "13:38", "13:40", 2), ("AKP", "14:28", "14:30", 2),
    ("VZM", "16:55", "17:00", 2), ("CHE", "17:48", "17:50", 2),
    ("PSA", "19:04", "19:06", 2), ("SPT", "19:31", "19:33", 2),
    ("IPM", "19:46", "19:48", 2), ("BAM", "20:10", "20:20", 2),
    ("CAP", "20:45", "20:47", 2), ("BALU", "21:33", "21:35", 2),
    ("KUR", "22:15", "22:20", 2), ("MCS", "00:02", "00:04", 3),
]:
    _STATIC_TRAIN_TIMES[_code] = {"arrival": _arrival, "departure": _departure, "day": str(_day)}
STATIC_TRAIN_INFO["11019"]["data"]["route"] = [
    {**stop, **_STATIC_TRAIN_TIMES.get(stop["stnCode"], {})}
    for stop in STATIC_TRAIN_INFO["11019"]["data"]["route"]
]


class RailKitError(Exception):
    """Base exception for RailKit integration failures."""


class RailKitConfigurationError(RailKitError):
    """Raised when the RailKit client is not configured."""


class RailKitValidationError(RailKitError):
    """Raised when the supplied PNR is not valid."""


class RailKitAPIError(RailKitError):
    """Raised when RailKit returns an unsuccessful response."""

    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class RailKitUnavailableError(RailKitError):
    """Raised when RailKit cannot be reached."""


def check_pnr_status(pnr: str) -> dict[str, Any]:
    """Fetch the current PNR status from RailKit.

    The complete successful RailKit response is returned, including its
    ``success`` and ``data`` fields. The API key is read only from settings
    and is never included in the returned value.
    """
    pnr = str(pnr).strip()
    if len(pnr) != 10 or not pnr.isdigit():
        raise RailKitValidationError("PNR must contain exactly 10 digits.")

    api_key = str(getattr(settings, "RAILKIT_API_KEY", "")).strip()
    if not api_key:
        raise RailKitConfigurationError("RAILKIT_API_KEY is not configured.")

    base_url = str(
        getattr(settings, "RAILKIT_API_BASE_URL", DEFAULT_RAILKIT_API_BASE_URL)
    ).rstrip("/")
    timeout = getattr(settings, "RAILKIT_API_TIMEOUT", 10)
    url = f"{base_url}/api/v1/pnr/{pnr}"

    try:
        response = requests.get(
            url,
            headers={"x-api-key": api_key, "accept": "application/json"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise RailKitUnavailableError("RailKit could not be reached.") from exc

    try:
        payload = response.json()
    except ValueError as exc:
        raise RailKitAPIError(
            "RailKit returned an invalid JSON response.",
            status_code=response.status_code,
        ) from exc

    if not response.ok:
        detail = payload.get("message") if isinstance(payload, dict) else None
        message = detail or f"RailKit returned HTTP {response.status_code}."
        raise RailKitAPIError(message, status_code=response.status_code)

    if not isinstance(payload, dict) or payload.get("success") is not True:
        detail = payload.get("message") if isinstance(payload, dict) else None
        raise RailKitAPIError(detail or "RailKit did not return a successful result.")

    return payload


def get_train_info(train_number: str) -> dict[str, Any]:
    """Fetch route information for a train from RailKit."""
    train_number = str(train_number).strip()
    if not train_number.isdigit() or not 1 <= len(train_number) <= 5:
        raise RailKitValidationError("Train number must contain 1 to 5 digits.")

    if getattr(settings, "RAILKIT_USE_STATIC_TRAIN_INFO", False):
        static_info = STATIC_TRAIN_INFO.get(train_number)
        if static_info:
            return static_info

    api_key = str(getattr(settings, "RAILKIT_API_KEY", "")).strip()
    if not api_key:
        raise RailKitConfigurationError("RAILKIT_API_KEY is not configured.")
    base_url = str(
        getattr(settings, "RAILKIT_API_BASE_URL", DEFAULT_RAILKIT_API_BASE_URL)
    ).rstrip("/")
    timeout = getattr(settings, "RAILKIT_API_TIMEOUT", 10)

    try:
        response = requests.get(
            f"{base_url}/api/v1/trains/{train_number}/info",
            headers={"x-api-key": api_key, "accept": "application/json"},
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise RailKitUnavailableError("RailKit could not be reached.") from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise RailKitAPIError(
            "RailKit returned an invalid JSON response.",
            status_code=response.status_code,
        ) from exc
    if not response.ok:
        detail = payload.get("error") or payload.get("message") if isinstance(payload, dict) else None
        raise RailKitAPIError(detail or f"RailKit returned HTTP {response.status_code}.", status_code=response.status_code)
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise RailKitAPIError("RailKit did not return train information.")
    return payload


def refresh_pnr_record(pnr_record):
    """Refresh a stored RailwayPNR and its passenger statuses from RailKit.

    Ticket names and registration mappings are intentionally preserved because
    RailKit identifies passengers by serial number rather than by name.
    """
    from yatra_registration.models import RailwayPNRPassenger

    payload = check_pnr_status(pnr_record.pnr)
    data = payload.get("data", {})
    journey = data.get("journey") or {}
    chart = data.get("chart") or {}
    train = data.get("train") or {}
    source = journey.get("source") or {}
    destination = journey.get("destination") or {}

    with transaction.atomic():
        pnr_record.train_number = str(train.get("number") or pnr_record.train_number or "")
        pnr_record.train_name = str(train.get("name") or pnr_record.train_name or "")
        pnr_record.from_location = str(source.get("name") or pnr_record.from_location or "")
        pnr_record.to_location = str(destination.get("name") or pnr_record.to_location or "")
        pnr_record.class_code = str(journey.get("class") or pnr_record.class_code or "")
        pnr_record.quota = str(journey.get("quota") or pnr_record.quota or "")
        pnr_record.chart_status = str(chart.get("status") or "")
        pnr_record.raw_response = payload
        pnr_record.last_checked_at = timezone.now()
        pnr_record.save()

        for fallback_serial, passenger in enumerate(data.get("passengers") or [], 1):
            serial_text = str(passenger.get("serialNumber") or "")
            serial_match = re.search(r"\d+", serial_text)
            serial = int(serial_match.group()) if serial_match else fallback_serial
            booking = passenger.get("booking") or {}
            current = passenger.get("current") or {}
            passenger_record, created = RailwayPNRPassenger.objects.get_or_create(
                pnr_record=pnr_record,
                serial_number=serial,
                defaults={"ticket_name": serial_text or f"Passenger {serial}"},
            )
            for field, value in {
                    "booking_status": str(booking.get("status") or ""),
                    "booking_details": str(booking.get("details") or ""),
                    "current_status": str(current.get("status") or ""),
                    "current_details": str(current.get("details") or ""),
                    "coach": str(current.get("coach") or booking.get("coach") or ""),
                    "berth_number": str(current.get("berthNo") or booking.get("berthNo") or ""),
                    "berth_code": str(current.get("berthCode") or booking.get("berthCode") or ""),
                    "raw_data": passenger,
                }.items():
                setattr(passenger_record, field, value)
            passenger_record.save(update_fields=[
                "booking_status", "booking_details", "current_status", "current_details",
                "coach", "berth_number", "berth_code", "raw_data",
            ])
    return pnr_record
