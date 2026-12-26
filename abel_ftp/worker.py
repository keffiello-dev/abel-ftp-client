import ftplib
import queue
import posixpath
import socket
import ssl
import threading
from dataclasses import replace
from pathlib import Path
from .lazy import paramiko
from PySide6.QtCore import QThread,Signal
from .adapters import connect,UnknownHostKey,ChangedHostKey,ReplaceUnsupported
from .profiles import data_dir
from .migration import connection_fingerprint
from .trust import TrustStore
from .conveniences import recoverable_error
from .transfers import TransferEngine,Cancelled,expand_upload,expand_download,make_task,safe_name

def error_message(exc):
    if isinstance(exc,ReplaceUnsupported):return "De server kan dit doel niet veilig vervangen. Het bestaande bestand blijft behouden. Gebruik een nieuwe naam, SFTP of privépublicatie."
    if isinstance(exc,ChangedHostKey): return 'Serversleutel veranderd. Verbinding geblokkeerd; controleer de serverbeheerder.'
    if isinstance(exc,ssl.SSLCertVerificationError): return 'Het FTPS-certificaat is niet vertrouwd of past niet bij het serveradres.'
    if isinstance(exc,paramiko.errors('AuthenticationException')): return 'Inloggen mislukt. Controleer gebruikersnaam en wachtwoord.'
    if isinstance(exc,(ftplib.error_perm,ftplib.error_temp)):
        response=' '.join(str(exc).split())[:500]
        code=response[:3]
        if code=='530':hint='Inloggen geweigerd. Controleer de FTP-gebruikersnaam en het FTP-wachtwoord.'
        elif code=='550':hint='Bestand of map niet beschikbaar, of geen toegang. Controleer het pad en de toegangsrechten.'
        elif code=='421':hint='De server heeft de verbinding gesloten. Probeer later opnieuw.'
        elif code in ('425','426'):hint='De gegevensverbinding is mislukt of onderbroken.'
        else:hint='De server weigert deze actie.'
        return f'{hint}\nServermelding: {response}'
    if isinstance(exc,(TimeoutError,socket.timeout)): return 'De server reageert niet op tijd. Controleer de verbinding.'
    if isinstance(exc,PermissionError): return 'Geen toestemming voor dit bestand of deze map.'
    if isinstance(exc,FileNotFoundError): return 'Bestand of map is niet meer beschikbaar.'
    if isinstance(exc,FileExistsError): return 'Het doel bestaat al of is geen gewone map.'
    if isinstance(exc,OSError) and exc.errno==28: return 'Onvoldoende vrije schijfruimte. Het bestaande downloadbestand blijft behouden.'
    if isinstance(exc,ValueError): return str(exc)  # Only locally generated validation messages.
    return 'Actie mislukt. Controleer het serveradres, de verbinding en de toegangsrechten.'

