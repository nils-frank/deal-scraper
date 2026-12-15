# deal-scraper

Checks a Home Assistant shopping watchlist against current
[Marktguru](https://www.marktguru.de/) supermarket flyer offers, and pushes a
notification (plus updates a to-do list) when something on the list is on sale. It
also answers ad-hoc questions such as "where can I get butter right now?" from the
same offer store (`deals find`).

The watchlist run completes once per invocation - meant to be triggered by a systemd
timer or cron, twice a week. Next to it, the same image runs a small always-on deal
service (`deals serve`): a JSON API for Home Assistant, answering from the same store.

This is a private, single-user homelab tool with a LAN-only service, shared here as a
code reference. It is not a running public service and not offered for anyone else's
use.

## How it works

1. **Fetch** - reads the watchlist from a Home Assistant `todo.*` entity, then queries
   Marktguru's offer search for each item (`src/deals/marktguru.py`, `src/deals/ha.py`).
   Every fetched offer is stored; searches are cached for 12 hours and capped at 30
   per day across every caller.
2. **Match** - Marktguru's product category rules out offers from other categories,
   then deterministic fuzzy matching (`rapidfuzz`) between watchlist text and offer
   titles, with confident-match/confident-reject score thresholds
   (`src/deals/match.py`). Every verdict is logged.
3. **Escalate the uncertain middle ground** - offers that fuzzy matching can't
   confidently call either way get one inference from a small local LLM
   ([Qwen2.5-1.5B-Instruct](https://huggingface.co/Qwen/Qwen2.5-1.5B-Instruct-GGUF),
   bundled into the image and run via `llama.cpp` as a subprocess) instead of a
   standing model service (`src/deals/llm_escalate.py`). See `DESIGN.md` for why 0.5B wasn't
   good enough and 1.5B was.
4. **Dedup** - a SQLite table tracks what's already been notified about, so the same
   offer doesn't get re-pushed on every run until it expires (`src/deals/store.py`).
5. **Notify** - one actionable Home Assistant push per watchlist item with new
   matches, plus the matched offers get written into a to-do list for the shopping
   trip (`src/deals/watchlist_run.py`). See "The push" below.

## A note on Marktguru's API

Marktguru's search endpoint isn't a documented public API - it's the same one their
own web frontend calls, with an `apiKey`/`clientKey` pair extracted at runtime from a
script block on their homepage (`src/deals/marktguru.py`). This is how a prior open
source project ([openclaw-supermarket-deals](https://github.com/benmillerat/openclaw-supermarket-deals))
does it too. This runs privately for one household at a handful of requests a week,
with a hard daily cap, isn't affiliated with Marktguru, and isn't run as or offered as
a service to anyone else. Marktguru's terms prohibit automated data extraction - check them
yourself before running this against their service, and don't scale it up.

## Running it

```bash
cp .env.example .env   # fill in real values
docker buildx build --platform linux/arm64 -t deal-scraper:local --load .
docker run --rm --env-file .env -v $(pwd)/data:/data deal-scraper:local
```

Without arguments the image runs the watchlist (`deals run-watchlist`). To ask about
one product instead:

```bash
docker run --rm --env-file .env -v $(pwd)/data:/data deal-scraper:local find Butter --when now
```

`--when` is `now` (valid today, or Monday when asked on a Sunday), `week` or `upcoming`; `--json`
prints the structured result and `--speech` the short German answer meant for Home
Assistant.

See `deploy/` for an example systemd service + timer pair to run it twice weekly, and
`.env.example` for every configuration value.

## The deal service

`deals serve [--host 0.0.0.0] [--port 8000]` runs one long-lived process with one port:

| Path | What it answers |
|---|---|
| `GET /api/find?q=Butter&when=now` | Current and upcoming offers grouped by product, cheapest first, plus `speech`, the short German sentence for Home Assistant Assist. Optional `stores=REWE,Lidl` and `limit=` |
| `GET /api/watchlist?when=week` | What the last watchlist run matched, per watchlist item, for a Home Assistant REST sensor. Read from the store, no Marktguru search |
| `GET /api/status` | The last watchlist run, the live searches used today and Marktguru's health |
| `POST /api/shopping-list` with `{"offer_key": "..."}` | Puts the offer on the shopping list, e.g. "Meggle Butter 1,29 € (REWE, bis Sa 31.10.)", unless it is already there |
| `POST /api/watchlist/remove` with `{"item": "..."}` | Takes the item off the watchlist; case does not matter |
| `GET /healthz` | Whether the store answers, and the age of the last watchlist run. Open, no token |

Every path except `/healthz` needs `Authorization: Bearer <DEAL_SERVICE_TOKEN>` and
answers 401 without it. The service speaks plain HTTP, so keep it on the LAN; the token
is the access control. It needs `DEAL_SERVICE_TOKEN` (at least 32 characters, e.g.
`openssl rand -hex 32`), `DEAL_SCRAPER_PLZ` and `HA_TOKEN`, and refuses to start without
them. `DB_PATH` must point at the same file the watchlist run uses, so both share one
Marktguru cache and one daily search budget; `SHOPPING_LIST_ENTITY_ID` names the
shopping list (default `todo.mealie_lebensmittel`). See `.env.example`.

```bash
docker run -d --name deal-service --env-file .env -v $(pwd)/data:/data -p 8000:8000 deal-scraper:local serve
curl http://localhost:8000/healthz
curl -H "Authorization: Bearer $DEAL_SERVICE_TOKEN" "http://localhost:8000/api/find?q=Butter"
```

An unknown `offer_key` or an item not on the watchlist answers 404, a body without the
non-empty string or an offer that has already ended answers 400, and a Home Assistant
failure answers 502. `POST /api/shopping-list` waits up to 60 s for Home Assistant to
add the item, since an add to the Mealie-backed list takes about 17 s, so a caller's own
timeout should allow for that.

### The push

The watchlist run sends one notification per watchlist item that has new offers in
that run, through `notify.<NOTIFY_SERVICE>`. Offers already pushed for that item are
never pushed again. The title is `Angebot: <item>`, and the message names the item's
new offers, current ones first, each group cheapest first, with price, chain and a
German validity span (at most five, then "und N weitere"). `▸` marks the offer
"Auf Einkaufsliste" puts on the list:

```
▸ Philadelphia 1,11 € bei REWE bis Samstag
Philadelphia 1,29 € bei Lidl bis Samstag (App-Preis)
Philadelphia 0,99 € bei Aldi Süd ab Montag bis 7. November
```

Today reads "heute", tomorrow "morgen", a later day within the coming week its weekday,
any later day its date.

`data` carries:

| Key | Value |
|---|---|
| `actions` | `{"action": "DEALS_ADD:<offer_key>", "title": "Auf Einkaufsliste"}` for the item's cheapest current offer, or the cheapest upcoming one when none runs yet, and `{"action": "DEALS_UNWATCH:<item>", "title": "Von Watchlist entfernen"}` with the item exactly as it is on the watchlist |
| `url`, `clickAction` | The tap target from `DASHBOARD_PATH` (default `/lovelace/deal-scraper`). Set a full URL when the Companion App does not navigate to the relative path |
| `tag` | `deal-scraper-<item>`, so a later push for the same item replaces the earlier one |

One Home Assistant automation on `mobile_app_notification_action` handles both
actions: it splits the action at the first `:` and calls `POST /api/shopping-list`
with the rest as `offer_key`, or `POST /api/watchlist/remove` with the rest as `item`,
with the service token. Offer keys and items may contain `:` themselves.

## Tests

Tests use synthetic offers only and need no network access:

```bash
pip install -e ".[dev]"
pytest
```

## Stack

Plain `requests` against Marktguru's search API and Home Assistant's REST API,
`rapidfuzz` for matching, SQLite for the offer store and dedup state, `llama.cpp` + a
bundled quantized model for the LLM escalation tier, and Starlette on uvicorn for the
deal service. One arm64-compatible image runs both the batch job and the service
(originally deployed on a Raspberry Pi).

## License

MIT, see `LICENSE`.
