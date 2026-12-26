"""Offline startup and dependency check in an isolated profile."""
import os
import tempfile
import time

def main():
    with tempfile.TemporaryDirectory(prefix='abel-ftp-smoke-', ignore_cleanup_errors=True) as profile:
        os.environ['APPDATA'] = profile
        os.environ['LOCALAPPDATA'] = profile
        os.environ['QT_QPA_PLATFORM'] = 'offscreen'
        import paramiko
        from PySide6.QtWidgets import QApplication
        from abel_ftp.adapters import ftps_context
        from abel_ftp.ui import MainWindow
        assert ftps_context().check_hostname
        assert paramiko.SSHClient
        app = QApplication([])
        window = MainWindow()
        app.processEvents()
        assert window.windowTitle()
        window.close()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            app.processEvents()
            if window.workspace.stopped() and window.scheduler.wait(100) and all(not t.isRunning() for t in window.background):
                break
            time.sleep(.05)
        else:
            raise RuntimeError('Application background workers did not stop')
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
