# MICROS Simphony / Atlas → Xero: proof of concept

This POC sends **daily sales and payment totals** from the POS into **Xero** as one
balanced journal per location per trading day. Each journal is created as a
**draft** for the accounts team to approve.

It runs end to end today against a **simulated Simphony tenant**, using two
sample sites and payloads modelled on the Simphony BI API, plus a **sample
Atlas CSV export**. Connecting the real systems means swapping in credentials
and confirming field names. The mapping, validation and Xero posting logic
stays the same.

```
Simphony BI API ─┐
                 ├─► normalise ─► map + validate ─► Xero ManualJournal (DRAFT)
Atlas export  ───┘   (DailySummary)  (config/mapping.json)   idempotent, per site/day
```

## With a real POS: OrderRestro as a stand-in for MICROS

OrderRestro, an open-source restaurant POS, plays the client's POS. A small
read-only "accounting feed" was added to it (see `scripts/poc/README.md` in the
OrderRestro repo for the full setup). The connector reads each outlet's day from
that feed, exactly as it will read Simphony's reporting API in production:

```bash
ORDERRESTRO_URL=http://localhost:4000 ORDERRESTRO_API_KEY=ordr_staff_... python3 -m poc.server
```

Open http://localhost:8000/connector. Pick a business day, review each
outlet's journal, map anything held (the sample has a GrabFood order paid as
`OTHER`), and post. Mappings made on the dashboard are saved to
`out/overrides.json`.

## Hosting it on AWS

[`deploy/aws/`](deploy/aws/README.md) sets up one EC2 server in Singapore with both the till and the connector on HTTPS. You paste one script into the launch form.

## POS simulator (the easiest way to see it)

A web till that stands in for the outlets' POS: ring up orders, take payment
(cash, Visa/Mastercard, Amex, NETS, PayNow, GrabFood, gift card), close the
day, and see the end-of-day export and the Xero journal it produces.

```bash
python3 -m poc.server
```

Open http://localhost:8000. With no Xero credentials it runs as a dry run and
saves each journal to `out/payloads/`. To post drafts into a Xero demo company:

```bash
XERO_CLIENT_ID=... XERO_CLIENT_SECRET=... python3 -m poc.server --live
```

The browser sends what the real POS would provide (Simphony reporting-API
payloads, or an Atlas end-of-day CSV), and the server runs it through the same
adapters, mapping and Xero client as the command line. `python3 demo/build_pos.py`
writes a standalone copy (`out/pos.html`) that runs without the server, with
Xero posting simulated.

Try: Holland Village and Robertson Quay each have a GrabFood order whose payment
type isn't mapped yet, so their day is held. Map it on the Xero tab, then post.

## What gets posted (per location, per business day)

| Dr / Cr | Xero account | From POS |
|---|---|---|
| Cr | Sales – Food / Soft Drinks / Alcohol (GST 9%) | Major group sales |
| Dr | Discounts & Comps (GST 9%) | Discounts |
| Cr | Service charge income (GST 9%) | 10% service charge |
| Cr | Tips payable to staff | Charged tips |
| Dr | Cash / Visa-MC / Amex / NETS / PayNow clearing, Gift card liability | Tender media |
| Dr/Cr | Cash over/short, POS rounding | Cash variance, pennies |

The lines are tax-inclusive, so Xero calculates the GST and it appears on the GST
return (IRAS Form F5). Every line is tagged with a `Location` tracking category for P&L by site.
The card clearing accounts then reconcile against the bank feed when the
acquirer, NETS or the bank settles.

## Safeguards built in

- **Nothing posts unless it balances.** If payments and sales differ by up to
  S$0.05, the difference goes to a rounding account. A larger difference blocks
  the day and reports it.
- **Unknown POS codes block the day** instead of being guessed. For example, a
  new tender like "GrabFood" must be mapped in `config/mapping.json` first.
- **No double posting.** A local ledger (`out/posted.json`) and Xero's
  `Idempotency-Key` header both prevent the same location and day from being
  posted twice.
- **GST cross-check.** The GST the POS reports is compared with what Xero will
  calculate.
