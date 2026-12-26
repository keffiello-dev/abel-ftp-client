from dataclasses import dataclass

@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    host: str
    port: int
    protocol: str
    username: str
    local_dir: str = ''
    remote_dir: str = '~'
    remember: bool = False
    publication_root: str = ''
    private_dir: str = ''
    private_confirmed: bool = False
    backup_replace: bool = False
    verify_sha256: bool = False

    def validate(self):
        if not self.id or not self.name.strip() or not self.host.strip():
            raise ValueError('Vul naam en serveradres in.')
        if self.protocol not in ('FTP','FTPS','SFTP') or not 1 <= self.port <= 65535:
            raise ValueError('Ongeldig protocol of poortnummer.')
        if self.backup_replace:
            import posixpath
            a=self.publication_root;b=self.private_dir
            if not self.private_confirmed or not a.startswith('/') or not b.startswith('/') or any(c in a+b for c in '\r\n\0') or posixpath.normpath(a)!=a or posixpath.normpath(b)!=b or a==b or a.startswith(b.rstrip('/')+'/') or b.startswith(a.rstrip('/')+'/'):
                raise ValueError('Kies een privémap buiten de publicatiewortel en bevestig dat deze niet via HTTP bereikbaar is.')
        if any(c in self.host + self.username + self.remote_dir for c in '\r\n\0'):
            raise ValueError('Een adres of pad bevat ongeldige tekens.')

@dataclass(frozen=True)
class Entry:
    name: str
    is_dir: bool
    size: int
    modified: float | None = None
    is_link: bool = False
    mode: int | None = None
