import ftplib
import json
import os
import posixpath
import ssl
from pathlib import Path
from dataclasses import asdict
from .lazy import paramiko
from .adapters import ChangedHostKey,UnknownHostKey,ResumeUnsupported,ReplaceUnsupported
from .jobs import FileIdentity
from .profiles import atomic_json
from .transfers import Cancelled,TransferEngine,Transfer

class SourceChanged(ValueError):pass

class RetryPolicy:
    def delays(self,exc):
        if isinstance(exc,(Cancelled,PermissionError,ValueError,ftplib.error_perm,ssl.SSLCertVerificationError,*paramiko.errors('AuthenticationException'),ChangedHostKey,UnknownHostKey,ResumeUnsupported,ReplaceUnsupported)):return ()
        if isinstance(exc,ftplib.error_temp):return (2,5,10)
        if isinstance(exc,(ConnectionError,TimeoutError,EOFError,*paramiko.errors('SSHException'))):return (2,5,10)
        if isinstance(exc,OSError) and exc.errno in (32,54,60,61,100,101,104,110,111,113,10054,10060):return (2,5,10)
        return ()

class ResumeStore:
    def __init__(self,path):self.path=Path(path);self.path.mkdir(parents=True,exist_ok=True)
    def file(self,job):job.validate();return self.path/(job.id+'.json')
    def load(self,job):
        path=self.file(job)
        if not path.exists():return None
        try:
            data=json.loads(path.read_text(encoding='utf-8'))
            if data.get('schema')!=1 or data.get('profile_id')!=job.profile_id or data.get('local')!=job.local_path or data.get('remote')!=job.remote_path:raise ValueError()
            return data
        except (OSError,ValueError) as e:raise ValueError('Herstelgegevens passen niet bij deze taak; tijdelijk bestand blijft behouden.') from e
    def save(self,job,metadata):
        atomic_json(self.file(job),{'schema':1,'profile_id':job.profile_id,'local':job.local_path,'remote':job.remote_path,**metadata})
    def delete(self,job):self.file(job).unlink(missing_ok=True)

def local_identity(path):
    s=Path(path).stat();return FileIdentity(s.st_size,s.st_mtime)

def entry_identity(entry):return FileIdentity(entry.size,entry.modified) if entry else None

def identities_match(a,b):
    return a is not None and b is not None and a.size==b.size and a.modified==b.modified

def ensure_local_safe(path):
    path=Path(path)
    if any(p.is_symlink() or (hasattr(p,'is_junction') and p.is_junction()) for p in (path,*path.parents)):raise ValueError('Doelpad bevat een symbolische koppeling of junction.')

def ensure_remote_ancestors_safe(path,adapter):
    parent=posixpath.dirname(path)
    while parent and parent not in ('/','.'):
        entry=adapter.stat(parent)
        if entry and (entry.is_link or not entry.is_dir):raise ValueError('Serverdoel bevat een koppeling of een bovenliggend bestand.')
        parent=posixpath.dirname(parent)

