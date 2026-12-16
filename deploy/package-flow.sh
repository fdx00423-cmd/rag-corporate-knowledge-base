#!/bin/sh
# Run from the repository checked out by Flow's build job.
set -eu
cd "$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
mkdir -p work
tar --exclude-from=deploy/runtime-excludes.txt \
    -czf work/enterprise-kb-source.tar.gz \
    backend frontend deploy scripts firmware docs/environment-monitor.md \
    eval/eval_cases.json eval/judgement.py docker-compose.aliyun.yml .dockerignore
printf 'Artifact: work/enterprise-kb-source.tar.gz\n'
