# SPDX-License-Identifier: AGPL-3.0-only
"""Command line: python -m niisa_ref <command> ...

  generate --preset tiny|standard|deep_wide --out DIR [--cells N] [--seed S]
  export DIR [--out OUT]
  describe DIR
  validate DIR
  read DIR --cube Finance Dim=Element ... [--explain]
  serve DIR [--log FILE]   (MCP server on stdio for agents)
  usage-report [TRANSCRIPT] [--call-log FILE] [--last N] [--hook]
"""

from __future__ import annotations

import argparse
import json
import sys
from decimal import Decimal

from .data import load_evaluator, load_model_dir
from .errors import NiisaError
from .generator import PRESETS, generate
from .model import Model


def _json(obj) -> str:
    return json.dumps(obj, indent=2, default=lambda o: str(o) if isinstance(o, Decimal) else repr(o))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="niisa_ref", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    gen = sub.add_parser("generate", help="Generate a synthetic reference finance model and data.")
    gen.add_argument("--preset", choices=list(PRESETS), default="tiny")
    gen.add_argument("--out", required=True)
    gen.add_argument("--cells", type=int, help="Override the preset's input cell count.")
    gen.add_argument("--seed", type=int, default=7)

    exp = sub.add_parser("export", help="Export a model directory for the Rust engine (writes DIR/engine).")
    exp.add_argument("model_dir")
    exp.add_argument("--out")

    desc = sub.add_parser("describe", help="Summarise a model's dimensions, cubes and rules.")
    desc.add_argument("model_dir")

    val = sub.add_parser("validate", help="Load the model and data and run every definition and data check.")
    val.add_argument("model_dir")

    read = sub.add_parser("read", help="Read one cell with the reference evaluator (small models only).")
    read.add_argument("model_dir")
    read.add_argument("--cube", default="Finance")
    read.add_argument("coords", nargs="+", help="Dimension=Element pairs, one per dimension.")
    read.add_argument("--explain", action="store_true")

    srv = sub.add_parser("serve", help="Run the Stage 1 agent API as an MCP server on stdio (small models only).")
    srv.add_argument("model_dir")
    srv.add_argument("--log", help="Append one JSON line per tool call (time, tool, server ms, sizes); default $NIISA_CALL_LOG.")

    sub.add_parser("usage-report", help="Per-prompt time and tokens for a session that used the niisa tools.", add_help=False)

    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "usage-report":
        from .usage_report import main as report

        return report(argv[1:])
    args = parser.parse_args(argv)
    if args.command == "serve":
        from .mcp_server import serve

        serve(args.model_dir, args.log)
        return 0
    try:
        if args.command == "generate":
            print(_json(generate(args.preset, args.out, cells=args.cells, seed=args.seed, progress=True)))
        elif args.command == "export":
            from .export import export_dir

            print(export_dir(args.model_dir, args.out))
        elif args.command == "describe":
            print(_json(Model.load(args.model_dir).describe()))
        elif args.command == "validate":
            model, data = load_model_dir(args.model_dir)
            counts = {cube: len(cells) for cube, cells in data.items()}
            print(_json({"model": model.name, "status": "ok", "input_cells": counts,
                         "rules": {c.name: len(c.rules) for c in model.cubes.values()}}))
        elif args.command == "read":
            names = dict(pair.split("=", 1) for pair in args.coords)
            evaluator = load_evaluator(args.model_dir)
            if args.explain:
                print(_json(evaluator.explain(args.cube, names)))
            else:
                print(_json({"cell": names, "value": evaluator.read(args.cube, names)}))
    except NiisaError as exc:
        print(_json(exc.to_dict()), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
