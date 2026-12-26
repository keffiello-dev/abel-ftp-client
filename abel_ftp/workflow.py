import fnmatch
import json
import posixpath
from dataclasses import dataclass,asdict,replace
from pathlib import Path
from .profiles import atomic_json
from .recovery import ensure_local_safe
from .publication import absolute
from .transfers import safe_name

@dataclass(frozen=True)
class Bookmark:
    local_path:str
    remote_path:str

@dataclass(frozen=True)
class UploadRules:
    only_newer:bool=False
    exclude_patterns:tuple[str,...]=()

def linked_paths(bookmark,relative):
    if '\\' in relative or relative.startswith('/') or '..' in relative.split('/') or '\0' in relative:raise ValueError('Gekoppeld pad verlaat de startmap.')
    if relative:
        for segment in relative.split('/'):safe_name(segment)
    root=Path(bookmark.local_path)
    if not root.is_absolute():raise ValueError('Bookmark moet absoluut zijn.')
    local=root/relative;ensure_local_safe(local)
    return str(local),posixpath.normpath(posixpath.join(absolute(bookmark.remote_path),relative))

def apply_upload_rules(rows,rules):
    result=[]
    for row in rows:
        selected=row.selected
        if any(fnmatch.fnmatchcase(row.relative_path.casefold(),pattern.casefold()) or fnmatch.fnmatchcase(posixpath.basename(row.relative_path).casefold(),pattern.casefold()) for pattern in rules.exclude_patterns):selected=False
        if rules.only_newer and row.local and row.remote:
            selected=selected and row.local.modified is not None and row.remote.modified is not None and row.local.modified>row.remote.modified+2
        result.append(replace(row,selected=selected))
    return result

class WorkflowStore:
    def __init__(self,path):self.path=Path(path)
    def load(self):
        if not self.path.exists():return {'schema':1,'profiles':{}}
        try:
            data=json.loads(self.path.read_text(encoding='utf-8'))
            if data['schema']!=1 or not isinstance(data['profiles'],dict):raise ValueError()
            return data
        except (KeyError,TypeError,ValueError) as exc:raise ValueError('Bookmarkbestand beschadigd; blijft behouden.') from exc
    def bookmarks(self,profile_id):return {name:Bookmark(**value) for name,value in self.load()['profiles'].get(profile_id,{}).get('bookmarks',{}).items()}
    def save_bookmark(self,profile_id,name,bookmark):
        linked_paths(bookmark,'');data=self.load();data['profiles'].setdefault(profile_id,{}).setdefault('bookmarks',{})[name]=asdict(bookmark);atomic_json(self.path,data)
