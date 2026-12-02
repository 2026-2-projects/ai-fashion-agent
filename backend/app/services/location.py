"""Kakao Local API를 이용한 장소 검색과 단일 장소 결정."""

from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any

import httpx

from app.core.config import KAKAO_REST_API_KEY
from app.services.errors import (
    AmbiguousPlaceError,
    ExternalServiceError,
    PlaceNotFoundError,
    ServiceConfigurationError,
    WeatherInputError,
)

KAKAO_KEYWORD_URL = "https://dapi.kakao.com/v2/local/search/keyword.json"
KAKAO_ADDRESS_URL = "https://dapi.kakao.com/v2/local/search/address.json"


@dataclass(frozen=True)
class Place:
    place_id: str
    name: str
    address: str
    road_address: str
    latitude: float
    longitude: float

    def public_candidate(self) -> dict[str, str]:
        """좌표와 외부 키를 제외한 사용자 확인용 후보."""
        return {
            "name": self.name,
            "address": self.road_address or self.address,
        }


def _normalized_name(value: str) -> str:
    return "".join(value.split()).casefold()


class KakaoLocalClient:
    def __init__(
        self,
        api_key: str | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.api_key = ((api_key if api_key is not None else KAKAO_REST_API_KEY) or "").strip()
        self.http_client = http_client

    def _connection(self):
        if self.http_client is not None:
            return nullcontext(self.http_client)
        return httpx.Client(timeout=10.0)

    def _search(
        self, client: httpx.Client, url: str, query: str, **options: str | int
    ) -> tuple[list[dict[str, Any]], bool]:
        query = query.strip()
        if not query:
            raise WeatherInputError("장소를 입력해 주세요.")
        if len(query) > 100:
            raise WeatherInputError("장소는 100자 이하로 입력해 주세요.")
        if (
            not self.api_key
            or not self.api_key.isascii()
            or not self.api_key.isprintable()
            or " " in self.api_key
        ):
            raise ServiceConfigurationError("Kakao Local API 설정이 필요합니다.")

        try:
            response = client.get(
                url,
                headers={"Authorization": f"KakaoAK {self.api_key}"},
                params={"query": query, **options},
                follow_redirects=False,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            # 원본 예외에는 요청 정보가 포함될 수 있으므로 API 키 노출을 막기 위해 전달하지 않는다.
            raise ExternalServiceError("장소 검색 서비스 응답을 확인할 수 없습니다.") from None

        try:
            documents = payload["documents"]
            meta = payload["meta"]
            is_end = meta["is_end"]
        except (KeyError, TypeError):
            raise ExternalServiceError("장소 검색 서비스 응답 형식이 올바르지 않습니다.") from None
        if (
            not isinstance(documents, list)
            or not isinstance(is_end, bool)
            or (not documents and not is_end)
            or not all(isinstance(doc, dict) for doc in documents)
        ):
            raise ExternalServiceError("장소 검색 서비스 응답 형식이 올바르지 않습니다.")
        if "pageable_count" in meta:
            count = meta["pageable_count"]
            if (
                type(count) is not int
                or count < len(documents)
                or is_end != (count == len(documents))
            ):
                raise ExternalServiceError("장소 검색 결과의 개수가 일치하지 않습니다.")
        return documents, is_end

    def search_places(self, query: str, *, size: int = 5) -> list[Place]:
        with self._connection() as client:
            places, _ = self._keywords(client, query, size=size)
            return places

    def _keywords(
        self, client: httpx.Client, query: str, *, size: int = 5
    ) -> tuple[list[Place], bool]:
        documents, is_end = self._search(
            client, KAKAO_KEYWORD_URL, query, size=size, sort="accuracy"
        )
        return [self._parse_place(doc) for doc in documents], is_end

    def _region(self, client: httpx.Client, query: str) -> Place | None:
        addresses, is_end = self._search(
            client, KAKAO_ADDRESS_URL, query, analyze_type="exact", size=5
        )
        regions = []
        parsed = []
        for document in addresses:
            kind = document.get("address_type")
            if kind not in ("REGION", "ROAD", "REGION_ADDR", "ROAD_ADDR"):
                raise ExternalServiceError("주소 검색 결과의 유형을 확인할 수 없습니다.")
            place = self._parse_place(document, name_field="address_name")
            parsed.append(place)
            if kind == "REGION":
                regions.append(place)
        if not is_end or (regions and len(addresses) > 1):
            raise AmbiguousPlaceError([place.public_candidate() for place in (regions or parsed)])
        return regions[0] if regions else None

    def resolve_place(self, query: str) -> Place:
        # Keyword search for a city returns local attractions. Try an exact
        # administrative area first, then reuse the same connection for landmarks.
        with self._connection() as client:
            region = self._region(client, query)
            if region is not None:
                return region
            places, is_end = self._keywords(client, query)
        if not is_end:
            raise AmbiguousPlaceError([place.public_candidate() for place in places])
        if not places:
            raise PlaceNotFoundError("검색된 장소가 없습니다.")

        normalized_query = _normalized_name(query)
        exact = [place for place in places if _normalized_name(place.name) == normalized_query]
        if len(exact) == 1:
            return exact[0]

        candidates = exact if len(exact) > 1 else places
        if len(candidates) > 1:
            raise AmbiguousPlaceError([place.public_candidate() for place in candidates])
        return candidates[0]

    @staticmethod
    def _parse_place(document: dict[str, Any], *, name_field: str = "place_name") -> Place:
        try:
            x, y = document["x"], document["y"]
            if isinstance(x, bool) or isinstance(y, bool):
                raise ValueError
            longitude, latitude = float(x), float(y)
            name = document[name_field]
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ExternalServiceError(
                "장소 검색 결과의 이름 또는 좌표가 올바르지 않습니다."
            ) from None
        if not (-90 < latitude < 90 and -180 <= longitude <= 180):
            raise ExternalServiceError("장소 검색 결과의 좌표 범위가 올바르지 않습니다.")
        address = document.get("address_name", "")
        road_address = document.get("road_address_name", "")
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(address, str)
            or not isinstance(road_address, str)
        ):
            raise ExternalServiceError("장소 검색 결과의 이름 또는 주소가 올바르지 않습니다.")
        return Place(
            place_id=str(document.get("id", "")),
            name=name.strip(),
            address=address,
            road_address=road_address,
            latitude=latitude,
            longitude=longitude,
        )
