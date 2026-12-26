"""Explicit, non-atomic private publication with fail-closed recovery."""
import hashlib
import json
import posixpath
import re
import uuid
import time
import threading
from pathlib import Path
from dataclasses import dataclass, asdict
from .profiles import atomic_json
from .migration import connection_fingerprint
from .recovery import ensure_local_safe, ensure_remote_ancestors_safe, local_identity, entry_identity
from .transfers import Cancelled

PHASES={'prepared','move_requested','old_saved','publish_requested','published','verified','recovery_required','restore_requested','restored'}

def check(cancel):
    if cancel.is_set():raise Cancelled()

def absolute(path):
    if not isinstance(path,str) or not path.startswith('/') or any(c in path for c in '\r\n\0') or posixpath.normpath(path)!=path:raise ValueError('Herstelpad moet absoluut en genormaliseerd zijn.')
    return path

def overlaps(a,b):return a==b or a.startswith(b.rstrip('/')+'/') or b.startswith(a.rstrip('/')+'/')

class HashSink:
    def __init__(self,cancel):self.hash=hashlib.sha256();self.cancel=cancel;self.size=0
    def write(self,value):check(self.cancel);self.hash.update(value);self.size+=len(value);return len(value)

def remote_hash(adapter,path,cancel):
    check(cancel);entry=adapter.stat(path)
    if entry is None:return None
    if entry.is_dir or entry.is_link:raise ValueError('Herstelbestand is geen gewoon bestand.')
    ensure_remote_ancestors_safe(path,adapter)
    sink=HashSink(cancel);adapter.read(path,sink,lambda n:check(cancel))
    if sink.size!=entry.size:raise ValueError('Serverbestand veranderde tijdens controle.')
    return sink.hash.hexdigest()

def local_hash(path,cancel):
    ensure_local_safe(path);h=hashlib.sha256()
    with Path(path).open('rb') as f:
        while data:=f.read(65536):check(cancel);h.update(data)
    return h.hexdigest()

@dataclass
class PublicationRecord:
    id:str
    job_id:str
    profile_id:str
    connection_fingerprint:str
    target_path:str
    staging_path:str
    backup_path:str
    source_sha256:str
    old_sha256:str|None
    phase:str='prepared'
    attempt_order:int=0
    verified_order:int=0
    def validate(self):
        for ident in (self.id,self.job_id,self.profile_id):
            if not re.fullmatch('[A-Za-z0-9_-]{1,100}',ident):raise ValueError('Ongeldige journalidentiteit.')
        if self.phase not in PHASES:raise ValueError('Ongeldige herstelfase.')
        for order in (self.attempt_order,self.verified_order):
            if type(order) is not int or order<0:raise ValueError('Ongeldige publicatievolgorde.')
        for value in (self.connection_fingerprint,self.source_sha256,self.old_sha256):
            if value is not None and not re.fullmatch('[a-f0-9]{64}',value):raise ValueError('Ongeldige herstelhash.')
        for p in (self.target_path,self.staging_path,self.backup_path):absolute(p)
        if posixpath.basename(self.staging_path)!=self.id+'.upload' or posixpath.basename(self.backup_path)!=self.id+'.backup':raise ValueError('Herstelpaden zijn niet van dit journal.')
        if posixpath.dirname(self.staging_path)!=posixpath.dirname(self.backup_path) or overlaps(posixpath.dirname(self.backup_path),self.target_path):raise ValueError('Onveilige herstelpaden.')

@dataclass(frozen=True)
class RecoveryDecision:
    record_id:str
    status:str
    explanation:str

class PublicationJournal:
    def __init__(self,root):self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True);self.lock=threading.RLock()
    def save(self,record):
        with self.lock:
            records=self.records()
            if not record.attempt_order:record.attempt_order=max(time.time_ns(),max((r.attempt_order for r in records),default=0)+1)
            if record.phase=='verified' and not record.verified_order:
                record.verified_order=max(time.time_ns(),max((r.verified_order for r in records),default=0)+1)
            record.validate();atomic_json(self.root/(record.id+'.json'),{'schema':1,**asdict(record)})
    def records(self):
        result=[]
        for path in sorted(self.root.glob('*.json')):
            try:
                data=json.loads(path.read_text(encoding='utf-8'))
                if data.pop('schema')!=1:raise ValueError()
                record=PublicationRecord(**data);record.validate()
                if path.stem!=record.id:raise ValueError()
                # Legacy v3 journals have no explicit ordering. Their immutable
                # loaded timestamps provide a deterministic compatibility fallback.
                if not record.attempt_order:record.attempt_order=path.stat().st_mtime_ns
                if record.phase=='verified' and not record.verified_order:record.verified_order=path.stat().st_mtime_ns
                result.append(record)
            except (OSError,ValueError,TypeError,KeyError) as exc:raise ValueError('Publicatiejournal beschadigd; bewaard voor handmatig herstel.') from exc
        return result
    def pending_connection(self,fingerprint):
        return [r for r in self.records() if r.connection_fingerprint==fingerprint and r.phase not in ('verified','restored')]
    def pending(self,profile_id):
        return [r for r in self.records() if r.profile_id==profile_id and r.phase not in ('verified','restored')]

