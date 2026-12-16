"""Exercise the optional migration in a disposable local MySQL 8.4 container."""

import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

REPO=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(REPO/'backend'))
import freshness
import mysql_storage
from migrate_snapshot_cache_mysql import install
import semantic_cache
import source_cache
import sources


def run():
    name='kb-perf-mysql-'+secrets.token_hex(4)
    password=secrets.token_hex(18)
    subprocess.run(['docker','run','--detach','--rm','--name',name,'--publish','127.0.0.1::3306',
                    '--env','MYSQL_DATABASE=perf','--env','MYSQL_ROOT_HOST=%',
                    '--env','MYSQL_ROOT_PASSWORD='+password,'mysql:8.4'],check=True,stdout=subprocess.DEVNULL)
    try:
        binding=subprocess.check_output(['docker','port',name,'3306/tcp'],text=True).strip()
        port=int(binding.rsplit(':',1)[1])
        with TemporaryDirectory() as directory:
            config=Path(directory)/'mysql.json'
            config.write_text(json.dumps(dict(host='127.0.0.1',port=port,user='root',password=password,database='perf')))
            with patch.dict(os.environ,KB_MYSQL_CONFIG=str(config)):
                import pymysql

                for _ in range(60):
                    try:
                        with mysql_storage.raw_connection() as connection, connection.cursor() as cursor:
                            cursor.execute('SELECT 1')
                        break
                    except pymysql.MySQLError:
                        time.sleep(1)
                else:
                    raise RuntimeError('Local MySQL did not start')
                with mysql_storage.raw_connection() as connection, connection.cursor() as cursor:
                    for ddl in (REPO/'backend/mysql_schema.sql').read_text(encoding='utf-8').split(';'):
                        if ddl.strip():
                            cursor.execute(ddl)
                    cursor.execute('INSERT INTO rag_write_guard VALUES (1)')
                with mysql_storage.connect() as sql:
                    sql.execute("INSERT INTO knowledge_bases(id,name,description) VALUES('kb','fixture','')")
                    sql.execute("INSERT INTO documents(id,kb_id,filename,content) VALUES('doc','kb','file.txt',?)",(b'first text',))
                with mysql_storage.connect() as sql:
                    sql.execute('BEGIN')
                    baseline=semantic_cache.knowledge_revision(sql,'kb'),freshness.capture_knowledge(sql,'kb','user')
                    assert source_cache.document_sections(sql,'doc')[0].text=='first text'
                with mysql_storage.raw_connection() as connection, connection.cursor() as cursor:
                    install(cursor)
                    install(cursor)
                with mysql_storage.connect() as sql:
                    sql.execute('BEGIN')
                    with patch.object(semantic_cache,'_read_knowledge_revision',wraps=semantic_cache._read_knowledge_revision) as read:
                        for _ in range(3):
                            assert (semantic_cache.knowledge_revision(sql,'kb'),freshness.capture_knowledge(sql,'kb','user'))==baseline
                        assert read.call_count==1
                    with patch.object(sources,'sections',wraps=sources.sections) as parse:
                        for _ in range(2):
                            assert source_cache.document_sections(sql,'doc')[0].text=='first text'
                        assert parse.call_count==1
                    with mysql_storage.connect() as writer:
                        writer.execute('BEGIN IMMEDIATE')
                        writer.execute("UPDATE documents SET content=?,version=2 WHERE id='doc'",(b'second text',))
                        freshness.next_change_seq(writer,'kb')
                        writer.execute("""INSERT INTO document_chunks(chunk_id,document_id,version,locator,excerpt,digest,indexed_at)
                            VALUES('chunk','doc',2,'{}','second text','digest','2026-12-02')""")
                    assert source_cache.document_sections(sql,'doc')[0].text=='first text'
                    assert semantic_cache.knowledge_revision(sql,'kb')==baseline[0]
                with mysql_storage.connect() as sql:
                    sql.execute('BEGIN')
                    edited=semantic_cache.knowledge_revision(sql,'kb'),freshness.capture_knowledge(sql,'kb','user')
                    assert edited[0]!=baseline[0] and edited[1]['fingerprint']!=baseline[1]['fingerprint']
                    assert source_cache.document_sections(sql,'doc')[0].text=='second text'
                with mysql_storage.connect() as sql:
                    sql.execute('BEGIN IMMEDIATE')
                    sql.execute("UPDATE document_chunks SET indexed_at='2026-12-03' WHERE chunk_id='chunk'")
                    assert semantic_cache.knowledge_revision(sql,'kb')!=edited[0]
                    sql.execute("UPDATE documents SET department='财务部' WHERE id='doc'")
                    assert freshness.capture_knowledge(sql,'kb','user')['fingerprint']!=edited[1]['fingerprint']
        print('MySQL 8.4 migration, rerun, fallback equivalence, warm reuse, MVCC, edit, chunk and department invalidation passed.')
    finally:
        subprocess.run(['docker','stop',name],check=False,stdout=subprocess.DEVNULL)


if __name__=='__main__':
    run()