- **Drafts by default.** Change `posting.status` to `AUTHORISED` once the team
  trusts it.
- Xero rate limits (429) and server errors are retried with backoff.

## Run it

Python 3.10+ is needed. It uses the standard library only, with no installs.

```bash
python3 -m poc.cli --from 2026-12-03 --to 2026-12-09
python3 -m unittest discover -s tests -t .
```

The sample run prepares 15 of 16 location-days. The blocked one is the Atlas
site on 9 Dec, whose "GrabFood" tender isn't mapped. That block is
deliberate, to show the validation. The JSON that would be sent to Xero is
written to `out/payloads/`, and the run summary to `out/run.json`.

To post to a real (demo) Xero organisation, create a **Custom Connection** in the
Xero developer portal, then run:

```bash
XERO_CLIENT_ID=... XERO_CLIENT_SECRET=... python3 -m poc.cli --from 2026-12-08 --to 2026-12-08 --live
```

## Layout

| File | Role |
|---|---|
| `poc/sources/simphony.py` | BI API client (live), mock tenant, payload parser |
| `poc/sources/atlas.py` | Atlas end-of-day CSV reader (placeholder until the system is confirmed) |
| `poc/model.py` | Source-neutral `DailySummary` |
| `poc/transform.py` | Mapping, balancing, GST check, Xero payload |
| `poc/xero.py` | Xero auth (client credentials), posting, retries |
| `poc/server.py` | Local web server: POS simulator, OrderRestro connector dashboard, Xero posting |
| `poc/sources/orderrestro.py` | Reads OrderRestro's accounting feed |
| `demo/connector.html` | Connector dashboard page |
| `demo/pos.html` | POS simulator page |
| `config/mapping.json` | POS code → Xero account / tax type / tracking |

## What the POC assumes (to confirm in scoping)

1. **Region and tax:** Singapore, SGD, GST-registered at 9%. "++" menu pricing:
   a 10% service charge, with GST charged on food and service charge. POS totals
   are taken GST-inclusive. The Xero tax type `SR_9_PLACEHOLDER` in
   `config/mapping.json` must be replaced with the organisation's own
   standard-rated 9% tax type (GET /TaxRates).
2. **Granularity:** one summary journal per site per day, not per check or
   invoice.
3. **Simphony access:** the Simphony BI API is enabled, and an API account can
   be created in EMC. Endpoint and field names in `simphony.py` are modelled on
   the BI API and must be checked against their Simphony version.
4. **Atlas:** which product this is, and whether it has an API or only exports,
   is unknown. A CSV export stands in.
5. **Chart of accounts:** account codes are placeholders.

## Questions for the client

- Which Xero organisation(s)? Is each entity GST-registered? One org for all sites, or one
  per entity?
- How many sites are on Simphony and how many on Atlas? What exactly is
  "Atlas" (vendor, version)?
- Simphony version and hosting (Oracle cloud or on-premise)? Is the BI API
  licensed, and can they create an API account?
- Daily summary journal, or a sales invoice plus payments per tender (easier
  bank reconciliation, more Xero objects)?
- Card acquirer(s), NETS and PayNow settlement timing? Should MDR / card fees be split out?
- How are tips paid out (payroll or cash)? Is the service charge
  included in sales, or kept separate for staff distribution?
- Delivery platforms (GrabFood, foodpanda), gift cards, deposits,
  accounts receivable or house accounts?
- Business-day cut-off, back-dated corrections and re-posting rules?
- Who approves journals, and who should be alerted on failures (email, Slack)?
- Hosting preference: their Azure/AWS, or a managed service from us?

## Path to production (indicative)

1. **Discovery (1 week):** answers to the questions above, BI API credentials,
   Xero demo org, chart of accounts.
2. **Connect (1–2 weeks):** live Simphony and Atlas readers, mapping finalised
   with the accountant.
3. **Parallel run (2–4 weeks):** drafts posted alongside the current manual
   process, with daily variance checks.
4. **Go-live:** scheduled nightly job, alerting, monitoring, handover notes.
