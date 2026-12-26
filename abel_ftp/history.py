import json
import time
import uuid
from pathlib import Path
from dataclasses import asdict
from .profiles import atomic_json
from .jobs import Job,FileIdentity
from .migration import connection_fingerprint

class HistoryStore:
    def __init__(self,root):self.path=Path(root)/'history.json'
    def records(self):
        if not self.path.exists():return []
        try:
            data=json.loads(self.path.read_text(encoding='utf-8'))
            if data['schema']!=1 or not isinstance(data['records'],list):raise ValueError()
            return data['records']
        except (ValueError,KeyError,TypeError) as exc:raise ValueError('Geschiedenis beschadigd; bestand blijft behouden.') from exc
    def archive(self,jobs,retained_ids):
        retained=set(retained_ids)|{j.id for j in jobs if j.state!='voltooid'};by_id={j.id:j for j in jobs}
        pending=list(retained)
        while pending:
            ident=pending.pop()
            if ident in by_id:
                for dep in by_id[ident].depends_on:
                    if dep not in retained:retained.add(dep);pending.append(dep)
        archived=[j for j in jobs if j.id not in retained]
        records=self.records();known={r['id'] for r in records}
        for j in archived:
            if j.id not in known:
                records.append({'id':j.id,'profile_id':j.profile_id,'local_path':j.local_path,'remote_path':j.remote_path,'direction':j.direction,'state':j.state,'time':time.time()})
        atomic_json(self.path,{'schema':1,'records':records})
        return [j for j in jobs if j.id in retained]
    def restore_job(self,record,profile):
        record.validate()
        if record.profile_id!=profile.id or record.connection_fingerprint!=connection_fingerprint(profile):raise ValueError('Herstelprofiel gewijzigd.')
        if record.old_sha256 is None:raise ValueError('Geen reservekopie beschikbaar.')
        # Caller downloads and verifies backup into this private local cache,
        # then binds actual source identity before explicit queue submission.
        ident=uuid.uuid4().hex;cache=self.path.parent/'restore-cache'/record.id
        return Job(ident,ident,profile.id,'upload',str(cache.resolve()),record.target_path,FileIdentity(0,None),state='gepauzeerd',connection_fingerprint=record.connection_fingerprint,restore_intent=True)
