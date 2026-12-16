"""Create one administrator per uncovered department and save initial credentials locally."""

import argparse
from hashlib import sha256
import os
from pathlib import Path
from secrets import token_urlsafe
import sys

from pwdlib import PasswordHash

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import access
import db
import gaps


DEPARTMENT_USERNAMES = {
    "人力资源部": "hr_admin", "财务部": "finance_admin", "行政部": "office_admin", "研发部": "dev_admin",
    "运维部": "ops_admin", "销售部": "sales_admin", "采购部": "procurement_admin", "客户服务部": "support_admin",
}


def provision(output):
    passwords = PasswordHash.recommended()
    wrote_file = False
    try:
        with db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            departments = set(access.departments(connection)) - {gaps.UNKNOWN_DEPARTMENT}
            covered = gaps.responsible_accounts(connection)
            names = {row[0] for row in connection.execute("SELECT username FROM users")}
            accounts = []
            for department in sorted(departments - covered.keys()):
                digest = sha256(department.encode()).hexdigest()[:12]
                base_name = DEPARTMENT_USERNAMES.get(department, f"department_{digest}_admin")
                username = base_name
                suffix = 2
                while username in names:
                    username = f"{base_name}_{suffix}"
                    suffix += 1
                names.add(username)
                password = token_urlsafe(24)
                connection.execute("""
                    INSERT INTO users(username,password_hash,role,department,department_admin)
                    VALUES(?,?,'user',?,1)
                """, (username, passwords.hash(password), department))
                db.audit(connection, "本地账号工具", "创建部门管理员", username, source="cli")
                accounts.append((department, username, password))
            if accounts:
                descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                wrote_file = True
                with os.fdopen(descriptor, "w", encoding="utf-8-sig") as file:
                    print("企业知识库部门管理员初始凭据", file=file)
                    print("请按部门单独交接。登录后可从左下角选择「改密码」。\n", file=file)
                    for department, username, password in accounts:
                        print(f"{department}\n  账号 {username}\n  初始密码 {password}\n", file=file)
        return len(accounts)
    except BaseException:
        if wrote_file:
            output.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials-file", type=Path, required=True, help="New file outside the Git checkout")
    args = parser.parse_args()
    output = args.credentials_file.resolve()
    if output.is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("请将初始凭据保存到项目目录以外的新文件")
    db.init()
    try:
        count = provision(output)
    except FileExistsError:
        parser.error("凭据文件已存在，请使用新路径")
    print(f"已创建 {count} 个部门管理员账号" if count else "每个部门已有启用的管理员")


if __name__ == "__main__":
    main()