class SessionWorker(QThread):
    connection=Signal(bool,str)
    listing=Signal(str,object)
    task_added=Signal(object)
    task_status=Signal(object,str,str)
    progress=Signal(str,object,object)
    question=Signal(object)
    error=Signal(str)
    refresh=Signal()
    def __init__(self,data_root=None,parent=None,scheduler=None):
        super().__init__(parent)
        self.scheduler=scheduler;self.profile=None;self.commands=queue.Queue();self.stopping=threading.Event();self.cancel_event=threading.Event()
        self.answer_event=threading.Event();self.answer_value=None
        self.adapter=None;self.engine=TransferEngine();self.trust=TrustStore(Path(data_root)/'known-hosts.json' if data_root else None)
    def submit(self,command,payload=None):
        if not self.stopping.is_set():self.commands.put((command,payload))
    def answer(self,value): self.answer_value=value;self.answer_event.set()
    def cancel_active(self):
        self.cancel_event.set()
        adapter=self.adapter
        if adapter and hasattr(adapter,'abort'):adapter.abort()
    def shutdown(self):
        self.stopping.set();self.cancel_active();self.answer_event.set();self.commands.put(('stop',None))
    def _ask(self,value):
        self.answer_value=None;self.answer_event.clear();self.question.emit(value)
        while not self.answer_event.wait(.1):
            if self.stopping.is_set() or self.cancel_event.is_set():raise Cancelled()
        if self.stopping.is_set() or self.cancel_event.is_set():raise Cancelled()
        return self.answer_value
    def _close(self):
        if self.adapter:
            self.adapter.close();self.adapter=None
    def run(self):
        try:
            while not self.stopping.is_set():
                command,payload=self.commands.get()
                if command=='stop': break
                self.cancel_event=threading.Event()
                try:self._dispatch(command,payload)
                except Cancelled:
                    self._close();self.connection.emit(False,'Geannuleerd. Verbind opnieuw om verder te gaan.')
                except Exception as e:
                    if not self.cancel_event.is_set() and recoverable_error(command,e,self._alive()):
                        # Map bestaat niet of geen toegang: melden, verbinding blijft open.
                        self.error.emit(error_message(e) if not isinstance(e,OSError) or isinstance(e,(FileNotFoundError,PermissionError)) else 'Deze map kan niet worden geopend. Controleer het pad en de toegangsrechten.');continue
                    self.error.emit('Actie geannuleerd.' if self.cancel_event.is_set() else error_message(e))
                    # Exceptions can leave the FTP control channel desynchronised.
                    self._close();self.connection.emit(False,'Verbinding gesloten na een fout. Je kunt opnieuw verbinden.')
        finally:
            self._close()
    def _chmod(self,payload):
        paths,mode=payload
        if not isinstance(mode,int) or not 0<=mode<=0o777:raise ValueError('Ongeldige rechten.')
        if not hasattr(self.adapter,'chmod'):raise ValueError('Deze verbinding ondersteunt het wijzigen van rechten niet.')
        for path in paths:self.adapter.chmod(path,mode)
    def _alive(self):
        adapter=self.adapter
        if adapter is None:return False
        transport=getattr(adapter,'transport',None)
        if transport is not None:return transport.is_active()
        return getattr(getattr(adapter,'ftp',None),'sock',None) is not None
    def _remote_dir(self,path):
        # '~' of leeg = thuismap van het account (waar de server je na het inloggen neerzet).
        path=(path or '').strip()
        if path in ('','~'):return self.adapter.absolute_path('.')
        if path.startswith('~/'):return self.adapter.absolute_path(path[2:])
        return self.adapter.absolute_path(path) if self.scheduler else path
    def _dispatch(self,command,payload):
        if command=='connect':
            self._close();p,password=payload;self.profile=p
            try:
                try:self.adapter=connect(p,password,trust=self.trust,cancel=self.cancel_event)
                except UnknownHostKey as e:
                    choice=self._ask({'kind':'trust','host':e.host,'port':e.port,'fingerprint':e.fingerprint})
                    if choice!='accept':raise Cancelled()
                    self.trust.accept(e.host,e.port,e.key)
                    self.adapter=connect(p,password,trust=self.trust,cancel=self.cancel_event)
            finally:password=None
            if self.stopping.is_set():raise Cancelled()
            self.connection.emit(True,f'Verbonden met {p.name} via {p.protocol}'+(' — onversleuteld' if p.protocol=='FTP' else ''))
            preferred=getattr(self,'preferred_dir',None);self.preferred_dir=None
            if preferred:
                # Laatst geopende map; als die niet meer bestaat, gewoon de startmap.
                try:
                    directory=self._remote_dir(preferred);self.listing.emit(directory,self.adapter.list(directory));return
                except Exception as e:
                    if not recoverable_error('list',e,self._alive()):raise
            directory=self._remote_dir(p.remote_dir or '~')
            self.listing.emit(directory,self.adapter.list(directory))
            return
        if command=='disconnect':
            self._close();self.connection.emit(False,'Niet verbonden.');return
        if not self.adapter:raise ConnectionError('Niet verbonden')
        if command=='list':
            directory=self._remote_dir(payload)
            self.listing.emit(directory,self.adapter.list(directory));return
        if self.scheduler and command in ('mkdir','rename','remove','chmod'):
            with self.scheduler.condition:
                if connection_fingerprint(self.profile) in self.scheduler.recovery_locks:raise ValueError('Herstelactie actief; wacht met serverwijzigingen.')
                if self.scheduler.journal and self.scheduler.journal.pending_connection(connection_fingerprint(self.profile)):raise ValueError('Los eerst openstaand publicatieherstel op.')
                if self.scheduler.connection_jobs(self.profile):raise ValueError('Stop of voltooi eerst de taken voordat je serverbestanden handmatig wijzigt.')
                if command=='mkdir':self.adapter.mkdir(payload)
                elif command=='rename':self.adapter.rename(*payload)
                elif command=='chmod':self._chmod(payload)
                else:self.adapter.remove(*payload)
            self.refresh.emit();return
        if command=='mkdir':self.adapter.mkdir(payload);self.refresh.emit();return
        if command=='rename':self.adapter.rename(*payload);self.refresh.emit();return
        if command=='remove':self.adapter.remove(*payload);self.refresh.emit();return
        if command=='chmod':self._chmod(payload);self.refresh.emit();return
        tasks=[]
        if command=='upload':
            paths,remote=payload
            if self.scheduler:remote=self.adapter.absolute_path(remote)
            for local in paths:tasks.extend(expand_upload(local,remote,cancel=self.cancel_event))
        elif command=='download':
            selected,local=payload
            for remote,entry in selected:
                if self.scheduler:remote=self.adapter.absolute_path(remote)
                safe_name(entry.name)
                target=Path(local)/entry.name
                if entry.is_link:raise ValueError('Symbolische koppelingen worden niet overgedragen.')
                if entry.is_dir:tasks.extend(expand_download(remote,target,self.adapter,cancel=self.cancel_event))
                else:tasks.append(make_task('download',target,remote,entry.size))
        else:raise ValueError('Onbekende opdracht.')
        if self.scheduler:
            from .jobs import Job,FileIdentity
            from .recovery import local_identity,entry_identity
            import uuid
            group=uuid.uuid4().hex;jobs=[];directories={}
            for task in tasks:
                parent=str(task.local_path.parent) if task.direction in ('download','local_mkdir') else posixpath.dirname(task.remote_path)
                deps=[directories[parent]] if parent in directories else []
                identity=local_identity(task.local_path) if task.direction=='upload' else entry_identity(self.adapter.stat(task.remote_path)) if task.direction=='download' else FileIdentity(0,None)
                if identity is None:raise FileNotFoundError()
                job=Job(task.id,group,self.profile.id,task.direction,str(task.local_path.absolute()),task.remote_path,identity,depends_on=deps)
                jobs.append(job)
                if task.direction.endswith('mkdir'):directories[str(task.local_path) if task.direction=='local_mkdir' else task.remote_path]=job.id
            for job in jobs:
                job.session_id=getattr(self,"session_id","");job.connection_fingerprint=connection_fingerprint(self.profile);job.verify_sha256=self.profile.verify_sha256
            self.scheduler.submit(jobs);return
        for task in tasks:self.task_added.emit(task)
        aborted=False
        for task in tasks:
            if aborted or self.stopping.is_set():
                self.task_status.emit(task,'geannuleerd','Afgebroken na annulering of fout in deze groep.');continue
            try:
                self._transfer(task)
            except Cancelled:
                aborted=True;self.task_status.emit(task,'geannuleerd','Overdracht geannuleerd.');self._close()
            except Exception as e:
                aborted=True
                message=error_message(e)
                if task.direction=='upload':message+=' Een onvolledig serverbestand kan achterblijven.'
                self.task_status.emit(task,'geannuleerd' if self.cancel_event.is_set() else 'mislukt','Overdracht geannuleerd.' if self.cancel_event.is_set() else message)
                if not self.cancel_event.is_set():self.error.emit(message)
                self._close()
        if not self.adapter:self.connection.emit(False,'Verbind opnieuw om verder te gaan.')
        self.refresh.emit()
    def _transfer(self,task):
        if self.cancel_event.is_set():raise Cancelled()
        if task.direction in ('upload','download'):
            existing=None
            if task.direction=='upload':
                name=posixpath.basename(task.remote_path)
                existing=next((e for e in self.adapter.list(posixpath.dirname(task.remote_path) or '/') if e.name==name),None)
                if existing and (existing.is_dir or existing.is_link):raise FileExistsError()
            else:
                if task.local_path.is_symlink() or task.local_path.is_dir():raise FileExistsError()
                existing=task.local_path.exists()
            if existing:
                choice=self._ask({'kind':'conflict','name':task.remote_path if task.direction=='upload' else str(task.local_path),'id':task.id})
                if choice=='skip':self.task_status.emit(task,'overgeslagen','Doelbestand behouden.');return
                if choice!='overwrite':raise Cancelled()
                task=replace(task,overwrite=True)
        self.task_status.emit(task,'bezig','')
        total=0
        def progress(delta):
            nonlocal total
            total+=delta;self.progress.emit(task.id,total,task.size)
        self.engine.run(task,self.adapter,self.cancel_event,progress)
        self.task_status.emit(task,'voltooid','')
