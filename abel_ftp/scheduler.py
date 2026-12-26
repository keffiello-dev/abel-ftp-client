import ftplib
import os
import posixpath
import ssl
import threading
import time
import uuid
from pathlib import Path
from PySide6.QtCore import QObject,Signal
from .profiles import storage_error_message
from .jobs import QueueStore,validate_graph
from .rate_limit import RateLimiter, LimitedAdapter
from .history import HistoryStore
from .recovery import RecoveryEngine,ResumeStore,RetryPolicy,entry_identity,local_identity
from .transfers import Cancelled
from .adapters import ChangedHostKey,UnknownHostKey
from .lazy import paramiko

TERMINAL={'voltooid','mislukt','geannuleerd','overgeslagen','geblokkeerd'}

class Scheduler(QObject):
    added=Signal(object)
    status=Signal(object,str,str)
    progress=Signal(str,object,object,float,float)
    question=Signal(object)
    notice=Signal(str)
    finished=Signal()
    def __init__(self,data_root,factory,*,engine=None,parent=None,profile_resolver=None,journal=None,verify_factory=None):
        super().__init__(parent);self.root=Path(data_root);self.store=QueueStore(self.root/'queue-v2.json');self.engine=engine or RecoveryEngine(ResumeStore(self.root/'resume'));self.rate_limiter=RateLimiter();self.history=HistoryStore(self.root/"history");self.factory=factory;self.profile_resolver=profile_resolver;self.journal=journal;self.verify_factory=verify_factory
        self.jobs=[];self.parallelism=2;self.paused=False;self.profile_limits={};self.blocked_profiles=set();self.active={};self.recovery_locks=set();self.requests={};self.question_lock=threading.Lock();self.condition=threading.Condition(threading.RLock());self.stopping=threading.Event();self.broken_store=False
        from .publication_batches import BatchStore
        self.batch_store=BatchStore(self.root/'publications')
        try:self.jobs=self.store.load()
        except ValueError:self.broken_store=True
        if not self.broken_store:
            try:
                self.batch_store.reconcile(self.journal.records() if self.journal else [],self.jobs)
            except (ValueError,OSError):self.broken_store=True
        self.thread=threading.Thread(target=self._dispatch,daemon=True);self.thread.start()
    def wait(self,milliseconds):self.thread.join(milliseconds/1000);return not self.thread.is_alive()
    def _save(self):
        if self.broken_store:return
        try:
            self.store.save(self.jobs)
            if any(j.batch_id for j in self.jobs):
                self.batch_store.reconcile(self.journal.records() if self.journal else [],self.jobs)
        except (OSError,ValueError) as e:
            self.paused=True;self._interrupt(list(self.active),'gepauzeerd');self.notice.emit(storage_error_message(e));raise
    def submit(self,jobs):
        with self.condition:
            if self.stopping.is_set():raise ValueError('Wachtrijbeheer is gestopt. Sluit de app en start opnieuw na herstel van de opslag.')
            if self.broken_store:raise ValueError('Herstelwachtrij beschadigd; herstel eerst het bestand.')
            ids={j.id for j in self.jobs}
            for j in jobs:
                j.validate()
                if j.id in ids:raise ValueError('Dubbele taakidentiteit.')
                ids.add(j.id)
            if any(dep not in ids for j in jobs for dep in j.depends_on):raise ValueError('Ontbrekende bovenliggende taak.')
            validate_graph(self.jobs+jobs)
            previous=list(self.jobs);self.jobs.extend(jobs)
            try:self._save()
            except OSError:self.jobs=previous;raise
            for j in jobs:self.added.emit(j)
            self.condition.notify_all()
    def set_priority(self,job_ids,value):
        if type(value) is not int or value not in (-1,0,1):raise ValueError('Ongeldige prioriteit.')
        with self.condition:
            for j in self.jobs:
                if j.id in job_ids and j.state in ('wachtend','gepauzeerd'):j.priority=value
            self._save();self.condition.notify_all()
    def retry_failed(self,job_ids):
        with self.condition:
            if self.broken_store:raise ValueError('Herstelopslag geblokkeerd; herstel de bestanden en start opnieuw.')
            for j in self.jobs:
                if j.id in job_ids and j.state in ('mislukt','geblokkeerd'):
                    j.state='wachtend';j.target_checked=False;j.message='';self.status.emit(j,j.state,'')
            self._save();self.condition.notify_all()
    def archive_completed(self):
        with self.condition:
            retained={r.job_id for r in self.journal.records()} if self.journal else set()
            retained.update(self.batch_store.retained_ids())
            previous=self.jobs
            self.jobs=self.history.archive(self.jobs,retained)
            try:self._save()
            except OSError:self.jobs=previous;raise
    def set_speed_limit(self,direction,bytes_per_second):
        self.rate_limiter.set_limit(direction,bytes_per_second)
    def set_parallelism(self,value):
        if not isinstance(value,int) or not 1<=value<=4:raise ValueError('Kies één tot vier gelijktijdige overdrachten.')
        with self.condition:self.parallelism=value;self.condition.notify_all()
    def _interrupt(self,ids,state):
        for ident in ids:
            if ident in self.active:
                slot=self.active[ident];slot['requested']=state;slot['cancel'].set()
                adapter=slot.get('adapter')
                if adapter and hasattr(adapter,'abort'):adapter.abort()
            else:
                j=next((j for j in self.jobs if j.id==ident),None)
                if j and (j.state not in TERMINAL or j.state in ('mislukt','geblokkeerd')):self._state(j,state,'')
    def pause(self):
        with self.condition:self.paused=True;self._interrupt(list(self.active),'gepauzeerd');self._save();self.condition.notify_all()
    def pause_jobs(self,ids):
        with self.condition:self._interrupt(ids,'gepauzeerd');self._save();self.condition.notify_all()
    def resume(self):
        with self.condition:
            if self.stopping.is_set():raise ValueError('Wachtrijbeheer is gestopt. Sluit de app en start opnieuw na herstel van de opslag.')
            if self.broken_store:raise ValueError('Herstelopslag geblokkeerd; herstel de bestanden en start opnieuw.')
            self.paused=False;self.blocked_profiles.clear()
            for j in self.jobs:
                if j.state=='gepauzeerd':j.state='wachtend';self.status.emit(j,j.state,'')
            self._save();self.condition.notify_all()
    def cancel(self,job_id=None,group_id=None):
        with self.condition:
            ids=[j.id for j in self.jobs if (job_id is None or j.id==job_id) and (group_id is None or j.group_id==group_id)]
            self._interrupt(ids,'geannuleerd');self._save();self.condition.notify_all()
    def shutdown(self):
        with self.condition:
            self.stopping.set();self.paused=True;self._interrupt(list(self.active),'gepauzeerd')
            for value in self.requests.values():value['event'].set()
            self.condition.notify_all()
    def answer(self,request_id,value):
        with self.condition:
            request=self.requests.get(request_id)
            if request:request['value']=value;request['event'].set()
    def _ask(self,job,cancel):
        with self.question_lock:
            if cancel.is_set():raise Cancelled()
            ident=uuid.uuid4().hex;event=threading.Event()
            with self.condition:self.requests[ident]={'event':event,'value':'cancel'}
            self.question.emit({'kind':'conflict','request_id':ident,'id':job.id,'name':job.remote_path if job.direction=='upload' else job.local_path})
            while not event.wait(.05):
                if cancel.is_set() or self.stopping.is_set():break
            with self.condition:value=self.requests.pop(ident)['value']
            if cancel.is_set() or self.stopping.is_set():raise Cancelled()
            return value
    def _state(self,j,state,message):j.state=state;j.message=message;self.status.emit(j,state,message)
    def recovery_action(self,profile,operation):
        from .migration import connection_fingerprint
        fingerprint=connection_fingerprint(profile)
        with self.condition:
            if fingerprint in self.recovery_locks or any(j.id in self.active for j in self.connection_jobs(profile)):
                raise ValueError('Wacht tot actieve taken op deze verbinding gestopt zijn voordat je herstel uitvoert.')
            self.recovery_locks.add(fingerprint)
        try:return operation()
        finally:
            with self.condition:self.recovery_locks.discard(fingerprint);self.condition.notify_all()
    def pending_recovery(self,job):
        if not self.journal:return []
        return self.journal.pending_connection(job.connection_fingerprint) if job.connection_fingerprint else self.journal.pending(job.profile_id)
    def connection_jobs(self,profile):
        from .migration import connection_fingerprint
        fingerprint=connection_fingerprint(profile)
        return [j for j in self.jobs if (j.profile_id==profile.id or j.connection_fingerprint==fingerprint) and j.state not in ('voltooid','geannuleerd','overgeslagen')]
    def _profile_limit(self,ident):
        profile=self.profile_resolver(ident) if self.profile_resolver else None
        needs_serial=bool(profile and profile.backup_replace)
        if profile and self.profile_resolver:
            from .migration import connection_fingerprint
            fingerprint=connection_fingerprint(profile)
            for job_id in self.active:
                job=next(j for j in self.jobs if j.id==job_id);other=self.profile_resolver(job.profile_id)
                if other and connection_fingerprint(other)==fingerprint and other.backup_replace:needs_serial=True
        return min(self.profile_limits.get(ident,self.parallelism),1 if needs_serial else self.parallelism)
    def _target_key(self,j):
        if j.direction in ('download','local_mkdir'):return ('local',os.path.normcase(os.path.abspath(j.local_path)))
        return (j.connection_fingerprint or j.profile_id,posixpath.normpath('/'+j.remote_path.lstrip('/')).casefold())
    def _dispatch(self):
        try:
            while not self.stopping.is_set():
                with self.condition:
                    by_id={j.id:j for j in self.jobs}
                    for j in self.jobs:
                        if j.state=='wachtend' and any(by_id[d].state in TERMINAL-{'voltooid'} for d in j.depends_on):self._state(j,'geblokkeerd','Bovenliggende taak is niet voltooid.');self._save()
                    if not self.paused and not self.broken_store:
                        occupied={self._target_key(by_id[k]) for k in self.active}
                        for j in sorted(self.jobs,key=lambda value:-value.priority):
                            if len(self.active)>=self.parallelism:break
                            active_profile=sum((by_id[k].connection_fingerprint or by_id[k].profile_id)==(j.connection_fingerprint or j.profile_id) for k in self.active)
                            if j.state!='wachtend' or (j.connection_fingerprint or j.profile_id) in self.recovery_locks or j.profile_id in self.blocked_profiles or self._target_key(j) in occupied or active_profile>=self._profile_limit(j.profile_id) or not all(by_id[d].state=='voltooid' for d in j.depends_on):continue
                            slot={'cancel':threading.Event(),'adapter':None,'requested':'geannuleerd'};self.active[j.id]=slot;occupied.add(self._target_key(j));self._state(j,'bezig','');self._save()
                            t=threading.Thread(target=self._run,args=(j,slot),daemon=True);slot['thread']=t;t.start()
                    self.condition.wait(.05)
        except Exception as e:
            self.notice.emit('Wachtrijbeheer gestopt. ' + storage_error_message(e) + ' Start de app opnieuw na herstel.')
            self.shutdown()
        finally:
            # An unsuccessful launch can reserve a slot before its thread exists.
            # Never report finished while earlier launched workers still own a connection.
            while True:
                with self.condition:
                    for ident,slot in list(self.active.items()):
                        if 'thread' not in slot:
                            job=next(j for j in self.jobs if j.id==ident)
                            self._state(job,'gepauzeerd','Taak niet gestart wegens opslagfout.');self.active.pop(ident)
                    threads=[slot['thread'] for slot in self.active.values()]
                if not threads:break
                for thread in threads:thread.join(.1)
            with self.condition:
                try:self._save()
                except OSError:pass
            self.finished.emit()
    def _preflight(self,j,a,cancel):
        if j.direction not in ('upload','download'):return True
        if j.remote_hash_checked:
            from .publication import remote_hash,local_hash
            if remote_hash(a,j.remote_path,cancel)!=j.expected_remote_sha256:raise ValueError('Serverdoel gewijzigd; maak een nieuw websitevoorstel.')
            if j.expected_source_sha256 is not None and local_hash(j.local_path,cancel)!=j.expected_source_sha256:raise ValueError('Broninhoud gewijzigd; maak een nieuw websitevoorstel.')
        if j.direction=='upload':
            e=a.stat(j.remote_path)
            if e and (e.is_dir or e.is_link):raise FileExistsError('Doel is geen gewoon bestand.')
            current=entry_identity(e)
        else:
            p=Path(j.local_path)
            if p.is_symlink() or p.is_dir():raise FileExistsError('Doel is geen gewoon bestand.')
            current=local_identity(p) if p.exists() else None
        if j.restore_intent or j.restore_expected_sha256 is not None:
            from .publication import remote_hash
            if remote_hash(a,j.remote_path,cancel)!=j.restore_expected_sha256:raise ValueError('Hersteldoel veranderd; maak een nieuw herstelvoorstel.')
        changed=j.target_checked and current!=j.expected_target
        if current is not None and (not j.target_checked or changed) or changed:
            choice=self._ask(j,cancel)
            if choice=='skip':return False
            if choice!='overwrite':raise Cancelled()
            j.overwrite=True
        j.expected_target=current;j.target_checked=True
        with self.condition:self._save()
        return True
    def _binding(self,j):
        if self.profile_resolver:
            from .migration import connection_fingerprint
            profile=self.profile_resolver(j.profile_id)
            if not profile or j.connection_fingerprint!=connection_fingerprint(profile):raise ValueError("Profielverbinding gewijzigd; bevestig een nieuwe selectie.")
            if j.batch_id:
                from .publication_batches import validate_binding
                from .website_projects import WebsiteProject
                batch=self.batch_store.load(j.batch_id);validate_binding(WebsiteProject(**batch.project_snapshot),profile,check_local=not bool(batch.restores_batch_id))
                item=next((f for f in batch.files if f.job_id==j.id),None)
                if item is None or item.relative_path!=posixpath.relpath(j.remote_path,batch.project_snapshot['remote_root']) or item.after_sha256!=j.expected_source_sha256 or item.before_sha256!=j.expected_remote_sha256:
                    raise ValueError('Publicatietaak past niet bij opgeslagen manifest.')
            return profile
        return None
    def _run(self,j,slot):
        cancel=slot['cancel'];start=time.monotonic();initial=j.bytes_done;state='mislukt';message='';attempt=0
        try:
            while True:
                a=None
                try:
                    if cancel.is_set():raise Cancelled()
                    try:
                        profile=self._binding(j)
                        if self.journal and self.pending_recovery(j) and j.direction in ("upload","remote_mkdir"):
                            raise ValueError("Openstaand publicatieherstel; beoordeel dit eerst.")
                    except ValueError as exc:
                        state="geblokkeerd";message=str(exc);break
                    a=LimitedAdapter(self.factory(j.profile_id,cancel),self.rate_limiter,cancel);slot['adapter']=a
                    if not self._preflight(j,a,cancel):state='overgeslagen';break
                    def update(delta):
                        seconds=max(.001,time.monotonic()-start);speed=max(0,j.bytes_done-initial)/seconds;eta=max(0,j.size-j.bytes_done)/speed if speed else -1
                        self.progress.emit(j.id,j.bytes_done,j.size,speed,eta)
                    if profile and profile.backup_replace and j.direction=='upload':
                        from .publication import publish_with_backup
                        publish_with_backup(j,profile,a,self.journal,cancel,update)
                    else:
                        expected_hash=None
                        if j.verify_sha256 and j.direction=='upload':
                            from .publication import local_hash
                            expected_hash=local_hash(j.local_path,cancel)
                        self.engine.run(j,a,cancel,update)
                        if expected_hash:
                            from .verification import verify_remote_sha256
                            factory=lambda event:LimitedAdapter((self.verify_factory or self.factory)(j.profile_id,event),self.rate_limiter,event)
                            if not verify_remote_sha256(j.remote_path,expected_hash,factory,cancel):raise ValueError('SHA256-controle mislukt.')
                    state='voltooid';break
                except Cancelled:state=slot['requested'];break
                except Exception as exc:
                    if cancel.is_set():state=slot['requested'];break
                    delays=RetryPolicy().delays(exc)
                    if self.journal and self.pending_recovery(j):
                        delays=();self.blocked_profiles.add(j.profile_id)
                        message="Publicatie onderbroken; beoordeel het hersteljournal."
                    if isinstance(exc,ftplib.error_temp) and str(exc).startswith('421'):
                        with self.condition:self.profile_limits[j.profile_id]=1
                        self.notice.emit('Server beperkt verbindingen; dit profiel gebruikt één overdracht.')
                    if attempt>=len(delays):
                        from .worker import error_message
                        message=error_message(exc)
                        if isinstance(exc,(ChangedHostKey,UnknownHostKey,*paramiko.errors('AuthenticationException'),ssl.SSLCertVerificationError)) or (isinstance(exc,ftplib.error_perm) and str(exc).startswith('530')):
                            with self.condition:
                                self.blocked_profiles.add(j.profile_id)
                                for other in self.jobs:
                                    if other.profile_id==j.profile_id and other.state=='wachtend':self._state(other,'gepauzeerd','Herstel de inloggegevens of serververtrouwen en kies Hervatten.')
                        break
                    delay=delays[attempt];attempt+=1
                    with self.condition:self._state(j,'opnieuw proberen',f'Nieuwe poging {attempt}/3 over {delay} seconden.');self._save()
                    if a:a.close();a=None;slot['adapter']=None
                    if cancel.wait(delay):state=slot['requested'];break
                finally:
                    if a:a.close()
                    slot['adapter']=None
        except OSError:
            state=slot['requested'] if cancel.is_set() else 'mislukt'
            message='Overdracht gestopt wegens een opslagfout. Herstel de opslag voordat je hervat.'
        finally:
            with self.condition:
                self._state(j,state,message);self.active.pop(j.id,None)
                try:self._save()
                except OSError:pass
                self.condition.notify_all()
