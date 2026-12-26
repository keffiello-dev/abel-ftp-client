import ftplib
from pathlib import Path
import posixpath
import socket
import ssl
import stat
import threading
import time
from datetime import datetime, timezone
from .lazy import paramiko
from .models import Entry
from .trust import TrustStore, fingerprint

TIMEOUT=15
BLOCK=65536

def ftps_context():
    context = ssl.create_default_context()
    # Complete servers' Sectigo chain; the Windows trust root and hostname
    # must still validate. No partial-chain trust or verification bypass.
    context.load_verify_locations(str(Path(__file__).with_name('sectigo-intermediate.pem')))
    return context

def valid_path(path):
    if any(c in path for c in '\r\n\0'): raise ValueError('Pad bevat ongeldige tekens.')
    return path

class UnknownHostKey(Exception):
    def __init__(self,host,port,key):
        self.host=host; self.port=port; self.key=key; self.fingerprint=fingerprint(key)
        super().__init__('Nieuwe serversleutel: '+self.fingerprint)
class ChangedHostKey(Exception): pass
class ResumeUnsupported(Exception): pass
class ReplaceUnsupported(Exception): pass

class ReusingFTP_TLS(ftplib.FTP_TLS):
    """Hergebruikt de TLS-sessie voor dataverbindingen; veel servers (o.a. ProFTPD) eisen dat."""
    def ntransfercmd(self,cmd,rest=None):
        conn,size=ftplib.FTP.ntransfercmd(self,cmd,rest)
        if self._prot_p:
            try:conn=self.context.wrap_socket(conn,server_hostname=self.host,session=getattr(self.sock,'session',None))
            except BaseException:conn.close();raise
        return conn,size

