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
        self.api_key = api_key if api_key is not None else KAKAO_REST_API_KEY
        self.http_client = http_client

    def _connection(self):
        if self.http_client is not None:
            return nullcontext(self.http_client)
        return httpx.Client(timeout=10.0)

    def _search(
        self, client: httpx.Client, url: str, query: str, **options: str | int
    ) -> list[dict[str, Any]]:
        query = query.strip()
        if not query:
            raise WeatherInputError("장소를 입력해 주세요.")
        if len(query) > 100:
            raise WeatherInputError("장소는 100자 이하로 입력해 주세요.")
        if not self.api_key:
            raise ServiceConfigurationError("Kakao Local API 설정이 필요합니다.")

        try:
            response = client.get(
                url,
                headers={"Authorization": f"KakaoAK {self.api_key}"},
                params={"query": query, **options},
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            # 원본 예외에는 요청 정보가 포함될 수 있으므로 API 키 노출을 막기 위해 전달하지 않는다.
            raise ExternalServiceError("장소 검색 서비스 응답을 확인할 수 없습니다.") from None

        documents = payload.get("documents") if isinstance(payload, dict) else None
        if not isinstance(documents, list):
            raise ExternalServiceError("장소 검색 서비스 응답 형식이 올바르지 않습니다.")
        return documents

    def search_places(self, query: str, *, size: int = 5) -> list[Place]:
        with self._connection() as client:
            return self._keywords(client, query, size=size)

    def _keywords(self, client: httpx.Client, query: str, *, size: int = 5) -> list[Place]:
        documents = self._search(client, KAKAO_KEYWORD_URL, query, size=size, sort="accuracy")
        places: list[Place] = []
        for document in documents:
            place = self._parse_place(document)
            if place is not None:
                places.append(place)
        return places

    def _region(self, client: httpx.Client, query: str) -> Place | None:
        addresses = self._search(client, KAKAO_ADDRESS_URL, query, analyze_type="exact", size=5)
        regions = []
        for document in addresses:
            if isinstance(document, dict) and document.get("address_type") == "REGION":
                region = self._parse_place(document, name_field="address_name")
                if region is None:
                    raise ExternalServiceError("행정구역 좌표를 확인할 수 없습니다.")
                regions.append(region)
        if not regions:
            return None
        if len(addresses) == 1:
            return regions[0]
        raise AmbiguousPlaceError([region.public_candidate() for region in regions])

    def resolve_place(self, query: str) -> Place:
        # Keyword search for a city returns local attractions. Try an exact
        # administrative area first, then reuse the same connection for landmarks.
        with self._connection() as client:
            region = self._region(client, query)
            if region is not None:
                return region
            places = self._keywords(client, query)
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
    def _parse_place(document: Any, *, name_field: str = "place_name") -> Place | None:
        if not isinstance(document, dict):
            return None
        try:
            latitude = float(document["y"])
            longitude = float(document["x"])
            name = document[name_field]
        except (KeyError, TypeError, ValueError):
            return None
        if not isinstance(name, str) or not name.strip():
            return None
        if not (-90 <= latitude <= 90) or not (-180 <= longitude <= 180):
            return None
        return Place(
            place_id=str(document.get("id", "")),
            name=name.strip(),
            address=str(document.get("address_name", "")),
            road_address=str(document.get("road_address_name", "")),
            latitude=latitude,
            longitude=longitude,
        )
