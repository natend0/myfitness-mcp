"""Exercise diary CRUD and search using the existing authenticated MFP session.

The web catalog uses legacy numeric identifiers; only v2 identifiers from
exercise diary history (or independently verified v2 catalog IDs) can be
used for the v2 write API. Never guess a mapping or expose session/CSRF tokens.
"""

from datetime import date as Date, datetime, timedelta, timezone
from typing import Annotated, Any, Literal
from urllib.parse import quote, urljoin, urlsplit
import re

from pydantic import BaseModel, ConfigDict, Field, model_validator

Id = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")]
ExerciseType = Literal["cardio", "strength"]
WEB = "https://www.myfitnesspal.com"
API = "https://api.myfitnesspal.com"
TIMEOUT = 20
FIELDS = ["exercise", "energy", "weight_per_set"]
READ = {"readOnlyHint": True, "destructiveHint": False,
        "idempotentHint": True, "openWorldHint": True}
ADD = {"readOnlyHint": False, "destructiveHint": False,
       "idempotentHint": False, "openWorldHint": True}
DELETE = {"readOnlyHint": False, "destructiveHint": True,
          "idempotentHint": False, "openWorldHint": True}


class ExerciseError(RuntimeError):
    """Safe, deliberately redacted diagnostic for the MCP caller."""


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ExerciseEntriesInput(Input):
    date: Date = Field(description="The diary date (YYYY-MM-DD), in the user's local timezone.")


class ExerciseHistorySearchInput(Input):
    end_date: Date
    days: int = Field(default=7, ge=1, le=14, description="Number of diary dates to inspect, including end_date.")
    query: str = Field(default="", max_length=80)
    exercise_type: ExerciseType | None = None


class ExerciseCatalogSearchInput(Input):
    date: Date
    exercise_type: ExerciseType
    query: str = Field(min_length=1, max_length=80)


class ExerciseAddInput(Input):
    date: Date
    exercise_id: Id = Field(description="Verified v2 exercise ID from exercise history; never a legacy website ID.")
    version: Id = Field(description="Exact v2 exercise version returned by history; do not guess it.")
    reference_date: Date = Field(description="Date of an existing diary entry for this exact exercise ID/version/type, from mfp_search_exercises (last_seen) or mfp_get_exercise_entries.")
    start_time: datetime = Field(description="Actual or user-approved approximate workout start time, including timezone offset.")
    allow_duplicate: bool = Field(default=False, description="True only when the user confirms a separate identical workout on the same date.")

    @model_validator(mode="after")
    def validate_date_and_time(self):
        if self.start_time.utcoffset() is None:
            raise ValueError("start_time must have a timezone offset")
        if self.start_time.date() != self.date:
            raise ValueError("start_time must fall on the specified date in its own timezone")
        return self


class CardioAddInput(ExerciseAddInput):
    duration_minutes: int = Field(gt=0, le=1440)
    calories_burned: float = Field(ge=0, le=10000, description="User/device-reported or user-approved estimate; use zero if no calorie credit is requested.")


class StrengthAddInput(ExerciseAddInput):
    sets: int = Field(gt=0, le=100)
    reps_per_set: int = Field(gt=0, le=1000)
    weight_lbs: float = Field(ge=0, le=5000, description="Weight per set, in pounds. Zero is allowed for bodyweight exercises.")


class ExerciseDeleteInput(ExerciseEntriesInput):
    entry_id: Id = Field(description="Exact diary entry ID returned by mfp_get_exercise_entries, NOT an exercise catalog ID.")
    confirm: Literal[True] = Field(description="True only after the user explicitly authorizes deleting this exact entry.")


def _response_items(response: Any, context: str) -> list[dict]:
    if response.status_code != 200:
        raise ExerciseError(f"{context}: HTTP {response.status_code}")
    data = response.json()
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise ExerciseError(f"{context}: unexpected response format")
    return items


def read_entries(client, headers, day: Date) -> list[dict]:
    r = client.session.get(
        API + "/v2/diary",
        params={"entry_date": day.isoformat(), "types": "exercise_entry", "fields[]": FIELDS},
        headers=headers(client), timeout=TIMEOUT, allow_redirects=False,
    )
    return _response_items(r, "Exercise diary retrieval")


