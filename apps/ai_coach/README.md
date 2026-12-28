# ai_coach — AI Workout Generator (v2)

Generates a workout (a `Program.content` blueprint) with OpenAI, grounded on existing exercises.
Full design: [`docs/v2-ai-coach-spec.md`](https://github.com/julien-schiele/NextStep/blob/main/docs/v2-ai-coach-spec.md) in the main repo.
Diagrams (PlantUML, UTF-8): [`specs/`](specs/): sequences for generate / save / quota / credit exhausted,
`TokenBudgetGuard` activity, `AIUsageLog` states, data model, components.

Prerequisites in `apps.programs`: `Exercise.goals` / `levels` (SQL grounding),
`Program.owner` / `source` and `Program.objects.visible_to(user)` (private AI programs).

## What is implemented

| Piece | File |
|---|---|
| `AIUsageLog`: one row per generation attempt, source of truth for all quotas | `models.py`, `choices.py` |
| `TokenBudgetGuard`: Layer 4 (prompt ≤ 1500 tokens, tiktoken), Layer 2 (global 24h cap), Layer 3 (per-user 24h tokens + generations), reservation/settlement of `AIUsageLog` | `token_budget.py` |
| Credit exhausted: switch-off for everyone during the cooldown, settlement as `INSUFFICIENT_QUOTA`, one email to `ADMIN_EMAIL` per cooldown | `token_budget.py` (`ensure_enabled`, `record_credit_exhausted`) |
| Detection of OpenAI's `insufficient_quota` (vs an ordinary rate limit) | `llm_errors.py` |
| Layer 1: DRF throttling, 5/min and 10/hour per user, for generate-program only (`AIGenerationThrottleMixin`); history in the shared `DatabaseCache` | `throttles.py` |
| API errors (`THROTTLED`, `PROMPT_TOO_LARGE`, `GLOBAL_DAILY_CAP_REACHED`, `USER_QUOTA_EXCEEDED`, `AI_DISABLED`, `NOT_ENOUGH_EXERCISES`, `AI_INVALID_OUTPUT`, `AI_OUTPUT_TRUNCATED`, `AI_PROVIDER_ERROR`), with `Retry-After` set by DRF from `wait` | `exceptions.py` |
| SQL grounding (exercises matching goal + level, keyed `E01`…), system and user prompts | `prompt.py` |
| Strict output schema; `build_workout_schema(keys)` narrows `exercise_id` to the request's keys | `schemas.py` |
| The OpenAI call (only module importing the client) | `llm.py` |
| `WorkoutGeneratorService`: key check → grounding → reserve → call → validation → settle; returns an unsaved private `Program` | `services.py` |
| `AIProgramDraft` (generated workout kept server-side, 24h) and `create_draft` / `save_draft` | `models.py`, `services.py` |
| API: `GET quota/`, `POST generate-program/` (throttled), `POST save-program/`, all `IsAuthenticated` | `views.py`, `serializers.py`, `urls.py` |

Demo accounts (decision D1): own limits and global pool (see Configuration); their AI programs are deleted by the full `seed_demo_data` run, not by `--tracking-only`.

## API (`/api/ai/`)

| Endpoint | Success | Errors (`{"code", "detail"}`) |
|---|---|---|
| `GET quota/` | 200 `{tokens_used, tokens_limit, generations_used, generations_limit, can_generate, blocking_reason, resets_at}`; writes nothing | 401 |
| `POST generate-program/` `{goal, level, sessions_per_cycle 1–4, cycles 1–4, notes ≤ 200}` | 200 `{draft_id, expires_at, program (same shape as GET /programs/{id}/), usage (this generation's tokens), quota}` | 400 · 401 · 400 `PROMPT_TOO_LARGE` · 422 `NOT_ENOUGH_EXERCISES` / `AI_INVALID_OUTPUT` · 429 `THROTTLED` / `GLOBAL_DAILY_CAP_REACHED` / `USER_QUOTA_EXCEEDED` (+ `Retry-After`) · 502 `AI_OUTPUT_TRUNCATED` / `AI_PROVIDER_ERROR` · 503 `AI_DISABLED` |
| `POST save-program/` `{draft_id, name?}` | 201 `{program_id}`: private `Program` (`owner`, `source=ai`), texts in the generation language + `en` | 400 · 401 · 404 (unknown or another user's draft) · 409 `DRAFT_ALREADY_SAVED` + `program_id` · 410 `DRAFT_EXPIRED` |

- Unauthenticated requests get **401** (JWT authentication answers 401, not 403), before throttles,
  so they consume nothing. CORS preflights are answered by `corsheaders` without auth.
- `blocking_reason` precedence: `AI_DISABLED` > `GLOBAL_DAILY_CAP_REACHED` > `USER_QUOTA_EXCEEDED`;
  global figures are never exposed. Computed by `TokenBudgetGuard.quota_status()` (same rules as `reserve()`).

## Generation (`WorkoutGeneratorService`)

- **No hallucinated exercise.** The model only sees catalog keys, and the strict schema makes
  `exercise_id` an enum of them. After the call, every key is checked against the request's
  catalog, then every `Exercise.id` is re-read from the DB (an exercise deleted meanwhile is
  caught). Slug, `practice_zone` and resolution come from the DB, never from the model.
- **Server-side bounds**: session count, 1–3 sequences × 1–3 exercises, values per resolution
  (reps 1–50, seconds 5–300) *including the last cycle after progression*, ≤ 6 progressions
  (increment 0–10, only on used exercises), 1–3 focus axes, text lengths. Then the existing
  `ProgramDataValidator` (climbing grouping, slugs, `duration_days`) on the unsaved program.
  Any failure → `invalid_output` with a precise `error_code` (`UNKNOWN_EXERCISE_ID`,
  `EXERCISE_NOT_FOUND`, `OUT_OF_BOUNDS`, `CONTENT_INVALID`, `PARSE_ERROR`, `REFUSAL`), real
  tokens kept, 422.
- **Why `responses.create` and not `responses.parse`**: `parse()` validates the JSON inside the
  SDK, so a truncated or malformed answer raises before `usage` can be read, and billed tokens
  would go unrecorded. `llm.py` sends the same strict schema (`type_to_text_format_param`, the
  helper `parse()` uses) and parses afterwards.
- Every exit settles the reservation: no `pending` row survives a request, even on an
  unexpected exception (settled as `provider_error`, `UNEXPECTED_<Class>`).
- Equipment: not a filter. The catalog is bodyweight only (spec P1).

## Configuration

All settings come from env (`core/settings.py`, examples in `.env.example` at the repo root).

| Variable | Default | Role |
|---|---|---|
| `OPENAI_API_KEY` | empty | Empty → AI Coach disabled (503 `AI_DISABLED`). Secret: only in the real `.env` files |
| `AI_MODEL_NAME` | `gpt-5.4-mini` | Model id, also selects the tiktoken encoding (fallback `o200k_base`) |
| `AI_REASONING_EFFORT` | `low` | Reasoning tokens count in the output cap; empty → parameter not sent |
| `AI_REQUEST_TIMEOUT_S` | `30` | OpenAI client timeout (1 retry), under gunicorn's 120 s |
| `AI_DEMO_USER_DAILY_MAX_GENERATIONS` / `AI_DEMO_USER_DAILY_TOKEN_LIMIT` | `50` / `100000` | Layer 3 for demo accounts (`demo1..3@nextstep.com`, shared by every visitor) |
| `AI_DEMO_GLOBAL_DAILY_TOKEN_LIMIT` | `100000` | Layer 2 pool of the demo accounts. Real users' pool (`AI_GLOBAL_DAILY_TOKEN_LIMIT`) excludes them, so demo usage never blocks real users; rows of deleted accounts stay in the real pool |
| `AI_DRAFT_TTL_HOURS` | `24` | After this delay a generated workout can no longer be saved (410) |
| `AI_MAX_CATALOG_EXERCISES` / `AI_MIN_CATALOG_EXERCISES` | `25` / `4` | Grounding: exercises offered; fewer than the minimum → 422 `NOT_ENOUGH_EXERCISES` |
| `AI_GLOBAL_DAILY_TOKEN_LIMIT` | `50000` | Layer 2, whole app, rolling 24h |
| `AI_USER_DAILY_TOKEN_LIMIT` | `5000` | Layer 3, per user, rolling 24h |
| `AI_USER_DAILY_MAX_GENERATIONS` | `3` | Layer 3, per user, rolling 24h |
| `AI_MAX_PROMPT_TOKENS` | `1500` | Layer 4, checked before the call |
| `AI_MAX_OUTPUT_TOKENS` | `1200` | Layer 4, passed to the provider as `max_output_tokens` |
| `AI_CREDIT_EXHAUSTED_COOLDOWN_MINUTES` | `30` | Switch-off after `insufficient_quota`, then the next request probes OpenAI again |
| `AI_PRICE_INPUT_PER_1M_USD` / `AI_PRICE_OUTPUT_PER_1M_USD` | empty | **Optional**, see below |

## Cost tracking (`AI_PRICE_*`)

The prices only feed `AIUsageLog.estimated_cost_usd`. **No guardrail uses them**: every limit
is in tokens.

- The OpenAI account runs on **prepaid credit without auto-recharge**, so spend is already
  hard-capped by OpenAI: once the credit is spent, the API refuses calls (`insufficient_quota`).
  The app then switches the AI Coach off for everyone for `AI_CREDIT_EXHAUSTED_COOLDOWN_MINUTES`
  and emails `ADMIN_EMAIL` once (spec section 4.4). After topping up the credit, it resumes by
  itself at the end of the cooldown.
- Leave them empty and the app works normally: cost is recorded as `0`.
- Set them (USD per 1M tokens, from OpenAI's pricing page for `AI_MODEL_NAME`) to see how fast
  the credit is consumed, e.g. in the Django shell:

  ```python
  from django.db.models import Sum
  from apps.ai_coach.models import AIUsageLog
  AIUsageLog.objects.aggregate(Sum("estimated_cost_usd"))
  ```
- Token counts are always exact, so past costs can be recomputed later if prices were unset:
  `prompt_tokens × input_price / 1e6 + completion_tokens × output_price / 1e6`.

## Throttling (Layer 1)

Rates are in `REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]` (`ai_burst` 5/min, `ai_sustained` 10/hour).
The history is in the default cache, a `DatabaseCache` (table `django_cache`, created by
`createcachetable` in `entrypoint.sh`) shared by the gunicorn workers: with a per-process cache
each worker would count separately and the real limit would double. DRF's own throttle message
is only half translated (it formats before translating), so `AIThrottled` uses this app's messages.

## tiktoken

The `o200k_base` encoding is downloaded at image build time into `TIKTOKEN_CACHE_DIR`
(`/opt/tiktoken_cache`, see `backend/Dockerfile`), so counting never needs the network in prod.
Outside that image (CI, a fresh container), tiktoken downloads it on first use.

## Tests & translations

```bash
docker compose exec django python manage.py test apps.ai_coach
# Messages of this app only (other apps' .po untouched):
docker compose exec django python manage.py makemessages -l en -l fr -l es \
  --ignore='apps/programs/*' --ignore='apps/tracking/*' --ignore='apps/users/*' \
  --ignore='apps/utils/*' --ignore='core/*' --ignore='apps/ai_coach/tests/*'
```
