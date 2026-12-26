import base64
import hashlib
import json
from pathlib import Path
from .profiles import data_dir, atomic_json

def fingerprint(key): return 'SHA256:'+base64.b64encode(hashlib.sha256(key).digest()).decode().rstrip('=')

class TrustStore:
    def __init__(self,path=None): self.path=Path(path) if path else data_dir()/'known-hosts.json'
    def _load(self):
        if not self.path.exists(): return {}
        try:
            value=json.loads(self.path.read_text(encoding='utf-8'))
            if not isinstance(value,dict) or any(not isinstance(v,str) for v in value.values()): raise ValueError()
            return value
        except (ValueError,OSError) as e: raise ValueError('Serversleutelbestand is niet leesbaar; verbinding geblokkeerd.') from e
    def check(self,host,port,key):
        value=self._load().get(f'{host}:{port}')
        return 'new' if value is None else ('known' if value==base64.b64encode(key).decode() else 'changed')
    def accept(self,host,port,key):
        value=self._load(); value[f'{host}:{port}']=base64.b64encode(key).decode(); atomic_json(self.path,value)
