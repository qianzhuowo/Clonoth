"""Delete dead letters an adapter's outbound queue took over from other channels.

Before the SDK checked outbound ownership at enqueue time, every adapter put every
``outbound_message`` of the shared event stream into its own queue, so the QQ queue
holds dead letters for web/test conversations (``send_to_channel missing target``).
This removes exactly those: ``status='dead_letter'`` rows the adapter does not own,
judged by the same rule the router now applies before enqueueing
(``clonoth_sdk.event_router.owns_outbound``). Owned dead letters, pending and sent
rows are never touched. Safe while the adapter runs (it never reads foreign rows).

Usage:
    python scripts/prune_foreign_outbound.py --store data/clonoth_sdk_outbound_qq_group.sqlite3 \
        --prefix qq_group --extra-prefix qq_private [--check]

``--check`` lists what would be deleted and changes nothing.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from clonoth_sdk.config import BotConfig  # noqa: E402
from clonoth_sdk.event_router import owns_outbound  # noqa: E402


def foreign_dead_letters(conn: sqlite3.Connection, config: BotConfig) -> list[tuple[str, int, str, str]]:
    rows = conn.execute(
        "SELECT key, seq, delivery_json, last_error FROM outbound WHERE status='dead_letter' ORDER BY seq"
    ).fetchall()
    foreign = []
    for key, seq, delivery_json, last_error in rows:
        delivery = json.loads(delivery_json or "{}")
        if not owns_outbound(delivery, config):
            foreign.append((key, seq, str(delivery.get("conversation_key") or ""), last_error or ""))
    return foreign


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--store", required=True, type=Path, help="adapter outbound sqlite")
    parser.add_argument("--prefix", required=True, help="adapter conversation_key_prefix, e.g. qq_group")
    parser.add_argument("--extra-prefix", action="append", default=[], help="extra prefix (repeatable)")
    parser.add_argument("--check", action="store_true", help="only list, do not delete")
    args = parser.parse_args(argv)
    if not args.store.is_file():
        print(f"no such store: {args.store}", file=sys.stderr)
        return 2
    config = BotConfig(base_url="", entry_node_id="", conversation_key_prefix=args.prefix,
                       extra_conversation_key_prefixes=args.extra_prefix)
    with sqlite3.connect(args.store, timeout=30) as conn:
        foreign = foreign_dead_letters(conn, config)
        for _key, seq, conv_key, error in foreign:
            print(f"seq={seq} conversation_key={conv_key or '<empty>'} error={error[:80]}")
        if args.check:
            print(f"would delete {len(foreign)} foreign dead letter(s); nothing changed (--check)")
            return 0
        conn.executemany("DELETE FROM outbound WHERE key=? AND status='dead_letter'", [(row[0],) for row in foreign])
    print(f"deleted {len(foreign)} foreign dead letter(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
