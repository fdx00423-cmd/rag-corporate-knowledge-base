"""Live document permissions shared by lists, retrieval, citations and feedback.

Classification remains shared/restricted for index compatibility. A shared
document with no department is public to employees; otherwise it belongs to
exactly one department. Restricted documents are always administrator-only.
"""

DEFAULT_DEPARTMENTS = ("人力资源部", "财务部", "行政部", "研发部", "运维部", "销售部", "采购部", "客户服务部")


DEPARTMENT_ADMIN = "department_admin"
DEPARTMENT_MANAGER = "department_manager"
DEPARTMENT_ROLES = (DEPARTMENT_MANAGER, DEPARTMENT_ADMIN)
ACCOUNT_ROLES = {"admin": "总管理员", DEPARTMENT_MANAGER: "部门负责人", DEPARTMENT_ADMIN: "部门管理员", "user": "普通用户"}

# Keep the legacy storage role and its existing CHECK constraint. Department
# administrators have the same document-read scope as departmental employees.
ACCOUNT_ROLE_SQL = "CASE WHEN role='user' AND department_admin=2 THEN 'department_manager' WHEN role='user' AND department_admin=1 THEN 'department_admin' ELSE role END"


def stored_role(role):
    # Existing integer marker: 0 employee, 1 operator, 2 department head.
    if role == DEPARTMENT_MANAGER:
        return "user", 2
    return ("user", 1) if role == DEPARTMENT_ADMIN else (role, 0)


class Scope(str):
    """A role string carrying a freshly loaded department, compatible with SQL.

    Plain legacy 'user' arguments have no department and only see public docs.
    Never construct this from request/JWT department claims.
    """

    def __new__(cls, role, department=None):
        value = super().__new__(cls, role)
        value.department = normalize_department(department)
        return value


def normalize_department(value):
    return value.strip() or None if isinstance(value, str) else None


def predicate(scope, alias="d"):
    # Alias is chosen only by application code, never a user-supplied identifier.
    prefix = alias + "." if alias else ""
    return (
        f"(?='admin' OR ({prefix}classification='shared' AND "
        f"({prefix}department IS NULL OR {prefix}department=?)))",
        (str(scope), getattr(scope, "department", None)),
    )


def allowed(document, scope):
    if scope == "admin":
        return True
    if document["classification"] != "shared":
        return False
    # All production reads select department. Missing scope metadata fails closed.
    try:
        department = document["department"]
    except (KeyError, IndexError):
        return False
    return department is None or (bool(getattr(scope, "department", None))
                                 and department == scope.department)


def departments(connection):
    # Merge in Python: upgraded MySQL tables may use different binary collations,
    # which makes a SQL UNION fail even though both columns contain valid names.
    names = set(DEFAULT_DEPARTMENTS)
    names.update(row[0] for row in connection.execute("SELECT name FROM org_departments"))
    for table in ("users", "documents", "knowledge_bases"):
        names.update(row[0] for row in connection.execute(
            f"SELECT DISTINCT department FROM {table} WHERE department IS NOT NULL") if row[0])
    return sorted(names)


def employee_knowledge_sql(alias="k", department_sql="?"):
    # Both SQL fragments are supplied by application code.
    prefix = alias + "." if alias else ""
    return (f"({prefix}visibility='public' OR "
            f"({prefix}visibility='department' AND {prefix}department={department_sql}))")


def knowledge_predicate(scope, alias="k"):
    return (
        f"(?='admin' OR {employee_knowledge_sql(alias)})",
        (str(scope), getattr(scope, "department", None)),
    )
