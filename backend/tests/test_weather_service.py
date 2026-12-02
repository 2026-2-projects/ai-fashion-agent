import logging
from datetime import datetime, timedelta

import httpx
import pytest

from app.services.errors import ExternalServiceError, ForecastUnavailableError, WeatherInputError
from app.services.weather import (
    KST,
    GridPoint,
    KmaForecastClient,
    latest_available_base,
    latitude_longitude_to_grid,
)


def _forecast_payload(date: str, time: str) -> dict:
    values = {
        "TMP": "7",
        "POP": "0",
        "PTY": "0",
        "WSD": "0.2",
        "REH": "80",
        "SKY": "1",
    }
    return {
        "response": {
            "header": {"resultCode": "00", "resultMsg": "NORMAL_SERVICE"},
            "body": {
                "pageNo": 1, "numOfRows": 1000, "totalCount": len(values),
                "items": {
                    "item": [
                        {
                            "fcstDate": date,
                            "fcstTime": time,
                            "baseDate": "20261102", "baseTime": "2000", "nx": 62, "ny": 89,
                            "category": category,
                            "fcstValue": value,
                        }
                        for category, value in values.items()
                    ]
                }
            },
        }
    }


def test_jeonju_university_grid_conversion() -> None:
    grid = latitude_longitude_to_grid(35.81411422757866, 127.08988123196553)
    assert grid == GridPoint(nx=62, ny=89)


def test_latest_base_time_respects_publication_delay() -> None:
    assert latest_available_base(datetime(2026, 11, 2, 2, 24, tzinfo=KST)) == datetime(
        2026, 11, 1, 23, 0, tzinfo=KST
    )
    assert latest_available_base(datetime(2026, 11, 2, 2, 25, tzinfo=KST)) == datetime(
        2026, 11, 2, 2, 0, tzinfo=KST
    )


def test_kma_response_is_normalized_and_nearest_hour_is_selected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["nx"] == "62"
        assert request.url.params["ny"] == "89"
        assert request.url.params["serviceKey"] == "encoded+key"
        return httpx.Response(200, json=_forecast_payload("20261103", "1500"))

    client = KmaForecastClient(
        service_key="encoded%2Bkey",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    result = client.get_forecast(
        GridPoint(62, 89),
        datetime(2026, 11, 3, 15, 10, tzinfo=KST),
        now=datetime(2026, 11, 2, 22, 0, tzinfo=KST),
    )

    assert result.as_dict() == {
        "temperature_c": 7,
        "precipitation_probability": 0,
        "precipitation_type": "none",
        "wind_mps": 0.2,
        "humidity_percent": 80,
        "sky": "clear",
    }


def test_missing_target_date_is_reported_as_unavailable() -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json=_forecast_payload("20261103", "1500"))
    )
    client = KmaForecastClient(
        service_key="test-key",
        http_client=httpx.Client(transport=transport),
    )
    with pytest.raises(ForecastUnavailableError):
        client.get_forecast(
            GridPoint(62, 89),
            datetime(2026, 11, 5, 15, 0, tzinfo=KST),
            now=datetime(2026, 11, 2, 22, 0, tzinfo=KST),
        )


def test_kma_upstream_error_is_sanitized() -> None:
    service_key = "not-a-real-secret-service-key"
    transport = httpx.MockTransport(lambda request: httpx.Response(401))
    client = KmaForecastClient(
        service_key=service_key,
        http_client=httpx.Client(transport=transport),
    )

    with pytest.raises(ExternalServiceError) as exc_info:
        client.get_forecast(
            GridPoint(62, 89),
            datetime(2026, 11, 3, 15, 0, tzinfo=KST),
            now=datetime(2026, 11, 2, 22, 0, tzinfo=KST),
        )
    assert service_key not in str(exc_info.value)


# KMA CLI validation, ksj03, 6e1caa7cd6b1.
@pytest.mark.parametrize(
    "latitude,longitude,expected",
    [
        (38, 126, (43, 136)),
        (37.5665, 126.978, (60, 127)),
        (35.1796, 129.0756, (98, 76)),
        (33.4996, 126.5312, (53, 38)),
    ],
    ids=["reference", "seoul", "busan", "jeju"],
)
def test_kma_reference_grid_points(latitude, longitude, expected):
    assert latitude_longitude_to_grid(latitude, longitude) == GridPoint(*expected)


@pytest.mark.parametrize(
    "instant,expected",
    [
        ("2026-09-22T00:30:00+09:00", "2026-09-21T23:00:00+09:00"),
        ("2026-09-22T03:00:00+09:00", "2026-09-22T02:00:00+09:00"),
        ("2026-09-21T18:00:00+00:00", "2026-09-22T02:00:00+09:00"),
        ("2026-01-01T00:00:00+09:00", "2025-12-31T23:00:00+09:00"),
    ],
    ids=["after-midnight", "kst-release", "utc-equivalent", "new-year"],
)
def test_kma_base_date_across_day_boundaries(instant, expected):
    assert latest_available_base(datetime.fromisoformat(instant)).isoformat() == expected


