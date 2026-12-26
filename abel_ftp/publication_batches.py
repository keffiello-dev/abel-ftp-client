"""Durable website content baselines and publication batches."""
import json
from dataclasses import dataclass, asdict
from pathlib import Path
import time
import uuid
import posixpath
import threading
from .website_projects import WebsiteProject
from .jobs import Job, FileIdentity
from .migration import connection_fingerprint
from .publication import overlaps
from .profiles import atomic_json
from .website_projects import identifier, digest, relative_path

@dataclass(frozen=True)
class BaselineEntry:
    relative_path: str
    local_sha256: str
    remote_sha256: str
    verified_order: int=0
    def validate(self):
        relative_path(self.relative_path);digest(self.local_sha256);digest(self.remote_sha256)
        if self.local_sha256!=self.remote_sha256:raise ValueError('Basis is niet geverifieerd.')
        if type(self.verified_order) is not int or self.verified_order<0:raise ValueError('Ongeldige basisvolgorde.')

class BaselineStore:
    def __init__(self,root):self.root=Path(root)
    def load(self,project_id):
        path=self.root/(identifier(project_id)+'.json')
        if not path.exists():return {}
        try:
            raw=json.loads(path.read_text(encoding='utf-8'))
            if raw['schema']!=1 or not isinstance(raw['entries'],list):raise ValueError()
            result={}
            for data in raw['entries']:
                e=BaselineEntry(**data);e.validate()
                if e.relative_path in result:raise ValueError()
                result[e.relative_path]=e
            return result
        except (OSError,ValueError,TypeError,KeyError) as exc:raise ValueError('Websitebasis beschadigd; automatische selectie geblokkeerd.') from exc
    def update_verified(self,project_id,entry):
        entry.validate();data=self.load(project_id);previous=data.get(entry.relative_path)
        if previous and previous.verified_order>entry.verified_order:return
        if previous==entry:return
        data[entry.relative_path]=entry
        atomic_json(self.root/(identifier(project_id)+'.json'),{'schema':1,'entries':[asdict(e) for e in data.values()]})

BATCH_STATES={'voorbereid','bezig','volledig','gedeeltelijk','herstel nodig','hersteld','gedeeltelijk hersteld'}
FILE_RESULTS={'wachtend','bezig','gepauzeerd','voltooid','mislukt','geannuleerd','overgeslagen','geblokkeerd','opnieuw proberen'}

@dataclass
class BatchFile:
    relative_path: str
    job_id: str
    journal_id: str|None
    before_sha256: str|None
    after_sha256: str|None
    expected_absent: bool
    result: str='wachtend'
    is_dir: bool=False
    verified_order: int=0
    restored_order: int=0
    def validate(self):
        relative_path(self.relative_path);identifier(self.job_id)
        if self.journal_id is not None:identifier(self.journal_id)
        for h in (self.before_sha256,self.after_sha256):
            if h is not None:digest(h)
        if type(self.expected_absent) is not bool or type(self.is_dir) is not bool or self.result not in FILE_RESULTS:raise ValueError('Ongeldig publicatieresultaat.')
        if not self.is_dir and self.after_sha256 is None:raise ValueError('Publicatie mist bronhash.')
        if type(self.verified_order) is not int or self.verified_order<0:raise ValueError('Ongeldige bestandsvolgorde.')
        if type(self.restored_order) is not int or self.restored_order<0:raise ValueError('Ongeldige herstelvolgorde.')
        if self.restored_order and (self.is_dir or self.before_sha256 is None or self.restored_order<=self.verified_order):raise ValueError('Ongeldig herstelbewijs.')
        if self.expected_absent!=(self.before_sha256 is None) and not self.is_dir:raise ValueError('Publicatie mist verwachte doeltoestand.')

@dataclass
class PublicationBatch:
    id: str
    project_snapshot: dict
    created_at: float
    files: list[BatchFile]
    state: str='voorbereid'
    restores_batch_id: str|None=None
    def validate(self):
        identifier(self.id);WebsiteProject(**self.project_snapshot).validate(check_local=False)
        if self.restores_batch_id is not None:identifier(self.restores_batch_id)
        if self.state not in BATCH_STATES or not isinstance(self.created_at,(int,float)) or self.created_at<0:raise ValueError('Ongeldig publicatiemanifest.')
        for f in self.files:f.validate()
        if len({f.job_id for f in self.files})!=len(self.files) or len({f.relative_path for f in self.files})!=len(self.files):raise ValueError('Dubbele publicatiebestanden.')