class RecoveryEngine:
    def __init__(self,store):self.store=store
    def cleanup(self,job,adapter):
        metadata=self.store.load(job)
        if metadata is None:raise ValueError('Geen eigen herstelgegevens gevonden; er wordt niets verwijderd.')
        expected=str(Path(job.local_path).parent/('.abel-'+job.id+'.part')) if job.direction=='download' else posixpath.join(posixpath.dirname(job.remote_path),'.abel-'+job.id+'.upload')
        if metadata.get('temp')!=expected:raise ValueError('Onjuist tijdelijk herstelpad; er wordt niets verwijderd.')
        if job.direction=='download':
            ensure_local_safe(expected);Path(expected).unlink(missing_ok=True)
        elif job.direction=='upload':
            entry=adapter.stat(expected)
            if entry:
                if entry.is_dir or entry.is_link:raise ValueError('Tijdelijk serverpad is geen gewoon bestand.')
                adapter.remove(expected,False)
        self.store.delete(job)
    def run(self,job,adapter,cancel,progress):
        job.validate()
        def check():
            if cancel.is_set():raise Cancelled()
        check();local=Path(job.local_path);ensure_local_safe(local)
        if job.direction in ("upload","remote_mkdir"):ensure_remote_ancestors_safe(job.remote_path,adapter)
        if job.direction in ('local_mkdir','remote_mkdir'):
            return TransferEngine().run(Transfer(job.id,job.direction,local,job.remote_path),adapter,cancel,progress)
        if job.direction=='upload':
            if not local.is_file():raise FileNotFoundError()
            identity=local_identity(local)
        else:
            entry=adapter.stat(job.remote_path)
            if not entry or entry.is_dir or entry.is_link:raise FileNotFoundError()
            identity=entry_identity(entry)
        if not identities_match(identity,job.expected_source):raise SourceChanged('De bron is veranderd. Maak een nieuwe selectie of vergelijking.')
        metadata=self.store.load(job)
        temp=str(local.parent/('.abel-'+job.id+'.part')) if job.direction=='download' else posixpath.join(posixpath.dirname(job.remote_path),'.abel-'+job.id+'.upload')
        if metadata and metadata.get('temp')!=temp:raise ValueError('Onjuist tijdelijk herstelpad.')
        if job.direction=='download':
            ensure_local_safe(temp);exists=Path(temp).exists();length=Path(temp).stat().st_size if exists else 0
        else:
            partial=adapter.stat(temp);exists=partial is not None
            if partial and (partial.is_dir or partial.is_link):raise ValueError('Tijdelijk serverpad is geen gewoon bestand.')
            length=partial.size if partial else 0
        if exists and metadata is None:raise ValueError('Tijdelijk bestand is niet van deze taak; het blijft behouden.')
        offset=length if metadata and metadata.get('source')==asdict(identity) and identity.modified is not None and length<=identity.size else 0
        job.bytes_done=offset
        self.store.save(job,{'source':asdict(identity),'temp':temp,'offset':offset})
        def update(n):
            check();job.bytes_done+=n;progress(n)
        if job.direction=='download':
            local.parent.mkdir(parents=True,exist_ok=True)
            if local.exists() and not job.overwrite:raise FileExistsError()
            def download(start):
                with Path(temp).open('r+b' if start else 'wb') as sink:
                    sink.seek(start)
                    try:adapter.read_from(job.remote_path,sink,start,update)
                    finally:sink.flush();os.fsync(sink.fileno())
            try:download(offset)
            except ResumeUnsupported:
                job.bytes_done=0;download(0)
            check()
            if Path(temp).stat().st_size!=identity.size:raise OSError('Download heeft niet de verwachte grootte.')
            if not identities_match(entry_identity(adapter.stat(job.remote_path)),identity):raise SourceChanged('Serverbestand veranderde tijdens de download.')
            ensure_local_safe(local)
            if local.exists() and not job.overwrite:raise FileExistsError()
            if job.target_checked and (local_identity(local) if local.exists() else None)!=job.expected_target:raise SourceChanged("Het doel is tijdens de overdracht veranderd. Maak een nieuwe selectie.")
            os.replace(temp,local)
        else:
            def upload(start):
                with local.open('rb') as source:source.seek(start);adapter.write_from(temp,source,start,update)
            try:upload(offset)
            except ResumeUnsupported:
                job.bytes_done=0;upload(0)
            check()
            partial=adapter.stat(temp)
            if not partial or partial.size!=identity.size:raise OSError('Upload heeft niet de verwachte grootte.')
            if not identities_match(local_identity(local),identity):raise SourceChanged('Het bronbestand veranderde tijdens de upload.')
            if job.target_checked and entry_identity(adapter.stat(job.remote_path))!=job.expected_target:raise SourceChanged("Het serverdoel is tijdens de overdracht veranderd. Maak een nieuwe vergelijking.")
            ensure_remote_ancestors_safe(job.remote_path,adapter)
            adapter.replace_temp(temp,job.remote_path,job.overwrite)
        self.store.delete(job)
