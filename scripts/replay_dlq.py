"""Admin CLI tool to inspect, replay, and manage Dead Letter Queue (DLQ) webhook jobs."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.queue import webhook_queue


def print_status() -> None:
    stats = webhook_queue.get_stats()
    print("=" * 45)
    print("       SELLERPILOT WEBHOOK QUEUE STATUS      ")
    print("=" * 45)
    print(f"  Pending (Main Queue) : {stats.get('queued', 0):>6}")
    print(f"  Delayed (Backoff)    : {stats.get('delayed', 0):>6}")
    print(f"  Dead Letter (DLQ)    : {stats.get('dlq', 0):>6}")
    print("=" * 45)


def list_dlq(limit: int = 50, offset: int = 0) -> None:
    items = webhook_queue.list_dlq(limit=limit, offset=offset)
    if not items:
        print("DLQ is currently empty. No dead-lettered jobs found.")
        return

    print("=" * 110)
    print(f"{'JOB ID':<34} | {'EVENT TYPE':<20} | {'TENANT':<15} | {'ATTEMPTS':<8} | {'LAST ERROR'}")
    print("-" * 110)
    for job in items:
        jid = job.get("job_id", "")[:32]
        etype = job.get("event_type", "")[:19]
        tenant = job.get("tenant_id", "")[:14]
        att = str(job.get("attempts", 0))
        err = str(job.get("last_error", "Unknown"))[:30]
        print(f"{jid:<34} | {etype:<20} | {tenant:<15} | {att:<8} | {err}")
    print("=" * 110)
    print(f"Showing {len(items)} jobs (offset={offset}, limit={limit}).")


def show_job(job_id: str) -> None:
    job = webhook_queue.get_dlq(job_id)
    if not job:
        print(f"Error: Job ID '{job_id}' not found in DLQ.", file=sys.stderr)
        sys.exit(1)
    print(json.dumps(job, indent=2))


def replay_job(job_id: str) -> None:
    success = webhook_queue.replay_dlq(job_id)
    if success:
        print(f"Successfully replayed job '{job_id}' back to the main queue.")
    else:
        print(f"Error: Could not replay job '{job_id}'. Not found in DLQ.", file=sys.stderr)
        sys.exit(1)


def replay_all() -> None:
    count = webhook_queue.replay_all_dlq()
    print(f"Successfully replayed {count} dead-lettered jobs back to the main processing queue.")


def purge_dlq(confirmed: bool) -> None:
    if not confirmed:
        resp = input("Are you sure you want to PURGE all DLQ jobs? This cannot be undone. [y/N]: ")
        if resp.lower() not in ("y", "yes"):
            print("Purge aborted.")
            return
    purged = webhook_queue.purge_dlq()
    print(f"Purged {purged} dead-lettered jobs from the DLQ.")


def main() -> None:
    parser = argparse.ArgumentParser(description="SellerPilot Webhook DLQ Admin Replay Tool")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", action="store_true", help="Display queue counts (main, delayed, DLQ)")
    group.add_argument("--list", action="store_true", help="List dead-lettered jobs in the DLQ")
    group.add_argument("--show", metavar="JOB_ID", help="Inspect complete details of a single DLQ job")
    group.add_argument("--replay", metavar="JOB_ID", help="Replay a specific job from DLQ to main queue")
    group.add_argument("--replay-all", action="store_true", help="Replay all dead-lettered jobs to main queue")
    group.add_argument("--purge", action="store_true", help="Purge all jobs from DLQ")

    parser.add_argument("--limit", type=int, default=50, help="Max jobs to display with --list")
    parser.add_argument("--offset", type=int, default=0, help="Pagination offset for --list")
    parser.add_argument("-y", "--yes", action="store_true", help="Bypass confirmation prompt for --purge")

    args = parser.parse_args()

    if args.status:
        print_status()
    elif args.list:
        list_dlq(limit=args.limit, offset=args.offset)
    elif args.show:
        show_job(args.show)
    elif args.replay:
        replay_job(args.replay)
    elif args.replay_all:
        replay_all()
    elif args.purge:
        purge_dlq(confirmed=args.yes)


if __name__ == "__main__":
    main()
