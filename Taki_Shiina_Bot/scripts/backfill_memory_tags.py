"""One-off: tag existing user facts with retrieval topics / single-valued slot.

Run from the Taki_Shiina_Bot directory with the production environment loaded
(DATA_ENC_KEY, DEEPSEEK_API_KEY, DEEPSEEK_MODEL). Back up foundation.sqlite3
first. --dry-run only counts untagged facts and makes no model call.
Cost: about one model call per 64 facts. Safe to rerun.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dotenv import load_dotenv

from secure_storage import load_encryption_config
from services.domain_cipher import DomainCipher
from services.memory_tagging import backfill
from services.reliable_chat_store import ReliableChatStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="path to foundation.sqlite3")
    parser.add_argument("--owner", action="append", help="limit to these owners (default: all chat owners)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    load_dotenv()
    if not Path(args.database).is_file():
        parser.error("database not found")
    store = ReliableChatStore(args.database, DomainCipher(load_encryption_config().key, os.getenv("FOUNDATION_KEY_ID", "primary-v1")))
    owners = args.owner or store.daily_known_owners()
    if args.dry_run:
        print(json.dumps({"owners": len(owners), "untagged": sum(len(store.untagged_facts(o, limit=100_000)) for o in owners)}))
        return
    asyncio.run(run(store, owners))


async def run(store, owners):
    from openai import AsyncOpenAI
    client = AsyncOpenAI(api_key=os.environ["DEEPSEEK_API_KEY"], base_url="https://api.deepseek.com")
    for index, owner in enumerate(owners):
        report = await backfill(store, client, owner)
        print(json.dumps({"owner_index": index, **report}))  # owner ids are not printed


if __name__ == "__main__":
    main()
