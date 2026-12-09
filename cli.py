#!/usr/bin/env python3
"""Command-line lookups for provider / payer status."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from clients.http_util import new_async_client
from clients.npi_util import validate_npi
from service import lookup_batch, lookup_provider_status, payers_catalog


def _print(data: Any, as_json: bool) -> None:
    if as_json or not isinstance(data, dict) or "summary" not in data:
        json.dump(data, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return
    summary = data.get("summary") or {}
    provider = data.get("provider") or {}
    pecos = data.get("medicare_pecos") or {}
    stedi = data.get("stedi_edi_enrollment") or {}
    print(f"NPI: {data.get('npi')}")
    print(f"Name: {provider.get('name') or 'not found in NPPES'}")
    print(
        "NPPES: "
        + (
            f"{'active' if provider.get('active') else 'inactive'} "
            f"{provider.get('enumeration_type') or ''}".strip()
            if provider.get("found")
            else "not found"
        )
    )
    if provider.get("primary_taxonomy"):
        tax = provider["primary_taxonomy"]
        print(f"Taxonomy: {tax.get('description') or tax.get('code')}")
    enrolled = pecos.get("enrolled")
    if enrolled is True:
        types = ", ".join(pecos.get("provider_types") or []) or "Medicare FFS"
        states = ", ".join(pecos.get("states") or [])
        print(f"Medicare PECOS: enrolled ({types}" + (f"; {states}" if states else "") + ")")
    elif enrolled is False:
        print("Medicare PECOS: not found in the public FFS enrollment file")
    else:
        print(f"Medicare PECOS: error ({pecos.get('error')})")
    print("Network status:")
    for row in (data.get("network_status") or {}).get("results") or []:
        if row.get("in_network"):
            networks = ", ".join(n.get("name") or n.get("id") for n in (row.get("networks") or [])[:8]) or "in directory"
            print(f"  - {row.get('payer_name')}: in-network ({networks})")
        elif row.get("error") and not row.get("found"):
            print(f"  - {row.get('payer_name')}: error ({row.get('error')})")
        else:
            print(f"  - {row.get('payer_name')}: not found")
    for skipped in (data.get("network_status") or {}).get("skipped") or []:
        print(f"  - {skipped.get('name') or skipped.get('payer')}: skipped ({skipped.get('reason')})")
    if not stedi.get("configured"):
        print("Stedi: not configured (set STEDI_API_KEY to enable EDI enrollment lookups)")
    elif stedi.get("error"):
        print(f"Stedi: {stedi.get('error')}")
    elif not stedi.get("enrollments"):
        print("Stedi: no enrollments found")
    else:
        print(f"Stedi: {summary.get('stedi')}")
        for enrollment in stedi.get("enrollments") or []:
            tx = ", ".join(t.get("label") or t.get("code") for t in (enrollment.get("transactions") or []))
            payer_name = (enrollment.get("payer") or {}).get("name") or (enrollment.get("payer") or {}).get("stedi_payer_id")
            print(f"  - {payer_name}: {enrollment.get('status')}" + (f" ({tx})" if tx else ""))
            for task in enrollment.get("open_tasks") or []:
                print(f"      open task ({task.get('responsible_party')}): {task.get('instructions') or task.get('id')}")


def _print_payer_profile(r: dict[str, Any]) -> None:
    if r.get("error"):
        print(f"error: {r['error']}")
        return
    rel = r.get("relationship") or {}
    print(f"Query: {r['query']['name']}" + (f" ({r['query']['state']})" if r['query'].get('state') else ""))
    print(f"Source: {(r.get('source') or {}).get('label')}")
    print(f"Payer or line of business: {rel.get('kind')} -- {rel.get('plain')}")
    p = r.get("payer")
    if not p:
        return
    print(f"Matched payer: {p['name']}  payer ID {p['primary_payer_id']}  Stedi {p['stedi_payer_id']}")
    print(f"  Aliases: {', '.join(p['aliases']) or '-'}")
    if p["other_names"]:
        print(f"  Other names: {'; '.join(p['other_names'][:12])}" + (" ..." if len(p['other_names']) > 12 else ""))
    print(f"States: {r['states']['plain']}")
    cov = r["coverage"]
    print(f"Coverage types: {', '.join(cov['types']) or '-'}" + (f"  Programs: {', '.join(cov['programs'])}" if cov['programs'] else ""))
    tx = r["transactions"]
    print(f"Transactions: no enrollment: {', '.join(tx['supported_no_enrollment']) or '-'}; "
          f"enrollment required: {', '.join(tx['enrollment_required']) or '-'}; not supported: {', '.join(tx['not_supported']) or '-'}")
    print(f"Carve-outs ({r.get('carve_out_family') or 'no curated family'}):")
    for cat, v in r["carve_outs"].items():
        who = v.get("vendor") or v.get("managed_by") or ""
        print(f"  - {cat}: {v['status']}" + (f" -- {who}" if who else "") + f" [confidence {v['confidence']}]")
        for ev in v.get("evidence") or []:
            print(f"      source: {ev['url']}")
    live = r.get("live_check")
    if live and live.get("ran"):
        for ind in live.get("indicators") or []:
            print(f"  live lead ({ind['category']}): '{ind['vendor']}' mentioned at {ind['url']}")
        if not live.get("indicators"):
            print("  live check: no vendor mentions found on the payer's site")


async def _lookup(npi: str, payer: str | None, tin: str | None) -> dict[str, Any]:
    async with new_async_client() as client:
        return await lookup_provider_status(client, npi, payer=payer, tin=tin)


async def _batch(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    async with new_async_client() as client:
        return await lookup_batch(client, items)


def _claim_status_cmd(args: argparse.Namespace) -> int:
    """Batch claim status from a CSV/XLSX/PDF; writes an XLSX/CSV export. Prints no PHI."""
    import os
    from datetime import datetime, timezone

    import httpx

    import claim_status as cs
    import claim_status_export as cs_export
    import claim_status_input as cs_input
    import claim_status_store as store
    from clients import stedi as stedi_client

    mock = bool(args.mock)
    if not mock and not stedi_client.is_configured():
        print("error: STEDI_API_KEY is not set (use --mock for a synthetic dry run)", file=sys.stderr)
        return 2
    with open(args.file, "rb") as fh:
        data = fh.read()
    try:
        parsed = cs_input.parse_upload(os.path.basename(args.file), data)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    rows = parsed["rows"]
    if not mock:
        from claim_status_api import guard_rows

        guard_rows(rows, False)
    bad = [r for r in rows if r["errors"]]
    print(f"Read {len(rows)} claim(s) from {os.path.basename(args.file)}; {len(bad)} with input errors (not sent).")
    for r in bad[:25]:
        print(f"  row {r['row']}: " + "; ".join(r["errors"]))
    if parsed.get("needs_review"):
        print("note: PDF input is best-effort - review the parsed rows (e.g. export with --dry-run) before trusting results.")
    if args.dry_run:
        return 0 if not bad else 1

    done = {"n": 0}

    def progress(_res: dict[str, Any]) -> None:
        done["n"] += 1
        if done["n"] % 10 == 0 or done["n"] == len(rows):
            print(f"  checked {done['n']}/{len(rows)}", file=sys.stderr)

    async def _go() -> list[dict[str, Any]]:
        if mock:
            from claim_status_mock import mock_transport

            client = httpx.AsyncClient(transport=mock_transport())
        else:
            client = new_async_client()
        async with client:
            return await cs.run_rows(client, rows, mock=mock, concurrency=args.concurrency, on_result=progress)

    results = asyncio.run(_go())
    summary = cs.summarize(results)
    batch = {"id": store.new_batch_id(), "name": args.name or os.path.basename(args.file),
             "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "mode": "mock" if mock else "live",
             "status": "done", "runs": 1, "rows": rows, "results": results, "summary": summary,
             "progress": {"done": len(results), "total": len(results)}}
    if not args.no_save:
        store.save(batch)
        print(f"Saved batch {batch['id']} (open it in the Claim Status tab).")
    out = args.output
    if out:
        if out.lower().endswith(".csv"):
            payload = cs_export.to_csv(results).encode("utf-8")
        else:
            payload = cs_export.to_xlsx({**store.public_view(batch), "results": results})
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        print(f"Wrote {out}")
    if args.json:
        json.dump({"batch_id": batch["id"], "summary": summary, "results": results}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    t = summary["totals"]
    print(f"\n{t['count']} claims | {t['problems']} with problems | billed {t['billed']:.2f} | paid {t['paid']:.2f} | open {t['open']:.2f}")
    for b in summary["buckets"]:
        print(f"  {b['label']:<28} {b['count']:>4}   billed {b['billed']:>10.2f}   paid {b['paid']:>10.2f}   open {b['open']:>10.2f}")
    probs = [r for r in results if r.get("problem")]
    if probs:
        print("\nProblems (row | account # | payer | status | root cause -> next step):")
        for r in probs[:200]:
            status = "/".join(x for x in (r.get("category"), r.get("status_code")) if x) or r.get("bucket")
            print(f"  {r['row']:>4} | {r.get('patient_account_number') or '-'} | {r.get('payer_name') or r.get('payer_id') or '-'} | {status} | "
                  f"{(r.get('root_cause') or '')[:140]} -> {(r.get('recommended_action') or '')[:140]}")
    return 0


def _normalize_argv(argv: list[str]) -> list[str]:
    """Allow `cli.py <npi>` in addition to explicit subcommands."""
    commands = {"lookup", "batch", "payers", "health", "payer-profile", "claim-status"}
    tokens = [a for a in argv if not a.startswith("-")]
    if not tokens or tokens[0] in commands:
        return argv
    out: list[str] = []
    inserted = False
    for arg in argv:
        if not inserted and not arg.startswith("-"):
            out.append("lookup")
            inserted = True
        out.append(arg)
    return out


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    argv = _normalize_argv(raw)
    parser = argparse.ArgumentParser(
        description="Look up a provider's NPPES, Medicare PECOS, Plan-Net, and Stedi EDI status."
    )
    parser.add_argument("--json", action="store_true", help="Always print raw JSON")
    sub = parser.add_subparsers(dest="command")

    lookup_parser = sub.add_parser("lookup", help="Look up one NPI (default command)")
    lookup_parser.add_argument("npi")
    lookup_parser.add_argument("--payer", help="Optional payer name or ID")
    lookup_parser.add_argument("--tin", help="Optional tax ID for Stedi filters")
    lookup_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Always print raw JSON")

    batch_parser = sub.add_parser("batch", help="Look up a JSON array of {npi, payer?, tin?} objects")
    batch_parser.add_argument("file", help="Path to JSON file, or - for stdin")

    sub.add_parser("payers", help="List supported live FHIR payers and CMS/Stedi sources")
    pp_parser = sub.add_parser("payer-profile", help="Payer vs line of business, states, coverage, and BH/PT/dental carve-outs")
    pp_parser.add_argument("name", help="Payer or plan name, payer ID, or alias")
    pp_parser.add_argument("--state", help="2-letter state, e.g. TN")
    pp_parser.add_argument("--live", action="store_true", help="Also scan the payer's website for vendor mentions (leads only)")
    pp_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Always print raw JSON")
    sub.add_parser("health", help="Show local health information")
    cs_parser = sub.add_parser("claim-status", help="Batch claim status (Stedi 276/277) from a CSV/XLSX/PDF, with root causes")
    cs_parser.add_argument("file", help="CSV or XLSX (template columns), or a CMS-1500 PDF (best-effort)")
    cs_parser.add_argument("-o", "--output", help="Write results to .xlsx (Summary/Problems/All claims) or .csv")
    cs_parser.add_argument("--name", help="Batch name for the history list")
    cs_parser.add_argument("--concurrency", type=int, default=3, help="Parallel Stedi requests (default 3)")
    cs_parser.add_argument("--mock", action="store_true", help="Synthetic mock backend; never calls Stedi")
    cs_parser.add_argument("--dry-run", action="store_true", help="Only parse and validate the file")
    cs_parser.add_argument("--no-save", action="store_true", help="Don't save the batch to local history")
    cs_parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print results as JSON")

    args = parser.parse_args(argv)
    command = args.command

    if command in {None, "lookup"}:
        npi = getattr(args, "npi", None)
        if not npi:
            parser.print_help()
            return 2
        try:
            npi = validate_npi(npi)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        result = asyncio.run(_lookup(npi, getattr(args, "payer", None), getattr(args, "tin", None)))
        _print(result, args.json)
        return 0

    if command == "batch":
        if args.file == "-":
            raw = sys.stdin.read()
        else:
            with open(args.file, encoding="utf-8") as handle:
                raw = handle.read()
        payload = json.loads(raw)
        if isinstance(payload, dict) and "items" in payload:
            payload = payload["items"]
        if not isinstance(payload, list) or not payload:
            print("error: batch file must be a JSON array of {npi, payer?, tin?} objects", file=sys.stderr)
            return 2
        if len(payload) > 50:
            print("error: batch is limited to 50 items", file=sys.stderr)
            return 2
        items = []
        for row in payload:
            try:
                items.append(
                    {
                        "npi": validate_npi(str(row.get("npi"))),
                        "payer": row.get("payer"),
                        "tin": row.get("tin"),
                    }
                )
            except ValueError as exc:
                print(f"error: {exc}", file=sys.stderr)
                return 2
        results = asyncio.run(_batch(items))
        json.dump({"count": len(results), "results": results}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    if command == "claim-status":
        return _claim_status_cmd(args)

    if command == "payer-profile":
        from payer_profile import payer_profile

        async def _pp() -> dict[str, Any]:
            async with new_async_client() as client:
                return await payer_profile(client, args.name, args.state, live=args.live)

        try:
            result = asyncio.run(_pp())
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            json.dump(result, sys.stdout, indent=2)
            sys.stdout.write("\n")
        else:
            _print_payer_profile(result)
        return 0

    if command == "payers":
        json.dump(payers_catalog(), sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    if command == "health":
        from clients.stedi import is_configured

        json.dump(
            {"status": "ok", "service": "provider-status-api", "stedi_configured": is_configured()},
            sys.stdout,
            indent=2,
        )
        sys.stdout.write("\n")
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(None))
