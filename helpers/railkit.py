"""RailKit API client helpers."""

from typing import Any
import re

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone


DEFAULT_RAILKIT_API_BASE_URL = "https://api.railkit.in"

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
    """Return saved route information, fetching it from RailKit if needed."""
    train_number = str(train_number).strip()
    if not train_number.isdigit() or not 1 <= len(train_number) <= 5:
        raise RailKitValidationError("Train number must contain 1 to 5 digits.")

    from yatra_registration.models import RailwayTrainInfo

    cached = RailwayTrainInfo.objects.filter(train_number=train_number).first()
    if cached is not None:
        return cached.response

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
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("route"), list) or not data["route"]:
        raise RailKitAPIError("RailKit did not return a train route.")
    train_info = data.get("trainInfo") or {}
    if not isinstance(train_info, dict):
        raise RailKitAPIError("RailKit returned invalid train information.")
    route_train = str(train_info.get("train_no") or "").strip()
    if route_train and route_train != train_number:
        raise RailKitAPIError("RailKit returned information for a different train.")
    cached, _ = RailwayTrainInfo.objects.get_or_create(
        train_number=train_number, defaults={"response": payload}
    )
    return cached.response


def refresh_pnr_record(pnr_record):
    """Refresh a stored RailwayPNR and its passenger statuses from RailKit.

    Ticket names and registration mappings are intentionally preserved because
    RailKit identifies passengers by serial number rather than by name.
    """
    with transaction.atomic():
        from yatra_registration.models import RailwayPNR, RailwayPNRPassenger

        pnr_record = RailwayPNR.objects.select_for_update().get(pk=pnr_record.pk)
        if pnr_record.status_locked:
            return pnr_record

        payload = check_pnr_status(pnr_record.pnr)
        data = payload.get("data", {})
        journey = data.get("journey") or {}
        chart = data.get("chart") or {}
        train = data.get("train") or {}
        source = journey.get("source") or {}
        destination = journey.get("destination") or {}

        pnr_record.train_number = str(train.get("number") or pnr_record.train_number or "")
        pnr_record.train_name = str(train.get("name") or pnr_record.train_name or "")
        pnr_record.from_location = str(source.get("name") or pnr_record.from_location or "")
        pnr_record.to_location = str(destination.get("name") or pnr_record.to_location or "")
        pnr_record.class_code = str(journey.get("class") or pnr_record.class_code or "")
        pnr_record.quota = str(journey.get("quota") or pnr_record.quota or "")
        pnr_record.chart_status = str(chart.get("status") or "")
        pnr_record.raw_response = payload
        pnr_record.last_checked_at = timezone.now()
        pnr_record.status_locked = False
        pnr_record.save(update_fields=[
            "train_number", "train_name", "from_location", "to_location",
            "class_code", "quota", "chart_status", "raw_response",
            "last_checked_at", "status_locked", "updated_at",
        ])

        api_passengers = data.get("passengers") or []
        for fallback_serial, passenger in enumerate(api_passengers, 1):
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
        stored_passengers = list(
            RailwayPNRPassenger.objects.filter(pnr_record=pnr_record)
        )
        stored_serials = {passenger.serial_number for passenger in stored_passengers}
        refreshed_serials = {
            int(re.search(r"\d+", str(p.get("serialNumber") or "")).group())
            if re.search(r"\d+", str(p.get("serialNumber") or ""))
            else index
            for index, p in enumerate(api_passengers, 1)
        }
        pnr_record.status_locked = bool(
            api_passengers
            and refreshed_serials == stored_serials
            and all(
                re.search(
                    r"\b(?:CNF|CONFIRMED)\b",
                    f"{passenger.current_status} {passenger.current_details}",
                    re.IGNORECASE,
                )
                for passenger in stored_passengers
            )
        )
        pnr_record.save(update_fields=["status_locked", "updated_at"])
    return pnr_record
