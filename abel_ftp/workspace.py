import uuid
from dataclasses import dataclass,field

@dataclass
class SessionContext:
    id:str
    profile_id:str|None
    worker:object
    local_path:str=''
    remote_path:str='/'
    selections:dict=field(default_factory=dict)
    filters:dict=field(default_factory=dict)
    scans:list=field(default_factory=list)
    job_ids:set=field(default_factory=set)
    connected:bool=False
    local:object=None
    remote:object=None
    widget:object=None
    message:str='Niet verbonden'
    linked:bool=False
    updating_paths:bool=False

class WorkspaceController:
    def __init__(self,scheduler,session_factory):self.scheduler=scheduler;self.session_factory=session_factory;self.sessions={};self.retired=[]
    def open(self,profile):
        worker=self.session_factory(profile);ident=uuid.uuid4().hex
        c=SessionContext(ident,profile.id if profile else None,worker,profile.local_dir if profile else '',profile.remote_dir if profile else '/')
        self.sessions[ident]=c;return c
    def close(self,tab_id,action):
        if action not in ('keep','pause','cancel'):raise ValueError('Ongeldige tabactie.')
        c=self.sessions[tab_id]
        if action=='pause':self.scheduler.pause_jobs(list(c.job_ids))
        elif action=='cancel':
            for ident in c.job_ids:self.scheduler.cancel(job_id=ident)
        for scan in c.scans:
            if scan.isRunning():scan.cancel()
        c.worker.shutdown();self.retired.append(c);del self.sessions[tab_id]
    def shutdown(self):
        for c in list(self.sessions.values()):self.close(c.id,'keep')
    def stopped(self):
        return all(c.worker.wait(0) and all(not s.isRunning() for s in c.scans) for c in self.retired)
