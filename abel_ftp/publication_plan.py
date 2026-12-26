"""Three-way content comparison. Metadata is never proof of equality."""
import fnmatch
import hashlib
import posixpath
from pathlib import Path
from dataclasses import dataclass
from .compare import scan_local, scan_remote
from .jobs import FileIdentity
from .publication import check, remote_hash
from .recovery import local_identity, entry_identity, ensure_local_safe, ensure_remote_ancestors_safe
from .transfers import Cancelled
from .website_projects import relative_path

@dataclass
class PlanRow:
    relative_path: str
    action: str
    selected: bool
    local_sha256: str|None=None
    remote_sha256: str|None=None
    expected_absent: bool=False
    local_identity: FileIdentity|None=None
    remote_identity: FileIdentity|None=None
    explanation: str=''

def classify_content(local,remote,base):
    if local is not None and local==remote:return 'equal'
    if base is None:return 'add' if local is not None and remote is None else 'unknown'
    if local is not None and remote==base:return 'change'
    return 'conflict'

def scan_project(project,adapter,baseline,cancel,on_progress):
    project.validate();check(cancel)
    root=Path(project.local_root)
    if not root.is_dir():raise ValueError('Lokale websitemap bestaat niet.')
    ensure_remote_ancestors_safe(project.remote_root+'/probe',adapter)
    remote_root=adapter.stat(project.remote_root)
    if remote_root is None or not remote_root.is_dir or remote_root.is_link:raise ValueError('Serverwortel ontbreekt of is onveilig.')
    left=scan_local(root,cancel,on_progress);right=scan_remote(project.remote_root,adapter,cancel,on_progress)
    paths=left.keys()|right.keys();folded={}
    for name in paths:
        relative_path(name)
        key=name.casefold()
        if key in folded and folded[key]!=name:raise ValueError('Bestandsnamen verschillen alleen in hoofdletters; selectie geblokkeerd.')
        folded[key]=name
    count=0
    def report(n,path):
        nonlocal count
        count+=n;on_progress(f'Controle: {count:,} bytes gelezen — {path}')
    result=[]
    for name in sorted(paths):
        check(cancel)
        if any(fnmatch.fnmatchcase(name.casefold(),p.casefold()) or fnmatch.fnmatchcase(posixpath.basename(name).casefold(),p.casefold()) for p in project.exclude_patterns):continue
        a=left.get(name);b=right.get(name)
        row=PlanRow(name,'unknown',False,expected_absent=b is None,local_identity=a[1] if a else None,remote_identity=b[1] if b else None)
        result.append(row)
        ancestors=name.split('/')[:-1]
        if any(right.get('/'.join(ancestors[:i+1]),(False,None,False))[2] or (right.get('/'.join(ancestors[:i+1])) and not right['/'.join(ancestors[:i+1])][0]) for i in range(len(ancestors))):
            row.explanation='Bovenliggend serverpad is een koppeling of bestand.';continue
        if b and b[2] or a and b and a[0]!=b[0]:
            row.explanation='Typeconflict of symbolische koppeling.';continue
        if a and a[0]:
            row.action='equal' if b else 'mkdir';row.selected=b is None;row.explanation='Map aanwezig.' if b else 'Nieuwe map.';continue
        if not a:
            row.action='conflict' if name in baseline else 'unknown';row.explanation='Alleen op server; wordt niet verwijderd.';continue
        path=root/name;remote=posixpath.join(project.remote_root,name)
        try:
            ensure_local_safe(path);before=local_identity(path);h=hashlib.sha256()
            with path.open('rb') as f:
                while chunk:=f.read(65536):
                    check(cancel);h.update(chunk);report(len(chunk),name)
            if before!=local_identity(path) or before!=a[1]:raise ValueError('Lokale bron veranderde tijdens controle.')
            row.local_sha256=h.hexdigest()
            ensure_remote_ancestors_safe(remote,adapter)
            if b:
                before_remote=entry_identity(adapter.stat(remote))
                # Progress includes actual remote streamed bytes.
                class Sink:
                    def __init__(self):self.hash=hashlib.sha256();self.size=0
                    def write(self,data):
                        check(cancel);self.hash.update(data);self.size+=len(data);report(len(data),name);return len(data)
                sink=Sink();adapter.read(remote,sink,lambda n:check(cancel))
                if before_remote!=entry_identity(adapter.stat(remote)) or before_remote!=b[1] or sink.size!=b[1].size:raise ValueError('Serverbron veranderde tijdens controle.')
                row.remote_sha256=sink.hash.hexdigest()
            elif adapter.stat(remote) is not None:raise ValueError('Serverdoel is ondertussen verschenen.')
            base=baseline.get(name)
            row.action=classify_content(row.local_sha256,row.remote_sha256,base.remote_sha256 if base else None)
            row.selected=row.action in ('add','change')
            row.explanation={'equal':'Inhoud gelijk; geen upload.','add':'Nieuw lokaal bestand.','change':'Alleen lokaal gewijzigd.','conflict':'Server veranderd sinds laatste publicatie.','unknown':'Bestaand doel zonder geverifieerde basis; beoordeel vervanging.'}[row.action]
        except Cancelled:raise
        except (OSError,ValueError) as exc:
            row.action='unknown';row.selected=False;row.local_sha256=None;row.remote_sha256=None
            row.explanation='Controle mislukt; niet uploaden: '+str(exc)
    return result
