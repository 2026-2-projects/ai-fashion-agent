import logging

import httpx
import pytest

from app.services.errors import (
    AmbiguousPlaceError,
    ExternalServiceError,
    PlaceNotFoundError,
    ServiceConfigurationError,
)
from app.services.location import KAKAO_ADDRESS_URL, KAKAO_KEYWORD_URL, KakaoLocalClient


def _client(payload: dict, status_code: int = 200) -> KakaoLocalClient:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "KakaoAK test-key"
        if "documents" in payload:
            docs = payload["documents"]
            if request.url.path.endswith("address.json") and any(
                "place_name" in doc for doc in docs
            ):
                docs = []
            return httpx.Response(status_code, json={"meta": {"is_end": True}, "documents": docs})
        return httpx.Response(status_code, json=payload)

    return KakaoLocalClient(
        api_key="test-key",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def _document(name: str, address: str, *, place_id: str = "1") -> dict[str, str]:
    return {
        "id": place_id,
        "place_name": name,
        "address_name": address,
        "road_address_name": "",
        "x": "127.08988123196553",
        "y": "35.81411422757866",
    }


@pytest.mark.parametrize("query", ["부산", "부산광역시"])
def test_city_uses_unique_exact_administrative_area_without_keyword_search(query) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url.copy_with(query=None)) == KAKAO_ADDRESS_URL
        assert request.url.params["query"] == query
        assert request.url.params["analyze_type"] == "exact"
        return httpx.Response(200, json={"meta": {"is_end": True}, "documents": [
            {"address_type": "REGION", "address_name": "부산", "x": "129.075", "y": "35.180"},
        ]})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        place = KakaoLocalClient(api_key="test-key", http_client=http).resolve_place(query)
    assert (place.name, place.latitude, place.longitude) == ("부산", 35.180, 129.075)


def test_ambiguous_administrative_names_ask_for_more_detail() -> None:
    client = _client({"documents": [
        {"address_type": "REGION", "address_name": "경기 광주시", "x": "127.26", "y": "37.43"},
        {"address_type": "REGION", "address_name": "광주광역시", "x": "126.85", "y": "35.15"},
    ]})
    with pytest.raises(AmbiguousPlaceError) as error:
        client.resolve_place("광주")
    assert [place["name"] for place in error.value.candidates] == ["경기 광주시", "광주광역시"]


def test_precise_landmark_uses_keyword_coordinates_after_empty_address_search() -> None:
    urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        urls.append(url)
        docs = [_document("전주대학교", "전북 전주시")] if url == KAKAO_KEYWORD_URL else []
        return httpx.Response(200, json={"meta": {"is_end": True}, "documents": docs})

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = KakaoLocalClient(api_key="test-key", http_client=http)
        assert client.resolve_place("전주대학교").name == "전주대학교"
    assert urls == [KAKAO_ADDRESS_URL, KAKAO_KEYWORD_URL]


def test_resolve_exact_place_from_multiple_search_results() -> None:
    client = _client(
        {
            "documents": [
                _document("전주대학교", "전북 전주시 완산구", place_id="1"),
                _document("전주대학교 스타센터", "전북 전주시 완산구", place_id="2"),
            ]
        }
    )

    place = client.resolve_place(" 전주대학교 ")

    assert place.name == "전주대학교"
    assert place.latitude == pytest.approx(35.81411422757866)
    assert place.longitude == pytest.approx(127.08988123196553)


def test_no_result_and_same_name_are_not_guessed() -> None:
    with pytest.raises(PlaceNotFoundError):
        _client({"documents": []}).resolve_place("없는 장소")

    client = _client(
        {
            "documents": [
                _document("중앙공원", "전북 전주시", place_id="1"),
                _document("중앙공원", "경기 성남시", place_id="2"),
            ]
        }
    )
    with pytest.raises(AmbiguousPlaceError) as exc_info:
        client.resolve_place("중앙공원")
    assert [candidate["address"] for candidate in exc_info.value.candidates] == [
        "전북 전주시",
        "경기 성남시",
    ]


