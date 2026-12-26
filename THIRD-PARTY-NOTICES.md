# Meegeleverde componenten

Het portable pakket bevat de officiële Python 3.12.10 embedded Windows x64-runtime en Windows-wheels voor PySide6-Essentials, shiboken6, Paramiko, cryptography, bcrypt, Invoke, PyNaCl, cffi en pycparser. De exacte wheelbestanden en hun SHA-256 staan in bundle-manifest.json.

Python: https://www.python.org/ — licentie staat in runtime/LICENSE.txt.
Qt / PySide6: https://www.qt.io/qt-for-python — de licentie- en auteursrechtbestanden staan in de meegeleverde PySide6- en shiboken6-dist-info-mappen. De Qt-bibliotheken worden dynamisch geladen en zijn vervangbaar. Bronnen en bijbehorende versies: https://code.qt.io/cgit/pyside/pyside-setup.git/ en https://code.qt.io/cgit/qt/.
Paramiko: https://www.paramiko.org/ — LGPL; overige afhankelijkheden behouden eveneens hun meegeleverde licenties in de dist-info-mappen.

Alle originele metadata- en licentiebestanden uit de wheels blijven in runtime/Lib/site-packages behouden. Dit pakket verleent geen eigendom over externe componenten.
