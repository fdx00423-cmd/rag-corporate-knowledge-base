#!/bin/sh
# Usage: sh /unpacked/source/deploy/deploy-flow.sh /unpacked/source
# Updates an existing installation; does not initialize or migrate databases.
set -eu

if [ "$#" -ne 1 ]; then
    printf 'Usage: sh deploy-flow.sh /unpacked/source\n' >&2
    exit 2
fi
source_dir=$(CDPATH= cd -- "$1" && pwd -P)
app_dir=$(CDPATH= cd -- "${KB_DEPLOY_DIR:-/opt/enterprise-kb}" && pwd -P)
if [ "$app_dir" = / ] || [ "$app_dir" = "$source_dir" ]; then
    printf 'Use a dedicated existing application directory and a separate source directory.\n' >&2
    exit 1
fi
case "$source_dir/" in
    "$app_dir/"*) printf 'Unpack the source outside the application directory.\n' >&2; exit 1 ;;
esac
for command_name in docker rsync flock; do
    command -v "$command_name" >/dev/null 2>&1 || {
        printf 'Required command missing: %s\n' "$command_name" >&2
        exit 1
    }
done
for source_file in docker-compose.aliyun.yml .dockerignore deploy/runtime-excludes.txt \
    deploy/backend.Dockerfile deploy/frontend.Dockerfile backend/requirements.txt frontend/package-lock.json \
    scripts/vector_health.py scripts/qdrant_snapshot.py eval/eval_cases.json eval/judgement.py; do
    test -f "$source_dir/$source_file" || {
        printf 'Incomplete source package: %s\n' "$source_file" >&2
        exit 1
    }
done

# Keep the lock outside the rsync destination so --delete cannot remove it.
exec 9>"${app_dir}.deploy.lock"
flock -w 1800 9
cd "$app_dir"
for config_file in .env deploy/.env.production deploy/mysql.env deploy/mysql-app.json; do
    test -f "$config_file" || {
        printf 'Existing production config missing: %s\n' "$config_file" >&2
        exit 1
    }
done
test -d deploy/mysql-vectors || {
    printf 'Existing vector directory missing; refusing to initialize a new data directory.\n' >&2
    exit 1
}
tls_overlay=deploy/docker-compose.environment-tls.yml
tls_enabled=false
if [ -f "$tls_overlay" ] && [ -n "$(docker compose -f docker-compose.aliyun.yml -f "$tls_overlay" ps -q environment-telemetry-tls)" ]; then
    tls_enabled=true
fi
compose() {
    if [ "$tls_enabled" = true ]; then
        docker compose -f docker-compose.aliyun.yml -f "$tls_overlay" "$@"
    else
        docker compose -f docker-compose.aliyun.yml "$@"
    fi
}
compose config --quiet
mysql_id=$(compose ps -q mysql)
test -n "$mysql_id" || {
    printf 'The existing MySQL service must be running before deployment.\n' >&2
    exit 1
}

# Excluded paths are protected from BOTH copying and deletion by rsync.
# Do not add --delete-excluded: these paths contain production data and secrets.
rsync -a --delete --exclude-from="$source_dir/deploy/runtime-excludes.txt" \
    "$source_dir/" "$app_dir/"
compose config --quiet
compose build backend frontend
# Add the nullable assignee before the new application's schema readiness check.
compose exec -T mysql sh -ec '
    export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"
    exists=$(mysql -uroot -Nse "SHOW COLUMNS FROM enterprise_kb.knowledge_gaps LIKE \"assigned_username\"")
    if [ -z "$exists" ]; then
        mysql -uroot -e "ALTER TABLE enterprise_kb.knowledge_gaps ADD COLUMN assigned_username VARCHAR(128)"
    fi
'
# Probe the new backend image with its service configuration before replacement.
compose run --rm --no-deps -w /app/backend backend python -c \
    "import db, mysql_storage; assert db.mysql_enabled(), 'MySQL configuration required'; mysql_storage.check_readiness(); db.init()"
# Recreate Nginx too, so it resolves the new backend container address.
compose up -d --no-deps --force-recreate --wait --wait-timeout 240 backend frontend
compose exec -T frontend wget -q -O - http://127.0.0.1/api/readyz
compose exec -T frontend sh -s < deploy/check-frontend.sh
compose exec -T backend python /app/scripts/vector_health.py
printf '\nDeployment succeeded.\n'
