"""`paper-trends resolve "DAC"`: what would this acronym or name fetch?"""

from __future__ import annotations

import sys

from .fetch import default_fetch_years, resolve_venue
from .openalex import OpenAlex


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="paper-trends resolve", description="Resolve an acronym or name to a fetchable conference.")
    p.add_argument("text", nargs="+")
    args = p.parse_args(argv)
    years = default_fetch_years()
    r = resolve_venue(OpenAlex(), " ".join(args.text), years=years)
    if not r:
        print("could not identify this conference reliably; try its full name, or pass a known --doi-prefix to fetch", file=sys.stderr)
        return 1
    print(f"name:         {r['name']}")
    print(f"doi prefixes: {' '.join(r['doi_prefixes']) or '(none inferred)'}")
    print(f"sources:      {len(r['source_ids'])}")
    print(f"papers:       ~{r['n_papers']:,} ({years[0]}-{years[1]})")
    if r["ambiguous"]:
        print("ambiguous:    the prefix is shared by several venues: " + "; ".join(f"{n} ({s:.0%})" for n, s in r["candidates"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
