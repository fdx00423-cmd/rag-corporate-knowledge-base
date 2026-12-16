#!/bin/sh
# SQL is the primary recoverable backup. Snapshots accelerate index recovery.
set -eu
verify=false
case "${1-}" in
    '') ;;
    --verify) verify=true ;;
    *) printf '%s\n' 'Usage: deploy/backup.sh [--verify]' >&2; exit 2 ;;
esac
cd "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
umask 077
mkdir -p deploy/backups
stage=$(mktemp -d deploy/backups/mysql-snapshot.XXXXXX)
archive="deploy/backups/mysql-data-$(date -u +%Y%m%dT%H%M%SZ).tar.gz"
test ! -e "$archive"
verifier=''
finish() {
    result=$?
    trap - EXIT
    if test -n "$verifier"; then docker rm -f "$verifier" >/dev/null 2>&1 || true; fi
    if ! docker compose -f docker-compose.aliyun.yml start --wait --wait-timeout 120 backend; then result=1; fi
    exit "$result"
}
docker compose -f docker-compose.aliyun.yml stop backend
trap finish EXIT
docker compose -f docker-compose.aliyun.yml exec -T mysql sh -c \
    'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysqldump --user=root --single-transaction --skip-lock-tables --set-gtid-purged=OFF --no-tablespaces --hex-blob --routines --triggers --default-character-set=utf8mb4 enterprise_kb' \
    > "$stage/database.sql"
test -s "$stage/database.sql"
cp -a deploy/mysql-vectors "$stage/vectors"
mkdir -p "$stage/recovery-tools/backend" "$stage/recovery-tools/scripts"
cp backend/*.py backend/enterprise.ttl backend/requirements.txt backend/mysql_schema.sql "$stage/recovery-tools/backend/"
cp scripts/*.py "$stage/recovery-tools/scripts/"
cp deploy/docs/10-Qdrant备份与SQL重建.md "$stage/recovery-tools/SQL-recovery.md"
snapshot_ok=false
verifier_ready=true
if "$verify"; then
    qid=$(docker compose -f docker-compose.aliyun.yml ps -q qdrant)
    network=$(docker inspect --format '{{range $name, $value := .NetworkSettings.Networks}}{{$name}}{{"\n"}}{{end}}' "$qid" | head -n 1)
    verifier="kb-backup-verify-$(date -u +%Y%m%dT%H%M%SZ)-$$"
    if test -z "$network" || ! docker run -d --name "$verifier" --network "$network" \
        --tmpfs /qdrant/storage qdrant/qdrant:v1.20.0 > "$stage/verifier-id.txt"; then
        verifier_ready=false
    fi
fi
if "$verifier_ready"; then
    if "$verify"; then
        if docker compose -f docker-compose.aliyun.yml run --rm --no-deps -T backend \
            python /app/scripts/qdrant_snapshot.py --verify-url "http://$verifier:6333" \
            > "$stage/qdrant.snapshot.part" 2> "$stage/snapshot-check.jsonl"; then snapshot_ok=true; fi
    else
        if docker compose -f docker-compose.aliyun.yml run --rm --no-deps -T backend \
            python /app/scripts/qdrant_snapshot.py \
            > "$stage/qdrant.snapshot.part" 2> "$stage/snapshot-check.jsonl"; then snapshot_ok=true; fi
    fi
fi
if "$snapshot_ok" && test -s "$stage/qdrant.snapshot.part"; then
    mv -- "$stage/qdrant.snapshot.part" "$stage/qdrant.snapshot"
    printf '%s\n' 'SQL backup complete. Qdrant snapshot available.' > "$stage/backup-status.txt"
else
    rm -f -- "$stage/qdrant.snapshot.part"
    printf '%s\n' '本次仅有 SQL 备份，恢复需走重建流程' > "$stage/backup-status.txt"
    printf '%s\n' 'ALERT: Qdrant snapshot unavailable. 本次仅有 SQL 备份，恢复需走重建流程' >&2
fi
tar -czf "$archive" -C "$stage" .
tar -tzf "$archive" >/dev/null
cp "$stage/backup-status.txt" "$archive.status.txt"
if test -f "$stage/snapshot-check.jsonl"; then cp "$stage/snapshot-check.jsonl" "$archive.snapshot-check.jsonl"; fi
# Remove only this newly created staging directory. Historical archives stay intact.
case "$stage" in deploy/backups/mysql-snapshot.*) rm -rf -- "$stage" ;; esac
printf 'Backup created: %s\n' "$archive"
