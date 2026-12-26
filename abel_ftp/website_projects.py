"""Validated website roots; stores contain no connection secrets."""
import json
import re
import posixpath
from pathlib import Path
from dataclasses import dataclass, asdict
from .profiles import atomic_json
from .publication import absolute
from .recovery import ensure_local_safe

def identifier(value):
    if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}',value):
        raise ValueError('Ongeldige website-identiteit.')
    return value

def digest(value):
    if not isinstance(value,str) or not re.fullmatch('[a-f0-9]{64}',value):
        raise ValueError('Ongeldige inhoudshash.')
    return value

def relative_path(value):
    if not isinstance(value,str) or not value or value.startswith('/') or '\\' in value or any(c in value for c in '\r\n\0') or any(p in ('','.', '..') for p in value.split('/')) or posixpath.normpath(value)!=value:
        raise ValueError('Bestandspad verlaat de website.')
    return value

@dataclass(frozen=True)
class WebsiteProject:
    id: str
    name: str
    profile_id: str
    connection_fingerprint: str
    local_root: str
    remote_root: str
    exclude_patterns: tuple[str,...]=()

    def validate(self,*,check_local=True):
        identifier(self.id);identifier(self.profile_id);digest(self.connection_fingerprint)
        if not isinstance(self.name,str) or not self.name.strip():raise ValueError('Geef de website een naam.')
        if not isinstance(self.local_root,str) or any(c in self.local_root for c in '\r\n\0') or not Path(self.local_root).is_absolute():raise ValueError('Kies een absolute lokale map.')
        if check_local:ensure_local_safe(self.local_root)
        absolute(self.remote_root)
        if not isinstance(self.exclude_patterns,(tuple,list)) or any(not isinstance(p,str) or any(c in p for c in '\r\n\0') for p in self.exclude_patterns):raise ValueError('Ongeldige uitsluitregels.')

class ProjectStore:
    def __init__(self,path):self.path=Path(path)
    def load(self):
        if not self.path.exists():return []
        try:
            raw=json.loads(self.path.read_text(encoding='utf-8'))
            if raw['schema']!=1 or not isinstance(raw['projects'],list):raise ValueError()
            result=[]
            for data in raw['projects']:
                data=dict(data);data['exclude_patterns']=tuple(data.get('exclude_patterns',()))
                p=WebsiteProject(**data);p.validate(check_local=False);result.append(p)
            if len({p.id for p in result})!=len(result):raise ValueError()
            return result
        except (OSError,ValueError,TypeError,KeyError) as exc:raise ValueError('Websiteprojecten beschadigd; bestand blijft behouden.') from exc
    def save(self,projects):
        for p in projects:p.validate(check_local=False)
        if len({p.id for p in projects})!=len(projects):raise ValueError('Dubbele website-identiteit.')
        atomic_json(self.path,{'schema':1,'projects':[asdict(p) for p in projects]})
