"""Rehearse the organization upgrade only on a temporary copy of an existing SQLite DB."""
import argparse
from collections import defaultdict
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from ci import ROOT, unit_environment


def snapshot(conn):
    import access
    accounts = [tuple(row) for row in conn.execute(
        f"SELECT id,{access.ACCOUNT_ROLE_SQL},department,active,token_version FROM users ORDER BY id")]
    docs = {}
    for uid, role, department, _, _ in accounts:
        scope = access.Scope(role, department)
        kb_sql, kb_params = access.knowledge_predicate(scope)
        doc_sql, doc_params = access.predicate(scope)
        docs[uid] = [row[0] for row in conn.execute(f"""
            SELECT d.id FROM documents d JOIN knowledge_bases k ON k.id=d.kb_id
            WHERE k.deleting=0 AND d.status='ready' AND d.source_indexed=1
                AND {kb_sql} AND {doc_sql} ORDER BY d.id""", (*kb_params, *doc_params))]
    return accounts, docs


def rehearse(source, directory):
    env = unit_environment(str(directory))
    os.environ.clear()
    os.environ.update(env, KB_SQL_BACKEND="sqlite")
    sys.path.insert(0, str(ROOT / "backend"))
    import access
    import db
    import migrate_document_digest
    import org_schema

    target = directory / "app.sqlite3"
    if db.DATA.resolve() != directory.resolve() or source == target.resolve():
        raise RuntimeError("临时目录检查失败")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original, \
            closing(sqlite3.connect(target)) as copy:
        original.backup(copy)
        before = snapshot(copy)
    updated = migrate_document_digest.migrate_sqlite(target)
    for _ in range(2):
        db.init()
        with db.connect() as conn:
            if snapshot(conn) != before:
                raise RuntimeError("账号、部门、岗位、登录版本或可见文档发生变化")
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("外键检查失败")
            for name, columns in org_schema.REQUEST_INDEXES.items():
                if [row[2] for row in conn.execute(f"PRAGMA index_info({name})")] != columns.split(","):
                    raise RuntimeError(f"审批索引缺失或列顺序异常 {name}")
            teams = conn.execute("SELECT COUNT(*) FROM org_departments").fetchone()[0]
    print(f"只读来源，临时副本补齐 {updated} 份摘要，{teams} 个部门，{len(before[0])} 个账号")
    print("连续两次升级通过，账号岗位、所属部门、启用状态、登录版本和逐账号可见文档均保持一致，外键和审批索引检查通过。")
    # Report staffing separately from schema readiness. Ignore unused default departments.
    assigned = defaultdict(set)
    for _, role, department, active, _ in before[0]:
        if active and department and role != "admin":
            assigned[department].add(role)
    for role in access.DEPARTMENT_ROLES:
        missing = sorted(dept for dept, roles in assigned.items() if role not in roles)
        if missing:
            print(f"岗位提示　{len(missing)} 个有在职成员的部门缺少{access.ACCOUNT_ROLES[role]}　{'、'.join(missing)}")
    print("岗位提示仅核对在职账号，不包含临时代理。实际审批还需逐单核对本人回避。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sqlite", type=Path, required=True)
    args = parser.parse_args()
    with TemporaryDirectory(prefix="kb-org-upgrade-") as tmp:
        rehearse(args.sqlite.resolve(strict=True), Path(tmp))
