#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Capture observed timesheet tokens locally. Run with python3 scripts/tokens.py.

Pi, pig and omp use message.usage input/output/cacheRead/cacheWrite. Claude uses
message.usage input_tokens/output_tokens/cache_*_input_tokens. Only the user
turns that invoke the timesheet binary are counted: a turn runs from one user
prompt to the next, so unrelated work in the same session is left out. A turn
is credited to the day it logged (its --date), else to the day it ran.
Runtime-prefixed CSV rows are refreshed, not appended twice. No transcript text
leaves the reader. These are observed turn totals, not isolated judgment cost.
"""

import argparse
import csv
from datetime import date
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from typing import Final, TypeAlias, TypedDict

SKILL_MARKER: Final = re.compile(
    r'(?:^|[;&|\n])\s*["\']?(?:[^\n"\']*/timesheet|timesheet|\$TS_BINARY)["\']?\s+'
    r"(?:log|submit|next|collect|draft|run|record|status|agent-submit)\b"
)
LOGGED_DATE: Final = re.compile(r"--date(?:=|\s+)[\"']?(\d{4}-\d{2}-\d{2})\b")
FIELDS: Final = ("date", "session_id", "input_tokens", "output_tokens", "cache_tokens", "total_tokens")
REPO: Final = Path(__file__).resolve().parents[1]
JSONValue: TypeAlias = None | bool | int | float | str | list["JSONValue"] | dict[str, "JSONValue"]
USAGE_KEYS: Final = (
    "input_tokens", "input", "output_tokens", "output",
    "cache_creation_input_tokens", "cache_read_input_tokens", "cacheRead", "cacheWrite",
)


class TokenRow(TypedDict):
    date: str
    session_id: str
    input_tokens: str
    output_tokens: str
    cache_tokens: str
    total_tokens: str


def collect_invocations(record: JSONValue, out: list[str]) -> None:
    """Append every command string in record that invokes the timesheet binary."""
    if isinstance(record, list):
        for item in record:
            collect_invocations(item, out)
        return
    if not isinstance(record, dict):
        return
    command = record.get("command")
    if isinstance(command, str) and SKILL_MARKER.search(command):
        out.append(command)
    for value in record.values():
        if isinstance(value, (dict, list)):
            collect_invocations(value, out)


def logged_dates(commands: list[str]) -> list[str]:
    """The valid explicit --date values a turn's timesheet commands logged."""
    dates = set()
    for command in commands:
        for value in LOGGED_DATE.findall(command):
            try:
                dates.add(date.fromisoformat(value).isoformat())
            except ValueError:
                continue
    return sorted(dates)


def is_prompt(record: dict[str, JSONValue], message: dict[str, JSONValue]) -> bool:
    """A user prompt starts a turn; tool results and subagent prompts do not."""
    if message.get("role") != "user" or record.get("isSidechain") is True:
        return False
    content = message.get("content")
    if isinstance(content, str):
        return bool(content.strip())
    if not isinstance(content, list) or not content:
        return False
    return not any(
        isinstance(item, dict) and item.get("type") == "tool_result" for item in content
    )


def scan_session(path: Path) -> dict[str, list[int]]:
    """Usage per logged day, summed over the turns that invoke the timesheet binary.

    A turn whose commands carry an explicit --date is credited to those dates,
    split evenly with the remainder on the earliest; otherwise to the day each
    usage record was written.
    """
    per_day: dict[str, list[int]] = {}
    turn: dict[str, list[int]] = {}
    commands: list[str] = []

    def add(day: str, values: list[int]) -> None:
        agg = per_day.setdefault(day, [0, 0, 0])
        for index, value in enumerate(values):
            agg[index] += value

    def close_turn() -> None:
        if not commands:
            return
        dates = logged_dates(commands)
        if not dates:
            for day, values in turn.items():
                add(day, values)
            return
        totals = [sum(values[index] for values in turn.values()) for index in range(3)]
        if not any(totals):
            return
        shares = [divmod(total, len(dates)) for total in totals]
        for position, day in enumerate(dates):
            add(day, [base + (position < rest) for base, rest in shares])

    session_date = None
    with path.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                record: JSONValue = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(record, dict):
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                message = {}
            if is_prompt(record, message):
                close_turn()
                turn, commands = {}, []
            collect_invocations(message.get("content", []), commands)
            ts = record.get("timestamp")
            try:
                day = (
                    date.fromisoformat(ts[:10]).isoformat()
                    if isinstance(ts, str)
                    else session_date
                )
            except ValueError:
                continue
            session_date = session_date or day
            usage = message.get("usage", record.get("usage"))
            if not day or not isinstance(usage, dict) or not usage:
                continue
            if not any(key in usage for key in USAGE_KEYS):
                continue
            counts = [usage.get(key, 0) for key in USAGE_KEYS]
            if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in counts):
                continue
            tokens = {k: v for k, v in usage.items() if isinstance(v, int) and not isinstance(v, bool)}
            values = [
                tokens.get("input_tokens", tokens.get("input", 0)),
                tokens.get("output_tokens", tokens.get("output", 0)),
                sum(tokens.get(key, 0) for key in USAGE_KEYS[4:]),
            ]
            agg = turn.setdefault(day, [0, 0, 0])
            for index, value in enumerate(values):
                agg[index] += value
    close_turn()
    return per_day


def expand_home(path: str) -> Path:
    if path == "~":
        return Path.home()
    return Path.home() / path[2:] if path.startswith("~/") else Path(path)


