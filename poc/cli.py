"""Run the POC end to end.

  python -m poc.cli --from 2026-12-08 --to 2026-12-09            # dry run
  XERO_CLIENT_ID=... XERO_CLIENT_SECRET=... python -m poc.cli ... --live
"""
from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

from .sources.atlas import read_atlas_csv
from .sources.simphony import MockSimphonyBI, SimphonyBIClient, parse_bi_payloads
from .state import State
from .transform import build_journal
from .xero import XeroClient

ROOT = Path(__file__).resolve().parent.parent


def daterange(a: str, b: str):
    d, end = date.fromisoformat(a), date.fromisoformat(b)
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


def collect(args):
    """Pull every location/day from every POS into DailySummary objects."""
    if args.simphony_host:
        import os
        simphony = SimphonyBIClient(args.simphony_host, args.simphony_org, os.environ["SIMPHONY_TOKEN"])
    else:
        simphony = MockSimphonyBI()
    out = []
    for loc in args.simphony_locations.split(","):
        for d in daterange(args.date_from, args.date_to):
            out.append(parse_bi_payloads(simphony.fetch_day(loc, d)))
    if args.atlas_csv:
        out += [s for s in read_atlas_csv(args.atlas_csv)
                if args.date_from <= s.business_date <= args.date_to]
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description="POS -> Xero daily sales POC")
    p.add_argument("--from", dest="date_from", required=True)
    p.add_argument("--to", dest="date_to", required=True)
    p.add_argument("--config", default=ROOT / "config/mapping.json")
    p.add_argument("--simphony-locations", default="1001,1002")
    p.add_argument("--simphony-host", help="real BI API host; omit to use the mock tenant")
    p.add_argument("--simphony-org")
    p.add_argument("--atlas-csv", default=ROOT / "sample_data/atlas/eod_export.csv")
    p.add_argument("--out", default=ROOT / "out")
    p.add_argument("--live", action="store_true", help="post to Xero (needs XERO_CLIENT_ID/SECRET)")
    args = p.parse_args(argv)

    cfg = json.loads(Path(args.config).read_text())
    out = Path(args.out)
    (out / "payloads").mkdir(parents=True, exist_ok=True)
    xero = XeroClient(dry_run=not args.live)
    state = State(out / "posted.json")
    rows = []

    for s in sorted(collect(args), key=lambda s: (s.business_date, s.source, s.location_ref)):
        r = build_journal(s, cfg)
        row = {
            "source": s.source, "location_ref": s.location_ref, "location": s.location_name,
            "date": s.business_date, "currency": s.currency,
            "gross_sales": str(s.gross_sales), "discounts": str(s.total_discounts),
            "service": str(s.total_service), "tips": str(s.total_tips),
            "tenders": str(s.total_tenders), "tax_collected": str(s.tax_collected),
            "over_short": str(s.cash_over_short), "checks": s.check_count, "guests": s.guest_count,
            "tender_lines": [{"name": l.name, "amount": str(l.amount)} for l in s.tenders],
            "debits": str(r.debits), "credits": str(r.credits),
            "errors": r.errors, "warnings": r.warnings, "key": r.idempotency_key,
            "lines": [{"account": l.account, "amount": str(l.amount), "tax": l.tax_type,
                       "description": l.description} for l in r.lines],
        }
        if not r.ok:
            row["status"] = "blocked"
        elif state.posted(r.idempotency_key):
            row["status"] = "already_posted"
        else:
            (out / "payloads" / f"{r.idempotency_key}.json").write_text(json.dumps(r.payload, indent=2))
            rate = cfg.get("tax", {}).get("rate")
            res = xero.post_manual_journal(r.payload, r.idempotency_key,
                                           tax_rate_percent=float(rate) * 100 if rate is not None else None)
            row["status"] = "dry_run" if res.get("dry_run") else "posted"
            row["xero"] = res
            if not res.get("dry_run"):
                state.mark(r.idempotency_key, res)
        rows.append(row)
        flag = {"blocked": "BLOCKED", "dry_run": "ready  ", "posted": "POSTED ", "already_posted": "skip   "}[row["status"]]
        print(f"{flag} {s.business_date} {s.source:<8} {s.location_name:<15} "
              f"sales {s.gross_sales:>9}  paid {s.total_tenders:>9}  lines {len(r.lines):>2}")
        for e in r.errors:
            print(f"        ! {e}")
        for w in r.warnings:
            print(f"        ~ {w}")

    (out / "run.json").write_text(json.dumps(rows, indent=2))
    ok = sum(r["status"] != "blocked" for r in rows)
    print(f"\n{ok}/{len(rows)} location-days ready{' and posted' if args.live else ' (dry run)'}; "
          f"payloads in {out/'payloads'}")
    return 0 if ok == len(rows) else 2


if __name__ == "__main__":
    raise SystemExit(main())