class BatchStore:
    def __init__(self,root):
        self.root=Path(root);self.baselines=BaselineStore(self.root.parent/'website-baselines');self.lock=threading.RLock()
    def save(self,batch):
        batch.validate()
        with self.lock:atomic_json(self.root/(batch.id+'.json'),{'schema':1,**asdict(batch)})
    def load(self,batch_id):
        path=self.root/(identifier(batch_id)+'.json')
        try:
            raw=json.loads(path.read_text(encoding='utf-8'))
            if raw.pop('schema')!=1:raise ValueError()
            raw['files']=[BatchFile(**f) for f in raw['files']]
            batch=PublicationBatch(**raw);batch.validate()
            if batch.id!=batch_id:raise ValueError()
            return batch
        except (OSError,KeyError,TypeError,ValueError) as exc:raise ValueError('Publicatiemanifest beschadigd; herstel geblokkeerd, bestand blijft behouden.') from exc
    def list(self):
        with self.lock:
            return sorted([self.load(p.stem) for p in self.root.glob('*.json')],key=lambda b:b.created_at,reverse=True)
    def retained_ids(self):
        return {f.job_id for b in self.list() for f in b.files}
    def _status(self,batch):
        if any(f.restored_order for f in batch.files):
            return 'hersteld' if all(f.restored_order for f in batch.files) else 'gedeeltelijk hersteld'
        if batch.state=='hersteld':return 'hersteld'
        if all(f.result=='voltooid' for f in batch.files) and batch.files:return 'volledig'
        if any(f.journal_id and f.result!='voltooid' for f in batch.files):return 'herstel nodig'
        if any(f.result in ('mislukt','geannuleerd','overgeslagen','geblokkeerd') for f in batch.files):return 'gedeeltelijk'
        return 'bezig' if any(f.result!='wachtend' for f in batch.files) else 'voorbereid'
    def record_result(self,batch_id,job_id,journal,result):
        with self.lock:
            batch=self.load(batch_id);item=next((f for f in batch.files if f.job_id==job_id),None)
            if item is None:raise ValueError('Taak ontbreekt in publicatie.')
            original=None;original_item=None
            if batch.restores_batch_id and result=='voltooid':
                original=self.load(batch.restores_batch_id)
                original_item=next((f for f in original.files if f.relative_path==item.relative_path),None)
                if batch.project_snapshot!=original.project_snapshot or original_item is None or original_item.is_dir or original_item.before_sha256 is None or original_item.result!='voltooid' or item.after_sha256!=original_item.before_sha256 or item.before_sha256 not in (None,original_item.after_sha256) or journal is None or journal.verified_order<=original_item.verified_order:
                    raise ValueError('Herstel past niet bij oorspronkelijke publicatie.')
            if journal is not None:
                project=WebsiteProject(**batch.project_snapshot)
                if journal.job_id!=job_id or journal.connection_fingerprint!=project.connection_fingerprint or journal.target_path!=posixpath.join(project.remote_root,item.relative_path) or journal.source_sha256!=item.after_sha256 or journal.old_sha256!=item.before_sha256:raise ValueError('Journal past niet bij publicatie.')
                item.journal_id=journal.id
                if result=='voltooid' and journal.phase!='verified':raise ValueError('Publicatie nog niet geverifieerd.')
                if result=='voltooid':
                    if not journal.verified_order:raise ValueError('Publicatie mist duurzame verificatievolgorde.')
                    item.verified_order=journal.verified_order
            elif result=='voltooid' and not item.is_dir:raise ValueError('Geverifieerd journal ontbreekt.')
            item.result=result;batch.state=self._status(batch);self.save(batch)
            if result=='voltooid' and not item.is_dir:
                self.baselines.update_verified(batch.project_snapshot['id'],BaselineEntry(item.relative_path,item.after_sha256,item.after_sha256,item.verified_order))
            if original is not None:
                # Historical verified restore actions, accumulated per file. This
                # is not a claim about the server's current contents.
                original_item.restored_order=max(original_item.restored_order,item.verified_order)
                original.state=self._status(original);self.save(original)
            return batch
    def reconcile(self,journals,jobs):
        by_job={}
        for record in journals:
            previous=by_job.get(record.job_id)
            if previous is None or (record.attempt_order,record.id)>(previous.attempt_order,previous.id):by_job[record.job_id]=record
        job_states={j.id:j.state for j in jobs}
        # BaselineStore uses immutable per-file verification order, independent of
        # batch creation order and of randomized journal filenames.
        for batch in reversed(self.list()):
            for f in batch.files:
                r=by_job.get(f.job_id);state=job_states.get(f.job_id,f.result)
                if r and r.phase=='verified':state='voltooid'
                elif r and r.phase not in ('verified','restored'):state='geblokkeerd'
                if r or state!=f.result:self.record_result(batch.id,f.job_id,r,state)

