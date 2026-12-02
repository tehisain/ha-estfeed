"""Estfeed API client and data types."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Self

import aiohttp

from .const import (
    API_BASE_URL,
    KEYCLOAK_TOKEN_URL,
    MAX_EICS_PER_REQUEST,
    RATE_LIMIT_SECONDS,
    RECENT_REQUESTS_BUFFER_SIZE,
    REQUEST_TIMEOUT_SECONDS,
    TOKEN_REFRESH_MARGIN_SECONDS,
    CommodityType,
    Kind,
    Resolution,
)

_LOGGER = logging.getLogger(__name__)
_MAX_ERROR_PAYLOAD_CHARS = 500


def _truncate_payload(payload: Any) -> str:
    """Bound raw error payload strings so huge HTML pages don't bloat logs."""
    text = str(payload)
    if len(text) > _MAX_ERROR_PAYLOAD_CHARS:
        return text[:_MAX_ERROR_PAYLOAD_CHARS] + "..."
    return text


def _parse_iso(s: str) -> datetime:
    """Parse an ISO-8601 datetime string from the Estfeed API."""
    # Estfeed returns "...Z"; Python's fromisoformat handles "+00:00".
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    return datetime.fromisoformat(s)


@dataclass(frozen=True, slots=True)
class Period:
    """An access-validity period for a metering point."""

    start: datetime
    end: datetime | None


@dataclass(frozen=True, slots=True)
class MeteringPoint:
    """A metering point exposed by the API key."""

    eic: str
    commodity_type: CommodityType
    periods: list[Period]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Self:
        return cls(
            eic=raw["eic"],
            commodity_type=CommodityType(raw["commodityType"]),
            periods=[
                Period(
                    start=_parse_iso(p["from"]),
                    end=_parse_iso(p["to"]) if p.get("to") else None,
                )
                for p in raw.get("periods", [])
            ],
        )


@dataclass(frozen=True, slots=True)
class AccountingInterval:
    """One accounting interval from the metering-data response."""

    period_start: datetime
    consumption_kwh: float | None
    production_kwh: float | None
    consumption_m3: float | None
    production_m3: float | None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Self:
        return cls(
            period_start=_parse_iso(raw["periodStart"]),
            consumption_kwh=raw.get("consumptionKwh"),
            production_kwh=raw.get("productionKwh"),
            consumption_m3=raw.get("consumptionM3"),
            production_m3=raw.get("productionM3"),
        )


def interval_value(interval: AccountingInterval, kind: Kind) -> float | None:
    """Return the kWh/m³ value for a kind, falling back across units.

    Single canonical implementation shared by the coordinator, statistics
    writer, pricing helpers, and sensors.
    """
    if kind == Kind.CONSUMPTION:
        if interval.consumption_kwh is not None:
            return interval.consumption_kwh
        return interval.consumption_m3
    if interval.production_kwh is not None:
        return interval.production_kwh
    return interval.production_m3


@dataclass(frozen=True, slots=True)
class MeterError:
    """Per-meter error embedded in a 200 response."""

    id: str
    message: str
    code: str
    trace_id: str
    args: list[Any]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Self:
        return cls(
            id=raw["id"],
            message=raw["message"],
            code=raw["code"],
            trace_id=raw["traceId"],
            args=list(raw.get("args", [])),
        )


@dataclass(frozen=True, slots=True)
class MeterData:
    """Metering data for one meter."""

    eic: str
    intervals: list[AccountingInterval]
    error: MeterError | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Self:
        return cls(
            eic=raw["meteringPointEic"],
            intervals=[
                AccountingInterval.from_dict(it) for it in raw.get("accountingIntervals", [])
            ],
            error=MeterError.from_dict(raw["error"]) if raw.get("error") else None,
        )