def pig_session_roots(override: str | None) -> list[Path]:
    if override:
        return [expand_home(override)]
    if os.environ.get("PIG_USE_PI_DIRS") == "1":
        agent = expand_home(
            os.environ.get("PI_CODING_AGENT_DIR") or str(Path.home() / ".pi/agent")
        )
    else:
        root = Path.home() / ".pig"
        if xdg := os.environ.get("XDG_CONFIG_HOME"):
            root = expand_home(xdg) / "pig"
        if home := os.environ.get("PIG_HOME"):
            root = expand_home(home)
        agent = (
            expand_home(os.environ["PIG_CODING_AGENT_DIR"])
            if os.environ.get("PIG_CODING_AGENT_DIR")
            else root / "agent"
        )
    return [agent / "sessions", Path.home() / ".config/pig/agent/sessions"]


def read_skips(path: Path, extra: list[str]) -> set[str]:
    """Session ids to leave out: one per line in path (# comments), plus extra."""
    skipped = set(extra)
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            entry = line.split("#", 1)[0].strip()
            if entry:
                skipped.add(entry)
    return skipped


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--claude-dir", default=str(Path.home() / ".claude"))
    parser.add_argument(
        "--pi-dir",
        default=str(
            expand_home(
                os.environ.get("PI_CODING_AGENT_DIR") or str(Path.home() / ".pi/agent")
            )
            / "sessions"
        ),
    )
    parser.add_argument(
        "--pig-dir",
        help="override pig environment/default stores and the legacy fallback",
    )
    parser.add_argument(
        "--omp-dir",
        default=str(Path.home() / ".omp/agent/sessions"),
        help="omp session store",
    )
    parser.add_argument("--out", default=str(REPO / "benchmarks/tokens.csv"))
    parser.add_argument(
        "--rows", choices=("newest", "all", "none"), default="newest",
        help="session-day rows to print: newest (default), all, or none",
    )
    parser.add_argument(
        "--skip-session", action="append", default=[], metavar="ID",
        help="leave out a session: transcript name or <runtime>:<name>; repeatable",
    )
    parser.add_argument(
        "--skip-file",
        help="file of session ids to leave out on every run "
        "(default: tokens.skip beside --out)",
    )
    args = parser.parse_args()
    out_path = Path(args.out)
    skipped = read_skips(
        Path(args.skip_file) if args.skip_file else out_path.with_suffix(".skip"),
        args.skip_session,
    )
    sources = [
        ("claude", Path(args.claude_dir) / "projects"),
        ("pi", Path(args.pi_dir)),
        ("omp", Path(args.omp_dir)),
    ]
    sources.extend(
        ("pig", root)
        for root in dict.fromkeys(
            root.resolve() for root in pig_session_roots(args.pig_dir)
        )
    )
    transcripts: dict[Path, tuple[Path, set[str]]] = {}
    for runtime, root in sources:
        for path in sorted(root.glob("**/*.jsonl")):
            transcripts.setdefault(path.resolve(), (path, set()))[1].add(runtime)
    rows: dict[tuple[str, str], TokenRow] = {}
    if out_path.exists():
        with out_path.open(newline="", encoding="utf-8") as stream:
            for row in csv.DictReader(stream):
                rows[row["date"], row["session_id"]] = TokenRow(
                    date=row["date"],
                    session_id=row["session_id"],
                    input_tokens=row["input_tokens"],
                    output_tokens=row["output_tokens"],
                    cache_tokens=row["cache_tokens"],
                    total_tokens=row["total_tokens"],
                )

    def is_skipped(session_id: str) -> bool:
        if session_id.startswith("timesheet-auto:"):
            return False
        return session_id in skipped or session_id.split(":", 1)[-1] in skipped

    stale = [key for key in rows if is_skipped(key[1])]
    for key in stale:
        del rows[key]
    captured, removed = 0, len(stale)
    for path, runtimes in transcripts.values():
        runtime = (
            "+".join(sorted(runtimes)) + "-shared"
            if len(runtimes) > 1
            else next(iter(runtimes))
        )
        shared = f"pi+pig-shared:{path.stem}"
        if runtimes <= {"pi", "pig"} and any(key[1] == shared for key in rows):
            runtime = "pi+pig-shared"
        session_id = f"{runtime}:{path.stem}"
        own = {f"{producer}:{path.stem}" for producer in runtimes} | {session_id}
        if path.stem in skipped or own & skipped:
            continue
        try:
            days = scan_session(path)
        except OSError:
            print("tokens.py: unreadable transcript skipped", file=sys.stderr)
            continue
        for key in [key for key in rows if key[1] in own]:
            del rows[key]
        for day, values in days.items():
            rows[day, session_id] = TokenRow(
                date=day,
                session_id=session_id,
                input_tokens=str(values[0]),
                output_tokens=str(values[1]),
                cache_tokens=str(values[2]),
                total_tokens=str(sum(values)),
            )
            captured += 1
    if not captured and not removed:
        print("tokens.py: usage unavailable; no matching sessions with valid usage")
        return 0
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", newline="", encoding="utf-8", dir=out_path.parent, delete=False
        ) as stream:
            temporary = Path(stream.name)
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows[key] for key in sorted(rows))
        os.replace(temporary, out_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    print(f"tokens.py: refreshed {captured} observed session-day row(s) in {out_path}")
    if removed:
        print(f"tokens.py: removed {removed} row(s) of skipped session(s)")
    ordered = [rows[key] for key in sorted(rows)]
    if args.rows == "newest":
        ordered = ordered[-1:]
    elif args.rows == "none":
        ordered = []
    for row in ordered:
        print(
            f"tokens.py: {row['session_id']} {row['date']} total={row['total_tokens']}"
        )
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, csv.Error, KeyError) as error:
        print(
            f"tokens.py: capture unavailable ({type(error).__name__})", file=sys.stderr
        )
        sys.exit(1)
