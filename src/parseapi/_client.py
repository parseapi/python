from __future__ import annotations

import os
import re
import math
import random
import time
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Coroutine, Dict, Generic, List, Literal, Optional, Protocol, Sequence, TypeVar, Union, cast, overload
from urllib.parse import quote

import httpx
from .city import CityAmbiguityCandidate, city_error_candidates

VERSION = "1.16.0"
_API_VERSION = "2.6.0"
DEFAULT_BASE_URL = "https://api.parseapi.com"
DEFAULT_TIMEOUT = 10.0
DEFAULT_RETRIES = 2
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_AFTER_CAP = 5.0

Json = Dict[str, Any]


_MATCH_FIELDS = {
    "ambiguous_company": ('id', 'name'),
    "ambiguous_state": ('country', 'state', 'name', 'type'),
    "ambiguous_county": ('country', 'state', 'county', 'name'),
    "ambiguous_emoji": ('emoji', 'name'),
}


class ParseAPIError(Exception):
    """Every non-2xx response from the API. Branch on `code`, never on the message."""

    # Present only on HTTP409 ambiguous_city; other error instances are unchanged.
    matches: Optional[List[Dict[str, Optional[str]]]] = None
    countries: Optional[List[str]] = None
    candidates: Optional[List[CityAmbiguityCandidate]]

    def __init__(self, status: int, code: str, message: str, docs: Optional[str], request_id: Optional[str], retry_after: Optional[str] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.docs = docs
        self.request_id = request_id
        self.retry_after = retry_after


def _seg(value: Any) -> str:
    return quote(str(value), safe="")


def _card_prefix(value: str) -> str:
    if not isinstance(value, str) or len(value) > 64 or re.fullmatch(r'[0-9]{2,11}', re.sub(r'[ \t\r\n-]', '', value)) is None:
        raise ValueError('parseapi: Card requires a string containing 2 to 11 digits. Send a prefix only.')
    return value


@overload
def _retry_delay(attempt: int, retry_after: None) -> float: ...


@overload
def _retry_delay(attempt: int, retry_after: Optional[str]) -> Optional[float]: ...


def _retry_delay(attempt: int, retry_after: Optional[str]) -> Optional[float]:
    if retry_after:
        value = retry_after.strip()
        if re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value):
            seconds = float(value)
            return None if seconds > RETRY_AFTER_CAP else seconds
        if re.match(r'^[A-Za-z]{3,9},? ', value):
            try:
                parsed = parsedate_to_datetime(value)
                if parsed.tzinfo is not None:
                    delay = max(parsed.timestamp() - time.time(), 0)
                    return None if delay > RETRY_AFTER_CAP else delay
            except (ValueError, TypeError, OverflowError):
                pass
    return random.random() * min(0.25 * (2**min(attempt, 16)), RETRY_AFTER_CAP)


def _error_from(response: httpx.Response) -> ParseAPIError:
    try:
        body = response.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    error = ParseAPIError(
        status=response.status_code,
        code=body.get("code") if isinstance(body.get("code"), str) else "unknown_error",
        message=body.get("message")
        if isinstance(body.get("message"), str)
        else f"Request failed with status {response.status_code}",
        docs=body.get("docs") if isinstance(body.get("docs"), str) else None,
        request_id=body.get("request_id") if isinstance(body.get("request_id"), str) else None,
        retry_after=response.headers.get("Retry-After"),
    )

    if error.status == 409 and error.code == "ambiguous_city":
        candidates = city_error_candidates(body.get("candidates"))
        if candidates is not None:
            error.candidates = candidates
    if error.status == 409:
        rows = body.get("matches")
        if error.code == "ambiguous_postal" and isinstance(body.get("countries"), list):
            error.countries = [c for c in body["countries"] if isinstance(c, str) and re.fullmatch(r"[A-Z]{2}", c)]
        elif error.code == "ambiguous_city" and isinstance(rows, list):
            error.matches = []
            for row in rows[:2]:
                if not isinstance(row, dict):
                    continue
                key = "city" if "city" in row else "id"
                for choice in city_error_candidates([{**row, "id": row.get(key)}]) or []:
                    error.matches.append({"city" if k == "id" else k: v for k, v in choice.items() if k != "object"})
        elif isinstance(rows, list) and error.code in _MATCH_FIELDS:
            choices = rows[:2] if error.code == "ambiguous_company" else rows
            nullable = {"ambiguous_state": "type", "ambiguous_county": "state"}.get(error.code)
            error.matches = []
            for row in choices:
                keys = ("company", "name") if error.code == "ambiguous_company" and isinstance(row, dict) and "company" in row else _MATCH_FIELDS[error.code]
                if isinstance(row, dict) and all(key in row and (isinstance(row[key], str) or
                        (key == nullable and row[key] is None)) for key in keys):
                    error.matches.append({"company" if key == "id" else key: row[key] for key in keys})
    return error


def _clean(params: Dict[str, Any]) -> Dict[str, Any]:
    return {name: value for name, value in params.items() if name not in ("deep", "details", "page") and value is not None and value is not False}


def _default_retries(path: str, params: Optional[Dict[str, Any]]) -> int:
    product = path.split("/")[1]
    metered = path == "/email/verify" or product in {"carrier", "caller", "hlr"}
    metered = metered or (product in {"email", "vat", "address"} and (params or {}).get("deep") is True)
    return 0 if metered else DEFAULT_RETRIES