def public_entry(item: dict) -> dict:
    ex = item.get("exercise") or {}
    return {
        "entry_id": item.get("id"),
        "date": item.get("date"),
        "start_time": item.get("start_time"),
        "exercise_id": ex.get("id"),
        "version": ex.get("version"),
        "description": ex.get("description"),
        "exercise_type": ex.get("type"),
        **{key: item[key] for key in ("duration", "energy", "sets", "reps_per_set", "weight_per_set") if key in item},
    }


def search_history(client, headers, params: ExerciseHistorySearchInput) -> dict:
    result = {}
    query = params.query.casefold().strip()
    for offset in range(params.days):
        day = params.end_date - timedelta(days=offset)
        for item in read_entries(client, headers, day):
            ex = item.get("exercise") or {}
            if not ex.get("id") or not ex.get("version") or not ex.get("description"):
                continue
            if params.exercise_type and ex.get("type") != params.exercise_type:
                continue
            if query not in str(ex["description"]).casefold():
                continue
            key = (str(ex["id"]), str(ex["version"]))
            result.setdefault(key, {
                "exercise_id": key[0], "version": key[1],
                "description": ex["description"], "exercise_type": ex.get("type"),
                "last_seen": day.isoformat(), "source": "v2_diary_history",
            })
    return {"matches": list(result.values()), "days_searched": params.days,
            "note": "These are verified v2 IDs from history, not the entire exercise catalog."}


def _matches(item: dict, payload: dict) -> bool:
    actual = item.get("exercise") or {}
    wanted = payload["exercise"]
    if str(actual.get("id")) != wanted["id"]:
        return False
    if str(actual.get("version")) != wanted["version"]:
        return False
    if "sets" in payload:
        return all(item.get(k) == payload[k] for k in ("sets", "reps_per_set", "weight_per_set"))
    return item.get("duration") == payload["duration"] and item.get("energy") == payload["energy"]


