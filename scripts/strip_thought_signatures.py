"""Strip thought signatures from stored sessions (the same code the engine runs
after a provider rejects a signature).

    python scripts/strip_thought_signatures.py <session_id> [<session_id> ...] [--data-dir data/conversations]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from engine.conversation_store import ConversationStore  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("session_ids", nargs="+")
    ap.add_argument("--data-dir", default=str(ROOT / "data" / "conversations"))
    args = ap.parse_args()
    store = ConversationStore(Path(args.data_dir))
    for sid in args.session_ids:
        print(f"{sid}: {store.strip_thought_signatures(sid)} signature(s) removed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
