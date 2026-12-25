"""Operator CLI (works from Termux): python -m garcar_parallel <command> ...

  status                                   settings + today's spend estimate
  search  "<objective>" "<q1>" ["<q2>" ...]  ~$0.001
  extract "<objective>" <url> [<url> ...]   $0.001 per URL
  answer  "<question>" [--effort low|medium|high]
  task    "<input>" "<output description>" [--processor lite|base] [--wait 600]
  result  <run_id> [--wait 600]
  decide  '<state json>' '<questions json>'
  lead    <email> [--name N] [--team T] [--market M]   enrich + fit-score one lead
  monitor create <preset>|--query "<q>"  |  monitor list  |  monitor cancel <id>  |  monitor events <id>
"""
from __future__ import annotations

import argparse
import json
import sys

from . import playbooks
from .client import TaskPending, get_intel


def _print(obj) -> None:
    json.dump(obj, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="garcar_parallel", description="Garcar x Parallel operator CLI")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    s = sub.add_parser("search"); s.add_argument("objective"); s.add_argument("queries", nargs="+")
    s.add_argument("--mode", choices=["turbo", "fast", "basic", "advanced"])
    e = sub.add_parser("extract"); e.add_argument("objective"); e.add_argument("urls", nargs="+")
    a = sub.add_parser("answer"); a.add_argument("question"); a.add_argument("--effort", choices=["low", "medium", "high"])
    t = sub.add_parser("task"); t.add_argument("input"); t.add_argument("output"); t.add_argument("--processor")
    t.add_argument("--wait", type=int, default=0)
    r = sub.add_parser("result"); r.add_argument("run_id"); r.add_argument("--wait", type=int, default=600)
    d = sub.add_parser("decide"); d.add_argument("state"); d.add_argument("questions")
    ld = sub.add_parser("lead"); ld.add_argument("email"); ld.add_argument("--name"); ld.add_argument("--team")
    ld.add_argument("--market"); ld.add_argument("--wait", type=int, default=300)
    m = sub.add_parser("monitor"); m.add_argument("action", choices=["create", "list", "cancel", "events"])
    m.add_argument("target", nargs="?"); m.add_argument("--query")
    args = p.parse_args(argv)
    intel = get_intel()

    if args.cmd == "status":
        _print(intel.status())
    elif args.cmd == "search":
        _print(intel.search(args.objective, args.queries, mode=args.mode))
    elif args.cmd == "extract":
        _print(intel.extract(args.urls, args.objective))
    elif args.cmd == "answer":
        _print(intel.answer(args.question, effort=args.effort))
    elif args.cmd == "task":
        run = intel.create_task(args.input, args.output, processor=args.processor, webhook=False)
        if args.wait:
            try:
                run = intel.task_result(run["run_id"], wait_seconds=args.wait)
            except TaskPending:
                pass
        _print(run)
    elif args.cmd == "result":
        _print(intel.task_result(args.run_id, wait_seconds=args.wait))
    elif args.cmd == "decide":
        _print(intel.decide(json.loads(args.state), json.loads(args.questions)))
    elif args.cmd == "lead":
        data = playbooks.lead_input(email=args.email, name=args.name, team_name=args.team, market=args.market)
        fit = intel.decide(playbooks.lead_state(data), playbooks.lead_fit_questions())
        run = intel.create_task(data, playbooks.LEAD_ENRICHMENT_SCHEMA, webhook=False, metadata={"kind": "lead_cli"})
        try:
            result = intel.task_result(run["run_id"], wait_seconds=args.wait)
        except TaskPending:
            result = run | {"note": "still running; use: result " + run["run_id"]}
        _print({"fit": fit, "enrichment": result})
    elif args.cmd == "monitor":
        if args.action == "list":
            _print(intel.list_monitors())
        elif args.action == "cancel":
            _print(intel.cancel_monitor(args.target))
        elif args.action == "events":
            _print(intel.monitor_events(args.target))
        else:
            if args.query:
                _print(intel.create_monitor(args.query))
            else:
                preset = playbooks.MONITOR_PRESETS.get(args.target or "")
                if not preset:
                    p.error(f"choose a preset {sorted(playbooks.MONITOR_PRESETS)} or pass --query")
                _print(intel.create_monitor(preset["query"], frequency=preset["frequency"],
                                            processor=preset["processor"], location=preset.get("location"),
                                            metadata={"preset": args.target}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
