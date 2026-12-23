"""Load emission factors from a published source file into the catalog.

Usage:
  python -m scripts.load_factors --source defra   --file conversion-factors-2024-flat-file.csv --version 2024
  python -m scripts.load_factors --source useeio  --file SupplyChainGHGEmissionFactors_v1.3_NAICS_CO2e_USD2022.csv --version 1.3 --price-basis purchaser
  python -m scripts.load_factors --source generic --file my_normalised_factors.csv --version 2025.1 --source-name MY_SOURCE

Sources are vintage-pinned: a load supersedes an OLDER vintage (earlier year, or
the same year under a lower version) of each matching platform factor, so the
resolver then uses the newest whatever order the files were loaded in. Back-filling
an earlier year supersedes nothing. Refused, with exit 2 and nothing written: a
--version with no defined order (it must be integers joined by '.', '-' or '_',
optionally after a 'v'), a row that cannot be placed against the live factor of
its key (older than, or the same version as, the live one of its year, the live tag
itself included, or a row with no year), and two rows of one factor and year in one
file. Each row skipped is named, with the reason. Only the free, redistributable
sources (DEFRA OGL, EPA/USEEIO public domain) are shipped as adapters; see
app/ef_catalog/registry.py for the licence of each source.
"""
import argparse
import sys
from pathlib import Path

from app.database import SessionLocal
from app.ef_catalog.loaders.base import load_factors
from app.ef_catalog.loaders.defra import parse_defra_flat_csv
from app.ef_catalog.loaders.useeio import parse_useeio_csv
from app.ef_catalog.loaders.generic import parse_generic_csv


_SHOWN = 5      # skip reasons printed in full; the rest are counted


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Load emission factors into the catalog.")
    ap.add_argument("--source", required=True, choices=["defra", "useeio", "generic"])
    ap.add_argument("--file", required=True)
    ap.add_argument("--version", required=True,
                    help="vintage/version tag with a defined order: integers joined by '.', "
                         "'-' or '_', optionally after a 'v' (e.g. 2024, 2024.1, 1.3)")
    ap.add_argument("--source-name", help="catalog source label (default derives from --source)")
    ap.add_argument("--price-basis", default="purchaser", choices=["purchaser", "basic"])
    ap.add_argument("--no-supersede", action="store_true",
                    help="supersede nothing: every vintage already loaded stays live, and the "
                         "resolver takes the newest year (then the row loaded last)")
    args = ap.parse_args(argv)

    data = Path(args.file).read_bytes()
    session = SessionLocal()
    try:
        if args.source == "defra":
            rows = parse_defra_flat_csv(data)
            source_name = args.source_name or "DEFRA_DESNZ"
        elif args.source == "useeio":
            rows = parse_useeio_csv(data, price_basis=args.price_basis)
            source_name = args.source_name or "USEEIO"
        else:
            rows = parse_generic_csv(data)
            source_name = args.source_name or "GENERIC"
        result = load_factors(session, rows, source=source_name, version=args.version,
                              supersede=not args.no_supersede)
    except ValueError as exc:
        print(f"Refusing to load: {exc}", file=sys.stderr)
        return 2
    finally:
        session.close()
    for why in result["skip_reasons"][:_SHOWN]:
        print(f"skipped: {why}")
    if len(result["skip_reasons"]) > _SHOWN:
        print(f"skipped: and {len(result['skip_reasons']) - _SHOWN} more")
    print(f"Loaded {result['added']} factors from {source_name} v{args.version} "
          f"(skipped {result['skipped']}, superseded {result['superseded']} prior).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
