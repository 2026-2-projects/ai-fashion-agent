"""기상청 격자 변환과 단기예보 조회/정규화."""

import logging
import math
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from time import monotonic
from typing import Any
from urllib.parse import unquote
from zoneinfo import ZoneInfo

import httpx

from app.core.config import KMA_SERVICE_KEY
from app.services.errors import (
    ExternalServiceError,
    ForecastUnavailableError,
    ServiceConfigurationError,
    WeatherInputError,
)

KST = ZoneInfo("Asia/Seoul")
KMA_FORECAST_URL = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
BASE_HOURS = (2, 5, 8, 11, 14, 17, 20, 23)
PUBLICATION_DELAY = timedelta(minutes=25)
PAGE_SIZE = 1000
MAX_PAGES = 20
REQUEST_TIMEOUT = 20.0

SKY_CODES = {"1": "clear", "3": "mostly_cloudy", "4": "cloudy"}
PRECIPITATION_CODES = {
    "0": "none",
    "1": "rain",
    "2": "rain_snow",
    "3": "snow",
    "4": "shower",
}
REQUIRED_CATEGORIES = {"TMP", "POP", "PTY", "WSD", "REH", "SKY"}


def _redact_kma_url(record: logging.LogRecord) -> bool:
    # HTTPX logs the URL of every completed request, even for HTTP errors.
    if isinstance(record.args, tuple):
        record.args = tuple(
            arg.copy_remove_param("serviceKey")
            if isinstance(arg, httpx.URL)
            and arg.host == "apis.data.go.kr"
            and "serviceKey" in arg.params
            else arg
            for arg in record.args
        )
    return True


logging.getLogger("httpx").addFilter(_redact_kma_url)


@dataclass(frozen=True)
class GridPoint:
    nx: int
    ny: int


@dataclass(frozen=True)
class WeatherForecast:
    temperature_c: int | float
    precipitation_probability: int
    precipitation_type: str
    wind_mps: float
    humidity_percent: int
    sky: str

    def as_dict(self) -> dict[str, int | float | str]:
        return asdict(self)


def latitude_longitude_to_grid(latitude: float, longitude: float) -> GridPoint:
    """기상청 DFS Lambert Conformal Conic 격자로 변환한다."""
    if not (-90 < latitude < 90) or not (-180 <= longitude <= 180):
        raise WeatherInputError("위도 또는 경도 범위가 올바르지 않습니다.")

    radius = 6371.00877 / 5.0
    radians = math.pi / 180.0
    standard_parallel_1 = 30.0 * radians
    standard_parallel_2 = 60.0 * radians
    origin_longitude = 126.0 * radians
    origin_latitude = 38.0 * radians

    sn = math.log(math.cos(standard_parallel_1) / math.cos(standard_parallel_2))
    sn /= math.log(
        math.tan(math.pi * 0.25 + standard_parallel_2 * 0.5)
        / math.tan(math.pi * 0.25 + standard_parallel_1 * 0.5)
    )
    sf = math.tan(math.pi * 0.25 + standard_parallel_1 * 0.5) ** sn
    sf *= math.cos(standard_parallel_1) / sn
    ro = radius * sf / math.tan(math.pi * 0.25 + origin_latitude * 0.5) ** sn
    ra = radius * sf / math.tan(math.pi * 0.25 + latitude * radians * 0.5) ** sn
    theta = longitude * radians - origin_longitude
    if theta > math.pi:
        theta -= 2.0 * math.pi
    if theta < -math.pi:
        theta += 2.0 * math.pi
    theta *= sn

    return GridPoint(
        nx=int(ra * math.sin(theta) + 43.5),
        ny=int(ro - ra * math.cos(theta) + 136.5),
    )


