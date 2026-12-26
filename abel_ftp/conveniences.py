"""Kleine hulpfuncties voor gebruiksgemak (4.1).

Alles hier is los testbaar en raakt geen overdrachts- of publicatielogica.
"""
import errno
import ftplib
import re
import socket
from pathlib import Path

MODE_PATTERN = re.compile(r'^[0-7]{3}$')
READ_ONLY_COMMANDS = ('list', 'chmod')



def parse_mode(text):
    """'644' -> 0o644. Alleen drie octale cijfers; speciale bits (setuid e.d.) bewust niet."""
    value = (text or '').strip()
    if not MODE_PATTERN.match(value):
        raise ValueError('Vul drie cijfers van 0 tot 7 in, bijvoorbeeld 644 voor bestanden of 755 voor mappen.')
    return int(value, 8)


def mode_text(mode, is_dir=False):
    """Huidige rechten als drie cijfers, of een veilige standaard als die onbekend zijn."""
    if mode is None:
        return '755' if is_dir else '644'
    return format(mode & 0o777, '03o')


def recoverable_error(command, exc, connection_alive=True):
    """Fouten bij bladeren/rechten waarbij de verbinding gewoon in orde blijft.

    Een map die niet bestaat of geen toegang geeft hoeft de verbinding niet te
    verbreken. Netwerkfouten, time-outs en onbekende fouten verbreken wel, zoals
    voorheen.
    """
    if command not in READ_ONLY_COMMANDS or not connection_alive:
        return False
    if isinstance(exc, (ConnectionError, TimeoutError, socket.timeout, EOFError)):
        return False
    if isinstance(exc, ftplib.error_perm):
        return str(exc)[:3] in ('550', '553')
    if isinstance(exc, (FileNotFoundError, PermissionError, NotADirectoryError)):
        return True
    if isinstance(exc, OSError) and exc.errno in (None, errno.ENOENT, errno.EACCES, errno.ENOTDIR, errno.EPERM):
        # SFTP-statusfouten (bijv. 'Failure' bij een bestand openen als map) hebben geen errno.
        return True
    return False


def remember_dir(settings, profile_id, side, path):
    """Bewaar de laatst geopende map per verbinding. Geeft True als er iets veranderde."""
    if not profile_id or side not in ('local', 'remote') or not path:
        return False
    store = settings.setdefault('last_dirs', {})
    if not isinstance(store, dict):
        store = settings['last_dirs'] = {}
    entry = store.setdefault(profile_id, {})
    if not isinstance(entry, dict):
        entry = store[profile_id] = {}
    if entry.get(side) == str(path):
        return False
    entry[side] = str(path)
    return True


def remembered_dir(settings, profile_id, side):
    entry = (settings.get('last_dirs') or {}).get(profile_id) if isinstance(settings.get('last_dirs'), dict) else None
    value = entry.get(side) if isinstance(entry, dict) else None
    return value if isinstance(value, str) and value else None


def remembered_local_dir(settings, profile_id):
    value = remembered_dir(settings, profile_id, 'local')
    return value if value and Path(value).is_dir() else None


def editable_entry(entry, max_bytes=20 * 1024 * 1024):
    """Alleen gewone bestanden tot 20 MB openen we om te bewerken."""
    if entry.is_dir or entry.is_link:
        return 'Alleen gewone bestanden kunnen worden bewerkt.'
    if entry.size > max_bytes:
        return 'Dit bestand is groter dan 20 MB. Download het en bewerk het lokaal.'
    return None
