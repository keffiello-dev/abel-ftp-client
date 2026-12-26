"""Durable, idempotent state migration and single-writer ownership."""
import hashlib
import json
import os
import tempfile
from pathlib import Path
from dataclasses import asdict
from PySide6.QtCore import QLockFile
from .profiles import ProfileStore, atomic_json
from .jobs import QueueStore

def connection_fingerprint(profile):
    values=[profile.protocol,profile.host.strip().casefold(),profile.port,profile.username]
    return hashlib.sha256(json.dumps(values,separators=(',',':')).encode()).hexdigest()

def acquire_instance_lock(root):
    root=Path(root);root.mkdir(parents=True,exist_ok=True)
    lock=QLockFile(str(root/'client.lock'))
    if not lock.tryLock(0):
        raise RuntimeError('ABEL FTP Client is al geopend. Sluit de andere instantie eerst.')
    return lock

def snapshot_file(source,destination):
    source=Path(source);destination=Path(destination)
    if destination.exists():return
    destination.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(dir=destination.parent,prefix='.snapshot-')
    try:
        with os.fdopen(fd,'wb') as stream:
            stream.write(source.read_bytes());stream.flush();os.fsync(stream.fileno())
        os.replace(temp,destination)
    finally:Path(temp).unlink(missing_ok=True)

def migrate_state(root):
    root=Path(root);p=root/'profiles.json';q=root/'queue-v2.json'
    # Validate BOTH inputs before creating snapshots or changing either file.
    profiles=ProfileStore(p).load();jobs=QueueStore(q).load()
    pending=[]
    for path in (p,q):
        if not path.exists():continue
        raw=json.loads(path.read_text(encoding='utf-8'))
        if isinstance(raw,list) or raw.get('schema')!=3:pending.append(path)
    for path in pending:snapshot_file(path,root/'migration-v3'/path.name)
    if p in pending:ProfileStore(p).save(profiles)
    if q in pending:QueueStore(q).save(jobs)