class EstfeedClient:
    """HTTP client for the Estfeed public API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        client_id: str,
        client_secret: str,
    ) -> None:
        self._session = session
        self._client_id = client_id
        self._client_secret = client_secret
        self._token: str | None = None
        self._token_expires_at: float = 0.0  # monotonic
        self._token_lock = asyncio.Lock()
        self._rate_lock = asyncio.Lock()
        self._last_request_at: float | None = None
        self.recent_requests: deque[dict[str, Any]] = deque(maxlen=RECENT_REQUESTS_BUFFER_SIZE)

    async def _invalidate_token(self) -> None:
        """Clear any cached bearer token so the next request fetches a fresh one."""
        async with self._token_lock:
            self._token = None
            self._token_expires_at = 0.0

    async def _ensure_token(self) -> str:
        """Return a valid bearer token, fetching/refreshing as needed."""
        token, _ = await self._ensure_token_with_origin()
        return token

    async def _ensure_token_with_origin(self) -> tuple[str, bool]:
        """Return ``(token, was_cached)``."""
        async with self._token_lock:
            now = time.monotonic()
            if self._token and now < self._token_expires_at - TOKEN_REFRESH_MARGIN_SECONDS:
                return self._token, True
            self._token, self._token_expires_at = await self._fetch_token(now)
            return self._token, False

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        status, payload, _ = await self._request_with_origin(method, path, params=params)
        return status, payload

    async def _request_with_origin(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> tuple[int, Any, bool]:
        async with self._rate_lock:
            if self._last_request_at is not None:
                now = time.monotonic()
                elapsed = now - self._last_request_at
                wait = RATE_LIMIT_SECONDS - elapsed
                if wait > 0:
                    await asyncio.sleep(wait)
            # Acquire token AFTER waiting on the rate limiter so queued callers
            # never send a token that expired while waiting for the lock.
            token, used_cached = await self._ensure_token_with_origin()
            url = f"{API_BASE_URL}{path}"
            started = time.monotonic()
            try:
                async with self._session.request(
                    method,
                    url,
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
                ) as resp:
                    duration_ms = int((time.monotonic() - started) * 1000)
                    self.recent_requests.append(
                        {
                            "method": method,
                            "path": path,
                            "status": resp.status,
                            "duration_ms": duration_ms,
                        }
                    )
                    body = await resp.read()
                    try:
                        payload = json.loads(body) if body else None
                    except ValueError:
                        # Non-JSON body (HTML error page, gateway timeout,
                        # maintenance notice, etc.). Surface the raw text so
                        # status-based error mapping in _request_json still
                        # produces a typed Estfeed exception.
                        payload = body.decode(errors="replace")
                    return resp.status, payload, used_cached
            finally:
                self._last_request_at = time.monotonic()

    async def _request_json(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        for attempt in range(2):
            try:
                status, payload, used_cached = await self._request_with_origin(
                    method, path, params=params
                )
            except TimeoutError as err:
                raise EstfeedTimeoutError(str(err)) from err
            except aiohttp.ClientError as err:
                raise EstfeedConnectionError(str(err)) from err

            if status == 200:
                return payload
            if status == 401 and used_cached and attempt == 0:
                # Cached token may have been invalidated server-side before
                # local expiry; clear cache and retry once with a fresh token.
                await self._invalidate_token()
                continue
            if status in (401, 403):
                await self._invalidate_token()
                raise EstfeedAuthError(f"{status}: {_truncate_payload(payload)}")
            if status == 429:
                raise EstfeedRateLimitError(f"{status}: {_truncate_payload(payload)}")
            raise EstfeedAPIError(f"{status}: {_truncate_payload(payload)}")
        raise EstfeedAPIError("Request failed")  # pragma: no cover

    async def list_metering_points(
        self,
        start: datetime,
        end: datetime,
    ) -> list[MeteringPoint]:
        params = {
            "startDateTime": start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "endDateTime": end.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        }
        payload = await self._request_json(
            "GET", "/api/public/v1/metering-point-eics", params=params
        )
        if not isinstance(payload, list):
            raise EstfeedAPIError("Invalid metering-point response")
        valid_commodities = {c.value for c in CommodityType}
        points: list[MeteringPoint] = []
        for item in payload:
            if not isinstance(item, dict):
                raise EstfeedAPIError("Invalid metering-point response")
            commodity = item.get("commodityType")
            if isinstance(commodity, str) and commodity not in valid_commodities:
                _LOGGER.warning(
                    "Skipping metering point %s with unsupported commodityType=%r",
                    item.get("eic"),
                    commodity,
                )
                continue
            try:
                points.append(MeteringPoint.from_dict(item))
            except (KeyError, TypeError, ValueError, AttributeError) as err:
                raise EstfeedAPIError("Invalid metering-point response") from err
        return points

    async def get_metering_data(
        self,
        start: datetime,
        end: datetime,
        resolution: Resolution,
        eics: Iterable[str] | None = None,
    ) -> list[MeterData]:
        eic_list = list(eics) if eics is not None else None
        if eic_list is not None and len(eic_list) > MAX_EICS_PER_REQUEST:
            raise ValueError(f"API supports up to 10 EICs per request, got {len(eic_list)}")
        params: dict[str, Any] = {
            "startDateTime": start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "endDateTime": end.astimezone(UTC).isoformat().replace("+00:00", "Z"),
            "resolution": resolution.value,
        }
        if eic_list:
            params["meteringPointEics"] = ",".join(eic_list)
        payload = await self._request_json("GET", "/api/public/v1/metering-data", params=params)
        if not isinstance(payload, list):
            raise EstfeedAPIError("Invalid metering-data response")
        try:
            return [MeterData.from_dict(item) for item in payload]
        except (KeyError, TypeError, ValueError, AttributeError) as err:
            raise EstfeedAPIError("Invalid metering-data response") from err

    async def _fetch_token(self, now_monotonic: float) -> tuple[str, float]:
        data = {
            "grant_type": "client_credentials",
            "client_id": self._client_id,
            "client_secret": self._client_secret,
        }
        async with self._session.post(
            KEYCLOAK_TOKEN_URL,
            data=data,
            timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
        ) as resp:
            if resp.status in (400, 401, 403):
                raise EstfeedAuthError(f"Token request failed: {resp.status}")
            if resp.status == 429:
                raise EstfeedRateLimitError(f"Token request failed: {resp.status}")
            if resp.status != 200:
                raise EstfeedAPIError(f"Token request failed: {resp.status}")
            try:
                payload = await resp.json()
                token = payload["access_token"]
                expires_in = float(payload.get("expires_in", 60))
                if not isinstance(token, str) or not token or expires_in <= 0:
                    raise ValueError("Invalid token or expiry")
            except (KeyError, TypeError, ValueError, AttributeError) as err:
                raise EstfeedAPIError("Invalid token response") from err
            return token, now_monotonic + expires_in


class EstfeedError(Exception):
    """Base error for the Estfeed integration."""


class EstfeedAuthError(EstfeedError):
    """Authentication / authorisation failure (401, 403, Keycloak failure)."""


class EstfeedRateLimitError(EstfeedError):
    """API returned 429 Too Many Requests."""


class EstfeedAPIError(EstfeedError):
    """Generic API failure (4xx other than 401/403/429, or 5xx)."""


class EstfeedTimeoutError(EstfeedError):
    """Network timeout."""


class EstfeedConnectionError(EstfeedError):
    """Connection-level failure (DNS, TLS, reset, malformed response body)."""