class FTPAdapter:
    def __init__(self,ftp): self.ftp=ftp; self.data_socket=None
    def absolute_path(self,path):return posixpath.normpath(posixpath.join(self.ftp.pwd(),valid_path(path)))
    def list(self,path):
        valid_path(path)
        try:
            rows=list(self.ftp.mlsd(path))
            result=[]
            for name,facts in rows:
                if name in ('.','..') or facts.get('type') in ('cdir','pdir'): continue
                modified=None
                try: modified=datetime.strptime(facts['modify'].split('.')[0],'%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).timestamp()
                except (ValueError,KeyError): pass
                kind=facts.get('type','')
                result.append(Entry(name,kind=='dir',int(facts.get('size',0)),modified,'slink' in kind.lower()))
            return result
        except ftplib.error_perm as e:
            if not str(e).startswith(('500','501','502','504')): raise
        # Probe cwd and SIZE using NLST; do not guess filename fields from LIST.
        old=self.ftp.pwd(); result=[]
        try:
            self.ftp.cwd(path)
            listing_dir=self.ftp.pwd()
            for raw in self.ftp.nlst():
                name=posixpath.basename(raw.rstrip('/'))
                if not name or name in ('.','..'): continue
                valid_path(name)
                is_dir=False
                try: self.ftp.cwd(name); is_dir=True
                except ftplib.error_perm: pass
                finally:
                    if is_dir: self.ftp.cwd(listing_dir)
                size=0; modified=None
                if not is_dir:
                    try: self.ftp.voidcmd('TYPE I'); size=self.ftp.size(name) or 0
                    except ftplib.error_perm: pass
                    try:
                        value=self.ftp.sendcmd('MDTM '+name)
                        modified=datetime.strptime(value[4:].split('.')[0],'%Y%m%d%H%M%S').replace(tzinfo=timezone.utc).timestamp()
                    except (ftplib.error_perm,ValueError): pass
                result.append(Entry(name,is_dir,size,modified))
            return result
        finally: self.ftp.cwd(old)
    def mkdir(self,path): self.ftp.mkd(valid_path(path))
    def chmod(self,path,mode): self.ftp.sendcmd(f'SITE CHMOD {mode:03o} {valid_path(path)}')
    def rename(self,source,target): self.ftp.rename(valid_path(source),valid_path(target))
    def remove(self,path,is_dir): (self.ftp.rmd if is_dir else self.ftp.delete)(valid_path(path))
    def stat(self,path):
        parent=posixpath.dirname(valid_path(path)) or '/';name=posixpath.basename(path)
        return next((e for e in self.list(parent) if e.name==name),None)
    def replace_temp(self,temp,target,overwrite):
        existing=self.stat(target)
        if existing:
            if not overwrite:raise FileExistsError('Doel bestaat al.')
            if existing.is_dir or existing.is_link:raise FileExistsError('Doel is geen gewoon bestand.')
            uploaded=self.stat(temp)
            # Eén hernoemopdracht over het doel heen: de server vervangt het bestand in één keer,
            # of weigert en laat het oude bestand staan. Nooit eerst verwijderen of verplaatsen.
            try:self.rename(temp,target)
            except ftplib.error_perm as e:raise ReplaceUnsupported('Deze FTP-server staat vervangen niet toe. Het bestaande bestand blijft behouden.') from e
            current=self.stat(target)
            if not current or (uploaded and current.size!=uploaded.size):raise OSError('Het vervangen bestand heeft niet de verwachte grootte.')
            return
        self.rename(temp,target)
    def read(self,path,sink,progress):return self.read_from(path,sink,0,progress)
    def read_bounded(self,path,sink,maximum,progress):
        self.ftp.voidcmd('TYPE I');remaining=maximum
        try:
            with self.ftp.transfercmd('RETR '+valid_path(path)) as conn:
                self.data_socket=conn
                while remaining:
                    data=conn.recv(min(BLOCK,remaining))
                    if not data:break
                    sink.write(data);progress(len(data));remaining-=len(data)
                if remaining==0:
                    self.abort();return True
                if isinstance(conn,ssl.SSLSocket):conn.unwrap()
            self.ftp.voidresp();return False
        finally:self.data_socket=None
    def read_from(self,path,sink,offset,progress):
        self.ftp.voidcmd('TYPE I')
        try:
            try:conn=self.ftp.transfercmd('RETR '+valid_path(path),rest=offset or None)
            except ftplib.error_perm as e:
                if offset and str(e).startswith(('500','501','502','504','550')):raise ResumeUnsupported() from e
                raise
            with conn:
                self.data_socket=conn
                while True:
                    data=conn.recv(BLOCK)
                    if not data: break
                    sink.write(data);progress(len(data))
                if isinstance(conn,ssl.SSLSocket):conn.unwrap()
            self.ftp.voidresp()
        finally:self.data_socket=None
    def write(self,path,source,progress):return self.write_from(path,source,0,progress)
    def write_from(self,path,source,offset,progress):
        self.ftp.voidcmd('TYPE I')
        try:
            try:conn=self.ftp.transfercmd('STOR '+valid_path(path),rest=offset or None)
            except ftplib.error_perm as e:
                if offset and str(e).startswith(('500','501','502','504','550')):raise ResumeUnsupported() from e
                raise
            with conn:
                self.data_socket=conn
                while True:
                    data=source.read(BLOCK)
                    if not data:break
                    conn.sendall(data);progress(len(data))
                if isinstance(conn,ssl.SSLSocket):conn.unwrap()
            self.ftp.voidresp()
        finally:self.data_socket=None
    def abort(self):
        interrupt_socket(self.data_socket);interrupt_socket(self.ftp.sock)
    def close(self): self.ftp.close()

class SFTPAdapter:
    def __init__(self,transport,sftp): self.transport=transport; self.sftp=sftp
    def absolute_path(self,path):return posixpath.normpath(posixpath.join(self.sftp.normalize("."),valid_path(path)))
    def list(self,path):
        return [Entry(a.filename,stat.S_ISDIR(a.st_mode),a.st_size or 0,a.st_mtime,stat.S_ISLNK(a.st_mode),stat.S_IMODE(a.st_mode) if a.st_mode is not None else None) for a in self.sftp.listdir_attr(valid_path(path)) if a.filename not in ('.','..')]
    def mkdir(self,path): self.sftp.mkdir(valid_path(path))
    def chmod(self,path,mode): self.sftp.chmod(valid_path(path),mode)
    def rename(self,source,target): self.sftp.rename(valid_path(source),valid_path(target))
    def remove(self,path,is_dir): (self.sftp.rmdir if is_dir else self.sftp.remove)(valid_path(path))
    def stat(self,path):
        try:a=self.sftp.lstat(valid_path(path))
        except FileNotFoundError:return None
        return Entry(posixpath.basename(path),stat.S_ISDIR(a.st_mode),a.st_size or 0,a.st_mtime,stat.S_ISLNK(a.st_mode))
    def replace_temp(self,temp,target,overwrite):
        existing=self.stat(target)
        if existing:
            if not overwrite:raise FileExistsError('Doel bestaat al.')
            try:self.sftp.posix_rename(valid_path(temp),valid_path(target))
            except OSError as e:raise ReplaceUnsupported('Veilige vervanging wordt niet ondersteund. Het bestaande bestand blijft behouden.') from e
        else:self.sftp.rename(valid_path(temp),valid_path(target))
    def read(self,path,sink,progress):return self.read_from(path,sink,0,progress)
    def read_bounded(self,path,sink,maximum,progress):
        remaining=maximum
        with self.sftp.open(valid_path(path),'rb') as f:
            while remaining:
                data=f.read(min(BLOCK,remaining))
                if not data:break
                sink.write(data);progress(len(data));remaining-=len(data)
        return remaining==0
    def read_from(self,path,sink,offset,progress):
        with self.sftp.open(valid_path(path),'rb') as f:
            f.seek(offset)
            while True:
                data=f.read(BLOCK)
                if not data: break
                sink.write(data); progress(len(data))
    def write(self,path,source,progress):return self.write_from(path,source,0,progress)
    def write_from(self,path,source,offset,progress):
        with self.sftp.open(valid_path(path),'r+b' if offset else 'wb') as f:
            f.seek(offset)
            while True:
                data=source.read(BLOCK)
                if not data: break
                f.write(data); progress(len(data))
    def abort(self): interrupt_socket(self.transport.sock)
    def close(self): self.transport.close()

def interrupt_socket(sock):
    if sock:
        try:sock.shutdown(socket.SHUT_RDWR)
        except OSError:pass
        try:sock.close()
        except OSError:pass

class ConnectionGuard:
    """Bounds every connection stage, including SSH subsystem negotiation."""
    def __init__(self,cancel):
        self.cancel=cancel;self.done=threading.Event();self.resources=[];self.expired=False
    def watch(self,get_socket):self.resources.append(get_socket)
    def __enter__(self):
        deadline=time.monotonic()+TIMEOUT
        def run():
            while not self.done.wait(.025):
                if (self.cancel and self.cancel.is_set()) or time.monotonic()>=deadline:
                    self.expired=True
                    for getter in self.resources:
                        interrupt_socket(getter())
                    return
        self.thread=threading.Thread(target=run,daemon=True);self.thread.start();return self
    def check(self):
        if self.cancel and self.cancel.is_set():raise ConnectionAbortedError('Verbinding geannuleerd.')
        if self.expired:raise TimeoutError('Verbindingstime-out.')
    def __exit__(self,*args):self.done.set();self.thread.join(1)

def connect(profile,password,*,trust=None,ssl_context=None,cancel=None):
    profile.validate()
    with ConnectionGuard(cancel) as guard:
        if profile.protocol in ('FTP','FTPS'):
            ftp=ReusingFTP_TLS(context=ssl_context or ftps_context(),timeout=TIMEOUT) if profile.protocol=='FTPS' else ftplib.FTP(timeout=TIMEOUT)
            guard.watch(lambda:ftp.sock)
            try:
                ftp.connect(profile.host,profile.port,timeout=TIMEOUT);guard.check();ftp.login(profile.username,password)
                if profile.protocol=='FTPS':ftp.prot_p()
                guard.check();return FTPAdapter(ftp)
            except BaseException:ftp.close();raise
        transport=None;sock=None
        guard.watch(lambda:sock)
        try:
            sock=socket.create_connection((profile.host,profile.port),TIMEOUT);guard.check()
            transport=paramiko.Transport(sock);transport.banner_timeout=TIMEOUT;transport.auth_timeout=TIMEOUT;transport.channel_timeout=TIMEOUT;transport.start_client(timeout=TIMEOUT)
            guard.check();key=transport.get_remote_server_key().asbytes()
            state=(trust or TrustStore()).check(profile.host,profile.port,key)
            if state=='new':raise UnknownHostKey(profile.host,profile.port,key)
            if state=='changed':raise ChangedHostKey('De serversleutel is veranderd. Verbinding geblokkeerd; controleer de serverbeheerder.')
            transport.auth_password(profile.username,password);guard.check()
            channel=transport.open_session(timeout=TIMEOUT);channel.settimeout(TIMEOUT);channel.invoke_subsystem('sftp')
            sftp=paramiko.SFTPClient(channel);guard.check();return SFTPAdapter(transport,sftp)
        except BaseException:
            if transport:transport.close()
            elif sock:sock.close()
            raise
