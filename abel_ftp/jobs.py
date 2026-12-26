import json
import re
from dataclasses import dataclass,field,asdict
from pathlib import Path
from .profiles import atomic_json
from .adapters import valid_path

@dataclass(frozen=True)
class FileIdentity:
    size:int
    modified:float|None

@dataclass
class Job:
    id:str
    group_id:str
    profile_id:str
    direction:str
    local_path:str
    remote_path:str
    expected_source:FileIdentity
    expected_target:FileIdentity|None=None
    depends_on:list[str]=field(default_factory=list)
    state:str='wachtend'
    bytes_done:int=0
    overwrite:bool=False
    target_checked:bool=False
    message:str=''
    connection_fingerprint:str=''
    priority:int=0
    verify_sha256:bool=False
    restore_expected_sha256:str|None=None
    session_id:str=""
    restore_intent:bool=False
    batch_id:str|None=None
    expected_remote_sha256:str|None=None
    remote_hash_checked:bool=False
    expected_source_sha256:str|None=None

    @property
    def size(self):return self.expected_source.size
    def validate(self):
        for value in (self.id,self.group_id):
            if not re.fullmatch('[A-Za-z0-9_-]{1,100}',value):raise ValueError('Ongeldige taakidentiteit.')
        if self.direction not in ('upload','download','local_mkdir','remote_mkdir'):raise ValueError('Ongeldige taakrichting.')
        if self.state not in ('wachtend','bezig','gepauzeerd','voltooid','mislukt','geannuleerd','overgeslagen','geblokkeerd','opnieuw proberen'):raise ValueError('Ongeldige taakstatus.')
        if not self.profile_id or not isinstance(self.bytes_done,int) or self.bytes_done<0 or self.expected_source.size<0:raise ValueError('Ongeldige taakgegevens.')
        if type(self.priority) is not int or self.priority not in (-1,0,1):raise ValueError('Ongeldige prioriteit.')
        if self.connection_fingerprint and not re.fullmatch('[a-f0-9]{64}',self.connection_fingerprint):raise ValueError('Ongeldige verbindingsidentiteit.')
        if self.restore_expected_sha256 is not None and not re.fullmatch('[a-f0-9]{64}',self.restore_expected_sha256):raise ValueError('Ongeldige hersteldoelhash.')
        if self.batch_id is not None and not re.fullmatch('[A-Za-z0-9_-]{1,100}',self.batch_id):raise ValueError('Ongeldige publicatie-identiteit.')
        if type(self.remote_hash_checked) is not bool:raise ValueError('Ongeldige doelcontrole.')
        for h in (self.expected_remote_sha256,self.expected_source_sha256):
            if h is not None and not re.fullmatch('[a-f0-9]{64}',h):raise ValueError('Ongeldige publicatiehash.')
        if self.batch_id and self.direction=='upload' and (not self.remote_hash_checked or not self.expected_source_sha256):raise ValueError('Publicatietaak mist inhoudscontrole.')
        valid_path(self.remote_path)
        if not self.remote_path.startswith("/"):raise ValueError("Servertaakpad moet absoluut zijn; open eerst de servermap.")
        if not Path(self.local_path).is_absolute():raise ValueError('Lokaal taakpad moet absoluut zijn.')

def validate_graph(jobs):
    by_id={j.id:j for j in jobs}
    if len(by_id)!=len(jobs):raise ValueError('Dubbele taakidentiteit.')
    visited=set();visiting=set()
    def visit(ident):
        if ident in visiting:raise ValueError('Taakafhankelijkheden bevatten een kringloop.')
        if ident in visited:return
        if ident not in by_id:raise ValueError('Ontbrekende bovenliggende taak.')
        visiting.add(ident)
        for dep in by_id[ident].depends_on:visit(dep)
        visiting.remove(ident);visited.add(ident)
    for ident in by_id:visit(ident)

class QueueStore:
    def __init__(self,path):self.path=Path(path)
    def save(self,jobs):
        for job in jobs:job.validate()
        validate_graph(jobs)
        atomic_json(self.path,{'schema':3,'jobs':[asdict(j) for j in jobs]})
    def load(self):
        if not self.path.exists():return []
        try:
            raw=json.loads(self.path.read_text(encoding='utf-8'))
            if raw['schema'] not in (1,3):raise ValueError()
            result=[]
            for data in raw['jobs']:
                data['expected_source']=FileIdentity(**data['expected_source'])
                if data.get('expected_target') is not None:data['expected_target']=FileIdentity(**data['expected_target'])
                j=Job(**data);j.validate()
                if j.state in ('wachtend','bezig','opnieuw proberen'):j.state='gepauzeerd'
                result.append(j)
            if len({j.id for j in result})!=len(result):raise ValueError()
            if any(dep not in {j.id for j in result} for j in result for dep in j.depends_on):raise ValueError()
            validate_graph(result)
            return result
        except (KeyError,TypeError,ValueError,OSError) as e:raise ValueError('Herstelwachtrij beschadigd; het bestand blijft bewaard.') from e