def test_kma_base_requires_a_timezone():
    with pytest.raises(WeatherInputError, match="시간대"):
        latest_available_base(datetime(2026, 9, 22))


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
def test_kma_transport_errors_omit_the_service_key(error):
    service_key = "synthetic-kma-test-key"

    def fail(request):
        raise error(str(request.url), request=request)

    with httpx.Client(transport=httpx.MockTransport(fail)) as http:
        client = KmaForecastClient(service_key=service_key, http_client=http)
        with pytest.raises(ExternalServiceError) as caught:
            client.get_forecast(
                GridPoint(60, 127),
                datetime(2026, 9, 22, 12, tzinfo=KST),
                now=datetime(2026, 9, 22, 10, tzinfo=KST),
            )
    assert service_key not in str(caught.value)
    assert "serviceKey" not in str(caught.value)


def _rows(at="1500", day="20261103", **fields):
    items = _forecast_payload(day, at)["response"]["body"]["items"]["item"]
    for item in items:
        if item["category"] in fields:
            item["fcstValue"] = fields[item["category"]]
    return items


def _page(rows, page=1, size=1000, total=None):
    return {
        "response": {
            "header": {"resultCode": "00"},
            "body": {
                "items": {"item": rows},
                "pageNo": page,
                "numOfRows": size,
                "totalCount": len(rows) if total is None else total,
            },
        },
    }


def _read_pages(pages, *, target=None, now=None):
    calls = []

    def respond(request):
        calls.append(int(request.url.params["pageNo"]))
        assert request.url.params["serviceKey"] == "fixture-weather"
        return httpx.Response(200, json=pages[calls[-1] - 1])

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        result = KmaForecastClient("fixture-weather", http).get_forecast(
            GridPoint(62, 89),
            target or datetime(2026, 11, 3, 15, tzinfo=KST),
            now=now if now is not None else datetime(2026, 11, 2, 22, tzinfo=KST),
        )
    return result, calls


@pytest.mark.parametrize(
    ("category", "value"),
    [
        ("TMP", "-999"),
        ("TMP", "-998.9"),
        ("TMP", "900"),
        ("TMP", "nan"),
        ("TMP", "inf"),
        ("POP", "101"),
        ("POP", "4.5"),
        ("POP", "-1"),
        ("REH", "inf"),
        ("REH", "101.7"),
        ("WSD", "-0.1"),
        ("WSD", "999"),
        ("PTY", "5"),
        ("PTY", "6"),
        ("PTY", "7"),
        ("SKY", "2"),
        ("TMP", None),
    ],
)
def test_invalid_measurements_never_form_a_forecast(category, value):
    with pytest.raises(ForecastUnavailableError):
        _read_pages([_page(_rows(**{category: value}))])


def test_numeric_zero_and_valid_subzero_temperature_are_retained():
    observation, _ = _read_pages([_page(_rows(TMP="-12.5", POP="0", REH="100", WSD="0", PTY="4"))])
    assert observation.as_dict() == {
        "temperature_c": -12.5,
        "precipitation_probability": 0,
        "humidity_percent": 100,
        "wind_mps": 0.0,
        "precipitation_type": "shower",
        "sky": "clear",
    }


def test_forecast_spanning_pages_matches_one_complete_slot():
    rows = _rows(TMP="6.5")
    result, calls = _read_pages([_page(rows[:3], 1, 3, 6), _page(rows[3:], 2, 3, 6)])
    assert calls == [1, 2] and result.temperature_c == 6.5 and result.humidity_percent == 80


@pytest.mark.parametrize(
    "damage", ["repeat", "different-total", "empty", "missing-meta", "bad-type"]
)
def test_inconsistent_forecast_page_is_not_used(damage):
    rows = _rows()
    second = _page(rows[3:], 2, 3, 6)
    body = second["response"]["body"]
    if damage == "repeat":
        body["pageNo"] = 1
    elif damage == "different-total":
        body["totalCount"] = 7
    elif damage == "empty":
        body["items"] = {"item": []}
    elif damage == "missing-meta":
        del body["totalCount"]
    else:
        body["numOfRows"] = True
    with pytest.raises(ExternalServiceError):
        _read_pages([_page(rows[:3], 1, 3, 6), second])


def test_missing_required_measurement_is_not_borrowed_from_another_hour():
    with pytest.raises(ForecastUnavailableError):
        _read_pages([_page(_rows()[:-1] + _rows("1600"))])


@pytest.mark.parametrize("extra", ["conflicting-value", "other-base", "other-grid"])
def test_incompatible_records_do_not_form_one_slot(extra):
    rows = _rows()
    if extra == "conflicting-value":
        rows.append({**rows[0], "fcstValue": "30"})
    elif extra == "other-base":
        rows[0].update(baseDate="20261101", baseTime="2000")
    else:
        rows[0].update(nx=8, ny=9)
    with pytest.raises((ExternalServiceError, ForecastUnavailableError)):
        _read_pages([_page(rows)])