def test_upstream_error_is_sanitized() -> None:
    with pytest.raises(ExternalServiceError) as exc_info:
        _client({"error": "unauthorized"}, status_code=401).search_places("전주대학교")
    assert "test-key" not in str(exc_info.value)


@pytest.mark.parametrize("key", ["", "   ", "\t\n"])
def test_blank_kakao_key_stops_both_searches_before_network(key):
    with httpx.Client(
        transport=httpx.MockTransport(lambda _: pytest.fail("unexpected call"))
    ) as http:
        service = KakaoLocalClient(key, http)
        with pytest.raises(ServiceConfigurationError):
            service.resolve_place("서울")
        with pytest.raises(ServiceConfigurationError):
            service.search_places("서울역")


@pytest.mark.parametrize("failure", [401, 403, 429, "timeout", "damaged-json"])
def test_kakao_failures_do_not_leak_credentials_or_trigger_a_second_lookup(failure, caplog):
    key = "synthetic-kakao-marker"
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert request.headers["Authorization"] == f"KakaoAK {key}"
        if failure == "timeout":
            raise httpx.ReadTimeout(key, request=request)
        if failure == "damaged-json":
            return httpx.Response(200, content=b"{")
        return httpx.Response(failure, json={"message": key})

    caplog.set_level(logging.DEBUG)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ExternalServiceError) as exc:
            KakaoLocalClient(key, http).resolve_place("서울")
    assert len(calls) == 1
    assert key not in str(exc.value) and key not in caplog.text


@pytest.mark.parametrize("bad", [None, {"x": None}, {"x": True}, {"y": "-90"}, {"y": "NaN"}])
def test_corrupt_keyword_candidate_cannot_be_dropped_or_selected(bad):
    valid = _document("중앙공원", "전주")
    damaged = {**valid, **bad} if bad is not None else None

    def respond(request):
        docs = [] if request.url.path.endswith("address.json") else [valid, damaged]
        return httpx.Response(200, json={"meta": {"is_end": True}, "documents": docs})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ExternalServiceError):
            KakaoLocalClient("fixture-kakao", http).resolve_place("중앙공원")


@pytest.mark.parametrize("region", [True, False])
def test_incomplete_kakao_results_do_not_prove_a_unique_match(region):
    doc = (
        {"address_type": "REGION", "address_name": "광주", "x": "126.85", "y": "35.15"}
        if region
        else _document("광주", "경기 광주시")
    )

    def respond(request):
        if not region and request.url.path.endswith("address.json"):
            return httpx.Response(200, json={"meta": {"is_end": True}, "documents": []})
        return httpx.Response(
            200,
            json={
                "meta": {"is_end": False, "total_count": 6, "pageable_count": 6},
                "documents": [doc],
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(AmbiguousPlaceError) as error:
            KakaoLocalClient("fixture-kakao", http).resolve_place("광주")
    assert error.value.candidates and set(error.value.candidates[0]) == {"name", "address"}


@pytest.mark.parametrize(
    "payload",
    [
        {"documents": []},
        {"meta": {"is_end": "false"}, "documents": []},
        {"meta": {"is_end": False}, "documents": []},
        {"meta": {"is_end": True}, "documents": [{"address_name": "광주"}]},
        {
            "meta": {"is_end": True, "pageable_count": 2},
            "documents": [
                {"address_type": "REGION", "address_name": "광주", "x": "126.85", "y": "35.15"}
            ],
        },
        {"meta": {"is_end": True}, "documents": [{"address_type": "ROAD", "x": None}]},
    ],
)
def test_damaged_address_result_does_not_fall_through_to_landmarks(payload):
    def respond(request):
        assert request.url.path.endswith("address.json")
        return httpx.Response(200, json=payload)

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ExternalServiceError):
            KakaoLocalClient("fixture-kakao", http).resolve_place("광주")
