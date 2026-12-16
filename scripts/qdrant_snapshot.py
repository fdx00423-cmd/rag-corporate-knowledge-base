"""Export a listed, size- and checksum-checked Qdrant snapshot."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from urllib.parse import quote

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'backend'))
import db
import qdrant_connection
from vector_store import COLLECTION_NAME


def verify_restore(url, path, expected_points):
    """Require an empty disposable target, restore, then compare exact count."""
    from qdrant_client import QdrantClient

    with closing(QdrantClient(url=url, timeout=180, check_compatibility=False)) as target:
        deadline = time.monotonic() + 60
        while True:
            try:
                collections = target.get_collections().collections
                break
            except Exception:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        if collections:
            raise ValueError('snapshot_verification_target_must_be_empty')
        with path.open('rb') as file:
            response = httpx.post(url.rstrip('/') + f'/collections/{COLLECTION_NAME}/snapshots/upload',
                params={'priority': 'snapshot'}, files={'snapshot': (path.name, file)},
                timeout=180, trust_env=False)
        if response.status_code != 200:
            raise ValueError(f'snapshot_restore_http_{response.status_code}: {response.text}')
        actual = target.count(COLLECTION_NAME, exact=True).count
        if actual != expected_points:
            raise ValueError(f'snapshot_restored_count_mismatch: {actual} != {expected_points}')
        return dict(ok=True, expected_points=expected_points, restored_points=actual)


def download(output, *, verify_url=None):
    url = os.environ['QDRANT_URL'].rstrip('/')
    if verify_url and verify_url.rstrip('/') == url:
        raise ValueError('verification_target_must_differ_from_source')
    headers = {'api-key': os.environ['QDRANT_API_KEY']} if os.getenv('QDRANT_API_KEY') else {}
    with qdrant_connection.client(timeout=180) as qdrant:
        expected_points = qdrant.count(COLLECTION_NAME, exact=True).count
        snapshot = qdrant.create_snapshot(COLLECTION_NAME, wait=True)
        try:
            matches = [item for item in qdrant.list_snapshots(COLLECTION_NAME) if item.name == snapshot.name]
            if len(matches) != 1 or matches[0].size <= 0:
                raise ValueError('snapshot_not_listed_or_empty')
            listed = matches[0]
            endpoint = f'{url}/collections/{COLLECTION_NAME}/snapshots/{quote(snapshot.name, safe="")}'
            with tempfile.TemporaryDirectory(prefix='qdrant-snapshot-') as directory:
                path = Path(directory) / 'qdrant.snapshot'
                digest, size = sha256(), 0
                with path.open('wb') as saved, httpx.stream('GET', endpoint, headers=headers,
                        timeout=180, trust_env=False) as response:
                    response.raise_for_status()
                    for block in response.iter_bytes():
                        saved.write(block)
                        digest.update(block)
                        size += len(block)
                if not size or size != listed.size or size != snapshot.size:
                    raise ValueError('snapshot_download_listed_size_mismatch')
                checksum = listed.checksum or snapshot.checksum
                if not checksum:
                    raise ValueError('snapshot_server_checksum_unavailable')
                if digest.hexdigest() != checksum.lower():
                    raise ValueError('snapshot_checksum_mismatch')
                verification = verify_restore(verify_url, path, expected_points) if verify_url else None
                if qdrant.count(COLLECTION_NAME, exact=True).count != expected_points:
                    raise ValueError('snapshot_source_changed_during_backup')
                with path.open('rb') as saved:
                    for block in iter(lambda: saved.read(1024 * 1024), b''):
                        output.write(block)
                output.flush()
                result = dict(snapshot_available=True, listed=True, size=size, listed_size=listed.size,
                    sha256=digest.hexdigest(), server_checksum=checksum, source_points=expected_points,
                    restore_verification=verification)
                print(json.dumps(result, ensure_ascii=False), file=sys.stderr)
                return result
        finally:
            try:
                qdrant.delete_snapshot(COLLECTION_NAME, snapshot.name, wait=True)
            except Exception as error:
                print(json.dumps(dict(snapshot_cleanup_error=type(error).__name__)), file=sys.stderr)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-url', help='Empty disposable Qdrant instance used by backup.sh --verify')
    args = parser.parse_args()
    try:
        download(sys.stdout.buffer, verify_url=args.verify_url)
    except Exception as error:
        print(json.dumps(dict(snapshot_available=False, error=type(error).__name__, reason=str(error)),
                         ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
