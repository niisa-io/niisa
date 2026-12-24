# SPDX-License-Identifier: AGPL-3.0-only
"""Extract the Stage 1 eval agents' MOLAP tool calls from their Claude Code transcripts.

The eval call logs (calls.jsonl) record each executed call's tool, time and request size, but not
its arguments. The arguments live in the transcripts of the agents that ran the tasks, as Bash
commands such as
  scripts/ev call RUN TOOL '{json}'      or      scripts/ev call RUN TOOL - <<'JSON' ... JSON
Transcripts also hold commands that failed or were retried, so the parsed calls are aligned with
each run's calls.jsonl (same tool, same request size, in order) and only calls that ran are kept.

Arguments the agent built with a script (python -c, a file written by python) are not
reconstructed: the extractor does not run transcript code. Such calls are reported and written
with "args": null, to be filled in by hand with "hand_filled": true.

Runs logged since the call log records arguments need no transcript: they are taken straight
from calls.jsonl (pass --runs without a transcript directory).

  python scripts/extract_eval_calls.py [TRANSCRIPT_DIR] --runs RUNS_DIR... -o tests/data/eval_calls.json
"""

import argparse
import glob
import json
import os
import re
import shlex
import sys

HEREDOC = re.compile(r"<<-?\s*'?(\w+)'?([^\n]*)\n(.*?)\n\1(?=\n|$)", re.S)


def calls_in(command):
    """(run, tool, raw request text or None) for each eval call in one Bash command, in order."""
    docs = []

    def stash(m):
        docs.append(m.group(3) + "\n")  # the shell feeds the heredoc with its final newline
        return f"<< HEREDOC{len(docs) - 1} {m.group(2)}\n"

    body = HEREDOC.sub(stash, command)
    lex = shlex.shlex(body, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return []
    tokens = unroll_loops(tokens)
    env = {}
    out = []
    for i, t in enumerate(tokens):
        m = re.fullmatch(r"([A-Za-z_]\w*)=(.*)", t, re.S)
        if m:
            env[m.group(1)] = None if "$(" in m.group(2) or "`" in m.group(2) else m.group(2)
            continue
        if t != "scripts/ev" or tokens[i + 1:i + 2] != ["call"] or len(tokens) < i + 4 or "-molap-" not in tokens[i + 2]:
            continue
        run, tool = tokens[i + 2], tokens[i + 3]
        nxt = tokens[i + 4] if len(tokens) > i + 4 else None
        if nxt is None or nxt in {";", "&&", "||", "|", ">", ">>"}:
            raw = "{}"
        elif nxt == "-":
            after = tokens[i + 5:i + 7]
            raw = docs[int(after[1][7:])] if len(after) == 2 and after[0] == "<<" and after[1].startswith("HEREDOC") else None
        else:
            raw = nxt
            for name in re.findall(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))", nxt):
                name = name[0] or name[1]
                value = env.get(name)
                if value is None:
                    raw = None
                    break
                raw = re.sub(r"\$(?:\{" + name + r"\}|" + name + r"\b)", lambda _: value, raw)
        out.append((run, tool, raw))
    return out


def unroll_loops(tokens):
    """for VAR in WORDS; do BODY; done  ->  VAR=WORD ; BODY ;  once per word (no nesting)."""
    out, i = [], 0
    while i < len(tokens):
        if tokens[i] == "for" and i + 2 < len(tokens) and tokens[i + 2] == "in" and "do" in tokens[i:] and "done" in tokens[i:]:
            var, j = tokens[i + 1], i + 3
            words = []
            while tokens[j] not in {";", "do"}:
                words.append(tokens[j])
                j += 1
            start = tokens.index("do", j) + 1
            end = tokens.index("done", start)
            for w in words:
                out += [f"{var}={w}", ";"] + tokens[start:end] + [";"]
            i = end + 1
        else:
            out.append(tokens[i])
            i += 1
    return out


def logged_calls(runs_dirs, run):
    for d in runs_dirs:
        path = os.path.join(d, run, "calls.jsonl")
        if os.path.exists(path):
            rows = [json.loads(line) for line in open(path)]
            task = json.load(open(os.path.join(d, run, "config.json")))["task"]
            return [r for r in rows if r["tool"] not in {"(tools)", "submit_answer"}], task
    return None, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("transcripts", nargs="?")
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("-o", "--out", required=True)
    a = ap.parse_args()
    sequences, problems = [], 0
    if not a.transcripts:
        for d in a.runs:
            for log_path in sorted(glob.glob(os.path.join(d, "*-molap-*", "calls.jsonl"))):
                run = os.path.basename(os.path.dirname(log_path))
                log, task = logged_calls(a.runs, run)
                if not all("args" in r or "raw" in r for r in log):
                    print(f"{run}: logged before arguments were recorded; needs its transcript", file=sys.stderr)
                    continue
                calls = [{"tool": r["tool"], "args": r["args"] if "args" in r else {"__raw__": r["raw"]},
                          "request_bytes": r["request_bytes"]} for r in log]
                sequences.append({"run": run, "task": task, "transcript": None, "calls": calls})
    for path in sorted(glob.glob(os.path.join(a.transcripts, "*.jsonl"))) if a.transcripts else []:
        by_run = {}
        for line in open(path):
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if m.get("type") != "assistant":
                continue
            for c in m.get("message", {}).get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use" and c.get("name") == "Bash":
                    for run, tool, raw in calls_in(c["input"].get("command", "")):
                        if tool != "submit_answer":
                            by_run.setdefault(run, []).append((tool, raw))
        for run, parsed in by_run.items():
            log, task = logged_calls(a.runs, run)
            if log is None:
                print(f"{run}: no calls.jsonl, skipped", file=sys.stderr)
                continue
            calls, j = [], 0
            for entry in log:
                # The next parsed call of this tool whose text has the logged size (or unknown text).
                # An exact size match wins over a call whose text a script built (size unknown).
                exact = (k for k in range(j, len(parsed)) if parsed[k][0] == entry["tool"]
                         and parsed[k][1] is not None and len(parsed[k][1]) == entry["request_bytes"])
                unknown = (k for k in range(j, len(parsed)) if parsed[k][0] == entry["tool"] and parsed[k][1] is None)
                k = next(exact, None)
                if k is None:
                    k = next(unknown, None)
                if k is None:
                    print(f"{run}: logged {entry['tool']} ({entry['request_bytes']} bytes) not found in the transcript", file=sys.stderr)
                    calls.append({"tool": entry["tool"], "args": None, "request_bytes": entry["request_bytes"]})
                    problems += 1
                    continue
                tool, raw = parsed[k]
                j = k + 1
                args = None
                if raw is not None:
                    try:
                        args = json.loads(raw)
                    except ValueError:
                        args = None
                    if not isinstance(args, dict):
                        args = {"__raw__": raw}  # the agent sent text that is not a JSON object
                if args is None:
                    print(f"{run}: {tool} ({entry['request_bytes']} bytes) built by a script; fill in by hand", file=sys.stderr)
                    problems += 1
                calls.append({"tool": tool, "args": args, "request_bytes": entry["request_bytes"]})
            sequences.append({"run": run, "task": task, "transcript": os.path.basename(path), "calls": calls})
    with open(a.out, "w") as f:
        json.dump(sequences, f, indent=1)
    total = sum(len(s["calls"]) for s in sequences)
    print(f"{len(sequences)} runs, {total} calls, {problems} to fill by hand -> {a.out}", file=sys.stderr)


if __name__ == "__main__":
    main()
