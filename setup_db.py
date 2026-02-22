#!/usr/bin/env python3
"""
Database setup script for the Polymarket Insider Trading Detection System.

This script creates all required tables in your Supabase project.

It tries two approaches in order:
  1. Direct PostgreSQL via psycopg2 (requires DB password in .env)
  2. Supabase SQL API via service role key (requires SUPABASE_SERVICE_KEY in .env)
  3. Falls back to printing the schema for manual copy-paste into SQL Editor.

Usage:
  python setup_db.py           # Create tables
  python setup_db.py --check   # Check if tables exist
"""
import os
import sys
import argparse
from pathlib import Path

# Ensure project root is on the path
sys.path.insert(0, str(Path(__file__).parent))

from dotenv import load_dotenv
load_dotenv()

SCHEMA_PATH = Path(__file__).parent / "src" / "db" / "schema.sql"
REQUIRED_TABLES = [
    "markets", "market_tokens", "trades",
    "wallet_deposits", "insider_scores", "indexer_state",
]


def check_tables_via_supabase() -> dict[str, bool]:
    """Check which tables already exist using the supabase-py client."""
    from supabase import create_client
    url = os.getenv("SUPABASE_URL", "")
    key = os.getenv("SUPABASE_KEY", "")
    client = create_client(url, key)

    results = {}
    for table in REQUIRED_TABLES:
        try:
            client.table(table).select("*").limit(0).execute()
            results[table] = True
        except Exception:
            results[table] = False
    return results


def run_schema_via_psycopg2(schema_sql: str) -> bool:
    """Try to run DDL directly via psycopg2 (requires DB_PASSWORD in .env)."""
    try:
        import psycopg2
    except ImportError:
        return False

    db_url = os.getenv("DATABASE_URL") or os.getenv("SUPABASE_DB_URL")
    if not db_url:
        # Try to construct from individual env vars
        host = os.getenv("DB_HOST")
        password = os.getenv("DB_PASSWORD")
        project_ref = os.getenv("SUPABASE_URL", "").replace("https://", "").split(".")[0]
        if host and password and project_ref:
            db_url = f"postgresql://postgres.{project_ref}:{password}@{host}:6543/postgres"

    if not db_url:
        return False

    try:
        conn = psycopg2.connect(db_url)
        conn.autocommit = True
        cur = conn.cursor()
        cur.execute(schema_sql)
        cur.close()
        conn.close()
        return True
    except Exception as exc:
        print(f"  psycopg2 error: {exc}")
        return False


def run_schema_via_service_key(schema_sql: str) -> bool:
    """Try to run DDL via Supabase REST API with service role key."""
    import httpx

    url = os.getenv("SUPABASE_URL", "")
    service_key = os.getenv("SUPABASE_SERVICE_KEY", "")
    if not service_key:
        return False

    # Supabase exposes a /rest/v1/rpc endpoint that requires functions to be defined.
    # For raw SQL, use the Management API (requires Supabase personal access token).
    project_ref = url.replace("https://", "").split(".")[0]
    api_url = f"https://api.supabase.com/v1/projects/{project_ref}/database/query"
    personal_token = os.getenv("SUPABASE_ACCESS_TOKEN", "")
    if not personal_token:
        return False

    try:
        resp = httpx.post(
            api_url,
            headers={
                "Authorization": f"Bearer {personal_token}",
                "Content-Type": "application/json",
            },
            json={"query": schema_sql},
            timeout=30,
        )
        resp.raise_for_status()
        return True
    except Exception as exc:
        print(f"  Management API error: {exc}")
        return False


def print_manual_instructions(schema_sql: str) -> None:
    """Print the schema and instructions for manual setup."""
    print()
    print("=" * 70)
    print("MANUAL SETUP REQUIRED")
    print("=" * 70)
    print()
    print("Please run the following SQL in your Supabase SQL Editor:")
    print("  https://supabase.com/dashboard/project/ypyabirdfcvxpcvduhlu/sql")
    print()
    print("-" * 70)
    print(schema_sql)
    print("-" * 70)
    print()
    print("After running the SQL, re-run this script with --check to verify.")
    print()


def main():
    parser = argparse.ArgumentParser(description="Setup Supabase database schema")
    parser.add_argument("--check", action="store_true", help="Only check if tables exist")
    args = parser.parse_args()

    schema_sql = SCHEMA_PATH.read_text()

    print("Polymarket Insider Detection — Database Setup")
    print("=" * 50)

    if args.check:
        print("Checking table status...")
        statuses = check_tables_via_supabase()
        all_ok = True
        for table, exists in statuses.items():
            status = "✓" if exists else "✗ MISSING"
            print(f"  {table}: {status}")
            if not exists:
                all_ok = False

        if all_ok:
            print("\n✓ All tables exist. Database is ready!")
        else:
            print("\n✗ Some tables are missing. Run: python setup_db.py")
        return

    # Try to create tables automatically
    print("Attempting to create tables...")

    # Method 1: psycopg2 direct connection
    print("  [1] Trying direct PostgreSQL connection (psycopg2)...")
    if run_schema_via_psycopg2(schema_sql):
        print("  ✓ Tables created via direct PostgreSQL!")
    else:
        print("  → Skipped (no DATABASE_URL or DB_PASSWORD in .env)")

        # Method 2: Management API
        print("  [2] Trying Supabase Management API...")
        if run_schema_via_service_key(schema_sql):
            print("  ✓ Tables created via Management API!")
        else:
            print("  → Skipped (no SUPABASE_ACCESS_TOKEN or SUPABASE_SERVICE_KEY in .env)")

            # Method 3: Manual
            print("  [3] Falling back to manual setup instructions.")
            print_manual_instructions(schema_sql)
            return

    # Verify creation
    print("\nVerifying tables...")
    statuses = check_tables_via_supabase()
    all_ok = True
    for table, exists in statuses.items():
        status = "✓" if exists else "✗ MISSING"
        print(f"  {table}: {status}")
        if not exists:
            all_ok = False

    if all_ok:
        print("\n✓ All tables ready! Run: python main.py index")
    else:
        print("\n✗ Some tables still missing. Please run the schema manually.")
        print_manual_instructions(schema_sql)


if __name__ == "__main__":
    main()
