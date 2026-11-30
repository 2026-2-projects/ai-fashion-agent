"""Location/Weather 도메인에서 API 계층까지 전달하는 안전한 오류."""


class WeatherToolError(Exception):
    """Location/Weather 처리의 기본 오류."""

    recommendation_notice = "목적지의 방문 시간대 예보를 확인할 수 없어 날씨를 제외하고 추천했어요."


class WeatherInputError(WeatherToolError):
    """날짜, 시간 또는 장소 입력이 유효하지 않음."""


class ForecastWindowError(WeatherInputError):
    """방문 시각이 단기예보 조회 범위를 벗어남."""

    def __init__(self, message: str, recommendation_notice: str) -> None:
        super().__init__(message)
        self.recommendation_notice = recommendation_notice


class ServiceConfigurationError(WeatherToolError):
    """외부 서비스 환경변수가 준비되지 않음."""


class PlaceNotFoundError(WeatherToolError):
    """검색어에 해당하는 장소가 없음."""

    recommendation_notice = (
        "목적지를 찾지 못해 날씨 없이 추천했어요. 지역명이나 정확한 장소 이름을 입력해 주세요."
    )


class AmbiguousPlaceError(WeatherToolError):
    """장소를 하나로 안전하게 결정할 수 없음."""

    recommendation_notice = (
        "같은 이름이나 비슷한 장소가 여러 곳이라 날씨 없이 추천했어요. "
        "시·군·구를 함께 입력해 주세요."
    )

    def __init__(self, candidates: list[dict[str, str]]) -> None:
        super().__init__("동일하거나 유사한 장소가 여러 개 검색되었습니다.")
        self.candidates = candidates


class ExternalServiceError(WeatherToolError):
    """Kakao 또는 기상청 외부 서비스 호출/응답 오류."""


class ForecastUnavailableError(WeatherToolError):
    """요청 시각에 사용할 수 있는 단기예보가 없음."""
