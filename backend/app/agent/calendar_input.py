"""Decide whether the request asks to read the connected calendar and for which day."""

import re

_SOURCE = r"(?:캘린더|calendar|일정(?:표)?)"
_PARTICLE = r"(?:에서|에도|에는|까지|대로|을|를|은|는|도|에|과|와)?\s*"
_ACTION = (
    r"(?:참고|참조|반영|확인(?!서)|조회|고려|기반|읽어|보고(?!서)|봐\s*줘|따라|맞(?:춰|추어|게|는))"
)
_REFERENCE = re.compile(
    rf"{_SOURCE}{_PARTICLE}{_ACTION}|"
    r"(?:캘린더|calendar)에\s*(?:있는|등록된|저장된|적힌)\s*(?:내\s*)?일정(?:으로|대로)|"
    r"\b(?:use|check|consult|based\s+on)\s+(?:my\s+|the\s+)?(?:google\s+)?calendar\b",
    re.IGNORECASE,
)
_OPT_OUT = re.compile(
    rf"{_SOURCE}{_PARTICLE}(?:다시\s*)?(?:"
    r"빼고|제외|말고|없이|무시|보지\s*(?:마|말|않)|맞추지\s*(?:마|말|않)|"
    rf"(?:{_ACTION})(?:을|를|은|는|도)?\s*(?:없이|말고|하지\s*(?:마|말|않)|안\s*(?:해|하)|할\s*필요\s*없))|"
    r"\b(?:don't|do\s+not|never)\s+(?:use|check|consult)\s+(?:my\s+|the\s+)?"
    r"(?:google\s+)?calendar\b",
    re.IGNORECASE,
)
# These modifiers describe the day or refer back to details supplied in the text.
_DESCRIBED_SCHEDULE = re.compile(
    r"(?:바쁜|빡빡한|빠듯한|빽빽한|한가한|적어\s*준|말한|알려\s*준|(?<!\w)(?:이|그|이런|그런))\s*$"
)


class MissingCalendarDate(ValueError):
    def __init__(self) -> None:
        super().__init__("참고할 일정의 날짜를 입력해 주세요.")

    def detail(self) -> dict:
        return {"code": "missing_calendar_date", "fields": ["date"], "message": str(self)}


def calendar_date(message: str, date: str | None) -> str | None:
    if _OPT_OUT.search(message):
        return None
    for match in _REFERENCE.finditer(message):
        if match.group().startswith("일정") and _DESCRIBED_SCHEDULE.search(message[:match.start()]):
            continue
        if date is None:
            raise MissingCalendarDate()
        return date
    return None
