"""Exercise tool tests: all requests are mocked; never contact a live MFP account."""
import asyncio
from datetime import date, datetime
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from myfitnesspal_mcp import exercise_tools as ex
from myfitnesspal_mcp import server

DAY = date(2026, 1, 5)
REFERENCE = date(2026, 1, 4)
START = datetime.fromisoformat("2026-01-05T08:30:00-05:00")
EXERCISE_ID = "123456789"
VERSION = "987654321"


def headers(client, json_body=False):
    return {"Authorization": "Bearer MOCK", **({"Content-Type": "application/json"} if json_body else {})}


def response(status=200, items=None, body=None, url=None, redirect=None):
    return Mock(status_code=status, json=Mock(return_value={"items": items or []}),
                content=(body or "").encode(), url=url or ex.WEB,
                headers={"Location": redirect} if redirect else {})


def cardio(**kwargs):
    return ex.CardioAddInput(**dict(date=DAY, start_time=START, exercise_id=EXERCISE_ID,
                                    version=VERSION, reference_date=REFERENCE, duration_minutes=20, calories_burned=120, **kwargs))


def strength(**kwargs):
    return ex.StrengthAddInput(**dict(date=DAY, start_time=START, exercise_id=EXERCISE_ID,
                                      version=VERSION, reference_date=REFERENCE, sets=3, reps_per_set=10, weight_lbs=20, **kwargs))


def entry(params, eid="entry-1"):
    p = ex.build_payload(params)
    p["id"] = eid
    p["exercise"].update(description="Example", type="cardio" if isinstance(params, ex.CardioAddInput) else "strength")
    return p


class ExerciseToolsTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()

    def test_cardio_payload(self):
        p = ex.build_payload(cardio())
        self.assertEqual(p["duration"], 1200)
        self.assertEqual(p["energy"], {"unit": "calories", "value": 120.0})
        self.assertEqual(p["start_time"], "2026-01-05T13:30:00Z")
        self.assertEqual(p["exercise"], {"id": EXERCISE_ID, "version": VERSION})

    def test_strength_payload_no_calorie_credit(self):
        p = ex.build_payload(strength())
        self.assertEqual(p["duration"], 0)
        self.assertEqual(p["energy"], {"unit": "calories", "value": 0})
        self.assertEqual(p["sets"], 3)
        self.assertEqual(p["reps_per_set"], 10)
        self.assertEqual(p["weight_per_set"], {"unit": "pounds", "value": 20.0})

    def test_reject_invalid_inputs(self):
        base = dict(date=DAY, start_time=START, exercise_id=EXERCISE_ID, version=VERSION,
                    duration_minutes=20, calories_burned=120)
        for changes in ({"exercise_id": "../etc"}, {"duration_minutes": 0},
                        {"calories_burned": float("nan")},
                        {"start_time": "2026-01-05T08:30:00"},
                        {"date": "2026-01-04"}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                ex.CardioAddInput(**(base | changes))
        with self.assertRaises(ValidationError):
            ex.ExerciseDeleteInput(date=DAY, entry_id="entry-1", confirm=False)

    def test_add_cardio_and_strength_readback(self):
        for params in (cardio(), strength()):
            with self.subTest(params=params):
                self.client.reset_mock()
                self.client.session.get.side_effect = [response(), response(items=[entry(params, "ref-entry")]), response(items=[entry(params)])]
                self.client.session.post.return_value = response(201)
                result = ex.add_entry(self.client, headers, params)
                self.assertEqual(result["status"], "verified")
                self.assertEqual(result["entry"]["entry_id"], "entry-1")
                self.assertEqual(self.client.session.post.call_args.args[0], ex.API + "/v2/diary/exercises")
                self.assertEqual(self.client.session.post.call_args.kwargs["json"], {"items": [ex.build_payload(params)]})
                self.assertFalse(self.client.session.post.call_args.kwargs["allow_redirects"])

    def test_duplicate_refused(self):
        self.client.session.get.return_value = response(items=[entry(strength())])
        with self.assertRaisesRegex(ex.ExerciseError, "identical"):
            ex.add_entry(self.client, headers, strength())
        self.client.session.post.assert_not_called()

    def test_reference_wrong_type_refuses_before_write(self):
        self.client.session.get.side_effect = [response(), response(items=[entry(strength())])]
        with self.assertRaisesRegex(ex.ExerciseError, "No existing reference"):
            ex.add_entry(self.client, headers, cardio())
        self.client.session.post.assert_not_called()

    def test_uncertain_write_does_not_retry(self):
        self.client.session.get.side_effect = [response(), response(items=[entry(cardio(), "ref-entry")])]
        self.client.session.post.side_effect = TimeoutError("secret")
        with self.assertRaisesRegex(ex.ExerciseError, "outcome unknown"):
            ex.add_entry(self.client, headers, cardio())
        self.assertEqual(self.client.session.post.call_count, 1)

    def test_write_readback_mismatch(self):
        self.client.session.get.side_effect = [response(), response(items=[entry(cardio(), "ref-entry")]), response(items=[entry(strength())])]
        self.client.session.post.return_value = response(201)
        with self.assertRaisesRegex(ex.ExerciseError, "could not be verified"):
            ex.add_entry(self.client, headers, cardio())

    def test_delete_requires_entry_on_correct_date(self):
        self.client.session.get.return_value = response(items=[entry(cardio())])
        with self.assertRaisesRegex(ex.ExerciseError, "not uniquely found"):
            ex.delete_entry(self.client, headers, ex.ExerciseDeleteInput(date=DAY, entry_id="wrong-entry", confirm=True))
        self.client.session.delete.assert_not_called()

    def test_delete_verifies_only_target(self):
        victim = entry(strength())
        other = entry(cardio(), "entry-2")
        self.client.session.get.side_effect = [response(items=[victim, other]), response(items=[other])]
        self.client.session.delete.return_value = response(204)
        result = ex.delete_entry(self.client, headers, ex.ExerciseDeleteInput(date=DAY, entry_id="entry-1", confirm=True))
        self.assertEqual(result["status"], "deleted_and_verified")
        self.assertEqual(self.client.session.delete.call_args.args[0], ex.API + "/v2/diary/exercises/entry-1")

    def test_history_deduplicates_ids_across_days(self):
        self.client.session.get.side_effect = [response(items=[entry(cardio())]), response(items=[entry(cardio(), "older-entry")])]
        result = ex.search_history(self.client, headers, ex.ExerciseHistorySearchInput(end_date=DAY, days=2, query="exam"))
        self.assertEqual(len(result["matches"]), 1)
        self.assertEqual(result["matches"][0]["exercise_id"], EXERCISE_ID)
        self.assertEqual(result["matches"][0]["version"], VERSION)

    def test_catalog_search_uses_csrf_and_legacy_ids_only(self):
        self.client.effective_username = "demo"
        diary_url = ex.WEB + "/exercise/diary/demo"
        add_url = ex.WEB + "/exercise/add_to_diary?type=strength"
        search_url = ex.WEB + "/exercise/search"
        self.client.session.get.side_effect = [
            response(302, redirect=diary_url),
            response(body='<a href="/exercise/add_to_diary?type=strength">Add Exercise</a>', url=diary_url),
            response(body='<form method="post" action="/exercise/search"><input name="authenticity_token" value="MOCK_TOKEN"><input name="type" value="strength"><input name="date" value="2026-01-05"></form>', url=add_url),
        ]
        self.client.session.post.return_value = response(
            body='<a href="/exercise/update_exercise/289">Squat</a><a href="/exercise/update_exercise/289">Squat</a><a href="https://example.com/exercise/update_exercise/1">Untrusted</a>', url=search_url)
        result = ex.search_catalog(self.client, ex.ExerciseCatalogSearchInput(date=DAY, exercise_type="strength", query="squat"))
        self.assertEqual(result["matches"], [{"legacy_id": "289", "description": "Squat", "exercise_type": "strength"}])
        self.assertEqual(self.client.session.post.call_args.kwargs["data"]["authenticity_token"], "MOCK_TOKEN")
        self.assertNotIn("MOCK_TOKEN", repr(result))

    def test_redirect_outside_myfitnesspal_is_blocked(self):
        self.client.session.get.return_value = response(302, redirect="https://example.com/exercise/search")
        with self.assertRaisesRegex(ex.ExerciseError, "Unexpected"):
            ex._web_get(self.client, ex.WEB + "/exercise/diary/demo")
        self.assertEqual(self.client.session.get.call_count, 1)

    def test_mcp_tool_registration(self):
        names = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
        self.assertTrue(set(["mfp_get_exercise_entries", "mfp_search_exercises", "mfp_search_exercise_catalog",
                             "mfp_add_cardio", "mfp_add_strength", "mfp_delete_exercise"]).issubset(names))
        self.assertTrue(names["mfp_delete_exercise"].annotations.destructiveHint)


if __name__ == "__main__":
    unittest.main()
