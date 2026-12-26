import posixpath
import uuid
from dataclasses import dataclass
from pathlib import Path
from .jobs import Job,FileIdentity
from .recovery import local_identity
from .transfers import Cancelled,safe_name

@dataclass
class CompareRow:
    relative_path:str
    category:str
    local:FileIdentity|None
    remote:FileIdentity|None
    selected:bool
    is_dir:bool=False


def scan_local(root,cancel,progress):
    result={};root=Path(root)
    def visit(path,depth):
        if cancel.is_set():raise Cancelled()
        if depth>=64:raise ValueError('Lokale map is te diep.')
        for p in sorted(path.iterdir()):
            if cancel.is_set():raise Cancelled()
            if p.is_symlink() or (hasattr(p,'is_junction') and p.is_junction()):continue
            relative=p.relative_to(root).as_posix();progress(relative);result[relative]=(p.is_dir(),local_identity(p),False)
            if p.is_dir():visit(p,depth+1)
    visit(root,0);return result


def scan_remote(root,adapter,cancel,progress):
    result={}
    def visit(path,relative,depth):
        if cancel.is_set():raise Cancelled()
        if depth>=64:raise ValueError('Servermap is te diep of bevat een kringloop.')
        entries=adapter.list(path)
        if cancel.is_set():raise Cancelled()
        for e in sorted(entries,key=lambda e:e.name):
            if cancel.is_set():raise Cancelled()
            safe_name(e.name);rel=posixpath.join(relative,e.name);progress(rel);result[rel]=(e.is_dir,FileIdentity(e.size,e.modified),e.is_link)
            if e.is_dir and not e.is_link:visit(posixpath.join(path,e.name),rel,depth+1)
    visit(root,'',0);return result


def compare_trees(local,remote,adapter,cancel,progress):
    left=scan_local(local,cancel,progress);right=scan_remote(remote,adapter,cancel,progress);rows=[]
    for relative in sorted(left.keys()|right.keys()):
        if cancel.is_set():raise Cancelled()
        a=left.get(relative);b=right.get(relative)
        if not a:category='alleen server'
        elif not b:category='alleen lokaal'
        elif a[0]!=b[0] or b[2]:category='typeconflict'
        elif a[0]:category='gelijk volgens metadata'
        elif a[1].size!=b[1].size:category='afwijkende grootte'
        elif a[1].modified is None or b[1].modified is None:category='onzeker'
        elif abs(a[1].modified-b[1].modified)>2:category='afwijkende datum'
        else:category='gelijk volgens metadata'
        selected=category in ('alleen lokaal','afwijkende grootte','afwijkende datum','onzeker')
        rows.append(CompareRow(relative,category,a[1] if a else None,b[1] if b else None,selected,a[0] if a else b[0]))
    return rows


def plan_upload(rows,profile_id,local,remote):
    by_path={r.relative_path:r for r in rows};group=uuid.uuid4().hex;mkdirs={};jobs=[]
    def mkdir(relative):
        if relative in mkdirs:return mkdirs[relative]
        row=by_path.get(relative)
        if row and row.category=='typeconflict':raise ValueError('Een bovenliggende map heeft een typeconflict.')
        parent=posixpath.dirname(relative);deps=[]
        if parent and by_path.get(parent) and by_path[parent].remote is None:deps=[mkdir(parent)]
        j=Job(uuid.uuid4().hex,group,profile_id,'remote_mkdir',str(Path(local)/relative),posixpath.join(remote,relative),FileIdentity(0,None),depends_on=deps)
        mkdirs[relative]=j.id;jobs.append(j);return j.id
    for row in rows:
        if not row.selected or not row.local or row.category in ('alleen server','typeconflict','gelijk volgens metadata'):continue
        for segment in row.relative_path.split('/'):safe_name(segment)
        if row.is_dir:
            if row.remote is None:mkdir(row.relative_path)
            continue
        parent=posixpath.dirname(row.relative_path);deps=[]
        ancestor=parent
        while ancestor:
            if by_path.get(ancestor) and by_path[ancestor].category=='typeconflict':raise ValueError('Een bovenliggende map heeft een typeconflict; deze upload is geblokkeerd.')
            ancestor=posixpath.dirname(ancestor)
        if parent and by_path.get(parent) and by_path[parent].remote is None:deps=[mkdir(parent)]
        jobs.append(Job(uuid.uuid4().hex,group,profile_id,'upload',str(Path(local)/row.relative_path),posixpath.join(remote,row.relative_path),row.local,row.remote,deps,overwrite=row.remote is not None,target_checked=True))
    return jobs
