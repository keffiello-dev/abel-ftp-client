"""Uitgesteld laden van zware bibliotheken (4.1).

paramiko (met cryptography, bcrypt en PyNaCl) is het zwaarste deel van het opstarten,
vooral op Windows waar de virusscanner elke DLL controleert. We laden het pas
wanneer er echt een SFTP-verbinding nodig is.
"""
import importlib
import sys


class LazyModule:
    def __init__(self, name):
        self._name = name
        self._module = None

    def _load(self):
        if self._module is None:
            self._module = importlib.import_module(self._name)
        return self._module

    def __getattr__(self, attr):
        return getattr(self._load(), attr)

    def loaded(self):
        return self._module is not None or self._name in sys.modules

    def errors(self, *names):
        """Exceptionklassen als tuple, zonder de module te laden als die nog niet in gebruik is.

        Een fout kan alleen van paramiko komen als paramiko al geladen is.
        """
        if not self.loaded():
            return ()
        module = self._load()
        return tuple(getattr(module, n) for n in names)


paramiko = LazyModule('paramiko')