def build_payload(params: CardioAddInput | StrengthAddInput) -> dict:
    payload = {
        "type": "exercise_entry", "date": params.date.isoformat(),
        "exercise": {"id": params.exercise_id, "version": params.version},
        "start_time": params.start_time.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if isinstance(params, CardioAddInput):
        payload.update(duration=params.duration_minutes * 60,
                       energy={"unit": "calories", "value": params.calories_burned})
    else:
        payload.update(duration=0, energy={"unit": "calories", "value": 0},
                       sets=params.sets, reps_per_set=params.reps_per_set,
                       weight_per_set={"unit": "pounds", "value": params.weight_lbs})
    return payload


def add_entry(client, headers, params: CardioAddInput | StrengthAddInput) -> dict:
    payload = build_payload(params)
    before = read_entries(client, headers, params.date)
    expected_type = "cardio" if isinstance(params, CardioAddInput) else "strength"
    reference = before if params.reference_date == params.date else read_entries(client, headers, params.reference_date)
    if not any(
        str((item.get("exercise") or {}).get("id")) == params.exercise_id
        and str((item.get("exercise") or {}).get("version")) == params.version
        and (item.get("exercise") or {}).get("type") == expected_type
        for item in reference
    ):
        raise ExerciseError("No existing reference entry with this v2 ID, version and exercise type. No write was attempted. Search history or log this exercise manually once.")
    if not params.allow_duplicate and any(_matches(item, payload) for item in before):
        raise ExerciseError("An identical exercise already exists on this date. No write was attempted. Set allow_duplicate only for a separate confirmed workout.")
    old_ids = {str(item["id"]) for item in before if item.get("id")}
    try:
        response = client.session.post(
            API + "/v2/diary/exercises", json={"items": [payload]},
            headers=headers(client, json_body=True), timeout=TIMEOUT,
            allow_redirects=False,
        )
    except Exception as exc:
        raise ExerciseError("Exercise write outcome unknown; inspect diary before retrying. No automatic retry was attempted.") from exc
    if response.status_code not in (200, 201):
        raise ExerciseError(f"Exercise write returned HTTP {response.status_code}; inspect diary before retrying.")
    try:
        after = read_entries(client, headers, params.date)
    except Exception as exc:
        raise ExerciseError("Write returned success, but read-back failed; inspect diary before retrying.") from exc
    # A result is only successful if the newly returned entry is unique, and
    # all intended measurements and catalog identifiers round-trip.
    matching = [item for item in after if item.get("id") and str(item["id"]) not in old_ids and _matches(item, payload)]
    if len(matching) != 1 or (matching[0].get("exercise") or {}).get("type") != expected_type:
        raise ExerciseError("Write returned success but an exact new exercise could not be verified; inspect diary before retrying.")
    return {"status": "verified", "entry": public_entry(matching[0])}


def delete_entry(client, headers, params: ExerciseDeleteInput) -> dict:
    before = read_entries(client, headers, params.date)
    matches = [item for item in before if str(item.get("id")) == params.entry_id]
    if len(matches) != 1:
        raise ExerciseError("The requested diary entry ID was not uniquely found on that date; no deletion was attempted.")
    try:
        r = client.session.delete(
            API + "/v2/diary/exercises/" + quote(params.entry_id, safe=""),
            headers=headers(client), timeout=TIMEOUT, allow_redirects=False,
        )
    except Exception as exc:
        raise ExerciseError("Deletion outcome unknown; inspect diary before retrying.") from exc
    if r.status_code not in (200, 204):
        raise ExerciseError(f"Exercise delete returned HTTP {r.status_code}; inspect diary before retrying.")
    try:
        after = read_entries(client, headers, params.date)
    except Exception as exc:
        raise ExerciseError("Delete returned success but read-back failed; inspect diary before retrying.") from exc
    if any(str(item.get("id")) == params.entry_id for item in after):
        raise ExerciseError("Delete returned success but the entry remains in the diary.")
    return {"status": "deleted_and_verified", "entry": public_entry(matches[0])}


def _web_url(url: str) -> bool:
    p = urlsplit(url)
    return (p.scheme == "https" and p.hostname in ("www.myfitnesspal.com", "myfitnesspal.com")
            and p.port in (None, 443) and not p.username and not p.password
            and p.path.startswith("/exercise/"))


def _web_get(client, url: str):
    for _ in range(5):
        if not _web_url(url):
            raise ExerciseError("Unexpected exercise website redirect.")
        r = client.session.get(url, timeout=TIMEOUT, allow_redirects=False)
        if r.status_code not in (301, 302, 303, 307, 308):
            if r.status_code != 200:
                raise ExerciseError(f"Exercise website returned HTTP {r.status_code}.")
            return r
        if not r.headers.get("Location"):
            raise ExerciseError("Exercise website redirect did not specify a destination.")
        url = urljoin(url, r.headers["Location"])
    raise ExerciseError("Too many exercise website redirects.")


def search_catalog(client, params: ExerciseCatalogSearchInput) -> dict:
    from lxml import html

    # The authenticated web flow is distinct from the v2 diary. Only submit
    # the observed search form, never a write form or a caller-supplied URL.
    user = quote(client.effective_username, safe="")
    r = _web_get(client, f"{WEB}/exercise/diary/{user}?date={params.date.isoformat()}")
    doc = html.fromstring(r.content)
    links = []
    for href in doc.xpath("//a[@href]/@href"):
        path = urljoin(r.url, href)
        if _web_url(path) and urlsplit(path).path == "/exercise/add_to_diary" and path not in links:
            links.append(path)
    for url in links[:6]:
        page = _web_get(client, url)
        tree = html.fromstring(page.content)
        for form in tree.xpath("//form"):
            action = urljoin(page.url, form.get("action", ""))
            if not _web_url(action) or urlsplit(action).path != "/exercise/search" or form.get("method", "").lower() != "post":
                continue
            data = {}
            for name in ("authenticity_token", "type", "date"):
                values = form.xpath(f'.//input[@name="{name}"]/@value')
                if values:
                    data[name] = values[0]
            if data.get("type") != params.exercise_type:
                continue
            if not data.get("authenticity_token"):
                raise ExerciseError("Exercise search form is missing its CSRF token.")
            data["search"] = params.query
            data["date"] = params.date.isoformat()
            result = client.session.post(
                WEB + "/exercise/search", data=data,
                headers={"Referer": page.url, "Origin": WEB}, timeout=TIMEOUT,
                allow_redirects=False,
            )
            if result.status_code in (301, 302, 303):
                redirect = result.headers.get("Location")
                if not redirect:
                    raise ExerciseError("Search redirect did not specify a destination.")
                result = _web_get(client, urljoin(result.url, redirect))
            elif result.status_code != 200:
                raise ExerciseError(f"Exercise search returned HTTP {result.status_code}.")
            rows = html.fromstring(result.content)
            matches = {}
            for link in rows.xpath("//a[@href]"):
                dest = urljoin(result.url, link.get("href"))
                if not _web_url(dest):
                    continue
                match = re.fullmatch(r"/exercise/update_exercise/(\d+)", urlsplit(dest).path)
                label = " ".join(link.text_content().split())
                if match and label:
                    matches.setdefault(match.group(1), {"legacy_id": match.group(1), "description": label, "exercise_type": params.exercise_type})
            return {"matches": list(matches.values())[:100],
                    "note": "Website IDs are legacy IDs, NOT v2 write IDs. Use mfp_search_exercises to find the corresponding previously logged v2 exercise, or log it manually once and retrieve its diary entry."}
    raise ExerciseError("The matching exercise search form was not found.")


def register_exercise_tools(mcp, get_client, api_headers):
    """Register tools on the existing FastMCP server without changing authentication."""
    def safe(fn, *args):
        try:
            return fn(*args)
        except ExerciseError as exc:
            return {"status": "error", "message": str(exc)}
        except Exception:
            return {"status": "error", "message": "Exercise operation failed. Check session validity and inspect the diary before retrying a write."}

    @mcp.tool(name="mfp_get_exercise_entries", annotations=READ)
    def get_exercise_entries(params: ExerciseEntriesInput) -> dict:
        """Read diary entry IDs, v2 exercise IDs/versions, and cardio/strength measurements. Use for verified deletion or logging a known exercise again."""
        return safe(lambda: {"date": params.date.isoformat(), "entries": [public_entry(i) for i in read_entries(get_client(), api_headers, params.date)]})

    @mcp.tool(name="mfp_search_exercises", annotations=READ)
    def search_exercises(params: ExerciseHistorySearchInput) -> dict:
        """Search recently logged exercises for reusable v2 IDs/versions. This is history-backed, not a public catalog search."""
        return safe(lambda: search_history(get_client(), api_headers, params))

    @mcp.tool(name="mfp_search_exercise_catalog", annotations=READ)
    def exercise_catalog(params: ExerciseCatalogSearchInput) -> dict:
        """Search the authenticated MyFitnessPal website's cardio or strength catalog. Results contain legacy IDs only, not usable for direct v2 writes."""
        return safe(lambda: search_catalog(get_client(), params))

    @mcp.tool(name="mfp_add_cardio", annotations=ADD)
    def add_cardio(params: CardioAddInput) -> dict:
        """Log a completed cardio workout only at the user's request. Use a verified v2 cardio ID/version, never a legacy ID. Read back and verify; never retry blindly."""
        return safe(lambda: add_entry(get_client(), api_headers, params))

    @mcp.tool(name="mfp_add_strength", annotations=ADD)
    def add_strength(params: StrengthAddInput) -> dict:
        """Log a completed strength exercise (sets, reps, pounds) only at the user's request. Use verified v2 strength ID/version. No calorie credit is assigned."""
        return safe(lambda: add_entry(get_client(), api_headers, params))

    @mcp.tool(name="mfp_delete_exercise", annotations=DELETE)
    def remove_exercise(params: ExerciseDeleteInput) -> dict:
        """Delete an explicitly authorized diary entry by its exact entry ID and date; verify the specific entry is gone."""
        return safe(lambda: delete_entry(get_client(), api_headers, params))