class _Config:
    def __init__(
        self,
        api_key: Optional[str],
        base_url: Optional[str],
        timeout: Optional[float],
        retries: Optional[int],
    ):
        # You found Dev. https://parseapi.com/dev
        key = api_key or os.environ.get("PARSEAPI_KEY")
        if not key:
            raise ValueError("parseapi: missing API key. Pass one or set PARSEAPI_KEY.")
        self.api_key = key
        self.base_url = (base_url or os.environ.get("PARSEAPI_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = DEFAULT_TIMEOUT if timeout is None else timeout
        self.timeout_explicit = timeout is not None
        self.retries = retries
        if type(self.timeout) not in (int, float) or not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("parseapi: timeout must be a finite positive number.")
        if self.retries is not None and (type(self.retries) is not int or self.retries < 0):
            raise ValueError("parseapi: retries must be a non-negative integer.")

    def timeout_for(self, path: str) -> float:
        return 35.0 if not self.timeout_explicit and path.startswith("/stack/") else self.timeout

    def headers(self) -> Dict[str, str]:
        return {"X-API-Key": self.api_key, "User-Agent": f"parseapi-python/{VERSION}", "X-API-Version": _API_VERSION}


class _CompanySyncClassCall(Protocol):
    def __call__(self, client: ParseAPI, /, number: str, *, country: Optional[str] = None,
        deep: bool = False, lang: Optional[str] = None) -> Json: ...


class _CompanyAsyncClassCall(Protocol):
    async def __call__(self, client: AsyncParseAPI, /, number: str, *, country: Optional[str] = None,
        deep: bool = False, lang: Optional[str] = None) -> Json: ...


_Client = TypeVar("_Client")
_Lookup = TypeVar("_Lookup")
_Namespace = TypeVar("_Namespace")


class _LookupMethod(Generic[_Client, _Lookup, _Namespace]):
    """Keep the class-level lookup callable and bind its namespace on first instance access."""

    def __init__(self, lookup: _Lookup, bind: Callable[[_Client, _Lookup], _Namespace]):
        self.lookup = lookup
        self.bind = bind

    def __set_name__(self, owner: type[Any], name: str) -> None:
        self.name = name

    @overload
    def __get__(self, instance: None, owner: Optional[type[Any]] = None) -> _Lookup: ...

    @overload
    def __get__(self, instance: _Client, owner: Optional[type[Any]] = None) -> _Namespace: ...

    def __get__(self, instance: Optional[_Client], owner: Optional[type[Any]] = None) -> Union[_Lookup, _Namespace]:
        if instance is None:
            return self.lookup
        namespace = self.bind(instance, self.lookup)
        vars(instance)[self.name] = namespace
        return namespace


class _EmailSyncClassCall(Protocol):
    def __call__(self, client: ParseAPI, /, email: str, *, deep: bool = False) -> Json: ...


_EmailResult = TypeVar("_EmailResult", covariant=True)


class _EmailCall(Protocol[_EmailResult]):
    def __call__(self, email: str, *, deep: bool = False) -> _EmailResult: ...
    def verify(self, email: str) -> _EmailResult: ...


def _bind_company_sync(lookup: _CompanySyncClassCall) -> _LookupMethod[ParseAPI, _CompanySyncClassCall, _CompanySync]:
    return _LookupMethod(lookup, lambda client, method: _CompanySync(client, method))


def _bind_email_sync(lookup: _EmailSyncClassCall) -> _LookupMethod[ParseAPI, _EmailSyncClassCall, _EmailCall[Json]]:
    def bind(client: ParseAPI, method: _EmailSyncClassCall) -> _EmailCall[Json]:
        def email(email: str, *, deep: bool = False) -> Json:
            """Check an email's format and domain."""
            return method(client, email, deep=deep)

        setattr(email, "verify", client.email_verify)
        return cast(_EmailCall[Json], email)

    return _LookupMethod(lookup, bind)


class _EmailAsyncClassCall(Protocol):
    async def __call__(self, client: AsyncParseAPI, /, email: str, *, deep: bool = False) -> Json: ...


def _bind_company_async(lookup: _CompanyAsyncClassCall) -> _LookupMethod[AsyncParseAPI, _CompanyAsyncClassCall, _CompanyAsync]:
    return _LookupMethod(lookup, lambda client, method: _CompanyAsync(client, method))


def _bind_email_async(lookup: _EmailAsyncClassCall) -> _LookupMethod[AsyncParseAPI, _EmailAsyncClassCall, _EmailCall[Coroutine[Any, Any, Json]]]:
    def bind(client: AsyncParseAPI, method: _EmailAsyncClassCall) -> _EmailCall[Coroutine[Any, Any, Json]]:
        async def email(email: str, *, deep: bool = False) -> Json:
            """Check an email's format and domain."""
            return await method(client, email, deep=deep)

        setattr(email, "verify", client.email_verify)
        return cast(_EmailCall[Coroutine[Any, Any, Json]], email)

    return _LookupMethod(lookup, bind)


class ParseAPI:
    """Synchronous client. `parse = ParseAPI()` reads PARSEAPI_KEY from the env."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
        transport: Optional[httpx.BaseTransport] = None,
    ):
        self._config = _Config(api_key, base_url, timeout, retries)
        self._http = httpx.Client(
            base_url=self._config.base_url,
            timeout=self._config.timeout,
            headers=self._config.headers(),
            transport=transport,
        )
        self.ip = _IpSync(self)
        self.continent = _ContinentSync(self)
        self.country = _CountrySync(self)
        self.currency = _CurrencySync(self)
        self.state = _StateSync(self)
        self.city = _CitySync(self)
        self.postal = _PostalSync(self)
        self.holiday = _HolidaySync(self)
        self.emoji = _EmojiSync(self)
        self.industry = _IndustrySync(self)
        self.naics = self.industry
        self.date = _DateSync(self)
        self.time = _TimeSync(self)
        self.timezone = _TimezoneSync(self)
        self.address = _AddressSync(self)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "ParseAPI":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def continents(self) -> Json:
        return self._get("/continent")

    def countries(self) -> Json:
        return self._get("/country")

    def account(self) -> Json:
        return self._get("/account")

    def language_detect(self, text: str) -> Json:
        return self._get("/language/detect", {"text": text})

    def preflight(self, input: Dict[str, Any]) -> Json:
        return self._get("/agent/preflight", json=input)

    def task_create(self, input: Dict[str, Any], request_id: str) -> Json:
        return self._get("/agent/task", headers={"Idempotency-Key": request_id}, json=input)

    def task_get(self, id: str) -> Json:
        return self._get(f"/agent/task/{_seg(id)}")

    def task_cancel(self, id: str) -> Json:
        return self._get(f"/agent/task/{_seg(id)}/cancel", json={})

    def task_lookup(self, id: str, input: Dict[str, Any], request_id: str) -> Json:
        return self._get(f"/agent/task/{_seg(id)}/lookup", headers={"Idempotency-Key": request_id}, json=input)

    def _get(self, path: str, params: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None, *, json: Optional[Dict[str, Any]] = None) -> Json:
        if json is None and path in ('/language/detect', '/email/verify', '/emoji/parse', '/emoji/convert', '/useragent'):
            field = {'/email/verify': 'email', '/useragent': 'ua'}.get(path, 'text')
            value = (params or {}).get(field)
            try:
                use_body = not isinstance(value, str) or len(str(self._http.base_url).rstrip('/') + path + '?' + str(httpx.QueryParams(_clean(params or {})))) > 8000
            except UnicodeEncodeError:
                use_body = True
            if use_body:
                json = {field: value}
                params = {key: item for key, item in (params or {}).items() if key != field}
        retries = 0 if path.startswith("/agent/task") else self._config.retries if self._config.retries is not None else _default_retries(path, params)
        attempt = 0
        while True:
            try:
                response = self._http.request("GET" if json is None else "POST", path, params=_clean(params or {}), headers=headers, json=json, timeout=self._config.timeout_for(path))
            except httpx.HTTPError:
                if attempt < retries:
                    time.sleep(_retry_delay(attempt, None))
                    attempt += 1
                    continue
                raise
            if response.is_success:
                return response.json()
            if response.status_code in RETRY_STATUS and attempt < retries:
                delay = _retry_delay(attempt, response.headers.get("Retry-After"))
                if delay is not None:
                    time.sleep(delay)
                    attempt += 1
                    continue
            raise _error_from(response)

    # Plain methods (no subresources)

    def county(self, code: str, *, country: Optional[str] = None, state: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._get(f"/county/{_seg(code)}", {"country": country, "state": state, "deep": deep, "lang": lang})

    def district(self, code: str, *, country: Optional[str] = None, state: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Deprecated source alias for county; API 2.2 returns county fields."""
        return self.county(code, country=country, state=state, deep=deep, lang=lang)

    @_bind_email_sync
    def email(self, email: str, *, deep: bool = False) -> Json:
        """Parse an email and check its format and domain. Deep explicitly requests a metered
        deliverability check. Deep checks use one attempt by default. An explicit retry
        count can repeat paid usage.
        """
        return self.email_verify(email) if deep else self._get(f"/email/{_seg(email)}")

    def email_verify(self, email: str) -> Json:
        """Run one explicit metered mailbox check. No automatic retries by default."""
        return self._get("/email/verify", {"email": email})











    def card(self, bin: str, *, deep: bool = False) -> Json:
        """Look up a 2-11 digit card prefix, preserving leading zeros."""
        return self._get(f"/card/{_seg(_card_prefix(bin))}", {"deep": deep})


    def phone(self, number: str, *, country: Optional[str] = None, deep: bool = False) -> Json:
        """Parse a phone number and its formats. Pass country for national numbers when needed. Deep
        adds numbering-plan geography on every plan. Carrier, caller, and HLR are separate metered lookups.
        """
        return self._get(f"/phone/{_seg(number)}", {"country": country, "deep": deep})

    def carrier(self, number: str, *, country: Optional[str] = None, deep: bool = False) -> Json:
        """Request a metered carrier lookup. No automatic retries by default.
        """
        return self._get(f"/carrier/{_seg(number)}", {"country": country, "deep": deep})

    def caller(self, number: str, *, country: Optional[str] = None) -> Json:
        """Request a metered caller-name lookup for a NANP number. No automatic retries by default.
        """
        return self._get(f"/caller/{_seg(number)}", {"country": country})

    def hlr(self, number: str, *, country: Optional[str] = None, deep: bool = False) -> Json:
        """Look up phone status at the last check. Live means assigned and connected means reachable
        at that check. Cached results may be returned. Null means unconfirmed. This check includes network
        diagnostics within the same metered lookup. No automatic retries by default."""
        return self._get(f"/hlr/{_seg(number)}", {"country": country, "deep": deep})

    def stack(self, domain: str, *, deep: bool = False, pretty: bool = False) -> Json:
        """Identify website technologies and versions by category.

        Categories are arrays or null.
        Lists are null when no page could be checked and empty for no matches.
        Pass a hostname without a URL scheme or path.
        """
        return self._get(f"/stack/{_seg(domain)}", {"deep": deep, "pretty": pretty})

    def domain(self, domain: str, *, deep: bool = False) -> Json:
        """Check the registrable domain for a hostname. Every plan includes available registration details. Use registered for the verdict and check registration before reading individual details."""
        return self._get(f"/domain/{_seg(domain)}", {"deep": deep})

    def asn(self, asn: str, *, lang: Optional[str] = None) -> Json:
        return self._get(f"/asn/{_seg(asn)}", {"lang": lang})


    def dns(self, domain: str, *, type: str | None = None) -> Json:
        """Published DNS records with TTLs. Omit type to check all supported types.

        Type selects the question and may include its CNAME chain. Values retain
        DNS presentation syntax, including TXT quoting. Pooled on every plan.
        """
        return self._get(f"/dns/{_seg(domain)}", {"type": type})

    def mx(self, domain: str) -> Json:
        return self._get(f"/mx/{_seg(domain)}")

    def useragent(self, ua: str, *, deep: bool = False) -> Json:
        return self._get("/useragent", {"ua": ua})

    @_bind_company_sync
    def company(self, number: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Deprecated. Use company.search() and company.get(id)."""
        return self._get(f"/company/{_seg(number)}", {"country": country, "deep": deep, "lang": lang})

    def language(self, code: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._get(f"/language/{_seg(code)}", {"deep": deep, "lang": lang})

    def name(self, name: str, *, country: Optional[str] = None, deep: bool = False, name_locale: Optional[str] = None) -> Json:
        """Parse a name. Country scopes gender. Name locale selects CLDR formatting, default en, without changing parsing."""
        return self._get(f"/name/{_seg(name)}", {"country": country, "deep": deep, "name_locale": name_locale})

    def elevation(self, lat: float, lon: float) -> Json:
        return self._get("/elevation", {"lat": lat, "lon": lon})

    def point(self, lat: float, lon: float, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Resolve the country, state, county and timezone at coordinates. Eligible plans include terrain and
        compact nearest-city context on every plan. The timezone ID stays in core. The nearest
        city is null when none is within 200 km."""
        return self._get("/point", {"lat": lat, "lon": lon, "deep": deep, "lang": lang})

    def weather(self, lat: float, lon: float, *, deep: bool = False, date: Optional[str] = None) -> Json:
        """Get current conditions in metric and imperial units. Eligible plans include specialist current
        measurements, forecasts and related detail. A date selects a past UTC day (YYYY-
        MM-DD) in history alongside current conditions."""
        return self._get("/weather", {"lat": lat, "lon": lon, "deep": deep, "date": date})


class _IpSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, ip: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Look up an IP. Deep enrichment is included with a paid plan, without a separate check meter.
        """
        return self._client._get(f"/ip/{_seg(ip)}", {"deep": deep, "lang": lang})

    def self(self, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Look up the public IP making this request. On a server, this is the server's IP.
        """
        return self._client._get("/ip", {"deep": deep, "lang": lang})


class _ContinentSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, code: str, *, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/continent/{_seg(code)}", {"lang": lang})

    def countries(self, code: str, *, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/continent/{_seg(code)}/countries", {"lang": lang})




class _CountrySync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, code: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/country/{_seg(code)}", {"deep": deep, "lang": lang})

    def states(self, code: str, *, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/country/{_seg(code)}/states", {"lang": lang})


class _StateSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, code: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/state/{_seg(code)}", {"country": country, "deep": deep, "lang": lang})

    def counties(self, code: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/state/{_seg(code)}/counties", {"country": country, "deep": deep, "lang": lang})

    def districts(self, code: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Deprecated source alias for counties; API 2.2 returns counties/county fields."""
        return self.counties(code, country=country, deep=deep, lang=lang)


class _CitySync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, name: str, *, country: Optional[str] = None, state: Optional[str] = None, type: Optional[str] = None, level: Optional[str] = None, grain: Optional[str] = None, aliases: bool = False, hierarchy: bool = False, ambiguity: Optional[str] = None, deep: bool = False, format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/city/{_seg(name)}", {"format": _city_format(format), "country": country, "state": state, "type": type, "level": level if level is not None else grain, "aliases": aliases, "ambiguity": ambiguity, "deep": deep, "lang": lang})

    def id(self, id: str, *, hierarchy: bool = False, deep: bool = False, format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/city/id/{_seg(id)}", {"format": _city_format(format), "deep": deep, "lang": lang})

    get = id

    def search(
        self,
        query: str,
        *,
        match: Optional[Literal["exact", "prefix", "fuzzy"]] = None, max_distance: Optional[int] = None,
        country: Optional[str] = None,
        state: Optional[str] = None,
        limit: Optional[int] = None,
        type: Optional[str] = None,
        level: Optional[str] = None, grain: Optional[str] = None,
        aliases: bool = False,
        hierarchy: bool = False,
        min_population: Optional[int] = None,
        max_population: Optional[int] = None,
        countries: Optional[Union[str, Sequence[str]]] = None, exclude_countries: Optional[Union[str, Sequence[str]]] = None, timezones: Optional[Union[str, Sequence[str]]] = None, min_elevation: Optional[float] = None, max_elevation: Optional[float] = None, bbox: Optional[str] = None,
        sort: Optional[str] = None,
        page: bool = False,
        cursor: Optional[str] = None,
        deep: bool = False,
        format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None,
    ) -> Json:
        spelling = match is not None or max_distance is not None
        result = self._client._get("/city/search" if spelling else "/city", {"format": _city_format(format), "countries": _city_csv(countries), "exclude_countries": _city_csv(exclude_countries), "timezones": _city_csv(timezones), "min_elevation": min_elevation, "max_elevation": max_elevation, "q": query, "match": match, "max_distance": max_distance, "country": country, "state": state, "type": type, "level": level if level is not None else grain, "aliases": aliases, "limit": limit, "min_population": min_population, "max_population": max_population, "bbox": bbox, "sort": sort, "cursor": cursor, "deep": deep, "lang": lang})
        if spelling and format is None and "data" in result:
            return {"q": query, **({"country": country} if country else {}), **({"state": state} if state else {}), "cities": result["data"], "next_cursor": result.get("next_cursor")}
        return result

    def nearest(self, lat: float, lon: float, *, country: Optional[str] = None, state: Optional[str] = None, type: Optional[str] = None, level: Optional[str] = None, grain: Optional[str] = None, hierarchy: bool = False, deep: bool = False, format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get("/city", {"format": _city_format(format), "lat": lat, "lon": lon, "country": country, "state": state, "type": type, "level": level if level is not None else grain, "deep": deep, "lang": lang})

    def nearby_id(self, id: str, *, radius: Optional[float] = None, unit: Optional[str] = None, limit: Optional[int] = None, cursor: Optional[str] = None, page: bool = False, lang: Optional[str] = None) -> Json:
        """Find neighbors of the selected City using HTTP 2.4."""
        return self._client._get(f"/city/id/{_seg(id)}/nearby", {"radius": radius, "unit": unit, "limit": limit, "cursor": cursor, "lang": lang})

    def nearby(
        self,
        name: str,
        *,
        radius: Optional[float] = None,
        unit: Optional[str] = None,
        country: Optional[str] = None,
        state: Optional[str] = None,
        limit: Optional[int] = None,
        type: Optional[str] = None,
        level: Optional[str] = None, grain: Optional[str] = None,
        aliases: bool = False,
        hierarchy: bool = False,
        ambiguity: Optional[str] = None,
        min_population: Optional[int] = None,
        max_population: Optional[int] = None,
        countries: Optional[Union[str, Sequence[str]]] = None, exclude_countries: Optional[Union[str, Sequence[str]]] = None, timezones: Optional[Union[str, Sequence[str]]] = None, min_elevation: Optional[float] = None, max_elevation: Optional[float] = None, bbox: Optional[str] = None,
        sort: Optional[str] = None,
        page: bool = False,
        cursor: Optional[str] = None,
        deep: bool = False,
        format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None,
    ) -> Json:
        return self._client._get(
            f"/city/{_seg(name)}/nearby",
            {"format": _city_format(format), "countries": _city_csv(countries), "exclude_countries": _city_csv(exclude_countries), "timezones": _city_csv(timezones), "min_elevation": min_elevation, "max_elevation": max_elevation, "radius": radius, "unit": unit, "country": country, "state": state, "type": type, "level": level if level is not None else grain, "aliases": aliases, "ambiguity": ambiguity, "limit": limit, "min_population": min_population, "max_population": max_population, "bbox": bbox, "sort": sort, "cursor": cursor, "deep": deep, "lang": lang},
        )


    def list(
        self, *, country: Optional[str] = None, state: Optional[str] = None,
        type: Optional[str] = None, level: Optional[str] = None, grain: Optional[str] = None,
        hierarchy: bool = False, limit: Optional[int] = None,
        min_population: Optional[int] = None, max_population: Optional[int] = None,
        countries: Optional[Union[str, Sequence[str]]] = None, exclude_countries: Optional[Union[str, Sequence[str]]] = None, timezones: Optional[Union[str, Sequence[str]]] = None, min_elevation: Optional[float] = None, max_elevation: Optional[float] = None, bbox: Optional[str] = None,
        sort: Optional[str] = None, cursor: Optional[str] = None, deep: bool = False, romanized: bool = False, lang: Optional[str] = None,
    ) -> Json:
        return self._client._get("/city", {"countries": _city_csv(countries), "exclude_countries": _city_csv(exclude_countries), "timezones": _city_csv(timezones), "min_elevation": min_elevation, "max_elevation": max_elevation, "country": country, "state": state,
            "type": type, "level": level if level is not None else grain, "limit": limit,
            "min_population": min_population, "max_population": max_population,
            "bbox": bbox, "sort": sort, "cursor": cursor, "deep": deep, "lang": lang})

    def nearby_coordinates(
        self, lat: float, lon: float, *, radius: Optional[float] = None,
        unit: Optional[str] = None, country: Optional[str] = None, state: Optional[str] = None,
        type: Optional[str] = None, level: Optional[str] = None, grain: Optional[str] = None,
        hierarchy: bool = False, limit: Optional[int] = None,
        min_population: Optional[int] = None, max_population: Optional[int] = None,
        countries: Optional[Union[str, Sequence[str]]] = None, exclude_countries: Optional[Union[str, Sequence[str]]] = None, timezones: Optional[Union[str, Sequence[str]]] = None, min_elevation: Optional[float] = None, max_elevation: Optional[float] = None, bbox: Optional[str] = None,
        sort: Optional[str] = None, cursor: Optional[str] = None, deep: bool = False, romanized: bool = False, lang: Optional[str] = None,
    ) -> Json:
        return self._client._get("/city", {"countries": _city_csv(countries), "exclude_countries": _city_csv(exclude_countries), "timezones": _city_csv(timezones), "min_elevation": min_elevation, "max_elevation": max_elevation, "lat": lat, "lon": lon, "nearby": True,
            "radius": radius, "unit": unit, "country": country, "state": state,
            "type": type, "level": level if level is not None else grain, "limit": limit,
            "min_population": min_population, "max_population": max_population,
            "bbox": bbox, "sort": sort, "cursor": cursor, "deep": deep, "lang": lang})

    def children(self, id: str, *, limit: Optional[int] = None, cursor: Optional[str] = None, romanized: bool = False, hierarchy: bool = False, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Return reviewed children as a canonical list. Relationship coverage is partial."""
        return self._client._get(f"/city/id/{_seg(id)}/children", {"limit": limit, "cursor": cursor, "deep": deep, "lang": lang})

    def ancestors(self, id: str, *, romanized: bool = False, hierarchy: bool = False, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Return reviewed ancestors as a canonical list. Relationship coverage is partial."""
        return self._client._get(f"/city/id/{_seg(id)}/ancestors", {"deep": deep, "lang": lang})

    def siblings(self, id: str, *, limit: Optional[int] = None, cursor: Optional[str] = None, romanized: bool = False, hierarchy: bool = False, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Return reviewed siblings as a canonical list. Relationship coverage is partial."""
        return self._client._get(f"/city/id/{_seg(id)}/siblings", {"limit": limit, "cursor": cursor, "deep": deep, "lang": lang})

    def distance(self, from_id: str, to_id: str) -> Json:
        """Great-circle distance between stored centers. Unknown coordinates yield null."""
        return self._client._get(f"/city/id/{_seg(from_id)}/distance/{_seg(to_id)}")



class _PostalSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, code: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Look up a postal area. Pass country when known. Check nullable coordinates before another
        location lookup.
        """
        return self._client._get(f"/postal/{_seg(code)}", {"country": country, "deep": deep, "lang": lang})

    def nearby(
        self,
        code: str,
        *,
        country: Optional[str] = None,
        radius: Optional[float] = None,
        unit: Optional[str] = None,
        deep: bool = False,
        lang: Optional[str] = None,
    ) -> Json:
        return self._client._get(f"/postal/{_seg(code)}/nearby", {"country": country, "radius": radius, "unit": unit, "deep": deep, "lang": lang})

    def distance(self, from_postal: str, to_postal: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/postal/{_seg(from_postal)}/distance/{_seg(to_postal)}", {"country": country, "deep": deep, "lang": lang})




class _HolidaySync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, country: str, *, year: Optional[int] = None) -> Json:
        return self._client._get(f"/holiday/{_seg(country)}", {"year": year})

    def calendar(self, country: str, year: int, region: Optional[str] = None) -> Json:
        return self._client._get(f"/holiday/{_seg(country)}/calendar", {"year": year, "region": region})

    def range(self, country: str, from_date: str, to_date: str, region: Optional[str] = None) -> Json:
        return self._client._get(f"/holiday/{_seg(country)}/range", {"from": from_date, "to": to_date, "region": region})

    def workdays(self, country: str, from_date: str, to_date: str, weekend: str, region: Optional[str] = None) -> Json:
        return self._client._get(f"/holiday/{_seg(country)}/workdays", {"from": from_date, "to": to_date, "weekend": weekend, "region": region})

    def business_date(self, country: str, start_date: str, business_days: int, weekend: str, region: Optional[str] = None) -> Json:
        return self._client._get(f"/holiday/{_seg(country)}/business-date", {"start_date": start_date, "business_days": business_days, "weekend": weekend, "region": region})

    def month(self, country: str, month: str) -> Json:
        return self._client._get(f"/holiday/{_seg(country)}/{_seg(month)}")

    def date(self, country: str, date: str) -> Json:
        return self._client._get(f"/holiday/{_seg(country)}/{_seg(date)}")


class _EmojiSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, emoji: str, *, deep: bool = False, lang: Optional[str] = None, shortcode_source: Optional[str] = None) -> Json:
        return self._client._get(f"/emoji/{_seg(emoji)}", {"deep": deep, "lang": lang, "shortcode_source": shortcode_source})

    def search(self, query: str, *, limit: Optional[int] = None, deep: bool = False, lang: Optional[str] = None, category: Optional[str] = None, subcategory: Optional[str] = None, version: Optional[str] = None, max_version: Optional[str] = None, include_skin_tones: Optional[bool] = None, offset: Optional[int] = None) -> Json:
        return self._client._get("/emoji", {"q": query, **{"limit": limit, "deep": deep, "lang": lang, "category": category, "subcategory": subcategory, "version": version, "max_version": max_version, "include_skin_tones": None if include_skin_tones is None else str(include_skin_tones).lower(), "offset": offset}})

    def browse(self, *, limit: Optional[int] = None, deep: bool = False, lang: Optional[str] = None, category: Optional[str] = None, subcategory: Optional[str] = None, version: Optional[str] = None, max_version: Optional[str] = None, include_skin_tones: Optional[bool] = None, offset: Optional[int] = None) -> Json:
        return self._client._get("/emoji", {"limit": limit, "deep": deep, "lang": lang, "category": category, "subcategory": subcategory, "version": version, "max_version": max_version, "include_skin_tones": None if include_skin_tones is None else str(include_skin_tones).lower(), "offset": offset})

    def catalog(self, *, lang: Optional[str] = None, category: Optional[str] = None, subcategory: Optional[str] = None, version: Optional[str] = None, max_version: Optional[str] = None, include_skin_tones: Optional[bool] = None) -> Json:
        """Download the complete filtered JSON inventory and offline resolution maps."""
        return self._client._get("/emoji/catalog", {"lang": lang, "category": category, "subcategory": subcategory, "version": version, "max_version": max_version, "include_skin_tones": None if include_skin_tones is None else str(include_skin_tones).lower()})


    def categories(self) -> Json:
        return self._client._get("/emoji/categories")

    def parse(self, text: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Extract complete emoji sequences. Positions are UTF-16 code units; end is exclusive."""
        return self._client._get("/emoji/parse", {"text": text, "deep": deep, "lang": lang})

    def convert(self, text: str, *, direction: str, shortcode_source: str = "cldr") -> Json:
        """Convert complete sequences; unresolved codes stay literal. Offsets refer to input UTF-16."""
        return self._client._get("/emoji/convert", {"text": text, "direction": direction, "shortcode_source": shortcode_source})



class _IndustrySync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, code: str, *, deep: bool = False) -> Json:
        """Look up a US NAICS 2022 code and its hierarchy."""
        return self._client._get(f"/industry/{_seg(code)}", {"deep": deep})

    def search(self, query: str, *, limit: Optional[int] = None, deep: bool = False) -> Json:
        """Search industry keywords. Limit defaults to 10 and accepts 1-50."""
        return self._client._get("/industry", {"q": query, "limit": limit, "deep": deep})









class AsyncParseAPI:
    """Async client. `parse = AsyncParseAPI()` reads PARSEAPI_KEY from the env."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        timeout: Optional[float] = None,
        retries: Optional[int] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self._config = _Config(api_key, base_url, timeout, retries)
        self._http = httpx.AsyncClient(
            base_url=self._config.base_url,
            timeout=self._config.timeout,
            headers=self._config.headers(),
            transport=transport,
        )
        self.ip = _IpAsync(self)
        self.continent = _ContinentAsync(self)
        self.country = _CountryAsync(self)
        self.currency = _CurrencyAsync(self)
        self.state = _StateAsync(self)
        self.city = _CityAsync(self)
        self.postal = _PostalAsync(self)
        self.holiday = _HolidayAsync(self)
        self.emoji = _EmojiAsync(self)
        self.industry = _IndustryAsync(self)
        self.naics = self.industry
        self.date = _DateAsync(self)
        self.time = _TimeAsync(self)
        self.timezone = _TimezoneAsync(self)
        self.address = _AddressAsync(self)

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "AsyncParseAPI":
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    async def continents(self) -> Json:
        return await self._get("/continent")

    async def countries(self) -> Json:
        return await self._get("/country")

    async def account(self) -> Json:
        return await self._get("/account")

    async def language_detect(self, text: str) -> Json:
        return await self._get("/language/detect", {"text": text})

    async def preflight(self, input: Dict[str, Any]) -> Json:
        return await self._get("/agent/preflight", json=input)

    async def task_create(self, input: Dict[str, Any], request_id: str) -> Json:
        return await self._get("/agent/task", headers={"Idempotency-Key": request_id}, json=input)

    async def task_get(self, id: str) -> Json:
        return await self._get(f"/agent/task/{_seg(id)}")

    async def task_cancel(self, id: str) -> Json:
        return await self._get(f"/agent/task/{_seg(id)}/cancel", json={})

    async def task_lookup(self, id: str, input: Dict[str, Any], request_id: str) -> Json:
        return await self._get(f"/agent/task/{_seg(id)}/lookup", headers={"Idempotency-Key": request_id}, json=input)

    async def _get(
        self, path: str, params: Optional[Dict[str, Any]] = None, headers: Optional[Dict[str, str]] = None, *, json: Optional[Dict[str, Any]] = None
    ) -> Json:
        import asyncio

        if json is None and path in ('/language/detect', '/email/verify', '/emoji/parse', '/emoji/convert', '/useragent'):
            field = {'/email/verify': 'email', '/useragent': 'ua'}.get(path, 'text')
            value = (params or {}).get(field)
            try:
                use_body = not isinstance(value, str) or len(str(self._http.base_url).rstrip('/') + path + '?' + str(httpx.QueryParams(_clean(params or {})))) > 8000
            except UnicodeEncodeError:
                use_body = True
            if use_body:
                json = {field: value}
                params = {key: item for key, item in (params or {}).items() if key != field}
        retries = 0 if path.startswith("/agent/task") else self._config.retries if self._config.retries is not None else _default_retries(path, params)
        attempt = 0
        while True:
            try:
                response = await self._http.request("GET" if json is None else "POST", path, params=_clean(params or {}), headers=headers, json=json, timeout=self._config.timeout_for(path))
            except httpx.HTTPError:
                if attempt < retries:
                    await asyncio.sleep(_retry_delay(attempt, None))
                    attempt += 1
                    continue
                raise
            if response.is_success:
                return response.json()
            if response.status_code in RETRY_STATUS and attempt < retries:
                delay = _retry_delay(attempt, response.headers.get("Retry-After"))
                if delay is not None:
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue
            raise _error_from(response)

    async def county(self, code: str, *, country: Optional[str] = None, state: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._get(f"/county/{_seg(code)}", {"country": country, "state": state, "deep": deep, "lang": lang})

    async def district(self, code: str, *, country: Optional[str] = None, state: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Deprecated source alias for county; API 2.2 returns county fields."""
        return await self.county(code, country=country, state=state, deep=deep, lang=lang)

    @_bind_email_async
    async def email(self, email: str, *, deep: bool = False) -> Json:
        """Parse an email and check its format and domain. Deep explicitly requests a metered
        deliverability check. Deep checks use one attempt by default. An explicit retry
        count can repeat paid usage.
        """
        return await self.email_verify(email) if deep else await self._get(f"/email/{_seg(email)}")

    async def email_verify(self, email: str) -> Json:
        """Run one explicit metered mailbox check. No automatic retries by default."""
        return await self._get("/email/verify", {"email": email})











    async def card(self, bin: str, *, deep: bool = False) -> Json:
        """Look up a 2-11 digit card prefix, preserving leading zeros."""
        return await self._get(f"/card/{_seg(_card_prefix(bin))}", {"deep": deep})


    async def phone(self, number: str, *, country: Optional[str] = None, deep: bool = False) -> Json:
        """Parse a phone number and its formats. Pass country for national numbers when needed. Deep
        adds numbering-plan geography on every plan. Carrier, caller, and HLR are separate metered lookups.
        """
        return await self._get(f"/phone/{_seg(number)}", {"country": country, "deep": deep})

    async def carrier(self, number: str, *, country: Optional[str] = None, deep: bool = False) -> Json:
        """Request a metered carrier lookup. No automatic retries by default.
        """
        return await self._get(f"/carrier/{_seg(number)}", {"country": country, "deep": deep})

    async def caller(self, number: str, *, country: Optional[str] = None) -> Json:
        """Request a metered caller-name lookup for a NANP number. No automatic retries by default.
        """
        return await self._get(f"/caller/{_seg(number)}", {"country": country})

    async def hlr(self, number: str, *, country: Optional[str] = None, deep: bool = False) -> Json:
        """Look up phone status at the last check. Live means assigned and connected means reachable
        at that check. Cached results may be returned. Null means unconfirmed. This check includes network
        diagnostics within the same metered lookup. No automatic retries by default."""
        return await self._get(f"/hlr/{_seg(number)}", {"country": country, "deep": deep})

    async def stack(self, domain: str, *, deep: bool = False, pretty: bool = False) -> Json:
        """Identify website technologies and versions by category.

        Categories are arrays or null.
        Lists are null when no page could be checked and empty for no matches.
        Pass a hostname without a URL scheme or path.
        """
        return await self._get(f"/stack/{_seg(domain)}", {"deep": deep, "pretty": pretty})

    async def domain(self, domain: str, *, deep: bool = False) -> Json:
        """Check the registrable domain for a hostname. Every plan includes available registration details. Use registered for the verdict and check registration before reading individual details."""
        return await self._get(f"/domain/{_seg(domain)}", {"deep": deep})

    async def asn(self, asn: str, *, lang: Optional[str] = None) -> Json:
        return await self._get(f"/asn/{_seg(asn)}", {"lang": lang})


    async def dns(self, domain: str, *, type: str | None = None) -> Json:
        """Published DNS records with TTLs. Omit type to check all supported types.

        Type selects the question and may include its CNAME chain. Values retain
        DNS presentation syntax, including TXT quoting. Pooled on every plan.
        """
        return await self._get(f"/dns/{_seg(domain)}", {"type": type})

    async def mx(self, domain: str) -> Json:
        return await self._get(f"/mx/{_seg(domain)}")

    async def useragent(self, ua: str, *, deep: bool = False) -> Json:
        return await self._get("/useragent", {"ua": ua})

    @_bind_company_async
    async def company(self, number: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Deprecated. Use company.search() and company.get(id)."""
        return await self._get(f"/company/{_seg(number)}", {"country": country, "deep": deep, "lang": lang})

    async def language(self, code: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._get(f"/language/{_seg(code)}", {"deep": deep, "lang": lang})

    async def name(self, name: str, *, country: Optional[str] = None, deep: bool = False, name_locale: Optional[str] = None) -> Json:
        """Parse a name. Country scopes gender. Name locale selects CLDR formatting, default en, without changing parsing."""
        return await self._get(f"/name/{_seg(name)}", {"country": country, "deep": deep, "name_locale": name_locale})

    async def elevation(self, lat: float, lon: float) -> Json:
        return await self._get("/elevation", {"lat": lat, "lon": lon})

    async def point(self, lat: float, lon: float, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Resolve the country, state, county and timezone at coordinates. Eligible plans include terrain and
        compact nearest-city context on every plan. The timezone ID stays in core. The nearest
        city is null when none is within 200 km."""
        return await self._get("/point", {"lat": lat, "lon": lon, "deep": deep, "lang": lang})

    async def weather(self, lat: float, lon: float, *, deep: bool = False, date: Optional[str] = None) -> Json:
        """Get current conditions in metric and imperial units. Eligible plans include specialist current
        measurements, forecasts and related detail. A date selects a past UTC day (YYYY-
        MM-DD) in history alongside current conditions."""
        return await self._get("/weather", {"lat": lat, "lon": lon, "deep": deep, "date": date})


class _IpAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, ip: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Look up an IP. Deep enrichment is included with a paid plan, without a separate check meter.
        """
        return await self._client._get(f"/ip/{_seg(ip)}", {"deep": deep, "lang": lang})

    async def self(self, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Look up the public IP making this request. On a server, this is the server's IP.
        """
        return await self._client._get("/ip", {"deep": deep, "lang": lang})


class _ContinentAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, code: str, *, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/continent/{_seg(code)}", {"lang": lang})

    async def countries(self, code: str, *, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/continent/{_seg(code)}/countries", {"lang": lang})




class _CountryAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, code: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/country/{_seg(code)}", {"deep": deep, "lang": lang})

    async def states(self, code: str, *, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/country/{_seg(code)}/states", {"lang": lang})


class _StateAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, code: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/state/{_seg(code)}", {"country": country, "deep": deep, "lang": lang})

    async def counties(self, code: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/state/{_seg(code)}/counties", {"country": country, "deep": deep, "lang": lang})

    async def districts(self, code: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Deprecated source alias for counties; API 2.2 returns counties/county fields."""
        return await self.counties(code, country=country, deep=deep, lang=lang)


class _CityAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, name: str, *, country: Optional[str] = None, state: Optional[str] = None, type: Optional[str] = None, level: Optional[str] = None, grain: Optional[str] = None, aliases: bool = False, hierarchy: bool = False, ambiguity: Optional[str] = None, deep: bool = False, format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/city/{_seg(name)}", {"format": _city_format(format), "country": country, "state": state, "type": type, "level": level if level is not None else grain, "aliases": aliases, "ambiguity": ambiguity, "deep": deep, "lang": lang})

    async def id(self, id: str, *, hierarchy: bool = False, deep: bool = False, format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/city/id/{_seg(id)}", {"format": _city_format(format), "deep": deep, "lang": lang})

    get = id

    async def search(
        self,
        query: str,
        *,
        match: Optional[Literal["exact", "prefix", "fuzzy"]] = None, max_distance: Optional[int] = None,
        country: Optional[str] = None,
        state: Optional[str] = None,
        limit: Optional[int] = None,
        type: Optional[str] = None,
        level: Optional[str] = None, grain: Optional[str] = None,
        aliases: bool = False,
        hierarchy: bool = False,
        min_population: Optional[int] = None,
        max_population: Optional[int] = None,
        countries: Optional[Union[str, Sequence[str]]] = None, exclude_countries: Optional[Union[str, Sequence[str]]] = None, timezones: Optional[Union[str, Sequence[str]]] = None, min_elevation: Optional[float] = None, max_elevation: Optional[float] = None, bbox: Optional[str] = None,
        sort: Optional[str] = None,
        page: bool = False,
        cursor: Optional[str] = None,
        deep: bool = False,
        format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None,
    ) -> Json:
        spelling = match is not None or max_distance is not None
        result = await self._client._get("/city/search" if spelling else "/city", {"format": _city_format(format), "countries": _city_csv(countries), "exclude_countries": _city_csv(exclude_countries), "timezones": _city_csv(timezones), "min_elevation": min_elevation, "max_elevation": max_elevation, "q": query, "match": match, "max_distance": max_distance, "country": country, "state": state, "type": type, "level": level if level is not None else grain, "aliases": aliases, "limit": limit, "min_population": min_population, "max_population": max_population, "bbox": bbox, "sort": sort, "cursor": cursor, "deep": deep, "lang": lang})
        if spelling and format is None and "data" in result:
            return {"q": query, **({"country": country} if country else {}), **({"state": state} if state else {}), "cities": result["data"], "next_cursor": result.get("next_cursor")}
        return result

    async def nearest(self, lat: float, lon: float, *, country: Optional[str] = None, state: Optional[str] = None, type: Optional[str] = None, level: Optional[str] = None, grain: Optional[str] = None, hierarchy: bool = False, deep: bool = False, format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get("/city", {"format": _city_format(format), "lat": lat, "lon": lon, "country": country, "state": state, "type": type, "level": level if level is not None else grain, "deep": deep, "lang": lang})

    async def nearby_id(self, id: str, *, radius: Optional[float] = None, unit: Optional[str] = None, limit: Optional[int] = None, cursor: Optional[str] = None, page: bool = False, lang: Optional[str] = None) -> Json:
        """Find neighbors of the selected City using HTTP 2.4."""
        return await self._client._get(f"/city/id/{_seg(id)}/nearby", {"radius": radius, "unit": unit, "limit": limit, "cursor": cursor, "lang": lang})

    async def nearby(
        self,
        name: str,
        *,
        radius: Optional[float] = None,
        unit: Optional[str] = None,
        country: Optional[str] = None,
        state: Optional[str] = None,
        limit: Optional[int] = None,
        type: Optional[str] = None,
        level: Optional[str] = None, grain: Optional[str] = None,
        aliases: bool = False,
        hierarchy: bool = False,
        ambiguity: Optional[str] = None,
        min_population: Optional[int] = None,
        max_population: Optional[int] = None,
        countries: Optional[Union[str, Sequence[str]]] = None, exclude_countries: Optional[Union[str, Sequence[str]]] = None, timezones: Optional[Union[str, Sequence[str]]] = None, min_elevation: Optional[float] = None, max_elevation: Optional[float] = None, bbox: Optional[str] = None,
        sort: Optional[str] = None,
        page: bool = False,
        cursor: Optional[str] = None,
        deep: bool = False,
        format: Optional[Literal["geojson"]] = None, romanized: bool = False, lang: Optional[str] = None,
    ) -> Json:
        return await self._client._get(
            f"/city/{_seg(name)}/nearby",
            {"format": _city_format(format), "countries": _city_csv(countries), "exclude_countries": _city_csv(exclude_countries), "timezones": _city_csv(timezones), "min_elevation": min_elevation, "max_elevation": max_elevation, "radius": radius, "unit": unit, "country": country, "state": state, "type": type, "level": level if level is not None else grain, "aliases": aliases, "ambiguity": ambiguity, "limit": limit, "min_population": min_population, "max_population": max_population, "bbox": bbox, "sort": sort, "cursor": cursor, "deep": deep, "lang": lang},
        )


    async def list(
        self, *, country: Optional[str] = None, state: Optional[str] = None,
        type: Optional[str] = None, level: Optional[str] = None, grain: Optional[str] = None,
        hierarchy: bool = False, limit: Optional[int] = None,
        min_population: Optional[int] = None, max_population: Optional[int] = None,
        countries: Optional[Union[str, Sequence[str]]] = None, exclude_countries: Optional[Union[str, Sequence[str]]] = None, timezones: Optional[Union[str, Sequence[str]]] = None, min_elevation: Optional[float] = None, max_elevation: Optional[float] = None, bbox: Optional[str] = None,
        sort: Optional[str] = None, cursor: Optional[str] = None, deep: bool = False, romanized: bool = False, lang: Optional[str] = None,
    ) -> Json:
        return await self._client._get("/city", {"countries": _city_csv(countries), "exclude_countries": _city_csv(exclude_countries), "timezones": _city_csv(timezones), "min_elevation": min_elevation, "max_elevation": max_elevation, "country": country, "state": state,
            "type": type, "level": level if level is not None else grain, "limit": limit,
            "min_population": min_population, "max_population": max_population,
            "bbox": bbox, "sort": sort, "cursor": cursor, "deep": deep, "lang": lang})

    async def nearby_coordinates(
        self, lat: float, lon: float, *, radius: Optional[float] = None,
        unit: Optional[str] = None, country: Optional[str] = None, state: Optional[str] = None,
        type: Optional[str] = None, level: Optional[str] = None, grain: Optional[str] = None,
        hierarchy: bool = False, limit: Optional[int] = None,
        min_population: Optional[int] = None, max_population: Optional[int] = None,
        countries: Optional[Union[str, Sequence[str]]] = None, exclude_countries: Optional[Union[str, Sequence[str]]] = None, timezones: Optional[Union[str, Sequence[str]]] = None, min_elevation: Optional[float] = None, max_elevation: Optional[float] = None, bbox: Optional[str] = None,
        sort: Optional[str] = None, cursor: Optional[str] = None, deep: bool = False, romanized: bool = False, lang: Optional[str] = None,
    ) -> Json:
        return await self._client._get("/city", {"countries": _city_csv(countries), "exclude_countries": _city_csv(exclude_countries), "timezones": _city_csv(timezones), "min_elevation": min_elevation, "max_elevation": max_elevation, "lat": lat, "lon": lon, "nearby": True,
            "radius": radius, "unit": unit, "country": country, "state": state,
            "type": type, "level": level if level is not None else grain, "limit": limit,
            "min_population": min_population, "max_population": max_population,
            "bbox": bbox, "sort": sort, "cursor": cursor, "deep": deep, "lang": lang})

    async def children(self, id: str, *, limit: Optional[int] = None, cursor: Optional[str] = None, romanized: bool = False, hierarchy: bool = False, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Return reviewed children as a canonical list. Relationship coverage is partial."""
        return await self._client._get(f"/city/id/{_seg(id)}/children", {"limit": limit, "cursor": cursor, "deep": deep, "lang": lang})

    async def ancestors(self, id: str, *, romanized: bool = False, hierarchy: bool = False, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Return reviewed ancestors as a canonical list. Relationship coverage is partial."""
        return await self._client._get(f"/city/id/{_seg(id)}/ancestors", {"deep": deep, "lang": lang})

    async def siblings(self, id: str, *, limit: Optional[int] = None, cursor: Optional[str] = None, romanized: bool = False, hierarchy: bool = False, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Return reviewed siblings as a canonical list. Relationship coverage is partial."""
        return await self._client._get(f"/city/id/{_seg(id)}/siblings", {"limit": limit, "cursor": cursor, "deep": deep, "lang": lang})

    async def distance(self, from_id: str, to_id: str) -> Json:
        """Great-circle distance between stored centers. Unknown coordinates yield null."""
        return await self._client._get(f"/city/id/{_seg(from_id)}/distance/{_seg(to_id)}")



class _PostalAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, code: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Look up a postal area. Pass country when known. Check nullable coordinates before another
        location lookup.
        """
        return await self._client._get(f"/postal/{_seg(code)}", {"country": country, "deep": deep, "lang": lang})

    async def nearby(
        self,
        code: str,
        *,
        country: Optional[str] = None,
        radius: Optional[float] = None,
        unit: Optional[str] = None,
        deep: bool = False,
        lang: Optional[str] = None,
    ) -> Json:
        return await self._client._get(
            f"/postal/{_seg(code)}/nearby", {"country": country, "radius": radius, "unit": unit, "deep": deep, "lang": lang}
        )

    async def distance(self, from_postal: str, to_postal: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/postal/{_seg(from_postal)}/distance/{_seg(to_postal)}", {"country": country, "deep": deep, "lang": lang})




class _HolidayAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, country: str, *, year: Optional[int] = None) -> Json:
        return await self._client._get(f"/holiday/{_seg(country)}", {"year": year})

    async def calendar(self, country: str, year: int, region: Optional[str] = None) -> Json:
        return await self._client._get(f"/holiday/{_seg(country)}/calendar", {"year": year, "region": region})

    async def range(self, country: str, from_date: str, to_date: str, region: Optional[str] = None) -> Json:
        return await self._client._get(f"/holiday/{_seg(country)}/range", {"from": from_date, "to": to_date, "region": region})

    async def workdays(self, country: str, from_date: str, to_date: str, weekend: str, region: Optional[str] = None) -> Json:
        return await self._client._get(f"/holiday/{_seg(country)}/workdays", {"from": from_date, "to": to_date, "weekend": weekend, "region": region})

    async def business_date(self, country: str, start_date: str, business_days: int, weekend: str, region: Optional[str] = None) -> Json:
        return await self._client._get(f"/holiday/{_seg(country)}/business-date", {"start_date": start_date, "business_days": business_days, "weekend": weekend, "region": region})

    async def month(self, country: str, month: str) -> Json:
        return await self._client._get(f"/holiday/{_seg(country)}/{_seg(month)}")

    async def date(self, country: str, date: str) -> Json:
        return await self._client._get(f"/holiday/{_seg(country)}/{_seg(date)}")


class _EmojiAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, emoji: str, *, deep: bool = False, lang: Optional[str] = None, shortcode_source: Optional[str] = None) -> Json:
        return await self._client._get(f"/emoji/{_seg(emoji)}", {"deep": deep, "lang": lang, "shortcode_source": shortcode_source})

    async def search(self, query: str, *, limit: Optional[int] = None, deep: bool = False, lang: Optional[str] = None, category: Optional[str] = None, subcategory: Optional[str] = None, version: Optional[str] = None, max_version: Optional[str] = None, include_skin_tones: Optional[bool] = None, offset: Optional[int] = None) -> Json:
        return await self._client._get("/emoji", {"q": query, **{"limit": limit, "deep": deep, "lang": lang, "category": category, "subcategory": subcategory, "version": version, "max_version": max_version, "include_skin_tones": None if include_skin_tones is None else str(include_skin_tones).lower(), "offset": offset}})

    async def browse(self, *, limit: Optional[int] = None, deep: bool = False, lang: Optional[str] = None, category: Optional[str] = None, subcategory: Optional[str] = None, version: Optional[str] = None, max_version: Optional[str] = None, include_skin_tones: Optional[bool] = None, offset: Optional[int] = None) -> Json:
        return await self._client._get("/emoji", {"limit": limit, "deep": deep, "lang": lang, "category": category, "subcategory": subcategory, "version": version, "max_version": max_version, "include_skin_tones": None if include_skin_tones is None else str(include_skin_tones).lower(), "offset": offset})

    async def catalog(self, *, lang: Optional[str] = None, category: Optional[str] = None, subcategory: Optional[str] = None, version: Optional[str] = None, max_version: Optional[str] = None, include_skin_tones: Optional[bool] = None) -> Json:
        """Download the complete filtered JSON inventory and offline resolution maps."""
        return await self._client._get("/emoji/catalog", {"lang": lang, "category": category, "subcategory": subcategory, "version": version, "max_version": max_version, "include_skin_tones": None if include_skin_tones is None else str(include_skin_tones).lower()})


    async def categories(self) -> Json:
        return await self._client._get("/emoji/categories")

    async def parse(self, text: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Extract complete emoji sequences. Positions are UTF-16 code units; end is exclusive."""
        return await self._client._get("/emoji/parse", {"text": text, "deep": deep, "lang": lang})

    async def convert(self, text: str, *, direction: str, shortcode_source: str = "cldr") -> Json:
        """Convert complete sequences; unresolved codes stay literal. Offsets refer to input UTF-16."""
        return await self._client._get("/emoji/convert", {"text": text, "direction": direction, "shortcode_source": shortcode_source})



class _IndustryAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, code: str, *, deep: bool = False) -> Json:
        """Look up a US NAICS 2022 code and its hierarchy."""
        return await self._client._get(f"/industry/{_seg(code)}", {"deep": deep})

    async def search(self, query: str, *, limit: Optional[int] = None, deep: bool = False) -> Json:
        """Search industry keywords. Limit defaults to 10 and accepts 1-50."""
        return await self._client._get("/industry", {"q": query, "limit": limit, "deep": deep})





class _DateSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, date: str, *, format: Optional[str] = None, to: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/date/{_seg(date)}", {"format": format, "to": to, "deep": deep, "lang": lang})

    def today(self, *, to: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get("/date", {"to": to, "deep": deep, "lang": lang})


class _DateAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, date: str, *, format: Optional[str] = None, to: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/date/{_seg(date)}", {"format": format, "to": to, "deep": deep, "lang": lang})

    async def today(self, *, to: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get("/date", {"to": to, "deep": deep, "lang": lang})


class _TimeSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, timezone: Optional[str] = None, *, datetime: Optional[str] = None, at: Optional[str] = None, to: Optional[Union[str, Sequence[str]]] = None, deep: bool = False, lang: Optional[str] = None, disambiguation: Optional[str] = None, targets: Optional[list[str]] = None, ip: Optional[str] = None, city: Optional[str] = None, country: Optional[str] = None, state: Optional[str] = None, iata: Optional[str] = None, icao: Optional[str] = None, unlocode: Optional[str] = None, address: Optional[str] = None) -> Json:
        """Current local time, UTC by default. With to, an offsetless datetime is source wall time.
        disambiguation selects compatible (default), earlier, later, or reject at clock changes.
        Explicit offsets select the instant directly."""
        source = _time_source(timezone, ip=ip, city=city, country=country, state=state, iata=iata, icao=icao, unlocode=unlocode, address=address)
        path = _time_path(timezone)
        return self._client._get(path, {**source, "datetime": datetime if datetime is not None else at, "to": _time_targets(targets, to), "deep": deep, "lang": lang, "disambiguation": disambiguation})

    def at(self, lat: float, lon: float, *, datetime: Optional[str] = None, at: Optional[str] = None, to: Optional[Union[str, Sequence[str]]] = None, deep: bool = False, lang: Optional[str] = None, disambiguation: Optional[str] = None, targets: Optional[list[str]] = None) -> Json:
        return self._client._get("/time", {"lat": lat, "lon": lon, "datetime": datetime if datetime is not None else at, "to": _time_targets(targets, to), "deep": deep, "lang": lang, "disambiguation": disambiguation})


    def zones(self, query: Optional[str] = None, *, country: Optional[str] = None, area: Optional[str] = None, offset: Optional[str] = None, abbreviation: Optional[str] = None, dst: Optional[bool] = None, observes_dst: Optional[bool] = None, datetime: Optional[str] = None, at: Optional[str] = None, details: bool = False, sort: Optional[str] = None) -> Json:
        """Search serving timezone IDs. Omit query to list all."""
        return self._client._get("/time/zones", {"q": query, "country": country, "area": area, "offset": offset, "abbreviation": abbreviation, "dst": None if dst is None else str(dst).lower(), "observes_dst": None if observes_dst is None else str(observes_dst).lower(), "datetime": datetime if datetime is not None else at, "details": details, "sort": sort})


class _TimezoneSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, id: str, *, datetime: Optional[str] = None, at: Optional[str] = None, to: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/timezone/{_seg(id)}", {"datetime": datetime if datetime is not None else at, "to": to, "deep": deep, "lang": lang})

    def at(self, lat: float, lon: float, *, datetime: Optional[str] = None, at: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get("/timezone", {"lat": lat, "lon": lon, "datetime": datetime if datetime is not None else at, "deep": deep, "lang": lang})


class _AddressSync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, address: str, *, country: Optional[str] = None, deep: bool = False) -> Json:
        return self._client._get(f"/address/{_seg(address)}", {"country": country, "deep": deep})

    def search(self, query: str, *, country: Optional[str] = None, postal: Optional[str] = None,
        city: Optional[str] = None, state: Optional[str] = None, ip: Optional[str] = None) -> Json:
        """Find address suggestions using the context supplied. Prefer postal, or city and state,
        from the form. ip is an optional end-user locality hint for server-side calls. An empty
        result has reason more_input, missing_context or no_matches. Suggestions have reason null.
        Operational failures are errors."""
        return self._client._get("/address", {"q": query, "country": country, "postal": postal, "city": city, "state": state, "ip": ip})


class _TimeAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, timezone: Optional[str] = None, *, datetime: Optional[str] = None, at: Optional[str] = None, to: Optional[Union[str, Sequence[str]]] = None, deep: bool = False, lang: Optional[str] = None, disambiguation: Optional[str] = None, targets: Optional[list[str]] = None, ip: Optional[str] = None, city: Optional[str] = None, country: Optional[str] = None, state: Optional[str] = None, iata: Optional[str] = None, icao: Optional[str] = None, unlocode: Optional[str] = None, address: Optional[str] = None) -> Json:
        """Current local time, UTC by default. With to, an offsetless datetime is source wall time.
        disambiguation selects compatible (default), earlier, later, or reject at clock changes.
        Explicit offsets select the instant directly."""
        source = _time_source(timezone, ip=ip, city=city, country=country, state=state, iata=iata, icao=icao, unlocode=unlocode, address=address)
        path = _time_path(timezone)
        return await self._client._get(path, {**source, "datetime": datetime if datetime is not None else at, "to": _time_targets(targets, to), "deep": deep, "lang": lang, "disambiguation": disambiguation})

    async def at(self, lat: float, lon: float, *, datetime: Optional[str] = None, at: Optional[str] = None, to: Optional[Union[str, Sequence[str]]] = None, deep: bool = False, lang: Optional[str] = None, disambiguation: Optional[str] = None, targets: Optional[list[str]] = None) -> Json:
        return await self._client._get("/time", {"lat": lat, "lon": lon, "datetime": datetime if datetime is not None else at, "to": _time_targets(targets, to), "deep": deep, "lang": lang, "disambiguation": disambiguation})


    async def zones(self, query: Optional[str] = None, *, country: Optional[str] = None, area: Optional[str] = None, offset: Optional[str] = None, abbreviation: Optional[str] = None, dst: Optional[bool] = None, observes_dst: Optional[bool] = None, datetime: Optional[str] = None, at: Optional[str] = None, details: bool = False, sort: Optional[str] = None) -> Json:
        """Search serving timezone IDs. Omit query to list all."""
        return await self._client._get("/time/zones", {"q": query, "country": country, "area": area, "offset": offset, "abbreviation": abbreviation, "dst": None if dst is None else str(dst).lower(), "observes_dst": None if observes_dst is None else str(observes_dst).lower(), "datetime": datetime if datetime is not None else at, "details": details, "sort": sort})


class _TimezoneAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, id: str, *, datetime: Optional[str] = None, at: Optional[str] = None, to: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/timezone/{_seg(id)}", {"datetime": datetime if datetime is not None else at, "to": to, "deep": deep, "lang": lang})

    async def at(self, lat: float, lon: float, *, datetime: Optional[str] = None, at: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get("/timezone", {"lat": lat, "lon": lon, "datetime": datetime if datetime is not None else at, "deep": deep, "lang": lang})


class _AddressAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, address: str, *, country: Optional[str] = None, deep: bool = False) -> Json:
        return await self._client._get(f"/address/{_seg(address)}", {"country": country, "deep": deep})

    async def search(self, query: str, *, country: Optional[str] = None, postal: Optional[str] = None,
        city: Optional[str] = None, state: Optional[str] = None, ip: Optional[str] = None) -> Json:
        """Find address suggestions using the context supplied. Prefer postal, or city and state,
        from the form. ip is an optional end-user locality hint for server-side calls. An empty
        result has reason more_input, missing_context or no_matches. Suggestions have reason null.
        Operational failures are errors."""
        return await self._client._get("/address", {"q": query, "country": country, "postal": postal, "city": city, "state": state, "ip": ip})


class _CompanySync:
    def __init__(self, client: ParseAPI, lookup: _CompanySyncClassCall):
        self._client = client
        self._number_lookup = lookup

    def __call__(self, number: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Deprecated. Use company.search() and company.get(id)."""
        return self._number_lookup(self._client, number, country=country, deep=deep, lang=lang)

    def domain(self, domain: str) -> Json:
        return self._client._get(f"/company/domain/{_seg(domain)}")

    def ticker(self, ticker: str, exchange: Optional[str] = None) -> Json:
        return self._client._get(f"/company/ticker/{_seg(ticker)}", {"exchange": exchange})

    def cik(self, cik: str) -> Json:
        return self._client._get(f"/company/cik/{_seg(cik)}")

    def id(self, id: str, *, deep: bool = False) -> Json:
        """Fetch a directory profile by its stable Company ID. Available profile fields are included."""
        return self._client._get(f"/company/id/{_seg(id)}", {"deep": deep})

    get = id

    def search(self, *, query: Optional[str] = None, domain: Optional[str] = None,
        ticker: Optional[str] = None, identifier: Optional[str] = None, country: Optional[str] = None,
        exchange: Optional[str] = None, authority: Optional[str] = None, limit: Optional[int] = None,
        cursor: Optional[str] = None, deep: bool = False, industry: Optional[str] = None,
        industry_type: Optional[str] = None) -> Json:
        """Use at most one selector, or discover by country, industry or selected registration.
        Pair a four-digit SIC industry string with industry_type="sic".
        Administrative registration status does not establish current business activity.
        The API validates selectors and filters. Review candidates before choosing an ID.
        Pass a returned cursor with the same selector and filters. Deep belongs to each result.
        """
        return self._client._get("/company", {"q": query, "domain": domain, "ticker": ticker,
            "identifier": identifier, "country": country, "exchange": exchange, "authority": authority,
            "limit": limit, "cursor": cursor, "deep": deep, "industry": industry, "industry_type": industry_type})


class _CompanyAsync:
    def __init__(self, client: AsyncParseAPI, lookup: _CompanyAsyncClassCall):
        self._client = client
        self._number_lookup = lookup

    async def __call__(self, number: str, *, country: Optional[str] = None, deep: bool = False, lang: Optional[str] = None) -> Json:
        """Deprecated. Use company.search() and company.get(id)."""
        return await self._number_lookup(self._client, number, country=country, deep=deep, lang=lang)

    async def domain(self, domain: str) -> Json:
        return await self._client._get(f"/company/domain/{_seg(domain)}")

    async def ticker(self, ticker: str, exchange: Optional[str] = None) -> Json:
        return await self._client._get(f"/company/ticker/{_seg(ticker)}", {"exchange": exchange})

    async def cik(self, cik: str) -> Json:
        return await self._client._get(f"/company/cik/{_seg(cik)}")

    async def id(self, id: str, *, deep: bool = False) -> Json:
        """Fetch a directory profile by its stable Company ID. Available profile fields are included."""
        return await self._client._get(f"/company/id/{_seg(id)}", {"deep": deep})

    get = id

    async def search(self, *, query: Optional[str] = None, domain: Optional[str] = None,
        ticker: Optional[str] = None, identifier: Optional[str] = None, country: Optional[str] = None,
        exchange: Optional[str] = None, authority: Optional[str] = None, limit: Optional[int] = None,
        cursor: Optional[str] = None, deep: bool = False, industry: Optional[str] = None,
        industry_type: Optional[str] = None) -> Json:
        """Use at most one selector, or discover by country, industry or selected registration.
        Pair a four-digit SIC industry string with industry_type="sic".
        Administrative registration status does not establish current business activity.
        The API validates selectors and filters. Review candidates before choosing an ID.
        Pass a returned cursor with the same selector and filters. Deep belongs to each result.
        """
        return await self._client._get("/company", {"q": query, "domain": domain, "ticker": ticker,
            "identifier": identifier, "country": country, "exchange": exchange, "authority": authority,
            "limit": limit, "cursor": cursor, "deep": deep, "industry": industry, "industry_type": industry_type})

def _time_source(timezone, **values):
    primary = [values.get(key) for key in ("ip", "city", "iata", "icao", "unlocode", "address") if values.get(key) is not None]
    present = any(value is not None for value in values.values())
    if (any(value is not None and (not isinstance(value, str) or not value.strip()) for value in values.values())
        or (timezone is not None and present) or len(primary) > 1
        or (values.get("country") is not None and primary and values.get("city") is None and values.get("address") is None)
        or (values.get("state") is not None and ((values.get("city") is None and values.get("address") is None) or values.get("country") is None))
        or (values.get("address") is not None and values.get("country") is None)):
        raise ValueError('Pass one Time source, using country only with city or address and state only with city or address and country.')
    return values


def _time_path(timezone: Optional[str]) -> str:
    if timezone is not None and timezone.strip().lower() in ("zones", "help"):
        raise ValueError("Time source must be an IANA timezone ID. Use timezone discovery to list IDs.")
    return "/time" if timezone is None else f"/time/{_seg(timezone)}"


def _time_targets(targets: Optional[list[str]], to: Optional[Union[str, Sequence[str]]]) -> Optional[str]:
    if targets is None:
        if to is None or isinstance(to, str):
            return to
        targets, to = list(to), None
    if to is not None or not isinstance(targets, (list, tuple)) or not 1 <= len(targets) <= 10 or any(not isinstance(zone, str) or not zone.strip() or ',' in zone for zone in targets):
        raise ValueError("Time targets requires 1 to 10 timezone IDs and cannot be combined with to.")
    return ','.join(targets)


def _city_csv(value: Optional[Union[str, Sequence[str]]]) -> Optional[str]:
    return value if isinstance(value, str) or value is None else ",".join(value)


class _CurrencySync:
    def __init__(self, client: ParseAPI):
        self._client = client

    def __call__(self, code: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        return self._client._get(f"/currency/{_seg(code)}", {"deep": deep, "lang": lang})

    def rate(
        self, base: str, quote_currency: str, *, date: Optional[str] = None, amount: Optional[float] = None
    ) -> Json:
        return self._client._get(
            f"/currency/{_seg(base)}/{_seg(quote_currency)}", {"date": date, "amount": amount}
        )


class _CurrencyAsync:
    def __init__(self, client: AsyncParseAPI):
        self._client = client

    async def __call__(self, code: str, *, deep: bool = False, lang: Optional[str] = None) -> Json:
        return await self._client._get(f"/currency/{_seg(code)}", {"deep": deep, "lang": lang})

    async def rate(
        self, base: str, quote_currency: str, *, date: Optional[str] = None, amount: Optional[float] = None
    ) -> Json:
        return await self._client._get(
            f"/currency/{_seg(base)}/{_seg(quote_currency)}", {"date": date, "amount": amount}
        )


def _city_format(value: Optional[str]) -> Optional[str]:
    if value not in (None, "geojson"):
        raise ValueError("Use format=geojson or omit format.")
    return value
