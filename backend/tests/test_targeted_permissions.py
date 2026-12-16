"""Server-side button assertions, including role changes after authentication."""
import unittest

import db
import main
import test_department_access


class WriteAuthorizationTests(unittest.TestCase):
    setUp = test_department_access.DepartmentAccessTests.setUp
    document = test_department_access.DepartmentAccessTests.document
    request = test_department_access.DepartmentAccessTests.request
    headers = test_department_access.DepartmentAccessTests.headers

    def writes(self):
        doc = self.finance['document_id']
        return [
            ('PATCH', '/api/kbs/kb', {'json': {'name': 'changed'}}),
            ('DELETE', '/api/kbs/kb', {}),
            ('POST', '/api/kbs/kb/documents', {'files': {'file': ('new.txt', b'text')}}),
            ('POST', '/api/kbs/kb/documents/batch', {
                'files': [('files', ('new.txt', b'text'))],
                'data': {'file_access': '[{"classification":"shared"}]'}}),
            ('POST', '/api/kbs/kb/example-documents', {}),
            ('PATCH', f'/api/kbs/kb/documents/{doc}/access', {'json': {'classification': 'restricted'}}),
            ('POST', f'/api/kbs/kb/documents/{doc}/reindex', {}),
            ('DELETE', f'/api/kbs/kb/documents/{doc}', {}),
        ]

    def test_employee_and_department_admin_cannot_press_admin_write_buttons(self):
        with db.connect() as c:
            c.execute('UPDATE users SET department_admin=1 WHERE id=3')
        for method, path, kwargs in self.writes():
            with self.subTest(method=method, path=path):
                self.assertEqual(self.client.request(method, path, **kwargs).status_code, 401)
                for user in (2, 3):
                    self.assertEqual(self.request(method, path, user=user, **kwargs).status_code, 403)

    def test_transaction_rechecks_role_after_dependency_authenticated_admin(self):
        stale = {'id': 1, 'username': 'admin', 'role': 'admin', 'department': None, 'token_version': 0}
        with db.connect() as c:
            c.execute("UPDATE users SET role='user' WHERE id=1")
        main.app.dependency_overrides[main.current_user] = lambda: stale
        self.addCleanup(main.app.dependency_overrides.pop, main.current_user)
        for method, path, kwargs in self.writes():
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path, user=1, **kwargs).status_code, 403)
        with db.connect() as c:
            self.assertEqual(c.execute("SELECT name,deleting FROM knowledge_bases WHERE id='kb'").fetchone()[:], ('企业资料', 0))
            self.assertEqual(c.execute('SELECT count(*) FROM documents').fetchone()[0], 4)
        self.vectors.delete.assert_not_called()

    def test_other_users_cannot_read_or_write_conversation(self):
        room = self.request('POST', '/api/conversations', json={'kb_id': 'kb'}).json()['id']
        for method, path, kwargs in (
            ('GET', f'/api/conversations/{room}/messages', {}),
            ('POST', f'/api/conversations/{room}/stream', {'json': {'content': '报销流程？'}}),
            ('POST', f'/api/conversations/{room}/graph/stream', {'json': {'content': '报销流程？'}}),
        ):
            self.assertEqual(self.request(method, path, user=3, **kwargs).status_code, 404)

    def test_authorized_admin_can_upload_and_rebuild(self):
        result = self.request('POST', '/api/kbs/kb/documents', user=1,
                              files={'file': ('authorized.txt', b'approved')})
        self.assertEqual(result.status_code, 202, result.text)
        result = self.request('POST', f"/api/kbs/kb/documents/{self.finance['document_id']}/reindex", user=1)
        self.assertEqual(result.status_code, 202, result.text)
