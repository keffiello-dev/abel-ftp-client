import os
import posixpath
import re
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from .adapters import valid_path

class Cancelled(Exception): pass

@dataclass(frozen=True)
class Transfer:
    id: str
    direction: str
    local_path: Path
    remote_path: str
    size: int = 0
    overwrite: bool = False

def safe_name(name):
    if not name or name in ('.','..') or name.endswith((' ','.')) or any(ord(c)<32 or c in '/\\:<>"|?*' for c in name):
        raise ValueError('Onveilige bestandsnaam op de server; overdracht geblokkeerd.')
    if re.fullmatch(r'(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])',name.split('.')[0],re.I):
        raise ValueError('Deze servernaam is gereserveerd op Windows.')
    return name

def make_task(direction,local,remote,size=0):
    return Transfer(uuid.uuid4().hex,direction,Path(local),valid_path(remote),size)

def expand_upload(local,remote,*,cancel=None):
    if cancel and cancel.is_set(): raise Cancelled()
    local=Path(local)
    if local.is_symlink(): raise ValueError('Symbolische koppelingen worden niet overgedragen.')
    target=posixpath.join(remote,valid_path(local.name))
    if local.is_file(): return [make_task('upload',local,target,local.stat().st_size)]
    if not local.is_dir(): raise FileNotFoundError('Lokaal bestand is niet meer beschikbaar.')
    tasks=[make_task('remote_mkdir',local,target)]
    for child in sorted(local.iterdir()):
        if not child.is_symlink(): tasks.extend(expand_upload(child,target,cancel=cancel))
    return tasks

def expand_download(remote,local,adapter,*,_depth=0,cancel=None):
    if cancel and cancel.is_set(): raise Cancelled()
    if _depth>=64: raise ValueError('De servermap is te diep of bevat een kringloop; overdracht geblokkeerd.')
    local=Path(local)
    tasks=[make_task('local_mkdir',local,remote)]
    entries=adapter.list(remote)
    if cancel and cancel.is_set(): raise Cancelled()
    for entry in sorted(entries,key=lambda e:e.name):
        if cancel and cancel.is_set(): raise Cancelled()
        safe_name(entry.name)
        if entry.is_link: continue
        child=local/entry.name; source=posixpath.join(remote,entry.name)
        if child.is_symlink(): raise ValueError('Het lokale doel is een symbolische koppeling.')
        if entry.is_dir: tasks.extend(expand_download(source,child,adapter,_depth=_depth+1,cancel=cancel))
        else: tasks.append(make_task('download',child,source,entry.size))
    return tasks

class TransferEngine:
    def run(self,task,adapter,cancel,progress):
        def check():
            if cancel.is_set(): raise Cancelled('Overdracht geannuleerd.')
        total=0
        def update(n):
            nonlocal total
            check(); total+=n;progress(n)
        check()
        local=Path(task.local_path)
        if local.is_symlink(): raise ValueError('Symbolische koppelingen worden niet overschreven.')
        if task.direction=='local_mkdir':
            if any(p.is_symlink() for p in (local,*local.parents)): raise ValueError('Doelpad bevat een symbolische koppeling.')
            local.mkdir(parents=True,exist_ok=True);return
        if task.direction=='remote_mkdir':
            parent=posixpath.dirname(task.remote_path) or '/';name=posixpath.basename(task.remote_path)
            existing=next((e for e in adapter.list(parent) if e.name==name),None)
            if existing:
                if not existing.is_dir or existing.is_link: raise FileExistsError('Doel is geen gewone map.')
            else: adapter.mkdir(task.remote_path)
            return
        if task.direction=='upload':
            if local.is_symlink() or not local.is_file(): raise ValueError('Het bronbestand is niet beschikbaar.')
            with local.open('rb') as source: adapter.write(task.remote_path,source,update)
            check()
            if total!=task.size: raise OSError('Het bronbestand is tijdens de overdracht veranderd.')
            return
        if task.direction!='download': raise ValueError('Onbekende overdracht.')
        local.parent.mkdir(parents=True,exist_ok=True)
        # All ancestors must be ordinary directories, even for single-file transfers.
        if any(p.is_symlink() for p in (local.parent,*local.parent.parents)): raise ValueError('Doelpad bevat een symbolische koppeling.')
        if local.exists() and not task.overwrite: raise FileExistsError('Doelbestand bestaat al.')
        fd,name=tempfile.mkstemp(dir=local.parent,prefix='.abel-download-',suffix='.part')
        try:
            with os.fdopen(fd,'wb') as sink:
                adapter.read(task.remote_path,sink,update);check();sink.flush();os.fsync(sink.fileno())
            if task.size and total!=task.size: raise OSError('Download heeft niet de verwachte grootte.')
            if local.exists() and not task.overwrite: raise FileExistsError('Doelbestand is intussen aangemaakt.')
            os.replace(name,local)
        finally: Path(name).unlink(missing_ok=True)