def validate_binding(project,profile,*,check_local=True):
    project.validate(check_local=check_local)
    if profile is None or profile.id!=project.profile_id or connection_fingerprint(profile)!=project.connection_fingerprint:raise ValueError('Websiteprofiel gewijzigd of verwijderd; scan opnieuw.')
    profile.validate()
    if not profile.backup_replace or not profile.private_confirmed:raise ValueError('Stel eerst publiceren met een bevestigde privémap in bij de verbinding.')
    if not (project.remote_root==profile.publication_root or project.remote_root.startswith(profile.publication_root.rstrip('/')+'/')) or overlaps(project.remote_root,profile.private_dir):raise ValueError('Website valt buiten de ingestelde publicatiewortel.')

def submit_batch(project,rows,scheduler,batch_store,session_id=''):
    profile=scheduler.profile_resolver(project.profile_id);validate_binding(project,profile)
    chosen=[r for r in rows if r.selected]
    if not chosen:raise ValueError('Geen bestanden geselecteerd.')
    by_path={r.relative_path:r for r in rows};jobs=[];dirs={};batch_id=uuid.uuid4().hex
    def mkdir(name):
        if name in dirs:return dirs[name]
        row=by_path.get(name)
        if row is None or row.action!='mkdir':raise ValueError('Bovenliggende map kan niet veilig worden aangemaakt.')
        parent=posixpath.dirname(name);deps=[mkdir(parent)] if parent and by_path.get(parent) and by_path[parent].action=='mkdir' else []
        j=Job(uuid.uuid4().hex,batch_id,project.profile_id,'remote_mkdir',str(Path(project.local_root)/name),posixpath.join(project.remote_root,name),FileIdentity(0,None),depends_on=deps,connection_fingerprint=project.connection_fingerprint,batch_id=batch_id)
        dirs[name]=j.id;jobs.append(j);return j.id
    for row in chosen:
        relative_path(row.relative_path)
        if row.action=='mkdir':mkdir(row.relative_path);continue
        if row.action not in ('add','change','unknown') or not row.local_sha256 or not row.local_identity or (not row.expected_absent and not row.remote_sha256):raise ValueError('Conflict of ongecontroleerd bestand; maak een nieuw voorstel.')
        parent=posixpath.dirname(row.relative_path);deps=[mkdir(parent)] if parent and by_path.get(parent) and by_path[parent].action=='mkdir' else []
        jobs.append(Job(uuid.uuid4().hex,batch_id,project.profile_id,'upload',str(Path(project.local_root)/row.relative_path),posixpath.join(project.remote_root,row.relative_path),row.local_identity,row.remote_identity,depends_on=deps,overwrite=not row.expected_absent,target_checked=True,connection_fingerprint=project.connection_fingerprint,batch_id=batch_id,expected_remote_sha256=row.remote_sha256,remote_hash_checked=True,expected_source_sha256=row.local_sha256))
    files=[]
    for j in jobs:
        name=posixpath.relpath(j.remote_path,project.remote_root)
        files.append(BatchFile(name,j.id,None,j.expected_remote_sha256,j.expected_source_sha256,j.expected_remote_sha256 is None,is_dir=j.direction=='remote_mkdir'))
    batch=PublicationBatch(batch_id,asdict(project),time.time(),files)
    for job in jobs:job.session_id=session_id
    batch_store.save(batch)
    scheduler.submit(jobs)
    return batch

@dataclass
class RestoreRow:
    relative_path: str
    action: str
    selected: bool
    explanation: str
    backup_sha256: str|None=None
    expected_current_sha256: str|None=None
    expected_absent: bool=False
    backup_path: str|None=None
    journal_id: str|None=None

