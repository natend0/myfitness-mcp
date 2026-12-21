# Exercise logging extension

This feature adds six tools to the existing authenticated MyFitnessPal MCP
server. It does not change the server transport, session handling, OAuth,
container permissions, or deployment configuration.

| Tool | Purpose |
|---|---|
| `mfp_get_exercise_entries` | Read a day's exercises with diary entry ID, v2 exercise ID/version, and recorded measurements. |
| `mfp_search_exercises` | Search a bounded window of previously logged exercises for reusable v2 IDs/versions. |
| `mfp_search_exercise_catalog` | Search the authenticated website's cardio or strength catalog. Results are **legacy** IDs only. |
| `mfp_add_cardio` | Log a completed cardio workout with duration (minutes), user-supplied calorie value, and a timezone-aware start timestamp. |
| `mfp_add_strength` | Log completed strength work with sets, reps, and pounds per set. No exercise-calorie credit is assigned. |
| `mfp_delete_exercise` | Delete one explicitly authorized diary entry, by date and exact diary entry ID. |

## How to use

1. Use the history search (specify an end date and number of days) or diary
   read tool to retrieve the exercise's v2 ID, exact version, category, and
   reference date. If the exercise has not been logged before, log it
   manually once in MyFitnessPal, then retrieve its entry using the read
   tool. The catalog search can help identify an exercise but cannot yet
   translate a website ID to its v2 ID.
2. Specify the actual completed workout date, a timezone-aware start time
   (or a user-approved approximate time), the matched ID/version and
   source reference date, and the measurements. These writes require a
   matching reference entry in the diary, so an unrelated ID or the wrong
   exercise type is rejected before writing.
3. Successful additions are read back and verified. An identical
   exercise on the same date is refused by default; explicitly allow a
   duplicate only for a genuinely separate workout. After an uncertain
   network outcome, always inspect the diary before retrying.
4. For deletion, first retrieve the date's entries. Use the **diary entry ID**,
   not the catalog exercise ID or version. Explicit user authorization is
   required; deletion is verified by reading the diary again.

Catalog search uses the site's authenticated search form and its existing
CSRF token. It never submits an exercise-creation or diary-write form.
The v2 API uses existing authenticated headers with bounded timeouts and
redirects disabled. No new secrets are required.

## Tests

Run the new offline test suite in a development environment with the
project's dependencies installed:

```sh
MCP_AUTH_MODE=none python -m unittest discover -s tests -p test_exercise_tools.py -v
```

These tests use mocked HTTP responses; they do not contact a real
MyFitnessPal account. The underlying v2 cardio and strength create/read/delete
sequences were verified against an authenticated account before implementing
this extension. The new MCP registration and logic have offline coverage;
live integration testing after deployment is still required.

## Limitations

- The legacy catalog-to-v2 ID mapping is not established. No conversion is
  guessed. A reusable exercise must have an existing v2 history reference.
- Strength logging currently accepts pounds, matching the tested payload.
- Start time must include a timezone offset; the diary date must match that
  start time in its supplied timezone.
- Exercise APIs are unofficial website/mobile endpoints and may change.
- This feature branch does not alter Docker publishing workflows. A fork
  should review the inherited upstream registry configuration before
  enabling publishing from its default branch.
