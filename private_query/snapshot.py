"""Initialize a separate fictional SQLite snapshot and dedicated test token."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3

KST = timezone(timedelta(hours=9))


def initialize(directory):
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(str(directory), 0o700)
    env_path = directory / 'private.env'
    # Never rotate an existing link or replace any existing database implicitly.
    if any((directory / name).exists() for name in ['private.env', 'access-token', 'demo.db']):
        raise ValueError('Private demo already initialized; refusing to replace credentials or DB')
    token = secrets.token_hex(32)
    created = datetime.now(KST)
    expires = created + timedelta(days=1)
    db_path = directory / 'demo.db'
    try:
        with sqlite3.connect(str(db_path)) as db:
            db.execute('CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT NOT NULL)')
            db.executemany('INSERT INTO metadata VALUES (?,?)', [
                ('data_kind', 'synthetic'), ('snapshot_created_at_kst', created.isoformat()),
                ('verification_code', 'SCANNER-PRIVATE-DEMO-V1')])
            db.execute('CREATE TABLE demo_quotes (date TEXT, ticker TEXT PRIMARY KEY, name TEXT, volume INTEGER)')
            db.executemany('INSERT INTO demo_quotes VALUES (?,?,?,?)', [
                ('2026-12-02','900001','가상테스트 A',1200),
                ('2026-12-02','900002','가상테스트 B',0),
                ('2026-12-02','900003','가상테스트 C',None)])
        os.chmod(str(db_path), 0o600)
        for path, content in [
            (directory / 'access-token', token+'\n'),
            (env_path, 'PRIVATE_QUERY_DB='+str(db_path)+'\nPRIVATE_QUERY_TOKEN_SHA256='+hashlib.sha256(token.encode()).hexdigest()+
             '\nPRIVATE_QUERY_TOKEN_EXPIRES_AT='+expires.isoformat()+'\n')]:
            fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                stream.write(content)
    except Exception:
        # Fail closed; do not expose a partially initialized gateway.
        raise
    return {'data_kind':'synthetic', 'expires_at_kst':expires.isoformat(), 'raw_token_printed':False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True)
    args = parser.parse_args()
    print(json.dumps(initialize(args.directory), ensure_ascii=False))