def plan_batch_restore(batch,journals,adapter,cancel):
    from .publication import remote_hash,check
    batch.validate();project=WebsiteProject(**batch.project_snapshot);by_id={r.id:r for r in journals};rows=[]
    for f in batch.files:
        check(cancel);row=RestoreRow(f.relative_path,'blocked',False,'Geen geverifieerde reservekopie beschikbaar.');rows.append(row)
        if f.is_dir or f.before_sha256 is None:
            row.action='manual_remove';row.explanation='Nieuw bestand of map: alleen handmatig verwijderen na beoordeling.';continue
        r=by_id.get(f.journal_id)
        if r is None:continue
        r.validate()
        if r.job_id!=f.job_id or r.connection_fingerprint!=project.connection_fingerprint or r.target_path!=posixpath.join(project.remote_root,f.relative_path) or r.old_sha256!=f.before_sha256 or r.source_sha256!=f.after_sha256 or r.phase!='verified':continue
        target=remote_hash(adapter,r.target_path,cancel);backup=remote_hash(adapter,r.backup_path,cancel)
        if backup!=f.before_sha256:row.explanation='Reservekopie veranderd of verdwenen.';continue
        if target is not None and target!=f.after_sha256:row.explanation='Serverbestand later gewijzigd; automatisch herstel geblokkeerd.';continue
        row.action='restore_missing' if target is None else 'restore';row.selected=target is not None
        row.explanation='Doel ontbreekt; herstel afzonderlijk bevestigen.' if target is None else 'Eigen reservekopie gecontroleerd; kan teruggezet worden.'
        row.backup_sha256=backup;row.expected_current_sha256=target;row.expected_absent=target is None;row.backup_path=r.backup_path;row.journal_id=r.id
    return rows

def prepare_restore_jobs(batch,rows,profile,adapter,cache_root,cancel):
    import os
    from .publication import remote_hash,local_hash,check,absolute
    from .recovery import ensure_local_safe,local_identity,entry_identity
    batch.validate();project=WebsiteProject(**batch.project_snapshot);validate_binding(project,profile,check_local=False)
    cache=Path(cache_root).resolve();ensure_local_safe(cache);cache.mkdir(parents=True,exist_ok=True)
    files={f.relative_path:f for f in batch.files};jobs=[]
    for row in rows:
        if not row.selected:continue
        check(cancel);f=files.get(row.relative_path)
        if row.action not in ('restore','restore_missing') or f is None or f.before_sha256 is None or row.backup_sha256!=f.before_sha256 or not row.journal_id or row.journal_id!=f.journal_id:
            raise ValueError('Herstelrij is niet gecontroleerd.')
        target=posixpath.join(project.remote_root,relative_path(row.relative_path))
        backup=absolute(row.backup_path)
        if backup!=profile.private_dir+'/'+row.journal_id+'.backup':raise ValueError('Reservekopie hoort niet bij de privémap.')
        if remote_hash(adapter,target,cancel)!=row.expected_current_sha256 or remote_hash(adapter,backup,cancel)!=f.before_sha256:raise ValueError('Doel of reservekopie veranderd; scan herstel opnieuw.')
        # A unique cache prevents later preparations from replacing an active source.
        path=cache/uuid.uuid4().hex;ensure_local_safe(path)
        with path.open('xb') as sink:
            adapter.read(backup,sink,lambda n:check(cancel));sink.flush();os.fsync(sink.fileno())
        if local_hash(path,cancel)!=f.before_sha256 or remote_hash(adapter,target,cancel)!=row.expected_current_sha256:raise ValueError('Herstelcontrole mislukt; geen upload gestart.')
        jobs.append(Job(uuid.uuid4().hex,batch.id,profile.id,'upload',str(path),target,local_identity(path),entry_identity(adapter.stat(target)),overwrite=not row.expected_absent,target_checked=True,connection_fingerprint=project.connection_fingerprint,verify_sha256=True,restore_expected_sha256=row.expected_current_sha256,restore_intent=True,expected_remote_sha256=row.expected_current_sha256,remote_hash_checked=True,expected_source_sha256=f.before_sha256))
    return jobs

def submit_restore_batch(original,jobs,scheduler,batch_store,session_id=''):
    if not jobs:raise ValueError('Geen herstelbestanden geselecteerd.')
    original.validate();project=WebsiteProject(**original.project_snapshot)
    validate_binding(project,scheduler.profile_resolver(project.profile_id),check_local=False);batch_id=uuid.uuid4().hex;files=[]
    for job in jobs:
        job.batch_id=batch_id;job.group_id=batch_id;job.session_id=session_id;job.validate()
        files.append(BatchFile(posixpath.relpath(job.remote_path,project.remote_root),job.id,None,job.expected_remote_sha256,job.expected_source_sha256,job.expected_remote_sha256 is None))
    batch=PublicationBatch(batch_id,dict(original.project_snapshot),time.time(),files,restores_batch_id=original.id)
    batch_store.save(batch);scheduler.submit(jobs);return batch
