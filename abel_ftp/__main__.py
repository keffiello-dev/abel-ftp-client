import sys
import time
_T0=time.perf_counter()
from pathlib import Path
from PySide6.QtCore import QTimer,QTranslator
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox
from .profiles import data_dir
from .migration import acquire_instance_lock, migrate_state
from .ui import MainWindow,STYLE

class DutchButtons(QTranslator):
    """Standaardknoppen van Qt in het Nederlands."""
    WORDS={'OK':'OK','Yes':'Ja','No':'Nee','Save':'Opslaan','Cancel':'Annuleren','Close':'Sluiten','Open':'Openen','Apply':'Toepassen','Help':'Help'}
    def translate(self,context,source,disambiguation=None,n=-1):
        return self.WORDS.get((source or '').replace('&','')) if context in ('QPlatformTheme','QDialogButtonBox','QMessageBox') else None
    def isEmpty(self):return False

def install_error_log(root,window):
    """Onverwachte fouten in een logbestand bewaren in plaats van stil laten verdwijnen."""
    import traceback
    path=Path(root)/'fouten.log'
    def hook(kind,value,trace):
        try:
            if path.exists() and path.stat().st_size>512000:path.unlink()
            with path.open('a',encoding='utf-8') as out:out.write(time.strftime('%Y-%m-%d %H:%M:%S ')+''.join(traceback.format_exception(kind,value,trace))+'\n')
        except OSError:pass
        window.show_error('Er ging iets onverwacht mis. De actie is gestopt; je kunt gewoon verder werken.')
    sys.excepthook=hook

SIGNAL_NAME='toon-venster.signaal'

def _wake_running_instance(root,timeout=12):
    """Vraag het al geopende venster om naar voren te komen.

    Werkt met een klein signaalbestand in de eigen instellingenmap, zodat er geen
    extra Qt-netwerkonderdelen nodig zijn (die zitten niet in het compacte pakket).
    """
    signal=Path(root)/SIGNAL_NAME
    try:signal.write_text(str(time.time()),encoding='utf-8')
    except OSError:return False
    # Wacht tot het open venster het signaal oppakt. Gebeurt dat niet (bijv. een oudere
    # versie of een vastgelopen venster), dan tonen we de gewone melding.
    deadline=time.monotonic()+timeout
    while time.monotonic()<deadline:
        if not signal.exists():return True
        time.sleep(.2)
    try:signal.unlink()
    except OSError:pass
    return False

def _watch_for_second_start(window,root):
    signal=Path(root)/SIGNAL_NAME
    try:signal.unlink()
    except OSError:pass
    def check():
        if signal.exists():
            try:signal.unlink()
            except OSError:pass
            if window.isMinimized():window.showNormal()
            window.show();window.raise_();window.activateWindow()
    timer=QTimer(window);timer.timeout.connect(check);timer.start(400)
    return timer

def main():
    app=QApplication(sys.argv);app.setApplicationName('ABEL FTP Client');app.setOrganizationName('ABEL');app.setStyle('Fusion');app.setStyleSheet(STYLE)
    translator=DutchButtons(app);app.installTranslator(translator)
    icon=Path(__file__).with_name('assets')/'abel-ftp.ico'
    if icon.exists():app.setWindowIcon(QIcon(str(icon)))
    root=data_dir()
    try:
        instance_lock=acquire_instance_lock(root)
        migrate_state(root)
    except RuntimeError as exc:
        # Al geopend: het bestaande venster naar voren halen in plaats van een foutmelding.
        if _wake_running_instance(root):return 0
        QMessageBox.critical(None,'ABEL FTP Client',str(exc));return 1
    except (ValueError,OSError) as exc:
        QMessageBox.critical(None,'ABEL FTP Client',str(exc));return 1
    window=MainWindow();install_error_log(root,window);window.show()
    watcher=_watch_for_second_start(window,root)
    def report_start():
        seconds=time.perf_counter()-_T0
        window.log.appendPlainText(f'Programma gestart in {seconds:.1f} seconden.'.replace('.',',',1))
    QTimer.singleShot(0,report_start)
    return app.exec()

if __name__=='__main__':sys.exit(main())
