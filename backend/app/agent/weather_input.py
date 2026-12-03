"""Decide when destination weather is optional and when missing inputs need correction."""

import re

from app.agent.contracts import AgentRecommendationRequest

_OPT_OUT = re.compile(
    r"""
    (?:날씨|기온|예보)(?:는|은|를|을|도|와는?|에)?\s*(?:다시\s*)?
    (?:
        (?:조회|확인|고려|반영|참고|검색)(?:을|를)?\s*(?:하지\s*(?:마|말|않)|안\s*(?:해|하))
      | (?:조회|확인|고려|반영|참고|검색)?\s*(?:없이|상관\s*없)
      | (?:빼|제외|무시)(?!\s*(?:하?지\s*(?:마|말|않)|안\s*해))
      | (?:맞추|따르|보)지\s*(?:마|말|않)
      | 안\s*(?:봐|보고|볼|찾아)
    )
    """,
    re.VERBOSE,
)

_EXPLICIT_WEATHER = re.compile(
    r"(?:날씨|기온|예보)(?:를|을|는|은|에도?|도|와)?\s*"
    r"(?:고려|반영|참고|감안|맞(?:는|게|춰|추어|춰서)|따라|조회|확인|찾아|보고|봐\s*줘)"
)
_WEATHER_LABELS = {"place": "장소", "date": "날짜", "time": "시간"}


class MissingWeatherFields(ValueError):
    def __init__(self, fields: list[str]):
        self.fields = fields
        names = "·".join(_WEATHER_LABELS[field] for field in fields)
        super().__init__(f"날씨를 반영하려면 {names} 항목을 입력해 주세요.")

    def detail(self) -> dict:
        return {"code": "missing_weather_fields", "fields": self.fields, "message": str(self)}


def weather_arguments(
    request: AgentRecommendationRequest,
    *,
    place: str | None,
    date: str | None,
    time: str | None,
) -> dict[str, str] | None:
    if request.include_weather is False or _OPT_OUT.search(request.message):
        return None
    if place and date and time:
        return {"place": place, "date": date, "time": time}
    if _EXPLICIT_WEATHER.search(request.message):
        values = {"place": place, "date": date, "time": time}
        raise MissingWeatherFields([field for field, value in values.items() if not value])
    return None
