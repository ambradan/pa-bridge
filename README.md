# pa-bridge

pa-bridge turns Italian public-administration data into one auditable JSON envelope.

**In 30 seconds.** From the repo folder (`cd pa-bridge`),
`uv run python -m pa_bridge.demo` starts a local fake tax portal and asks for a
customer's documents with their (simulated) SPID consent. It reads their CU (on the
**official 2026 form** of the Agenzia delle Entrate) and 730 into what a lender
needs: income per year, and what it left out and why.
[`docs/casebook.html`](https://ambradan.github.io/pa-bridge/casebook.html) shows 38 cases, in Italian, English
and Spanish, where the naive reading gives the wrong number.

![pa-bridge demo: SPID approval on the simulated phone, then the summary and the CU read box by box](docs/demo.gif)

pa-bridge is a small working model of the job in the Python Scraping Engineer
posting. Before a loan, the lender needs the customer's official documents: tax
returns and the Certificazione Unica (CU) from each employer. The customer logs
in with SPID and consents; pa-bridge downloads the documents and turns them into
data a credit model can use. pa-bridge does that against a simulated SPID
portal, and adds two real public side checks (VAT number, land registry).

| In Spain | In Italy | In this repo |
|---|---|---|
| Cl@ve | SPID / CIE | simulated: push approval, refusal, expiry, no answer, level 1 |
| Agencia Tributaria | Agenzia delle Entrate, cassetto fiscale: 730, Redditi PF, CU | fake portal: list of returns; CU on the official 2026 form and an imitated 730, read into JSON |
| Seguridad Social | INPS: contribution record, pension slips | not yet |
| Catastro | Catasto: per-person property records (behind login) | only the public map, by coordinates (real) |

The Spanish column follows public descriptions of how this is done in Spain
with Cl@ve.

A `200` from a source is the easy half. The other half is answers that are
correct in form and still lead a lender to the wrong decision: two CU for one
year, one of which corrects another without saying so; a fixed-term contract
whose income is in point 2 instead of point 1; a 730 precompilato the customer
never sent; a joint return where the applicant is the second column; a scanned
CU that reads as zero income; a customer who refuses the SPID request and a
retry loop that asks her again; two jobs for the same customer at once.
**[`docs/casebook.html`](https://ambradan.github.io/pa-bridge/casebook.html)** (Italian/English/Spanish) walks
through those cases; `scripts/casebook.py` produces each one, and
`scripts/casebook_text.json` holds the wording in the three languages.

| Connector | Source | Input | How | Runs on |
|---|---|---|---|---|
| `documenti-http` | demo tax portal (local, fake data) | codice fiscale | SPID consent, signed API, CU read box by box on the official form | Lambda |
| `cassetto-http` | same demo portal | codice fiscale | SPID consent, replayed HTTP flow, signature re-implemented | Lambda |
| `cassetto-browser` | same demo portal | codice fiscale | Playwright, real Chromium | EKS worker |
| `vies` | EU VIES, Italian node (**real**) | partita IVA | JSON API | Lambda |
| `catasto` | Agenzia delle Entrate cadastral WMS (**real**) | `lat,lon` | HTML scraping of GetFeatureInfo | Lambda |

A demo can't touch the sources behind SPID/CIE, so `demo_portal/` reproduces
their hard parts: a SPID-style login with no password, where a
simulated customer approves (or refuses, or ignores) a request on their phone;
CSRF-bound forms; HttpOnly session; a table that JavaScript renders; an internal
API that needs a short-lived token plus a per-request signature the browser
computes; pagination, random 503s, 429 with `Retry-After`, a "v3" deploy that
renames a field; and the customer's PDFs. The CU is the official 2026 model
(`data/ade/CU_modelloSINTETICO_2026.pdf`, unmodified, source and hash in
`PROVENIENZA.md`) with invented people and amounts printed on it; the 730
remains a simplified imitation and says "fac-simile" on every page. The rest of
the portal is fake.

### En español

pa-bridge convierte datos de la administración pública italiana en un JSON
verificable. Es un modelo pequeño del trabajo de la oferta: antes de un
préstamo, el cliente entra con SPID (el Cl@ve italiano) y da su consentimiento;
pa-bridge descarga sus documentos fiscales (la Certificazione Unica de cada
empleador, la declaración 730) y los convierte en datos para el modelo de
riesgo. El portal y el móvil son simulaciones locales; la CU es el modelo
oficial 2026 con datos inventados. Obtener un `200` es la mitad fácil; la
difícil son las respuestas correctas en la forma que llevan a una decisión
equivocada. [`docs/casebook.html?lang=es`](https://ambradan.github.io/pa-bridge/casebook.html?lang=es) recorre
38 casos en español, cada uno producido ejecutando el código. Un solo
comando lo muestra todo: `uv run python -m pa_bridge.demo`.

## The envelope

```json
{
  "source": "it.agenziaentrate.catasto.wms",
  "subject": {"type": "coordinates", "lat": 45.3, "lon": 9.45, "crs": "EPSG:4258"},
  "status": "ok",
  "data": {
    "national_cadastral_reference": "E651_001100.48",
    "comune_code": "E651", "sezione": null, "foglio": 11,
    "allegato": "0", "sviluppo": "0", "particella": "48", "...": "..."
  },
  "provenance": {
    "url": "https://wms.cartografia.agenziaentrate.gov.it/...",
    "method": "http", "fetched_at": "2026-12-27T11:20:15+00:00",
    "duration_ms": 366, "requests_sent": 1, "raw_sha256": "…"
  },
  "warnings": [],
  "error": null
}
```

`status` is one of `ok`, `not_found`, `invalid_input`, `ambiguous`,
`source_unavailable`, `rate_limited`, `auth_failed`, `schema_drift`,
`internal_error`. A machine-readable `reason` refines it (`maintenance`,
`session_taken_over`, `outside_ade_coverage_tavolare`, `nearby_candidates`, …)
and `details` carries structured extras, such as the candidate parcels. For a
bank, the distinction that matters most is **not_found** (the source answered:
there is no record) against **source_unavailable** (we couldn't ask). Merging them
tells a lender a real company doesn't exist. `raw_sha256` is the hash of the
first payload the fields came from; pa-bridge stores no payloads, so proving it
later means the caller keeps the payload.

## Things found by poking the real sources

**VIES** answers `200` with `isValid: false` and `userError: MS_UNAVAILABLE`
when the Italian node is down. A naive read gives "invalid VAT number";
here it's `source_unavailable`.

**Catasto WMS**
- The WMS rejects `EPSG:4326` with `InvalidFormat`. `EPSG:4258` works, and
  under WMS 1.3.0 the BBOX is **lat,lon**.
- Only `text/html` GetFeatureInfo carries attributes; GML returns a bounding
  box and nothing else, so the connector parses HTML.
- The HTML template ships commented-out rows with placeholders
  (`[BEGINLIFESPANVERSION]`). A regex over the raw text picks them up; an HTML
  parser that skips comments doesn't. A test pinned to the recording covers
  this.
- A point on a street returns `200` with the literal body
  `Content-Type: text/html` (the CGI header leaking into the body). It counts
  as `not_found` with no error.

Fixtures recorded from the live services (`tests/fixtures/`) pin all four.

## Domain cases

Each case pairs a naive integration's conclusion with pa-bridge's answer; the
test suite and the casebook page cover all of them.

**SPID access (simulated)**
- *Every login is a notification on the customer's phone.* The connector sends
  the `POST` that starts it once and never retries it, even on a 503 (the
  generic retry policy allows 4 attempts for everything else). Waiting for the
  answer means polling the request's status, which sends nothing to the customer.
- *Refused, expired, unanswered, level 1* are four reasons where a naive client
  sees one "login failed": `consent_denied`, `consent_expired`,
  `consent_timeout` (the customer didn't answer, the portal is fine),
  `spid_level_insufficient` (the source wants level 2; asking again with the
  same identity can't work). pa-bridge retries none of them: `details.retry`
  says a new attempt starts only from the customer.
- *Session taken over* (below) now costs the customer a second notification,
  one more reason to stop after one re-login.

**Documents: CU and 730 as PDF**
- *The official form, read box by box.* The CU here is the Agenzia's own
  2026 "modello sintetico" with the data printed in, as a payroll program
  does. `pdf_docs.py` subtracts the blank official form from the page:
  fragments that match it (same text, within 1 pt) are form; the rest is
  data, and each piece of data belongs to the numbered box it sits in.
- *Text order differs from reading order.* A text extractor gives point 2's
  label on page 2 at line 8 and its amount at line 224, after every label on
  the page, with nothing saying which box it came from. Reading by position
  ignores that order.
- *Fixed-term income is point 2.* On the 2026 form point 1 is open-ended
  employment, point 2 fixed-term, point 3 pensions. Reading only "redditi di
  lavoro dipendente" in point 1 loses Beta's 23,410 and gives 14,200 for 2025
  instead of 37,610. pa-bridge sums points 1 and 2 and reports each apart.
- *The reader reports each filled box it skips.* It interprets only the boxes
  listed in `CU_BOXES`; anything else written on the form comes back in
  `punti_non_letti` with a warning.
- *Another year's form* (or a page that doesn't match the blank 2026 one at
  95% of its labels) is `schema_drift/layout_changed`, with no guess. A page 2
  with someone else's codice fiscale, or a year box other than 2025, is
  `inconsistent`.
- *Two employers, one year.* pa-bridge sums two CU for 2025 (Alfa, 120 days;
  Beta, 245 days) and reports the days of each with a warning; one CU alone
  understates income by more than half. Under 365 days gets the partial-year
  flag.
- *A CU that corrects another without saying so.* The employee's copy has no
  "replaces" box: a corrected CU is another CU from the same employer for the
  same year, with a later date. The latest one counts; pa-bridge leaves out
  the others with the reason. Summing every CU of the year gives 60,560
  instead of 37,610. Same employer, same year, same date: that year's income
  is unknown, with a warning; no random pick.
- *730 precompilato.* From late April the cassetto holds a proposal with real
  numbers. No protocollo telematico means not filed: it goes under
  `730_non_presentati`, apart from the returns.
- *Joint 730.* The applicant may be the spouse column. pa-bridge picks the
  column by the subject's codice fiscale and matches cells by position, so an
  empty cell in the first column doesn't shift the second.
- *Minus means credit.* `-412,00` in the settlement is a refund:
  `esito: {"tipo": "credito", "importo": 412.0}`. A regex that drops the sign
  reads it as tax due.
- *A scan has no text.* That CU goes under `non_letti` and its year becomes
  `completo: false` with income `null`, even when pa-bridge read other CU of
  the same year: one missing CU makes the total unknown instead of smaller.
- *Someone else's document* (`other_person`) stays out, with a warning; an
  unknown document or a moved label returns an error with a reason, never
  empty data.

**Identity**
- *Omocodia.* If two people would get the same codice fiscale, the Agenzia
  replaces digits with letters (`RSSMRA85T10A56NH`). A validator with `\d` in
  the date positions rejects a valid code; a matcher that "normalises" it
  merges two different people. Here the code validates, decodes to the same
  birth data, and stays a separate identity.
- *No century.* `BNCLRA20A41H501P` is born in 1920 or 2020. The decoder returns
  both candidates and flags a possible minor, picking neither.
- *Impossible dates.* A code issued with wrong data stays the person's valid
  code. 31 February decodes to "no real date", with no rejection.

**Partita IVA (VIES, recorded from the live service)**
- *Gruppo IVA.* Members of a VAT group share the group's number and name:
  `11991500015` is "GRUPPO IVA INTESA SANPAOLO", `10536040966` is "MEDIOBANCA
  GRUPPO IVA" (the words come after, so a `startswith` check misses it).
  pa-bridge flags them `vat_group: true`, with a warning to identify the
  borrower by its own codice fiscale.
- *A company missing from VIES can still exist.* Intesa Sanpaolo S.p.A.'s own
  codice fiscale, `00799960158`, is `isValid: false` for VIES: it's inside the
  group, and VIES enrolment is optional. The `not_found` message says so and
  points to the AdE register.

**Catasto (AdE WMS; references read live on 27 Dec 2026)**
- *Street vs. nowhere.* pa-bridge checks an empty parcel answer against the
  sheet layer. Sheet present: the point is on a street, `no_parcel_at_point`,
  retry with `lat,lon~20` to get the nearby parcels as `ambiguous` candidates
  (never "the nearest one"). No sheet: `outside_ade_coverage`.
- *An error isn't an empty map.* A miss is one exact body: the WMS prints
  `Content-Type: text/html` and nothing else. Any status other than `200` is
  `source_unavailable`; a page with no table that isn't that body (an error
  page, a maintenance notice) is `schema_drift`. Neither becomes `not_found`.
- *Tavolare.* In Trentino-Alto Adige the AdE map has nothing, and the property
  may exist: land is in the Libro fondiario (`outside_ade_coverage_tavolare`).
  In Trieste and Gorizia the map *does* show parcels (`L424A001700.2873/1`,
  `E098A001800..962`), but the Libro fondiario holds ownership and mortgages;
  pa-bridge sets `registry: "tavolare"`, and `.962` is a particella
  edificiale. Cortina d'Ampezzo is tavolare although it's in Veneto, so a
  province rule isn't enough.
- *Merged comuni.* Valsamoggia (2014) merged five comuni, and the map keeps
  them apart as sezioni (B, C and D seen: Bazzano, Crespellano, Monteveglio);
  foglio/particella numbers repeat across them. `comune + foglio + particella`
  isn't a key there; pa-bridge always carries the sezione and warns about it.
- *Refusal vs. drift.* While I was mapping these cases, the WMS began answering a
  request it had accepted with `200` + `ServiceException ERRX-2`, and
  kept doing so (I polled every 5 minutes; it still refused about 40 minutes
  later). A malformed request gets "Richiesta … non valida" instead. The first
  is `source_unavailable/wms_refused` (back off), the second `schema_drift`
  (fix the code). Tests and the casebook never call the live WMS:
  `pa_bridge.cassette` records once, at a slow pace, and replays.

**List of tax returns (demo portal)**
- *Model year vs. tax year.* A taxpayer files `730/2026` in 2026 for 2025
  income. Every row carries `anno_modello` and `anno_imposta`; no bare `anno`
  leaves the connector, and a label that disagrees with its year is
  `schema_drift`.
- *Integrativa.* A corrected return supersedes the original. Summing all rows
  counts the year twice; taking the first takes the superseded figure.
  `per_anno_imposta` holds the effective one, and pa-bridge keeps the original
  with `superseded_by`.
- *Null vs. zero.* A year with no tax due shows `—`. It stays `null`, with a
  warning, never parsed as `0,00` or dropped.
- *Maintenance with 200.* The planned-outage page is HTML with status 200.
  That's `source_unavailable/maintenance` after one request, with no drift and
  no retry storm.
- *Token expiring mid-pagination*: the connector refreshes it once per page,
  then fails with `token_rejected`.
- *One session per user.* If the customer logs in while we read, the portal
  ends our session. The HTTP connector logs in again once (a second SPID
  request) and resumes from the same page; the second time, it stops with
  `session_taken_over`. The browser connector stops at the first one.
- *Two jobs for the same customer at once* would close each other's session
  and send her two SPID requests. Connectors that log in as the customer
  (`logs_in_as_subject`) take a lock on the codice fiscale first; the second
  job gets `rate_limited/subject_busy` with `retry_after_s: 30` before sending
  anything. The lock is in memory within a process and an `flock` file across
  processes (`PA_BRIDGE_LOCK_DIR`), with a hash for a name, never the codice
  fiscale. Across Lambdas it has to be the queue: SQS FIFO with
  `MessageGroupId = subject_lock.message_group_id(cf)`, which
  `deploy/template.yaml` describes and I haven't built.

## Reverse engineering the demo portal

`cassetto_http.py` documents the flow I recovered from the network tab and
`app.js`:

1. `GET /login`: `pf_pre` cookie plus hidden `_csrf`
2. `POST /login` (codice fiscale, `_csrf`): 302 to `/idp/attesa?req=R`; a request is now on the customer's phone
3. `GET /idp/stato?req=R`: `pending`, `approved` (with `next`), `denied` or `expired`
4. `GET next` (`/sso/callback?code=…`): 302 to `/cassetto`, `PFSESSION` cookie
5. `GET /cassetto`: inline `window.__PF__ = {api, k, v}`, i.e. API base and per-session key
6. `POST {api}/session/token`: short-lived token
7. `GET {api}/dichiarazioni?page=N` or `{api}/documenti` and `{api}/documenti/{id}.pdf`, with
   `X-PF-Token`, `X-PF-Ts`, and `X-PF-Sig = sha256(k|path?query|ts)[:16]`

I measured on my machine, 10 runs each, before adding the SPID step (password
login). With SPID, the customer's answer dominates the wall time:

| | median | requests | runs on |
|---|---|---|---|
| `cassetto-http` | **16 ms** | 6 | Lambda |
| `cassetto-browser` | 644 ms | 8 | EKS worker (2 GB image) |

I keep both on purpose. The HTTP replay is about 40x faster and fits in a
Lambda; it's also the first thing to break when the portal changes its
front-end. The browser path survives that, because the page's own JavaScript
does the work. A test asserts the two return **identical** `data`, which also
covers parsing `45.123,40` from the Italian-locale DOM.

## Failure behaviour (all tested)

| Portal does | Result |
|---|---|
| 30% random 503s | `ok`; 20/20 runs succeeded while 20 errors were injected |
| 100% 503 | `source_unavailable` after bounded retries with jitter |
| `429 Retry-After: 1` | waits and retries; `Retry-After` above 30 s fails fast instead of sleeping inside a Lambda, with `retry_after_s` in `details` |
| renames `reddito_complessivo` | `schema_drift` on both connectors; never a row with a silent `null` |
| drops pages but keeps `total` | `schema_drift`: "announced 6, read 2" is an error, not a shorter tax history |
| serves a maintenance page with `200` | `source_unavailable/maintenance`, one request |
| expires the token between pages | refreshed, `ok` |
| ends our session (another login) | HTTP: logs in again once and resumes, twice is `auth_failed/session_taken_over`; browser: stops at once |
| changes the signature scheme | `auth_failed` with a hint, not empty data |
| customer refuses / never answers / request expires | `auth_failed` with `consent_denied` / `consent_timeout` / `consent_expired`; one notification sent |
| customer's SPID is level 1 | `auth_failed/spid_level_insufficient` |
| 503 on the login `POST` | `source_unavailable`, the `POST` sent once (it's a notification) |
| 503 on the page after the customer approves | retried; the one-time callback code is sent once, never replayed |
| codice fiscale with no cassetto | `auth_failed/unknown_user`, no notification sent |
| session cookie, key and tokens | never in the envelope |
| PDF without text, PDF of someone else, unknown PDF | `non_letti` + incomplete year / left out with a warning / `schema_drift` |
| CU on another year's form, or with a page 2 of someone else | `schema_drift/layout_changed` / `inconsistent` |
| two CU, same employer, year and date | that year's income `null`, with a warning |
| CU with pension or other income in points 3-4 | read, and a warning: `lavoro_dipendente` counts points 1 and 2 only |
| a document for someone else | left out; the warning never contains the other person's codice fiscale |
| second job for a customer already being read | `rate_limited/subject_busy`, 0 requests sent, `retry_after_s: 30` |
| connector bug (`KeyError`) | `internal_error` envelope, logged with a stack trace; the caller never gets one |

## Run it

```bash
uv sync --extra browser
uv run --extra browser pytest       # 134 tests, offline (recorded fixtures + local portal)
uv run pytest -m live               # 2 tests against the real VIES and catasto
uv run python -m pa_bridge vies 00905811006
uv run python -m pa_bridge catasto 45.3,9.45
uv run python -m pa_bridge catasto 45.30351,9.417~12    # on a street: list nearby parcels

# the whole thing in one command, on fake data
uv run python -m pa_bridge.demo                # summary; --json for the envelope
uv run python -m pa_bridge.demo --phone        # you press "Autorizza" on the simulated phone
uv run python -m pa_bridge.demo --phone --it   # same, summary in Italian

# the casebook page (docs/casebook.html) and the GIF (docs/demo.gif)
uv run --extra browser python scripts/casebook.py
uv run --extra browser --with pillow python scripts/record_demo.py
uv run --extra browser python scripts/record_video.py --lang it   # walkthrough video (WebM), checks what it shows

# demo portal + connectors
uv run python -m pa_bridge.demo_portal.server &        # PF_CHAOS=0.3 PF_VARIANT=v3 to misbehave
uv run python -m pa_bridge documenti-http NRELCU90H52F205X     # declarant: CU, 730 precompilato, joint 730, scan
uv run python -m pa_bridge documenti-http NREMRC88C04L219R     # spouse: second column of the joint 730
uv run python -m pa_bridge cassetto-http RSSMRA85T10A562S
uv run --extra browser python -m pa_bridge cassetto-browser RSSMRA85T10A562S
```

The simulated customer approves after 0.3 s. `PF_CUSTOMER=deny` or `ignore`
changes that, `PF_SPID_LEVEL=1` lowers the identity level, and
`PF_CUSTOMER=manual` leaves the answer to you: open
`http://127.0.0.1:8765/idp/app?cf=<codice fiscale>` (the "phone") and press
Autorizza or Nega.

Use `PW_CHANNEL=chrome` to drive an installed Chrome instead of Playwright's
bundled Chromium.

## Deploy

- `deploy/Dockerfile.lambda` + `deploy/template.yaml` (SAM): one container
  Lambda for the HTTP connectors. `ReservedConcurrentExecutions` caps the
  pressure on the public sources, whatever the traffic upstream. The Lambda
  refuses browser connectors with an envelope that says where to send them.
- `deploy/Dockerfile.worker` + `deploy/k8s/worker.yaml`: the browser worker
  (`python -m pa_bridge.worker`, `POST /run`). One job per pod, answers `429`
  when busy, liveness on `/healthz`, readiness on `/readyz` (checks a browser
  can start). Non-root, read-only root filesystem, all capabilities dropped,
  memory-backed `/dev/shm` (Chromium crashes on the default 64 Mi), no CPU
  limit (a throttled Chromium times out instead of failing fast), HPA.

The Lambda handler shortens the SPID wait to the time the Lambda has left,
minus 30 s for the downloads, so a slow customer ends in `consent_timeout`
instead of a killed Lambda that something re-runs with a second notification.

Local checks: both images build; the Lambda image answered real VIES and
catasto requests through the Lambda runtime interface emulator; the worker
image, run with the same restrictions as the manifest (`--read-only`,
`--cap-drop ALL`, uid 10001), read the demo portal end to end.

## Limits

- I haven't deployed it to a real AWS account, applied `template.yaml` and
  `worker.yaml` to a cluster, or validated them with `sam validate` /
  `kubectl --dry-run`.
- No authenticated public source. The SPID/CIE flow is a simulation: the real one goes through an identity provider of the
  customer's choice and its own app; the demo models only the outcomes
  (approve, refuse, expire, level).
- The CU reader knows one form: the 2026 "modello sintetico" (income year
  2025), and only the boxes in `CU_BOXES`. Other years' forms stop as
  `layout_changed`; each needs its blank form added. The demo CU are that
  official form with data printed by `demo_portal/pdfs.py`; CU from a real
  payroll program will have different fonts and offsets. The 730 remains an
  imitation. pa-bridge detects scans without reading them: there is no OCR.
- The per-customer lock covers one process (memory) and one machine
  (`flock`). Across Lambdas or pods it needs the SQS FIFO queue that
  `deploy/template.yaml` describes, which I haven't built.
- pa-bridge doesn't cover INPS (contribution record, pension slips).
- The split of `E651_001100.48` into foglio/allegato/sviluppo is my reading of
  the INSPIRE identifier; pa-bridge always keeps the raw reference, and an
  unknown layout produces a warning instead of a guess.
- pa-bridge resolves Belfiore codes with the ISTAT list of current comuni
  (`data/comuni_istat.csv`, CC BY 4.0). Abolished comuni aren't in it: an old
  code produces a warning and no name.
- The tavolare rule is provinces BZ/TN/TS/GO plus a hand-written list of
  comuni elsewhere (Cortina, Livinallongo, Colle Santa Lucia, Magasa,
  Valvestino, Pedemonte, Tarvisio, Malborghetto Valbruna). The Udine part of
  that list is incomplete. Outside-coverage detection in Trentino-Alto Adige
  uses a bounding box, which also covers a few border comuni that are not
  tavolare.
- I modelled the demo portal's integrativa, `—` and maintenance behaviours on
  descriptions of these cases; I have no recording of the real cassetto.
- No CAPTCHA solving and no anti-bot evasion. The client identifies itself,
  keeps retries conservative and honours `Retry-After`. If you hit a CAPTCHA,
  talk to the data owner or use an official channel.
- The worker image is 2 GB (full Chromium plus system deps); the headless shell
  alone would slim it down.
