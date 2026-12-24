# SPDX-License-Identifier: AGPL-3.0-only
"""Per-prompt usage report for agent sessions that call the niisa MCP tools.

Joins a Claude Code session transcript (one JSON record per line, with every prompt, model
request, token usage and tool call, timestamped) with the server's call log (NIISA_CALL_LOG),
and reports for each prompt: wall time, model requests, tokens, niisa calls with their round
trip time and the part spent in the server, and other tool calls.

  python -m niisa_ref usage-report [TRANSCRIPT] [--call-log FILE] [--last N]
  python -m niisa_ref usage-report --hook   (Stop hook: reads the hook's JSON on stdin)
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

PROJECTS = Path.home() / ".claude" / "projects"
TOOL_PREFIXES = ("mcp__niisa__", "mcp__molap__")  # current server name, and the old one in older transcripts


def _ts(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def _is_prompt(r: dict) -> bool:
    if r.get("type") != "user" or r.get("isMeta") or r.get("toolUseResult") is not None:
        return False
    content = (r.get("message") or {}).get("content")
    if isinstance(content, str):
        return not content.lstrip().startswith("<")  # skip command and system wrappers
    return isinstance(content, list) and any(isinstance(x, dict) and x.get("type") == "text" for x in content) and not any(
        isinstance(x, dict) and x.get("type") == "tool_result" for x in content)


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(x.get("text", "") for x in content if isinstance(x, dict))
    return ""


@dataclass
class Turn:
    prompt: str
    start: float
    end: float = 0.0
    usage: Dict[str, dict] = field(default_factory=dict)  # requestId -> usage (last record wins)
    calls: Dict[str, dict] = field(default_factory=dict)  # tool_use id -> {name, start, end, chars}
    server_ms: float = 0.0
    server_calls: int = 0

    def tokens(self, key: str) -> int:
        return sum(int(u.get(key) or 0) for u in self.usage.values())

    @property
    def niisa(self) -> List[dict]:
        return [c for c in self.calls.values() if c["name"].startswith(TOOL_PREFIXES)]

    def row(self) -> dict:
        niisa = self.niisa
        trips = sum(c["end"] - c["start"] for c in niisa if c.get("end"))
        tools = sum(c["end"] - c["start"] for c in self.calls.values() if c.get("end"))
        wall = max(self.end - self.start, 0.0)
        return {
            "prompt": self.prompt,
            "wall_s": round(wall, 1),
            "model_s": round(max(wall - tools, 0.0), 1),
            "model_requests": len(self.usage),
            "input_tokens": self.tokens("input_tokens"),
            "cache_write_tokens": self.tokens("cache_creation_input_tokens"),
            "cache_read_tokens": self.tokens("cache_read_input_tokens"),
            "output_tokens": self.tokens("output_tokens"),
            "niisa_calls": len(niisa),
            "niisa_round_trip_s": round(trips, 2),
            "niisa_server_ms": round(self.server_ms, 1) if self.server_calls else None,
            "niisa_result_tokens_est": sum(c.get("chars", 0) for c in niisa) // 4,
            "other_tool_calls": len(self.calls) - len(niisa),
        }


def turns(transcript: Path, call_log: Optional[Path] = None) -> List[Turn]:
    out: List[Turn] = []
    with open(transcript) as handle:
        for line in handle:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "timestamp" not in r:
                continue
            ts = _ts(r["timestamp"])
            if _is_prompt(r):
                out.append(Turn(" ".join(_text(r["message"]["content"]).split())[:60], ts, ts))
                continue
            if not out:
                continue
            t = out[-1]
            message = r.get("message") or {}
            if r.get("type") == "assistant":
                t.end = max(t.end, ts)
                if message.get("usage") and r.get("requestId"):
                    t.usage[r["requestId"]] = message["usage"]
                for block in message.get("content") or []:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        t.calls.setdefault(block["id"], {"name": block.get("name", ""), "start": ts})
            elif r.get("type") == "user" and isinstance(message.get("content"), list):
                for block in message["content"]:
                    if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in t.calls:
                        call = t.calls[block["tool_use_id"]]
                        call["end"] = ts
                        call["chars"] = len(_text(block.get("content")))
                        t.end = max(t.end, ts)
    if call_log and call_log.exists():
        records = [json.loads(line) for line in open(call_log) if line.strip()]
        for t in out:
            for rec in records:
                if t.start <= rec["ts"] <= t.end + 1:
                    t.server_ms += rec["server_ms"]
                    t.server_calls += 1
    return out


def latest_transcript() -> Optional[Path]:
    """The most recently modified session transcript that called a niisa tool."""
    for path in sorted(PROJECTS.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
        with open(path) as handle:
            if any(p in line for line in handle for p in TOOL_PREFIXES):
                return path
    return None


def _n(x: int) -> str:
    return f"{x:,}"


def table(rows: List[dict]) -> str:
    head = ("| Prompt | Wall s | Model s | Requests | Tokens in (new / cache write / cache read) | Out | "
            "niisa calls | niisa round trip s | server ms | niisa result tok (est) | Other tools |")
    lines = [head, "|" + "---|" * (head.count("|") - 1)]
    for r in rows:
        server = "" if r["niisa_server_ms"] is None else f"{r['niisa_server_ms']:.0f}"
        lines.append(f"| {r['prompt']} | {r['wall_s']} | {r['model_s']} | {r['model_requests']} | "
                     f"{_n(r['input_tokens'])} / {_n(r['cache_write_tokens'])} / {_n(r['cache_read_tokens'])} | "
                     f"{_n(r['output_tokens'])} | {r['niisa_calls']} | {r['niisa_round_trip_s']} | {server} | "
                     f"{_n(r['niisa_result_tokens_est'])} | {r['other_tool_calls']} |")
    return "\n".join(lines)


def one_line(r: dict) -> str:
    server = "" if r["niisa_server_ms"] is None else f", {r['niisa_server_ms']:.0f} ms in server"
    total_in = r["input_tokens"] + r["cache_write_tokens"] + r["cache_read_tokens"]
    return (f"niisa turn: {r['wall_s']} s wall ({r['model_s']} s model), {r['model_requests']} model requests, "
            f"{_n(total_in)} tokens in ({_n(r['cache_read_tokens'])} cached), {_n(r['output_tokens'])} out; "
            f"{r['niisa_calls']} niisa calls, {r['niisa_round_trip_s']} s round trip{server}; {r['other_tool_calls']} other tools")


def main(argv: List[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="niisa_ref usage-report", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("transcript", nargs="?", help="Session transcript (default: latest one that used niisa).")
    parser.add_argument("--call-log", help="Server call log (default: $NIISA_CALL_LOG).")
    parser.add_argument("--last", type=int, help="Only the last N prompts.")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--hook", action="store_true", help="Run as a Claude Code Stop hook.")
    args = parser.parse_args(argv)
    import os

    call_log = Path(args.call_log or os.environ.get("NIISA_CALL_LOG", "")) if (args.call_log or os.environ.get("NIISA_CALL_LOG")) else None
    if args.hook:
        try:
            event = json.load(sys.stdin)
            ts = turns(Path(event["transcript_path"]), call_log)
        except Exception:  # noqa: BLE001 - a report must never block the session
            return 0
        if ts and ts[-1].niisa:
            print(json.dumps({"systemMessage": one_line(ts[-1].row())}))
        return 0
    path = Path(args.transcript) if args.transcript else latest_transcript()
    if path is None or not path.exists():
        print("No session transcript with niisa calls found.", file=sys.stderr)
        return 1
    rows = [t.row() for t in turns(path, call_log)]
    rows = rows[-args.last:] if args.last else rows
    if args.json:
        print(json.dumps(rows, indent=2))
    else:
        print(f"Session: {path.name}\n")
        print(table(rows))
        niisa = [r for r in rows if r["niisa_calls"]]
        if niisa:
            print(f"\nPrompts that used niisa: {len(niisa)}; wall {sum(r['wall_s'] for r in niisa):.0f} s, "
                  f"of which niisa round trips {sum(r['niisa_round_trip_s'] for r in niisa):.1f} s; "
                  f"{sum(r['niisa_calls'] for r in niisa)} niisa calls; "
                  f"{_n(sum(r['output_tokens'] for r in niisa))} output tokens.")
    return 0
