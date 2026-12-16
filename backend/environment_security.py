"""SQL-backed device authentication and budgets shared by all application workers."""
import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import time

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

import access
import org_policy
import db
import environment_notices as notices

log = logging.getLogger(__name__)
MAX_SKEW = 60
KEY_TTL = 86400
BODY_TELEMETRY = 1024
BODY_QUESTION = 16384
BODY_SETTINGS = 4096
TABLES = ('environment_request_nonces', 'environment_rate_buckets')
DEVICE_COLUMNS = {
    'tenant_id': "VARCHAR(128) NOT NULL DEFAULT 'local'",
    'enabled': 'INTEGER NOT NULL DEFAULT 1',
    'credential_account_id': 'BIGINT',
    'credential_account_version': 'BIGINT',
    'key_expires_at': 'DOUBLE',
    'secret_ciphertext': 'VARCHAR(256)',
}
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS environment_request_nonces (
        tenant_id VARCHAR(128) NOT NULL, device_id VARCHAR(32) NOT NULL,
        nonce VARCHAR(64) NOT NULL, expires_at DOUBLE NOT NULL,
        PRIMARY KEY(tenant_id,device_id,nonce))""",
    """CREATE TABLE IF NOT EXISTS environment_rate_buckets (
        id VARCHAR(64) NOT NULL PRIMARY KEY, tenant_id VARCHAR(128) NOT NULL,
        window_start DOUBLE NOT NULL, requests INTEGER NOT NULL, expires_at DOUBLE NOT NULL)""",
)


def now():
    return time.time()


def reject(code, status=401, *, retry=None):
    # Never log keys, JWTs, signatures, bodies, or byte-by-byte signature differences.
    log.warning('environment_security_reject code=%s', code)
    headers = {'Retry-After': str(max(1, math.ceil(retry)))} if retry is not None else None
    raise HTTPException(status, {'code': code}, headers=headers)


def init_sqlite(connection):
    columns = {row[1] for row in connection.execute('PRAGMA table_info(environment_devices)')}
    for name, ddl in DEVICE_COLUMNS.items():
        if name not in columns:
            connection.execute(f'ALTER TABLE environment_devices ADD COLUMN {name} {ddl}')
    for sql in SCHEMA:
        connection.execute(sql)
    connection.execute('''UPDATE environment_devices SET tenant_id=COALESCE(
        (SELECT tenant_id FROM knowledge_bases WHERE knowledge_bases.id=environment_devices.kb_id),'local')
        WHERE credential_account_id IS NULL''')
    connection.execute('CREATE INDEX IF NOT EXISTS environment_nonce_expiry ON environment_request_nonces(expires_at)')
    connection.execute('CREATE INDEX IF NOT EXISTS environment_budget_expiry ON environment_rate_buckets(expires_at)')


def cipher():
    secret = os.environ.get('JWT_SECRET', '')
    if len(secret) < 32:
        raise RuntimeError('device_secret_encryption_key_not_configured')
    key = hashlib.sha256(('environment-device-v1:' + secret).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def issue(connection, device_id, account_id, *, ttl=KEY_TTL):
    account = connection.execute('SELECT id,active,token_version FROM users WHERE id=?', (account_id,)).fetchone()
    if account is None or not account['active']:
        reject('device_account_unavailable', 422)
    secret = secrets.token_urlsafe(32)
    expires = now() + ttl
    connection.execute('''UPDATE environment_devices SET secret_hash=?,secret_ciphertext=?,
        credential_account_id=?,credential_account_version=?,key_expires_at=? WHERE id=?''',
        (hashlib.sha256(secret.encode()).hexdigest(), cipher().encrypt(secret.encode()).decode(),
         account_id, account['token_version'], expires, device_id))
    return {'device_key': secret, 'key_expires_at': expires, 'credential_account_id': account_id}


def active_device(connection, device_id, *, account_id=None):
    row = connection.execute('''SELECT d.*,u.active AS account_active,u.token_version AS account_version
        FROM environment_devices d LEFT JOIN users u ON u.id=d.credential_account_id WHERE d.id=?''',
        (device_id,)).fetchone()
    if row is None or row['mode'] != 'live' or not row['enabled'] or not row['secret_ciphertext']:
        reject('device_credential_unavailable')
    if row['key_expires_at'] is None or row['key_expires_at'] <= now():
        reject('device_credential_expired')
    if not row['account_active'] or row['account_version'] != row['credential_account_version']:
        reject('device_account_revoked')
    if account_id is not None and row['credential_account_id'] != account_id:
        reject('device_account_mismatch', 403)
    return row


def canonical(method, target, timestamp, nonce, body):
    return '\n'.join(['env-v1', method.upper(), target, str(timestamp), nonce, hashlib.sha256(body).hexdigest()]).encode()


def signing_headers(secret, device_id, method, target, body, *, timestamp=None, nonce=None):
    """Wire-compatible reference for firmware/tests; never transmits the key."""
    timestamp = str(int(now()) if timestamp is None else timestamp)
    nonce = nonce or secrets.token_hex(16)
    signature = hmac.new(secret.encode(), canonical(method,target,timestamp,nonce,body), hashlib.sha256).hexdigest()
    return {'X-Device-Id': device_id, 'X-Device-Timestamp': timestamp,
            'X-Device-Nonce': nonce, 'X-Device-Signature': signature}


def peer_ip(request):
    # Never parse a client-supplied X-Forwarded-For. Run uvicorn with --no-proxy-headers.
    return request.client.host if request.client else 'unknown'


def cleanup(connection, table, key, moment):
    rows = connection.execute(f'SELECT {key} FROM {table} WHERE expires_at<? LIMIT 100', (moment,)).fetchall()
    if table == 'environment_rate_buckets':
        connection.executemany('DELETE FROM environment_rate_buckets WHERE id=?', [(row[0],) for row in rows])
    else:
        # Nonces have a composite key; the bounded subquery is read before deletion for MySQL compatibility.
        rows = connection.execute('SELECT tenant_id,device_id,nonce FROM environment_request_nonces WHERE expires_at<? LIMIT 100', (moment,)).fetchall()
        connection.executemany('DELETE FROM environment_request_nonces WHERE tenant_id=? AND device_id=? AND nonce=?', [tuple(row) for row in rows])


def budget(connection, tenant, actor, device_id, ip, group, *, telemetry=False):
    """Caller holds BEGIN IMMEDIATE (the MySQL adapter holds the shared write guard)."""
    moment = now()
    window = math.floor(moment / 60) * 60
    # The resource/IP budget cannot be bypassed by changing an alarm ID or query string.
    scopes = [([tenant, actor, device_id, ip, group], 30 if telemetry else 12),
              ([tenant, actor, 'all-resources'], 120), ([tenant, ip, 'all-actors'], 240)]
    pending = []
    for scope, limit in scopes:
        identity = hashlib.sha256(json.dumps(scope, separators=(',', ':')).encode()).hexdigest()
        row = connection.execute('SELECT window_start,requests FROM environment_rate_buckets WHERE id=?', (identity,)).fetchone()
        count = row['requests'] if row and row['window_start'] == window else 0
        if count >= limit:
            return max(1, math.ceil(window + 60 - moment))
        pending.append((identity, count+1))
    for identity,count in pending:
        connection.execute('''INSERT INTO environment_rate_buckets(id,tenant_id,window_start,requests,expires_at)
            VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET window_start=excluded.window_start,
            requests=excluded.requests,expires_at=excluded.expires_at''', (identity,tenant,window,count,window+120))
    cleanup(connection,'environment_rate_buckets','id',moment)
    return None


async def authenticate_device(request: Request, *, user=None):
    headers = request.headers
    device_id = headers.get('x-device-id', '')
    timestamp = headers.get('x-device-timestamp', '')
    nonce = headers.get('x-device-nonce', '')
    signature = headers.get('x-device-signature', '')
    if not (re.fullmatch('[0-9a-f]{32}',device_id) and re.fullmatch('[0-9]{10,11}',timestamp)
            and re.fullmatch('[0-9a-f]{32,64}',nonce) and re.fullmatch('[0-9a-f]{64}',signature)):
        reject('device_source_missing_or_malformed')
    if int(timestamp) > now()+5 or now()-int(timestamp) > MAX_SKEW:
        reject('device_source_expired')
    if request.path_params.get('device_id',device_id) != device_id:
        reject('device_source_target_mismatch')
    if any(headers.get(k) for k in ('origin','referer','forwarded','x-forwarded-for')):
        reject('device_source_headers_not_allowed')
    if user is None and headers.get('authorization'):
        reject('device_source_unexpected_account_token')
    body = await request.body()
    target = request.url.path + (('?' + request.url.query) if request.url.query else '')
    return await run_in_threadpool(verify_and_budget, request, device_id, timestamp, nonce, signature, body, target, user)


def verify_and_budget(request, device_id, timestamp, nonce, signature, body, target, user):
    retry = None
    with db.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = active_device(connection,device_id,account_id=user['id'] if user else None)
        try:
            secret = cipher().decrypt(row['secret_ciphertext'].encode())
        except InvalidToken:
            reject('device_credential_unavailable')
        expected = hmac.new(secret,canonical(request.method,target,timestamp,nonce,body),hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected,signature):
            reject('device_source_invalid')
        if connection.execute('SELECT 1 FROM environment_request_nonces WHERE tenant_id=? AND device_id=? AND nonce=?',
                              (row['tenant_id'],device_id,nonce)).fetchone():
            reject('device_source_replayed')
        retry = budget(connection,row['tenant_id'],row['credential_account_id'],device_id,peer_ip(request),
                       'telemetry' if request.url.path.endswith('/telemetry') else 'ask',telemetry=request.url.path.endswith('/telemetry'))
        if retry is None:
            connection.execute('INSERT INTO environment_request_nonces VALUES(?,?,?,?)',
                               (row['tenant_id'],device_id,nonce,int(timestamp)+MAX_SKEW+1))
        cleanup(connection,'environment_request_nonces','nonce',now())
        context = {'id':device_id,'tenant_id':row['tenant_id'],'secret_hash':row['secret_hash'],
                   'account_id':row['credential_account_id']}
    # Over-budget traffic cannot grow the nonce ledger. No business table is touched.
    if retry:
        reject('device_write_budget_exceeded',429,retry=retry)
    return context


def recheck(connection, credential):
    row = active_device(connection,credential['id'],account_id=credential['account_id'])
    if row['secret_hash'] != credential['secret_hash'] or row['tenant_id'] != credential['tenant_id']:
        reject('device_credential_changed')
    return row


def account_budget(request, actor, *, kb_id=None, sampling=False):
    resource = request.path_params.get('device_id','account:'+str(actor['id']))
    tenant = 'local'
    with db.connect() as connection:
        connection.execute('BEGIN IMMEDIATE')
        account = connection.execute(f'SELECT active,token_version,{access.ACCOUNT_ROLE_SQL} AS role,department FROM users WHERE id=?',(actor['id'],)).fetchone()
        if account is None or not account['active'] or account['token_version'] != actor['token_version']:
            reject('account_revoked')
        group = request.scope['route'].name
        if account['role'] != 'admin':
            # Do not let unauthorized requests debit another tenant's shared IP budget.
            if group not in {'read_notification','resolve','guidance','change_work_order'}:
                reject('environment_admin_required',403)
            scope = access.Scope(account['role'], account['department'])
            department = notices.department_for(scope) if group in {'read_notification', 'guidance'} else None
            alarm = notices.visible_device(connection, request.path_params.get('alarm_id'), actor['id'], department)
            if alarm is None and group in {'change_work_order','guidance'} and org_policy.device_access(connection,scope,resource):
                alarm = connection.execute('SELECT device_id FROM environment_alarms WHERE id=? AND device_id=?',
                                           (request.path_params.get('alarm_id'),resource)).fetchone()
            if alarm is None or request.path_params.get('device_id',alarm['device_id']) != alarm['device_id']:
                reject('environment_alarm_unavailable',404)
        if 'alarm_id' in request.path_params and 'device_id' not in request.path_params:
            alarm = connection.execute('SELECT device_id FROM environment_alarms WHERE id=?',(request.path_params['alarm_id'],)).fetchone()
            if alarm:
                resource = alarm['device_id']
        row = connection.execute('SELECT tenant_id FROM environment_devices WHERE id=?',(resource,)).fetchone()
        if row:
            tenant = row['tenant_id']
        elif kb_id:
            kb = connection.execute('SELECT tenant_id FROM knowledge_bases WHERE id=?',(kb_id,)).fetchone()
            if kb:
                tenant = kb['tenant_id']
        retry = budget(connection,tenant,actor['id'],resource,peer_ip(request),group,telemetry=sampling)
    if retry:
        reject('environment_write_budget_exceeded',429,retry=retry)


class WriteBoundary:
    """Bound raw bodies before JSON parsing, including chunked requests and false Content-Length."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get('path','')
        protected = path == '/api/device/ask' or path.startswith('/api/environment/')
        if scope['type'] != 'http' or scope.get('method') not in {'POST','PUT','PATCH','DELETE'} or not protected:
            return await self.app(scope,receive,send)
        limit = BODY_QUESTION if path == '/api/device/ask' else BODY_TELEMETRY if path.endswith(('/telemetry','/simulate')) else BODY_SETTINGS
        headers = {k.decode('latin-1').lower():v.decode('latin-1') for k,v in scope['headers']}
        def response(code,status):
            log.warning('environment_security_reject code=%s',code)
            return JSONResponse({'detail':{'code':code}},status_code=status)
        # Browser writes use same-origin bearer authorization; hardware endpoints also require HMAC.
        # TLS can terminate before the application. Compare browser writes with the
        # configured public origin, retaining direct same-origin checks in development.
        expected_origin = os.getenv('KB_PUBLIC_WEB_ORIGIN') or scope.get('scheme','http')+'://'+headers.get('host','')
        if headers.get('origin') and headers['origin'] != expected_origin:
            return await response('write_origin_rejected',403)(scope,receive,send)
        try:
            declared = int(headers.get('content-length','0'))
            if declared < 0:
                raise ValueError
        except ValueError:
            return await response('invalid_content_length',400)(scope,receive,send)
        if declared > limit:
            return await response('request_body_too_large',413)(scope,receive,send)
        body = bytearray()
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            body.extend(message.get('body',b''))
            if len(body) > limit:
                return await response('request_body_too_large',413)(scope,receive,send)
            if not message.get('more_body',False):
                break
        delivered = False
        async def replay():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {'type':'http.request','body':bytes(body),'more_body':False}
            return await receive()
        await self.app(scope,replay,send)