def latest_available_base(now: datetime) -> datetime:
    if now.utcoffset() is None:
        raise WeatherInputError("현재 시각에는 시간대 정보가 필요합니다.")
    safe_now = now.astimezone(KST) - PUBLICATION_DELAY
    available_hours = [hour for hour in BASE_HOURS if hour <= safe_now.hour]
    if available_hours:
        return safe_now.replace(hour=available_hours[-1], minute=0, second=0, microsecond=0)
    previous_day = safe_now - timedelta(days=1)
    return previous_day.replace(hour=23, minute=0, second=0, microsecond=0)


class KmaForecastClient:
    def __init__(
        self,
        service_key: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        raw_key = service_key if service_key is not None else KMA_SERVICE_KEY
        self.service_key = unquote(raw_key or "").strip()
        self.http_client = http_client

    def get_forecast(
        self,
        grid: GridPoint,
        target: datetime,
        *,
        now: datetime | None = None,
    ) -> WeatherForecast:
        if not self.service_key:
            raise ServiceConfigurationError("기상청 단기예보 API 설정이 필요합니다.")
        if target.utcoffset() is None:
            raise WeatherInputError("예보 시각에는 시간대 정보가 필요합니다.")

        base = latest_available_base(now if now is not None else datetime.now(KST))
        target = target.astimezone(KST)
        # The extended dates use three-hour wind categories, not speeds in m/s.
        first_qualitative_day = 3 if base.hour < 17 else 4
        if (target.date() - base.date()).days >= first_qualitative_day:
            raise ForecastUnavailableError("요청 시각의 정량 풍속 예보를 확인할 수 없습니다.")
        params = {
            "serviceKey": self.service_key,
            "numOfRows": PAGE_SIZE,
            "dataType": "JSON",
            "base_date": base.strftime("%Y%m%d"),
            "base_time": base.strftime("%H%M"),
            "nx": grid.nx,
            "ny": grid.ny,
        }
        connection = (
            nullcontext(self.http_client) if self.http_client is not None else httpx.Client()
        )
        with connection as client:
            items = self._forecast_items(client, params)
        values = self._nearest_values(items, target, base, grid)
        return self._normalize(values)

    @staticmethod
    def _forecast_items(client: httpx.Client, params: dict[str, str | int]) -> list[dict]:
        rows: list[dict] = []
        seen: set[tuple[str, str, str]] = set()
        deadline = monotonic() + REQUEST_TIMEOUT
        expected = None
        for page in range(1, MAX_PAGES + 1):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ExternalServiceError("기상청 단기예보 응답 시간이 초과되었습니다.")
            batch, number, size, total = _read_page(client, params, page, remaining)
            if (
                number != page
                or not 1 <= size <= PAGE_SIZE
                or not 0 <= total <= size * MAX_PAGES
                or len(batch) != min(size, total - len(rows))
                or (expected is not None and expected != (size, total))
            ):
                raise ExternalServiceError("기상청 단기예보의 페이지 정보가 올바르지 않습니다.")
            expected = size, total
            # A single issue and grid have one record for each forecast hour and category.
            for item in batch:
                key = item.get("fcstDate"), item.get("fcstTime"), item.get("category")
                if not all(isinstance(part, str) for part in key) or key in seen:
                    raise ExternalServiceError(
                        "기상청 단기예보 항목이 잘못되었거나 중복되었습니다."
                    )
                seen.add(key)
            rows.extend(batch)
            if len(rows) == total:
                return rows
        raise ExternalServiceError("기상청 단기예보의 페이지 범위를 초과했습니다.")

    @staticmethod
    def _nearest_values(
        items: list[dict], target: datetime, base: datetime, grid: GridPoint
    ) -> dict:
        day = target.strftime("%Y%m%d")
        base_day, base_time = base.strftime("%Y%m%d"), base.strftime("%H%M")
        grouped: dict[datetime, dict] = {}
        for item in items:
            if item.get("fcstDate") != day:
                continue
            hour = item.get("fcstTime")
            if len(hour) != 4 or not hour.isascii() or not hour.isdigit() or hour[2:] != "00":
                continue
            try:
                forecast_at = target.replace(hour=int(hour[:2]), minute=0, second=0, microsecond=0)
            except ValueError:
                continue
            if forecast_at <= base or abs(forecast_at - target) >= timedelta(hours=1):
                continue
            if (
                item.get("baseDate") != base_day
                or item.get("baseTime") != base_time
                or str(item.get("nx")) != str(grid.nx)
                or str(item.get("ny")) != str(grid.ny)
            ):
                raise ExternalServiceError(
                    "기상청 단기예보의 발표 시각 또는 격자가 일치하지 않습니다."
                )
            category = item.get("category")
            if category not in REQUIRED_CATEGORIES:
                continue
            values = grouped.setdefault(forecast_at, {})
            values[category] = str(item.get("fcstValue"))

        if not grouped:
            raise ForecastUnavailableError("요청 시각에 사용할 수 있는 시간별 단기예보가 없습니다.")
        nearest = min(grouped, key=lambda slot: (abs(slot - target), slot))
        if not REQUIRED_CATEGORIES.issubset(grouped[nearest]):
            raise ForecastUnavailableError("요청 시각의 필수 예보 항목이 부족합니다.")
        return grouped[nearest]

    @staticmethod
    def _normalize(values: dict[str, str]) -> WeatherForecast:
        try:
            temperature = float(values["TMP"])
            probability = float(values["POP"])
            wind = float(values["WSD"])
            humidity = float(values["REH"])
            precipitation_type = PRECIPITATION_CODES[values["PTY"]]
            sky = SKY_CODES[values["SKY"]]
        except (KeyError, ValueError, OverflowError):
            raise ForecastUnavailableError("예보 값을 정규화할 수 없습니다.") from None
        # KMA reserves values at or beyond ±900 for missing measurements.
        if not (
            -900 < temperature < 900
            and 0 <= wind < 900
            and probability.is_integer()
            and 0 <= probability <= 100
            and humidity.is_integer()
            and 0 <= humidity <= 100
        ):
            raise ForecastUnavailableError(
                "요청 시각의 예보가 결측이거나 허용 범위를 벗어났습니다."
            )
        return WeatherForecast(
            temperature_c=int(temperature) if temperature.is_integer() else temperature,
            precipitation_probability=int(probability),
            precipitation_type=precipitation_type,
            wind_mps=wind,
            humidity_percent=int(humidity),
            sky=sky,
        )


def _read_page(
    client: httpx.Client, params: dict[str, str | int], page: int, timeout: float
) -> tuple[list[dict], int, int, int]:
    try:
        response = client.get(
            KMA_FORECAST_URL,
            params={**params, "pageNo": page},
            timeout=timeout,
            follow_redirects=False,
        )
        response.raise_for_status()
        envelope = response.json()["response"]
        code = str(envelope["header"]["resultCode"])
        if code in {"03", "3"} and page == 1:
            raise ForecastUnavailableError("요청에 해당하는 단기예보가 없습니다.")
        if code not in {"00", "0"}:
            raise ExternalServiceError("기상청에서 예보 요청을 처리하지 못했습니다.")
        body = envelope["body"]
        number, size, total = (
            _page_integer(body[k]) for k in ("pageNo", "numOfRows", "totalCount")
        )
        items = body["items"]
        batch = [] if total == 0 and items in ("", None) else items["item"]
    except (httpx.HTTPError, KeyError, TypeError, ValueError):
        # HTTPX exceptions can contain the complete URL with its service key.
        raise ExternalServiceError("기상청 단기예보 응답을 확인할 수 없습니다.") from None
    if not isinstance(batch, list) or not all(isinstance(item, dict) for item in batch):
        raise ExternalServiceError("기상청 단기예보 항목 형식이 올바르지 않습니다.")
    return batch, number, size, total


def _page_integer(value: Any) -> int:
    if type(value) is int or isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    raise ValueError("invalid page metadata")
