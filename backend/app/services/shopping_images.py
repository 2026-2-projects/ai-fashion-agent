"""SerpApi Google Shopping 상품 이미지 조회와 프로세스 로컬 캐시."""

import re
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import httpx

SERPAPI_SEARCH_ENDPOINT = "https://serpapi.com/search.json"
PROVIDER = "serpapi_google_shopping"
CACHE_VERSION = "v1"
COUNTRY = "kr"
LANGUAGE = "ko"
DEVICE = "desktop"
TOKEN_PATTERN = re.compile(r"[0-9a-zA-Z가-힣]+")
SHOPPING_COLOR_NAMES = {
    "검정": "블랙",
    "검정색": "블랙",
    "검은색": "블랙",
    "흰색": "화이트",
    "흰": "화이트",
    "갈색": "브라운",
}

ImageStatus = Literal[
    "found",
    "not_found",
    "provider_unavailable",
    "provider_disabled",
]

SLOT_TERMS: dict[str, tuple[str, ...]] = {
    "top": ("상의", "셔츠", "니트", "티셔츠", "블라우스", "탑"),
    "bottom": ("하의", "팬츠", "바지", "슬랙스", "데님", "스커트"),
    "shoes": ("신발", "슈즈", "스니커즈", "로퍼", "부츠", "샌들"),
    "outer": ("아우터", "재킷", "자켓", "코트", "점퍼", "블루종"),
    "accessory": ("액세서리", "가방", "모자", "벨트", "스카프", "주얼리"),
}


@dataclass(frozen=True)
class ShoppingImageResult:
    """라우트 계층이 외부 응답 세부사항 없이 사용할 안전한 결과."""

    status: ImageStatus
    url: str | None = None
    title: str | None = None
    source_name: str | None = None
    source_url: str | None = None
    provider: str = PROVIDER


@dataclass(frozen=True)
class _CacheEntry:
    result: ShoppingImageResult
    expires_at: float


