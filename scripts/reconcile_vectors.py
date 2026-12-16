"""Probe the failure ledger or retry Qdrant retirement jobs while the writer is stopped."""

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))
sys.path.insert(0, str(ROOT / 'scripts'))

import index_runtime
import vector_sync
import vector_retirement
from vector_sql import readonly_sql


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        with readonly_sql() as connection:
            rows = vector_sync.pending(connection)
            jobs = vector_retirement.pending_jobs(connection)
        count = len({row['id'] for row in rows} | {job['id'] for job in jobs})
        report = dict(dry_run=args.dry_run, pending=count, succeeded=0, failed=0, remaining=count,
                      errors=[], retirement_pending=len(jobs))
        if not args.dry_run:
            with index_runtime.worker_lock():
                results = vector_retirement.drain()
                with readonly_sql() as connection:
                    remaining = {row['id'] for row in vector_sync.pending(connection)} | {
                        job['id'] for job in vector_retirement.pending_jobs(connection)}
            report.update(succeeded=sum(result['ok'] and not result['skipped'] for result in results),
                          failed=len(remaining), remaining=len(remaining),
                          errors=[result['error'] for result in results if not result['ok']],
                          unresolved_ids=sorted(remaining))
    except Exception as error:
        print(json.dumps({'error': vector_sync.failure_reason(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(report, ensure_ascii=False))
    print(f"待同步数：{report['pending']} / 本次成功：{report['succeeded']} / 仍失败：{report['failed']} / 剩余待同步：{report['remaining']}")
    return 1 if report['failed'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