def test_remote_hour_is_not_substituted_for_requested_time():
    with pytest.raises(ForecastUnavailableError):
        _read_pages([_page(_rows("0500"))])


def test_nearest_hour_tie_is_deterministic_across_page_order():
    target = datetime(2026, 11, 3, 15, 30, tzinfo=KST)
    result, _ = _read_pages([_page(_rows("1600", TMP="22") + _rows(TMP="7"))], target=target)
    assert result.temperature_c == 7


@pytest.mark.parametrize(
    ("base_hour", "day", "quantitative"),
    [
        (14, "20261105", False),
        (17, "20261105", True),
        (17, "20261106", False),
    ],
)
def test_extended_wind_category_is_not_a_speed(base_hour, day, quantitative):
    target = datetime.strptime(day + "1500", "%Y%m%d%H%M").replace(tzinfo=KST)
    now = datetime(2026, 11, 2, base_hour, 25, tzinfo=KST)
    pages = [_page([{**item, "baseTime": f"{base_hour:02}00"} for item in _rows(day=day, WSD="2")])]
    if quantitative:
        assert _read_pages(pages, now=now, target=target)[0].wind_mps == 2
    else:
        with pytest.raises(ForecastUnavailableError):
            _read_pages(pages, now=now, target=target)


def test_forecast_clock_must_be_timezone_aware():
    with pytest.raises(WeatherInputError):
        _read_pages([_page(_rows())], now=datetime(2026, 11, 2, 22))


def test_no_data_is_unavailable_without_invented_values():
    with pytest.raises(ForecastUnavailableError):
        _read_pages([{"response": {"header": {"resultCode": "03", "resultMsg": "NODATA_ERROR"}}}])


def test_key_is_sent_to_provider_and_removed_from_http_logs(caplog):
    caplog.set_level(logging.DEBUG)
    result, _ = _read_pages([_page(_rows())])
    assert result.temperature_c == 7
    assert "fixture-weather" not in caplog.text and "serviceKey=" not in caplog.text


@pytest.mark.parametrize("field", ["baseDate", "baseTime", "nx", "ny"])
def test_missing_forecast_origin_is_not_assumed(field):
    rows = _rows()
    del rows[0][field]
    with pytest.raises((ExternalServiceError, ForecastUnavailableError)):
        _read_pages([_page(rows)])


@pytest.mark.parametrize("damage", ["absent", "repeated-content", "excessive-total"])
def test_forecast_paging_must_be_complete_and_bounded(damage):
    rows = _rows()
    page = _page(rows)
    if damage == "absent":
        page["response"]["body"] = {"items": {"item": rows}}
        pages = [page]
    elif damage == "repeated-content":
        pages = [_page(rows, 1, 6, 12), _page(rows, 2, 6, 12)]
    else:
        pages = [_page(rows, 1, 6, 1000000)]
    with pytest.raises(ExternalServiceError):
        _read_pages(pages)


@pytest.mark.parametrize(
    ("target", "slot"),
    [
        ("2026-11-03T14:59:00+00:00", "2300"),
        ("2026-11-03T15:10:00+09:00", "1600"),
    ],
)
def test_partial_hour_only_uses_a_nearby_slot_on_the_requested_korean_date(target, slot):
    result, _ = _read_pages([_page(_rows(slot))], target=datetime.fromisoformat(target))
    assert result.temperature_c == 7


@pytest.mark.parametrize("status", [401, 429, 503, "invalid-json", "timeout"])
def test_forecast_failure_never_exposes_the_key(status, caplog):
    marker = "synthetic-kma-marker"

    def respond(request):
        if status == "timeout":
            raise httpx.ReadTimeout(marker, request=request)
        if status == "invalid-json":
            return httpx.Response(200, content=b"{")
        return httpx.Response(status, json={"error": marker})

    caplog.set_level(logging.DEBUG)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        with pytest.raises(ExternalServiceError) as exc:
            KmaForecastClient(marker, http).get_forecast(
                GridPoint(62, 89),
                datetime(2026, 11, 3, 15, tzinfo=KST),
                now=datetime(2026, 11, 2, 22, tzinfo=KST),
            )
    assert marker not in str(exc.value) and marker not in caplog.text


def test_all_eight_issues_switch_at_the_application_safety_delay():
    for hour in (2, 5, 8, 11, 14, 17, 20, 23):
        issue = datetime(2026, 12, 31, hour, tzinfo=KST)
        assert latest_available_base(
            issue + timedelta(minutes=24, seconds=59)
        ) == issue - timedelta(hours=3)
        assert latest_available_base(issue + timedelta(minutes=25)) == issue


def test_out_of_order_overlapping_pages_are_invalid():
    rows = _rows()
    pages = [_page(rows, 1, 6, 12), _page(rows[::-1], 2, 6, 12)]
    with pytest.raises(ExternalServiceError):
        _read_pages(pages)


def test_valid_empty_forecast_page_has_no_weather():
    page = _page([])
    page["response"]["body"]["items"] = ""
    with pytest.raises(ForecastUnavailableError):
        _read_pages([page])