class PublicationRecovery:
    def __init__(self,journal):self.journal=journal
    def inspect(self,record,adapter,cancel):
        record.validate()
        target=remote_hash(adapter,record.target_path,cancel)
        backup=remote_hash(adapter,record.backup_path,cancel)
        staged=remote_hash(adapter,record.staging_path,cancel)
        # Bytes alone do not prove ownership; require the persisted mutation phase
        # and the owned staging disappearance as well as the retained old backup.
        if record.phase in ('publish_requested','published','verified') and target==record.source_sha256 and staged is None and (record.old_sha256 is None or backup==record.old_sha256):
            return RecoveryDecision(record.id,'already_published','Nieuw bestand aanwezig; controleer en bevestig afronding.')
        if target is None and record.old_sha256 is not None and backup==record.old_sha256:
            return RecoveryDecision(record.id,'safe_restore','Doel ontbreekt; eigen reservekopie kan teruggezet worden.')
        if target==record.old_sha256 and backup is None and record.phase in ('restore_requested','restored'):
            return RecoveryDecision(record.id,'restored','Origineel teruggezet; bevestig afronding.')
        return RecoveryDecision(record.id,'manual','Geen eenduidige toestand; bestanden blijven behouden.')
    def restore(self,record,adapter,cancel):
        decision=self.inspect(record,adapter,cancel)
        if decision.status!='safe_restore':raise ValueError('Herstel geblokkeerd: doel of reservekopie veranderde.')
        record.phase='restore_requested';self.journal.save(record);check(cancel)
        if adapter.stat(record.target_path) is not None or remote_hash(adapter,record.backup_path,cancel)!=record.old_sha256:raise ValueError('Doel of reservekopie veranderde vlak voor herstel.')
        adapter.rename(record.backup_path,record.target_path)
        if remote_hash(adapter,record.target_path,cancel)!=record.old_sha256:raise ValueError('Herstelcontrole mislukt.')
        record.phase='restored';self.journal.save(record)

def publish_with_backup(job,profile,adapter,journal,cancel,progress):
    job.validate();check(cancel)
    if not profile.backup_replace or not profile.private_confirmed:raise ValueError('Bevestig eerst een privémap en publicatie met reservekopie.')
    root=absolute(profile.publication_root);private=absolute(profile.private_dir);target=absolute(job.remote_path)
    if overlaps(root,private) or not target.startswith(root.rstrip('/')+'/'):raise ValueError('Privémap moet buiten de publicatiewortel liggen.')
    if job.connection_fingerprint!=connection_fingerprint(profile):raise ValueError('Profielverbinding is gewijzigd.')
    if journal.pending_connection(connection_fingerprint(profile)):raise ValueError('Beoordeel eerst het openstaande publicatieherstel.')
    ensure_local_safe(job.local_path);ensure_remote_ancestors_safe(target,adapter);ensure_remote_ancestors_safe(private+'/probe',adapter)
    folder=adapter.stat(private)
    if folder is None or not folder.is_dir or folder.is_link:raise ValueError('Privémap bestaat niet of is onveilig.')
    if local_identity(job.local_path)!=job.expected_source:raise ValueError('Bron gewijzigd.')
    source_hash=local_hash(job.local_path,cancel)
    if job.expected_source_sha256 is not None and source_hash!=job.expected_source_sha256:raise ValueError('Broninhoud gewijzigd; maak een nieuw voorstel.')
    current=adapter.stat(target)
    if current and (current.is_dir or current.is_link):raise ValueError('Doel is geen gewoon bestand.')
    if current and not job.overwrite:raise FileExistsError('Doel bestaat al.')
    if not job.target_checked or entry_identity(current)!=job.expected_target:raise ValueError('Doel gewijzigd; maak een nieuwe selectie.')
    current_hash=remote_hash(adapter,target,cancel)
    if job.remote_hash_checked and current_hash!=job.expected_remote_sha256:raise ValueError('Serverdoel gewijzigd; maak een nieuw voorstel.')
    if (job.restore_intent or job.restore_expected_sha256 is not None) and remote_hash(adapter,target,cancel)!=job.restore_expected_sha256:raise ValueError('Hersteldoel veranderd; maak een nieuw voorstel.')
    ident=uuid.uuid4().hex
    record=PublicationRecord(ident,job.id,profile.id,job.connection_fingerprint,target,private+'/'+ident+'.upload',private+'/'+ident+'.backup',source_hash,current_hash)
    if adapter.stat(record.staging_path) or adapter.stat(record.backup_path):raise ValueError('Privédoel bestaat al.')
    journal.save(record)
    job.bytes_done=0
    def update(n):check(cancel);job.bytes_done+=n;progress(n)
    with Path(job.local_path).open('rb') as source:adapter.write_from(record.staging_path,source,0,update)
    if local_identity(job.local_path)!=job.expected_source or local_hash(job.local_path,cancel)!=record.source_sha256 or remote_hash(adapter,record.staging_path,cancel)!=record.source_sha256:raise ValueError('Bron of upload veranderde.')
    ensure_remote_ancestors_safe(target,adapter)
    if entry_identity(adapter.stat(target))!=job.expected_target or remote_hash(adapter,target,cancel)!=record.old_sha256:raise ValueError('Serverdoel veranderde tijdens upload.')
    if current:
        record.phase='move_requested';journal.save(record);check(cancel)
        adapter.rename(target,record.backup_path)
        record.phase='old_saved';journal.save(record)
        if remote_hash(adapter,record.backup_path,cancel)!=record.old_sha256:raise ValueError('Reservekopie veranderde.')
    record.phase='publish_requested';journal.save(record);check(cancel)
    if adapter.stat(target) is not None:raise ValueError('Serverdoel is opnieuw aangemaakt; handmatig herstel nodig.')
    adapter.rename(record.staging_path,target)
    record.phase='published';journal.save(record)
    if remote_hash(adapter,target,cancel)!=record.source_sha256:raise ValueError('Publicatiecontrole mislukt.')
    record.phase='verified';journal.save(record)
    return record
