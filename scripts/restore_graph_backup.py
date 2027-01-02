#!/usr/bin/env python3
"""
Graph Database Restore Script

Restores graph database from JSON backup created by backup_graph.py, into the
graph GRAPH_DB_URL and GRAPH_DB_NAME name. A graph that already holds nodes is
refused unless --clear is given, and the first failure stops the restore with a
non-zero exit.
"""

import json
import sys
from pathlib import Path

import redis
from redis.commands.graph import Graph

# Add parent directory to path
sys.path.insert(0, str(Path(__file__).parent.parent))

from baselith.core.config import get_storage_config
from baselith.core.observability.redaction import redact_url_credentials

_storage_config = get_storage_config()
GRAPH_DB_URL = _storage_config.graph_db_url
GRAPH_DB_NAME = _storage_config.graph_db_name


def _quote_name(name: str) -> str:
    """A label, relationship type or property name, quoted for Cypher."""
    return "`" + name.replace("`", "``") + "`"


def _named(properties: dict) -> dict:
    """``properties`` with quoted keys: the client quotes only the values."""
    return {_quote_name(key): value for key, value in properties.items()}


def restore_graph(backup_file: Path, clear_existing: bool = False):
    """Restore graph database from JSON backup."""
    if not backup_file.exists():
        print(f"❌ Backup file not found: {backup_file}")
        return False

    print(f"📂 Loading backup from {backup_file}")
    with open(backup_file, encoding="utf-8") as f:
        backup_data = json.load(f)

    print("📊 Backup info:")
    print(f"   Timestamp: {backup_data['timestamp']}")
    print(f"   Graph: {backup_data['graph_name']}")
    print(f"   Nodes: {len(backup_data['nodes'])}")
    print(f"   Relationships: {len(backup_data['relationships'])}")

    print(f"\n🔄 Connecting to graph database: {redact_url_credentials(GRAPH_DB_URL)}")

    try:
        # The URL carries the password, the database number and TLS.
        r = redis.Redis.from_url(GRAPH_DB_URL, decode_responses=True)
        r.ping()
        print("✅ Connected to Redis")
    except Exception as e:
        print(f"❌ Failed to connect to Redis: {e}")
        return False

    graph = Graph(r, GRAPH_DB_NAME)

    if clear_existing:
        print("⚠️  Clearing existing graph data...")
        try:
            graph.query("MATCH (n) DETACH DELETE n")
            print("✅ Existing data cleared")
        except Exception as e:
            print(f"❌ Failed to clear existing data: {e}")
            return False
    else:
        try:
            existing = graph.query("MATCH (n) RETURN count(n)").result_set[0][0]
        except Exception as e:
            print(f"❌ Failed to read the target graph: {e}")
            return False
        if existing:
            print(
                f"❌ Graph '{GRAPH_DB_NAME}' already holds {existing} nodes; nothing "
                "was restored. Pass --clear to delete them first."
            )
            return False

    # Restore nodes
    print(f"\n📦 Restoring {len(backup_data['nodes'])} nodes...")
    node_map = {}  # Map old IDs to new IDs
    try:
        for i, node in enumerate(backup_data["nodes"], 1):
            labels = "".join(f":{_quote_name(label)}" for label in node["labels"])
            # Values travel as parameters: text with a quote in it is data.
            result = graph.query(
                f"CREATE (n{labels}) SET n = $props RETURN id(n)",
                {"props": _named(node["properties"])},
            )
            node_map[node["id"]] = result.result_set[0][0]
            if i % 100 == 0:
                print(f"   Restored {i}/{len(backup_data['nodes'])} nodes...")
        print(f"✅ Restored {len(node_map)} nodes")

        # Restore relationships
        print(f"\n🔗 Restoring {len(backup_data['relationships'])} relationships...")
        for i, rel in enumerate(backup_data["relationships"], 1):
            graph.query(
                "MATCH (a), (b) WHERE id(a) = $source AND id(b) = $target "
                f"CREATE (a)-[r:{_quote_name(rel['type'])}]->(b) SET r = $props",
                {
                    "source": node_map[rel["source_id"]],
                    "target": node_map[rel["target_id"]],
                    "props": _named(rel.get("properties") or {}),
                },
            )
            if i % 100 == 0:
                print(
                    f"   Restored {i}/{len(backup_data['relationships'])} relationships..."
                )
    except Exception as e:
        print(f"❌ Restore stopped: {type(e).__name__}: {e}")
        print("   The graph is incomplete. Run again with --clear to start over.")
        return False

    print(f"✅ Restored {len(backup_data['relationships'])} relationships")
    print("\n✅ Restore complete!")

    return True


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(
        description="Restore FalkorDB graph from JSON backup"
    )
    parser.add_argument("backup_file", type=Path, help="Path to backup JSON file")
    parser.add_argument(
        "--clear", action="store_true", help="Clear existing graph data before restore"
    )

    args = parser.parse_args()

    if args.clear:
        confirm = input(
            "⚠️  This will DELETE all existing graph data. Continue? (yes/no): "
        )
        if confirm.lower() != "yes":
            print("❌ Restore cancelled")
            sys.exit(1)

    success = restore_graph(args.backup_file, args.clear)
    sys.exit(0 if success else 1)
