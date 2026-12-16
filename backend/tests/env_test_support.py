"""Synthetic credentials for real device requests in isolated SQL fixtures."""
import json

import environment_security


def body_bytes(payload):
    return json.dumps(payload,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()


def signed_request(client, method, path, secret, device_id, payload=None, *, headers=None, **signing):
    body = body_bytes(payload) if payload is not None else b''
    source = environment_security.signing_headers(secret,device_id,method,path,body,**signing)
    return client.request(method,path,headers={'Content-Type':'application/json',**(headers or {}),**source},content=body)
