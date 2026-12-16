"""Seed a new isolated SQLite directory, never overwrite an existing DB.

Set KB_DATA_DIR and EVAL_PASSWORD. Then start main:app with that KB_DATA_DIR
and an independent QDRANT_URL; its worker indexes the example documents.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys

from dataset_support import DEFAULT_DATASET, document_id, load_dataset


DEFAULT_ACCOUNTS = {
    'admin': 'eval_admin', 'public': 'eval_public', '财务部': 'eval_finance',
    '研发部': 'eval_dev', '人力资源部': 'eval_hr', '采购部': 'eval_purchase',
}


def seed_accounts(connection, password, accounts=None):
    """Shared fixture accounts; custom department-to-login mapping stays isolated."""
    from pwdlib import PasswordHash
    passwords = PasswordHash.recommended()
    for department, username in (accounts or DEFAULT_ACCOUNTS).items():
        role = 'admin' if department == 'admin' else 'user'
        scope = None if department in {'admin', 'public'} else department
        connection.execute(
            'INSERT INTO users(username,password_hash,role,department) VALUES(?,?,?,?)',
            (username, passwords.hash(password), role, scope))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dataset', type=Path, default=DEFAULT_DATASET)
    args = parser.parse_args()
    repo=Path(__file__).resolve().parent.parent
    sys.path.insert(0,str(repo/'backend'))
    directory=os.environ.get('KB_DATA_DIR')
    if not directory or Path(directory).resolve()==(repo/'backend/data').resolve():
        raise SystemExit('KB_DATA_DIR must explicitly name a separate eval directory')
    if any(Path(directory).glob('app.sqlite3*')):
        raise SystemExit('Existing database refused; choose a new eval directory')
    password=os.environ.get('EVAL_PASSWORD','')
    if not 12<=len(password)<=256:
        raise SystemExit('EVAL_PASSWORD must contain 12–256 characters')
    dataset=load_dataset(args.dataset, repo)
    field = dataset.get('metrics_version') == 'field-v1-quote-passages'
    hard = field or dataset.get('metrics_version') in {'hard-v1-quote-passages', 'temporal-v1-quote-passages'}
    if hard:
        collection = os.getenv('QDRANT_COLLECTION_NAME', '')
        if not collection.startswith('eval_hard_'):
            raise SystemExit('Hard fixture requires a fresh QDRANT_COLLECTION_NAME with eval_hard_ prefix')
        import qdrant_connection
        with qdrant_connection.client() as client:
            if client.collection_exists(collection):
                raise SystemExit('Existing Qdrant collection refused; choose a new collection')
    import db
    if db.mysql_enabled():
        raise SystemExit('This fixture command only supports isolated SQLite')
    import example_documents
    db.init()
    with db.connect() as c:
        seed_accounts(c, password)
        c.execute("INSERT INTO knowledge_bases(id,name,description,visibility) VALUES(?,?,?,'public')",(dataset['fixture_kb_id'],dataset['id']+'评估隔离库','Fictional source-verified disposable fixture'))
        added,skipped=([],0) if field else example_documents.insert(c,dataset['fixture_kb_id'])
        for item in dataset.get('additional_documents', []):
            path=repo/'backend/example_documents'/item['path']
            raw=path.read_bytes()
            identity=document_id(dataset['fixture_kb_id'],path.name)
            c.execute('''INSERT INTO documents(id,kb_id,filename,content,content_digest,classification,department)
                         VALUES(?,?,?,?,?,?,?)''',
                      (identity,dataset['fixture_kb_id'],path.name,raw,hashlib.sha256(raw).hexdigest(),
                       item['classification'],item['department']))
            added.append(identity)
    print(json.dumps(dict(kb_id=dataset['fixture_kb_id'],added_count=len(added),skipped=skipped,
                          dataset_sha256=hashlib.sha256(args.dataset.read_bytes()).hexdigest())))


if __name__=='__main__':main()