class _ApiKeyQueryTransport(httpx.BaseTransport):
    """httpx의 상위 요청 로그에 API 키가 남지 않게 전송 직전에만 추가한다."""

    def __init__(
        self,
        api_key: str,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api_key = api_key
        self._transport = transport or httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if (
            request.url.scheme != "https"
            or request.url.host != "serpapi.com"
            or request.url.path != "/search.json"
        ):
            raise httpx.UnsupportedProtocol("SerpApi 고정 엔드포인트만 호출할 수 있습니다.")

        authenticated_request = httpx.Request(
            method=request.method,
            url=request.url.copy_merge_params({"api_key": self._api_key}),
            headers=request.headers,
            content=request.content,
            extensions=request.extensions,
        )
        return self._transport.handle_request(authenticated_request)

    def close(self) -> None:
        self._transport.close()


class ShoppingImageService:
    """동일 검색을 병합하고 결과를 제한된 메모리에 보관한다."""

    def __init__(
        self,
        api_key: str | None,
        *,
        enabled: bool = True,
        timeout_seconds: float = 8.0,
        max_cache_entries: int = 1000,
        success_ttl_seconds: float = 24 * 60 * 60,
        not_found_ttl_seconds: float = 10 * 60,
        error_ttl_seconds: float = 60,
        http: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds는 양수여야 합니다.")
        if max_cache_entries <= 0:
            raise ValueError("max_cache_entries는 양수여야 합니다.")
        if min(success_ttl_seconds, not_found_ttl_seconds, error_ttl_seconds) <= 0:
            raise ValueError("캐시 TTL은 모두 양수여야 합니다.")

        self._api_key = api_key.strip() if isinstance(api_key, str) else ""
        self._enabled = enabled
        self._timeout_seconds = timeout_seconds
        self._max_cache_entries = max_cache_entries
        self._success_ttl_seconds = success_ttl_seconds
        self._not_found_ttl_seconds = not_found_ttl_seconds
        self._error_ttl_seconds = error_ttl_seconds
        if http is not None and transport is not None:
            raise ValueError("http와 transport를 동시에 지정할 수 없습니다.")
        self._http = http or httpx.Client(
            transport=_ApiKeyQueryTransport(self._api_key, transport=transport),
            follow_redirects=False,
        )
        self._clock = clock
        self._cache: OrderedDict[tuple[str, ...], _CacheEntry] = OrderedDict()
        self._inflight: dict[tuple[str, ...], threading.Event] = {}
        self._lock = threading.Lock()

    def resolve(self, name: str, slot: str) -> ShoppingImageResult:
        """서버가 검증한 의류 이름과 슬롯으로 상품 이미지 하나를 선택한다."""
        if not self._enabled or not self._api_key:
            return ShoppingImageResult(status="provider_disabled")

        normalized_name = _normalize_text(name)
        normalized_slot = _normalize_text(slot)
        if not normalized_name or normalized_slot not in SLOT_TERMS:
            return ShoppingImageResult(status="not_found")

        key = (
            CACHE_VERSION,
            PROVIDER,
            COUNTRY,
            LANGUAGE,
            normalized_slot,
            normalized_name,
        )
        owner, event, cached = self._claim(key)
        if cached is not None:
            return cached
        if not owner:
            event.wait(timeout=self._timeout_seconds + 1)
            with self._lock:
                cached = self._get_cached_locked(key)
            return cached or ShoppingImageResult(status="provider_unavailable")

        result = ShoppingImageResult(status="provider_unavailable")
        try:
            result = self._search(normalized_name, normalized_slot)
        except Exception:
            # API 키가 포함된 요청 객체나 원본 응답을 상위 계층에 노출하지 않는다.
            result = ShoppingImageResult(status="provider_unavailable")
        finally:
            with self._lock:
                self._store_locked(key, result)
                completed = self._inflight.pop(key, None)
                if completed is not None:
                    completed.set()
        return result

    def _claim(
        self,
        key: tuple[str, ...],
    ) -> tuple[bool, threading.Event, ShoppingImageResult | None]:
        with self._lock:
            cached = self._get_cached_locked(key)
            if cached is not None:
                return False, threading.Event(), cached
            event = self._inflight.get(key)
            if event is not None:
                return False, event, None
            event = threading.Event()
            self._inflight[key] = event
            return True, event, None

    def _get_cached_locked(self, key: tuple[str, ...]) -> ShoppingImageResult | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return entry.result

    def _store_locked(self, key: tuple[str, ...], result: ShoppingImageResult) -> None:
        self._cache[key] = _CacheEntry(
            result=result,
            expires_at=self._clock() + self._ttl_for(result.status),
        )
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_cache_entries:
            self._cache.popitem(last=False)

    def _ttl_for(self, status: ImageStatus) -> float:
        if status == "found":
            return self._success_ttl_seconds
        if status == "not_found":
            return self._not_found_ttl_seconds
        return self._error_ttl_seconds

    def _search(self, name: str, slot: str) -> ShoppingImageResult:
        qualifiers = {"top": "의류", "shoes": ""}
        qualifier = qualifiers.get(slot, SLOT_TERMS[slot][0])
        search_name = name
        if slot in qualifiers:
            search_name = TOKEN_PATTERN.sub(
                lambda token: SHOPPING_COLOR_NAMES.get(token[0], token[0]), name
            )
        params = {
            "engine": "google_shopping",
            "q": f"{search_name} {qualifier}".strip(),
            "gl": COUNTRY,
            "hl": LANGUAGE,
            "device": DEVICE,
            "no_cache": "false",
        }
        try:
            response = self._http.get(
                SERPAPI_SEARCH_ENDPOINT,
                params=params,
                timeout=self._timeout_seconds,
            )
        except (httpx.TimeoutException, httpx.RequestError):
            return ShoppingImageResult(status="provider_unavailable")
        if not response.is_success:
            return ShoppingImageResult(status="provider_unavailable")

        try:
            payload = response.json()
        except ValueError:
            return ShoppingImageResult(status="provider_unavailable")
        if not isinstance(payload, dict) or isinstance(payload.get("error"), str):
            return ShoppingImageResult(status="provider_unavailable")

        raw_results = payload.get("shopping_results")
        if raw_results is None:
            return ShoppingImageResult(status="not_found")
        if not isinstance(raw_results, list):
            return ShoppingImageResult(status="provider_unavailable")

        selected = _select_candidate(raw_results, name, slot)
        return selected or ShoppingImageResult(status="not_found")


def _normalize_text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _https_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    parsed = urlsplit(normalized)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    return normalized


def _optional_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


# Merchant titles often omit color or fit and use a different term for the same garment.
# Positive garment evidence is required even when the search query is specific.
TEES = r"티셔츠|티\s?샤츠|반팔티|반소매티|(?:^|[^a-z])(?:t[\s-]?shirts?|tees?)(?![a-z])"
SHIRTS = r"셔츠|남방|(?:^|[^a-z])shirts?(?![a-z])|버튼\s*다운|버튼\s*업|button[\s-]?(?:down|up)"
SNEAKERS = (
    r"스니커|운동화|캔버스\s*(?:화|슈즈)|코트화|테니스화"
    r"|러닝화|런닝화|독일군|sneaker|trainer|canvas\s+shoes?"
    r"|high[\s-]?tops?|low[\s-]?tops?|하이[탑톱컷]|로우[탑톱컷]"
    r"|척\s*(?:테일러|70)|chuck\s*(?:taylor|70)"
    r"|(?:아디다스|adidas)\s*(?:삼바|samba)"
)
TOP_RULES = (
    (
        r"맨투맨|스웨트셔츠|스웻셔츠|sweatshirts?",
        r"맨투맨|스웨트셔츠|스웻셔츠|sweatshirts?",
        r"후드|hood",
    ),
    (r"후드티|후디|hoodie", r"후드|후디|hood", r"집업|zip[\s-]?up"),
    (
        r"니트\s*베스트|knit\s*vest",
        r"(?:니트|스웨터|knit|sweater)\s*(?:베스트|vest|조끼)",
        r"셔츠|shirt",
    ),
    (TEES + r"|반팔\s*$", TEES + r"|반팔|반소매", r"슬리브리스|민소매|sleeveless"),
    (
        SHIRTS,
        SHIRTS,
        TEES + r"|슬리브리스|민소매|sleeveless|스웨트셔츠|스웻셔츠"
        r"|sweatshirt|shirt[\s-]?dress|\bdress\b(?![\s-]+shirts?\b)",
    ),
    (r"니트|스웨터|sweater|knit", r"니트|스웨터|knit|sweater|풀오버|pullover", r"베스트|조끼|vest"),
    (
        r".",
        r"셔츠|후드|후디|니트|스웨터|베스트|조끼|블라우스|맨투맨|탑|shirt|knit|vest|blouse|sweater|hoodie|\btop\b",
        None,
    ),
)
SHOE_RULES = (
    (
        r"로퍼|loafer",
        r"로퍼|loafer|드라이빙\s*슈즈|driving\s*shoes?",
        r"운동화|스니커|sneaker|trainer|부츠|boots?|슬리퍼|샌들|sandal",
    ),
    (
        SNEAKERS,
        SNEAKERS,
        r"로퍼|loafer|슬리퍼|slipper|샌들|sandal|부츠|\bboots?\b|구두|펌프스|pumps|하이힐",
    ),
    (r"부츠|\bboots?\b", r"부츠|\bboots?\b", r"로퍼|스니커|sneaker|샌들"),
    (r"샌들|sandal", r"샌들|sandal", r"부츠|스니커|sneaker"),
    (r".", SNEAKERS + r"|신발|슈즈|구두|로퍼|부츠|샌들|슬리퍼|shoes?|loafer|boots?|sandal", None),
)
WRONG_PRODUCT = {
    "top": (
        r"옷걸이|행거|헹거|hanger|clothing rack|garment rack"
        r"|카라핀|커프스\s*링크|cufflinks?|옷커버|의류커버"
        r"|팬츠|바지|반바지|쇼츠|스커트|치마|원피스|신발|신발끈"
        r"|스니커|재킷|자켓"
        r"|\b(?:pants|shorts|trousers|jeans|skirt|shoes?|jacket)\b"
    ),
    "shoes": (
        r"팬츠|바지|셔츠|재킷|자켓|양말|깔창|신발\s*끈|운동화\s*끈|슈\s*레이스"
        r"|신발장|슈트리|신발\s*(?:가방|주머니|커버)|슈즈\s*백"
        r"|풋커버|클리너|인솔|슈참|지비츠"
        r"|\b(?:socks?|insoles?|shoe[\s-]?laces?|laces?"
        r"|shoe[\s-]?(?:bag|cover|tree|charm|cleaner)s?|shirts?|pants|shorts)\b"
    ),
}
COLOR_TERMS = (
    r"블랙|검정|검은|black",
    r"화이트|흰색|흰\s|하얀|white|ivory|아이보리",
    r"차콜|charcoal|그레이|grey|gray|회색",
    r"네이비|navy|인디고|indigo|블루|blue|청색|파랑",
    r"베이지|beige|크림|cream",
    r"브라운|brown|갈색",
    r"올리브|olive|카키|khaki|그린|green|초록",
    r"레드|\bred\b|빨강|빨간",
    r"핑크|pink|분홍",
    r"옐로우|yellow|노랑",
    r"퍼플|purple|보라",
)
SHOE_HEIGHT_TERMS = (
    r"하이[탑톱컷]|high[\s-]?(?:tops?|cut)",
    r"로우[탑톱컷]|low[\s-]?(?:tops?|cut)",
)
SHIRT_FIT_TERMS = (
    r"와이드|루즈\s*핏|오버\s*(?:핏|사이즈)|wide|loose|oversiz",
    r"스키니|슬림|skinny|slim",
)

WIDE_COLLAR = re.compile(r"(?:와이드|wide)[\s-]*(?:칼라|카라|collar)")


def _matches_garment(name: str, title: str, slot: str) -> bool:
    if re.search(WRONG_PRODUCT[slot], title):
        return False
    rules = TOP_RULES if slot == "top" else SHOE_RULES
    for requested, accepted, rejected in rules:
        if re.search(requested, name):
            return bool(re.search(accepted, title)) and not (
                rejected and re.search(rejected, title)
            )
    return False


def _attribute_score(name: str, title: str, slot: str) -> int | None:
    score = 0
    shape_terms = SHOE_HEIGHT_TERMS if slot == "shoes" else SHIRT_FIT_TERMS
    for terms in (COLOR_TERMS, shape_terms):
        requested = {term for term in terms if re.search(term, name)}
        if not requested:
            continue
        listed = {term for term in terms if re.search(term, title)}
        if listed and requested.isdisjoint(listed):
            return None
        score += len(requested & listed)
    return score


def _category_matches(name: str, title: str, slot: str) -> bool:
    if not title:
        return False
    n, t = _normalize_text(name), _normalize_text(title)
    if re.search(r"guitar|music man|stingray|악기|전자기타|피규어|책|가구|키링", t):
        return False
    rules: list[tuple[str, str, str]] = []
    if slot in {"top", "shoes"}:
        return _matches_garment(n, t, slot)
    if slot == "bottom":
        rules = [
            (
                r".",
                r"팬츠|바지|슬랙스|데님|청바지|trousers|jeans|pants|jogger|denim",
                r"스커트|치마|skirt|원피스|dress|쇼츠|shorts|반바지|하프.?팬츠|bermuda|jorts",
            )
        ]
    elif slot == "outer":
        rules = [
            (r"코트|coat", r"코트|coat", r"팬츠|바지|셔츠|신발|스니커"),
            (
                r".",
                r"자켓|재킷|점퍼|블루종|패딩|바람막이|코트|jacket|coat|outer|jumper",
                r"팬츠|바지|셔츠|신발|기타",
            ),
        ]
    elif slot == "accessory":
        rules = [
            (
                r".",
                r"가방|모자|캡|벨트|스카프|목걸이|귀걸이|bag|cap|hat|belt|scarf|necklace|ring",
                r"팬츠|바지|코트|셔츠",
            )
        ]
    for required, accepted, rejected in rules:
        if re.search(required, n):
            if re.search(rejected, t) or not re.search(accepted, t):
                return False
            # A requested full-length/wide trouser should not become shorts or slim trousers.
            if (
                slot == "bottom"
                and re.search(r"와이드|wide", n)
                and re.search(r"슬림|스키니|skinny|slim.fit", t)
            ):
                return False
            return True
    return False


def _select_candidate(
    raw_results: list[object],
    name: str,
    slot: str,
) -> ShoppingImageResult | None:
    query_tokens = set(TOKEN_PATTERN.findall(_normalize_text(name)))
    candidates: list[tuple[int, int, int, str, ShoppingImageResult]] = []

    for fallback_position, raw in enumerate(raw_results, start=1):
        if not isinstance(raw, dict):
            continue
        image_url = _https_url(raw.get("serpapi_thumbnail")) or _https_url(raw.get("thumbnail"))
        if image_url is None:
            continue

        title = _optional_text(raw.get("title"))
        if not _category_matches(name, title or "", slot):
            continue
        normalized_title = _normalize_text(title)
        if slot == "top":
            normalized_title = WIDE_COLLAR.sub("", normalized_title)
        attribute_score = (
            _attribute_score(name, normalized_title, slot) if slot in {"top", "shoes"} else 0
        )
        if attribute_score is None:
            continue
        title_tokens = set(TOKEN_PATTERN.findall(normalized_title))
        token_score = len(query_tokens & title_tokens)
        slot_score = 2 if any(term in normalized_title for term in SLOT_TERMS[slot]) else 0
        position = raw.get("position")
        if not isinstance(position, int) or isinstance(position, bool) or position <= 0:
            position = fallback_position

        result = ShoppingImageResult(
            status="found",
            url=image_url,
            title=title,
            source_name=_optional_text(raw.get("source")),
            source_url=_https_url(raw.get("product_link")),
        )
        candidates.append(
            (-attribute_score, -(token_score + slot_score), position, title or "", result)
        )

    if not candidates:
        return None
    return min(candidates, key=lambda candidate: candidate[:-1])[-1]
