import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

import jwt
from fastapi.testclient import TestClient

import db
import environment_monitor as monitor
import environment_security as security
import main
from env_test_support import body_bytes, signed_request

ROOT = '/api/environment/devices'


class SecurityTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.object(db,'DATA',Path(self.directory)))
        self.enterContext(patch.dict(os.environ,JWT_SECRET='environment-security-test-secret-'*2,KB_SQL_BACKEND='sqlite'))
        db.init()
        with db.connect() as c:
            c.executemany('INSERT INTO users(id,username,password_hash,role,department) VALUES(?,?,?,?,?)',
                          [(1,'admin','unused','admin',None),(2,'A','unused','user','A'),(3,'B','unused','user','B')])
            c.executemany('INSERT INTO knowledge_bases(id,name,description,visibility,department,tenant_id) VALUES(?,?,?,?,?,?)',
                          [('a','A','','department','A','tenant-a'),('b','B','','department','B','tenant-b')])
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.device = self.register()
        self.path = ROOT+'/'+self.device['id']+'/telemetry'
        self.payload = {'temperature':26,'humidity':50}

    def test_browser_write_after_tls_termination(self):
        data = {"name":"验收点位","location":"测试","mode":"demo"}
        with patch.dict(os.environ, KB_PUBLIC_WEB_ORIGIN="https://kb.example.test"):
            headers = {**self.auth(), "Origin":"https://kb.example.test"}
            result = self.client.post(ROOT, json=data, headers=headers)
            self.assertEqual(result.status_code, 201, result.text)
            headers["Origin"] = "https://other.example.test"
            self.assertEqual(self.client.post(ROOT,json=data,headers=headers).status_code,403)

    def auth(self,user=1,**claims):
        return {'Authorization':'Bearer '+jwt.encode({'sub':str(user),'ver':0,'exp':int(time.time())+600,**claims},
                                                    os.environ['JWT_SECRET'],algorithm='HS256')}

    def register(self,**changes):
        response = self.client.post(ROOT,headers=self.auth(),json={'name':'test','location':'A','mode':'live',
              'kb_id':'a','credential_account_id':2,'hold_seconds':0,**changes})
        self.assertEqual(response.status_code,201,response.text)
        return response.json()

    def send(self,**kwargs):
        return signed_request(self.client,'POST',self.path,self.device['device_key'],self.device['id'],self.payload,**kwargs)

    def business(self):
        with db.connect() as c:
            tables=[r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'") if r[0] not in security.TABLES]
            return {t:sorted(repr(tuple(row)) for row in c.execute('SELECT * FROM '+t)) for t in tables}

    def test_missing_forged_expired_and_replayed_sources_never_mutate_business_tables(self):
        before=self.business()
        for name,headers in [('missing',{}),('old-bearer',{'X-Device-Key':self.device['device_key']})]:
            with self.subTest(name=name):
                response=self.client.post(self.path,json=self.payload,headers=headers)
                self.assertEqual(response.status_code,401,response.text)
                self.assertEqual(before,self.business())
        for kwargs in [{'timestamp':int(time.time())-61},{'timestamp':int(time.time())+10}]:
            self.assertEqual(self.send(**kwargs).status_code,401)
            self.assertEqual(before,self.business())
        body=body_bytes(self.payload)
        headers=security.signing_headers(self.device['device_key'],self.device['id'],'POST',self.path,body)
        headers['X-Device-Signature']='0'*64
        with self.assertLogs('environment_security',level='WARNING') as log:
            response=self.client.post(self.path,content=body,headers={'Content-Type':'application/json',**headers})
        self.assertEqual(response.status_code,401)
        self.assertIn('code=device_source_invalid',' '.join(log.output))
        self.assertNotIn(self.device['device_key'],' '.join(log.output))
        self.assertEqual(before,self.business())
        self.assertEqual(self.send(nonce='1'*32).status_code,200)
        before=self.business()
        self.assertEqual(self.send(nonce='1'*32).status_code,401)
        self.assertEqual(before,self.business())

    def test_signature_binds_method_target_and_exact_body(self):
        body=body_bytes(self.payload)
        for method,path,sent in [('PUT',self.path,body),('POST',self.path+'?x=1',body),('POST',self.path,body+b' ')]:
            headers=security.signing_headers(self.device['device_key'],self.device['id'],method,path,body)
            response=self.client.post(self.path,headers={'Content-Type':'application/json',**headers},content=sent)
            self.assertEqual(response.status_code,401,response.text)

    def test_one_nonce_is_accepted_once_across_concurrent_clients(self):
        # Plain clients do not run lifespan or contact model/vector services.
        clients=[TestClient(main.app) for _ in range(5)]
        for client in clients:self.addCleanup(client.close)
        def post(client):
            return signed_request(client,'POST',self.path,self.device['device_key'],self.device['id'],self.payload,nonce='f'*32).status_code
        with ThreadPoolExecutor(max_workers=5) as pool:
            statuses=list(pool.map(post,clients))
        self.assertEqual(sorted(statuses),[200,401,401,401,401])

    def test_rotation_revoke_expiry_device_disable_and_account_invalidation(self):
        with db.connect() as c:c.execute('UPDATE environment_devices SET key_expires_at=? WHERE id=?',(time.time()-1,self.device['id']))
        self.assertEqual(self.send().status_code,401)
        rotated=self.client.post(ROOT+'/'+self.device['id']+'/key',headers=self.auth()).json()
        self.assertEqual(self.send().status_code,401)
        self.device.update(rotated)
        self.assertEqual(self.send().status_code,200)
        self.assertEqual(self.client.patch(ROOT+'/'+self.device['id']+'/status',headers=self.auth(),json={'enabled':False}).status_code,200)
        self.assertEqual(self.send().status_code,401)
        self.client.patch(ROOT+'/'+self.device['id']+'/status',headers=self.auth(),json={'enabled':True})
        with db.connect() as c:c.execute('UPDATE users SET token_version=1 WHERE id=2')
        self.assertEqual(self.send().status_code,401)
        self.device.update(self.client.post(ROOT+'/'+self.device['id']+'/key',headers=self.auth()).json())
        with db.connect() as c:c.execute('UPDATE users SET active=0 WHERE id=2')
        self.assertEqual(self.send().status_code,401)
        with db.connect() as c:c.execute('UPDATE users SET active=1 WHERE id=2')
        self.assertEqual(self.client.delete(ROOT+'/'+self.device['id']+'/key',headers=self.auth()).status_code,204)
        self.assertEqual(self.send().status_code,401)

    def test_expired_or_other_account_jwt_cannot_use_signed_question(self):
        payload={'kb_id':'a','question':'question'}
        for h,status in [(self.auth(2,exp=int(time.time())-1),401),(self.auth(3),403),({},401)]:
            response=signed_request(self.client,'POST','/api/device/ask',self.device['device_key'],self.device['id'],payload,headers=h)
            self.assertEqual(response.status_code,status,response.text)

    def test_origin_forwarded_headers_cannot_claim_device_source(self):
        before=self.business()
        for key,value in [('Origin','https://evil.invalid'),('Referer','https://evil.invalid'),('X-Forwarded-For','192.0.2.99')]:
            response=self.send(headers={key:value})
            self.assertIn(response.status_code,(401,403),response.text)
        self.assertEqual(before,self.business())

    def test_body_caps_whitelist_text_and_array_boundaries(self):
        for path,limit in [(self.path,security.BODY_TELEMETRY),('/api/device/ask',security.BODY_QUESTION),(ROOT,security.BODY_SETTINGS)]:
            response=self.client.post(path,content=b' '* (limit+1))
            self.assertEqual(response.status_code,413,response.text)
            response=self.client.post(path,content=iter([b' '*limit,b'x']))
            self.assertEqual(response.status_code,413,response.text)
        for payload in [{**self.payload,'other':1},[self.payload],{**self.payload,'temperature':True},
                        {**self.payload,'temperature':86},{**self.payload,'humidity':'Infinity'}]:
            response=signed_request(self.client,'POST',self.path,self.device['device_key'],self.device['id'],payload)
            self.assertEqual(response.status_code,422,response.text)
        for payload in [{'kb_id':'a','question':'q','extra':True},{'kb_id':'a','question':'x'*2001},
                        {'kb_id':'x'*65,'question':'q'},{'kb_id':'a','question':'q','conversation_id':'x'*65},
                        {'kb_id':'a','question':['q']}]:
            response=signed_request(self.client,'POST','/api/device/ask',self.device['device_key'],self.device['id'],payload,headers=self.auth(2))
            self.assertEqual(response.status_code,422,response.text)
        for field,value in [('name','x'*81),('location','x'*121),('kb_id','x'*129),('hold_seconds',601)]:
            payload={'name':'x','location':'x','mode':'demo',field:value}
            self.assertEqual(self.client.post(ROOT,headers=self.auth(),json=payload).status_code,422)
        self.assertEqual(monitor.Resolution(note='x'*500).note,'x'*500)
        self.assertEqual(len(main.DeviceQuestion(kb_id='x'*64,question='x'*2000,conversation_id='x'*64).question),2000)
        self.assertEqual(monitor.Registration(name='x'*80,location='x'*120,kb_id='x'*128,mode='demo').name,'x'*80)

    def test_every_account_write_has_retry_after_and_shared_sql_state(self):
        path=ROOT+'/'+self.device['id']
        payload={'name':'x','location':'A','kb_id':'a'}
        with patch.object(security,'now',return_value=1800000001):
            statuses=[]
            for _ in range(13):
                response=self.client.put(path,headers=self.auth(),json=payload)
                statuses.append(response.status_code)
            self.assertEqual(statuses,[200]*12+[429])
            self.assertEqual(response.headers['Retry-After'],'59')
            with db.connect() as c:
                stored=[dict(r) for r in c.execute('SELECT * FROM environment_rate_buckets')]
            self.assertTrue(stored)
            other=TestClient(main.app)
            self.addCleanup(other.close)
            self.assertEqual(other.put(path,headers=self.auth(),json=payload).status_code,429)

    def test_rate_budgets_are_isolated_by_sql_tenant_and_source_ip(self):
        with db.connect() as c:
            before=[tuple(row) for row in c.execute('SELECT * FROM environment_rate_buckets ORDER BY id')]
        response=self.client.put(ROOT+'/'+self.device['id'],headers=self.auth(3),json={'name':'x','location':'x'})
        self.assertEqual(response.status_code,403)
        with db.connect() as c:
            self.assertEqual(before,[tuple(row) for row in c.execute('SELECT * FROM environment_rate_buckets ORDER BY id')])
        with db.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            for _ in range(12):self.assertIsNone(security.budget(c,'tenant-a',2,'device','192.0.2.1','settings'))
            self.assertIsNotNone(security.budget(c,'tenant-a',2,'device','192.0.2.1','settings'))
            self.assertIsNone(security.budget(c,'tenant-b',2,'device','192.0.2.1','settings'))
            self.assertIsNone(security.budget(c,'tenant-a',2,'device','192.0.2.2','settings'))

    def test_signed_device_cannot_select_another_tenant_or_knowledge_base(self):
        before=self.business()
        response=signed_request(self.client,'POST','/api/device/ask',self.device['device_key'],self.device['id'],
                                {'kb_id':'b','question':'question'},headers=self.auth(2))
        self.assertEqual(response.status_code,404,response.text)
        self.assertEqual(before,self.business())


if __name__=='__main__':
    unittest.main()
