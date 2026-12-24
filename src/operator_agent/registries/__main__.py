"""Command line for the registries.

python -m operator_agent.registries check            validate every entry
python -m operator_agent.registries render           write OFFER.md and RULES.md
python -m operator_agent.registries render --check   fail if either file is out of date
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from operator_agent.registries.loader import RegistryError, load_registries
from operator_agent.registries.render import render_offer, render_rules
from operator_agent.settings import get_settings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m operator_agent.registries")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="validate every entry")
    render = commands.add_parser("render", help="write OFFER.md and RULES.md")
    render.add_argument("--check", action="store_true", help="only report if out of date")
    render.add_argument("--out", type=Path, default=Path("."), help="folder to write into")
    args = parser.parse_args(argv)

    root = get_settings().registries_dir
    try:
        registries = load_registries(root)
    except RegistryError as error:
        print(error, file=sys.stderr)
        return 1

    if args.command == "check":
        print(
            f"{root}: {len(registries.owners)} owners, {len(registries.products)} products, "
            f"{len(registries.agents)} agents. All entries are valid."
        )
        return 0

    documents = {"OFFER.md": render_offer(registries), "RULES.md": render_rules(registries)}
    stale = []
    for name, text in documents.items():
        path = args.out / name
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current == text:
            continue
        stale.append(name)
        if not args.check:
            path.write_text(text, encoding="utf-8")
    if args.check and stale:
        print(f"out of date: {', '.join(stale)}. Run the render command.", file=sys.stderr)
        return 1
    print("up to date" if not stale else f"wrote {', '.join(stale)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
