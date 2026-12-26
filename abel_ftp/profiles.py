import json
import errno
import os
import tempfile
from pathlib import Path
from dataclasses import asdict
from .models import Profile

def data_dir():
    path = Path(os.environ.get('APPDATA', str(Path.home()/'.config'))) / 'ABEL FTP Client'
    path.mkdir(parents=True,exist_ok=True)
    return path

def package_family():
    """Naam van het Store-pakket, of None als de app gewoon geïnstalleerd is."""
    if os.name!='nt':return None
    import ctypes
    try:
        size=ctypes.c_uint32(0);call=ctypes.windll.kernel32.GetCurrentPackageFamilyName
        if call(ctypes.byref(size),None)!=122:return None
        buffer=ctypes.create_unicode_buffer(size.value)
        return buffer.value if call(ctypes.byref(size),buffer)==0 else None
    except (AttributeError,OSError):return None

def edit_dir():
    """Map voor bestanden die je in een ander programma opent.

    In de Store-versie schermt Windows %APPDATA% af voor andere programma's. De eigen
    LocalState-map van het pakket is wel gewoon leesbaar voor bijvoorbeeld Kladblok.
    """
    family=package_family();local=os.environ.get('LOCALAPPDATA')
    if family and local:return Path(local)/'Packages'/family/'LocalState'/'bewerken'
    return data_dir()/'bewerken'

def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True,exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent,prefix='.abel-')
    try:
        with os.fdopen(fd,'w',encoding='utf-8') as f:
            json.dump(data,f,ensure_ascii=False,indent=2)
            f.flush(); os.fsync(f.fileno())
        os.replace(name,path)
    finally:
        Path(name).unlink(missing_ok=True)

class ProfileStore:
    def __init__(self,path=None): self.path = Path(path) if path else data_dir()/'profiles.json'
    def load(self):
        if not self.path.exists(): return []
        try:
            raw=json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(raw,dict):
                if raw.get('schema')!=3:raise ValueError()
                raw=raw['profiles']
            if not isinstance(raw,list): raise ValueError()
            profiles=[Profile(**p) for p in raw]
            for p in profiles: p.validate()
            if len({p.id for p in profiles})!=len(profiles): raise ValueError()
            return profiles
        except (OSError,ValueError,TypeError,KeyError) as e:
            raise ValueError('Het profielbestand is beschadigd of niet leesbaar. Het blijft bewaard.') from e
    def save(self,profiles):
        for p in profiles: p.validate()
        atomic_json(self.path,{'schema':3,'profiles':[asdict(p) for p in profiles]})

class WindowsCredentials:
    def __init__(self):
        if os.name != 'nt': raise RuntimeError('Wachtwoorden onthouden is alleen beschikbaar op Windows.')
        import ctypes
        from ctypes import wintypes as w
        class CREDENTIAL(ctypes.Structure):
            _fields_=[('Flags',w.DWORD),('Type',w.DWORD),('TargetName',w.LPWSTR),('Comment',w.LPWSTR),('LastWritten',w.FILETIME),('CredentialBlobSize',w.DWORD),('CredentialBlob',ctypes.POINTER(ctypes.c_ubyte)),('Persist',w.DWORD),('AttributeCount',w.DWORD),('Attributes',ctypes.c_void_p),('TargetAlias',w.LPWSTR),('UserName',w.LPWSTR)]
        self.ctypes=ctypes; self.C=CREDENTIAL
        self.api=ctypes.WinDLL('advapi32',use_last_error=True)
        self.api.CredReadW.argtypes=[w.LPCWSTR,w.DWORD,w.DWORD,ctypes.POINTER(ctypes.POINTER(CREDENTIAL))]
        self.api.CredReadW.restype=w.BOOL
        self.api.CredWriteW.argtypes=[ctypes.POINTER(CREDENTIAL),w.DWORD]; self.api.CredWriteW.restype=w.BOOL
        self.api.CredDeleteW.argtypes=[w.LPCWSTR,w.DWORD,w.DWORD]; self.api.CredDeleteW.restype=w.BOOL
        self.api.CredFree.argtypes=[ctypes.c_void_p]; self.api.CredFree.restype=None
    def target(self,k): return 'ABEL-FTP-Client/'+k
    def get(self,k):
        c=self.ctypes.POINTER(self.C)()
        if not self.api.CredReadW(self.target(k),1,0,self.ctypes.byref(c)):
            err=self.ctypes.get_last_error()
            if err==1168: return None
            raise self.ctypes.WinError(err)
        try: return self.ctypes.string_at(c.contents.CredentialBlob,c.contents.CredentialBlobSize).decode('utf-16-le')
        finally: self.api.CredFree(c)
    def set(self,k,v):
        raw=v.encode('utf-16-le')
        if len(raw)>2560: raise ValueError('Het wachtwoord is te lang om te bewaren.')
        buf=(self.ctypes.c_ubyte*len(raw)).from_buffer_copy(raw)
        c=self.C(); c.Type=1; c.TargetName=self.target(k); c.CredentialBlobSize=len(raw); c.CredentialBlob=buf; c.Persist=2; c.UserName='ABEL FTP Client'
        if not self.api.CredWriteW(self.ctypes.byref(c),0): raise self.ctypes.WinError(self.ctypes.get_last_error())
    def delete(self,k):
        if not self.api.CredDeleteW(self.target(k),1,0) and self.ctypes.get_last_error()!=1168:
            raise self.ctypes.WinError(self.ctypes.get_last_error())

class Credentials:
    def __init__(self,backend=None): self.backend=backend
    def _backend(self):
        if self.backend is None: self.backend=WindowsCredentials()
        return self.backend
    def get(self,profile_id): return self._backend().get(profile_id)
    def set(self,profile_id,password): self._backend().set(profile_id,password)
    def delete(self,profile_id): self._backend().delete(profile_id)


def storage_error_message(error):
    """Describe the actual storage failure without assuming disk exhaustion."""
    if isinstance(error, PermissionError) or getattr(error, 'winerror', None) in (5, 32, 33):
        reason = 'Toegang geweigerd of bestand in gebruik. Controleer de schrijfrechten en of een ander programma het bestand blokkeert.'
    elif getattr(error, 'errno', None) == errno.ENOSPC or getattr(error, 'winerror', None) == 112:
        reason = 'Onvoldoende schijfruimte. Maak ruimte vrij.'
    else:
        reason = 'Opslagfout: ' + str(error)
    return 'Wachtrij kon niet worden bewaard. ' + reason + ' Hervat pas na herstel.'
