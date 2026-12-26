import threading
import time
from PySide6.QtCore import QThread,Signal,Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog,QVBoxLayout,QLabel,QTableWidget,QTableWidgetItem,QDialogButtonBox,QAbstractItemView,QHeaderView
from .transfers import Cancelled
from .worker import error_message

class ScanTask(QThread):
    result=Signal(object);problem=Signal(str);activity=Signal(str)
    def __init__(self,factory,profile,operation,parent=None):
        super().__init__(parent);self.factory=factory;self.profile=profile;self.operation=operation;self.stopping=threading.Event();self.adapter=None;self.last_report=0
    def report(self,message):
        if time.monotonic()-self.last_report>.1:self.activity.emit(message);self.last_report=time.monotonic()
    def cancel(self):
        self.stopping.set()
        if self.adapter:self.adapter.abort()
    def run(self):
        try:
            self.adapter=self.factory(self.profile,self.stopping);result=self.operation(self.adapter,self.stopping,self.report)
            if not self.stopping.is_set():self.result.emit(result)
        except Cancelled:pass
        except Exception as e:
            if not self.stopping.is_set():self.problem.emit(error_message(e))
        finally:
            if self.adapter:self.adapter.close();self.adapter=None

class CompareDialog(QDialog):
    def __init__(self,rows,parent):
        super().__init__(parent);self.setWindowTitle('Vergelijking — lokaal naar server');self.resize(820,550);self.rows=rows
        layout=QVBoxLayout(self);note=QLabel('Selecteer de bestanden voor upload. Er wordt niets op de server verwijderd.\nGelijk volgens metadata is geen inhoudscontrole. FTP/FTPS kan bestaande doelen niet veilig vervangen; zo’n upload wordt geweigerd.');note.setWordWrap(True);layout.addWidget(note)
        self.table=QTableWidget(len(rows),4);self.table.setHorizontalHeaderLabels(['Pad / uploadselectie','Verschil','Bytes lokaal / server','Datum lokaal / server']);self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);self.table.setColumnWidth(0,240);self.table.setColumnWidth(1,210);self.table.setColumnWidth(2,160);self.table.setColumnWidth(3,230);self.resize(1000,550);layout.addWidget(self.table)
        for i,row in enumerate(rows):
            item=QTableWidgetItem(row.relative_path);item.setFlags(Qt.ItemFlag.ItemIsEnabled|Qt.ItemFlag.ItemIsUserCheckable)
            if row.category in ('alleen server','typeconflict','gelijk volgens metadata'):item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            item.setCheckState(Qt.CheckState.Checked if row.selected else Qt.CheckState.Unchecked);self.table.setItem(i,0,item);self.table.setItem(i,1,QTableWidgetItem(row.category))
            self.table.setItem(i,2,QTableWidgetItem(f'{row.local.size if row.local else "—"} / {row.remote.size if row.remote else "—"}'))
            from datetime import datetime,timezone
            date=lambda x:datetime.fromtimestamp(x.modified,timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC') if x and x.modified is not None else 'onbekend'
            self.table.setItem(i,3,QTableWidgetItem(date(row.local)+' / '+date(row.remote)));self.table.item(i,3).setToolTip(date(row.local)+' / '+date(row.remote))
        self.total=QLabel();layout.addWidget(self.total);self.table.itemChanged.connect(self.update_total);self.update_total()
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel);buttons.button(QDialogButtonBox.StandardButton.Cancel).setText('Annuleren');buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Geselecteerde uploads starten');buttons.accepted.connect(self.confirm);buttons.rejected.connect(self.reject);layout.addWidget(buttons)
    def update_total(self):
        total=sum(r.local.size for i,r in enumerate(self.rows) if r.local and not r.is_dir and self.table.item(i,0).checkState()==Qt.CheckState.Checked)
        self.total.setText(f'Geselecteerd: '+f"{total:,}".replace(',','.')+' bytes')
    def confirm(self):
        for i,row in enumerate(self.rows):row.selected=self.table.item(i,0).checkState()==Qt.CheckState.Checked
        self.accept()

class SearchDialog(QDialog):
    def __init__(self,results,limited,parent):
        super().__init__(parent);self.results=results;self.setWindowTitle('Zoekresultaten');self.resize(780,500);layout=QVBoxLayout(self)
        layout.addWidget(QLabel(f'{len(results)} resultaten'+(' • limiet van 10.000 resultaten bereikt' if limited else '')+'\nSelecteer bestanden om te downloaden. Relatieve mappen worden behouden.'))
        self.table=QTableWidget(len(results),1);self.table.setHorizontalHeaderLabels(['Volledig serverpad']);self.table.setColumnWidth(0,720);self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows);self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection);self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);layout.addWidget(self.table)
        for i,(path,e) in enumerate(results):self.table.setItem(i,0,QTableWidgetItem(path+(' /' if e.is_dir else '')))
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel);buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Selectie downloaden');buttons.accepted.connect(self.accept);buttons.rejected.connect(self.reject);layout.addWidget(buttons)
    def selected(self):return [self.results[i.row()] for i in self.table.selectionModel().selectedRows() if not self.results[i.row()][1].is_dir and not self.results[i.row()][1].is_link]

def show_image(image,path,parent):
    dialog=QDialog(parent);dialog.setWindowTitle(path);dialog.resize(800,600);layout=QVBoxLayout(dialog);label=QLabel();label.setAlignment(Qt.AlignmentFlag.AlignCenter);label.setPixmap(QPixmap.fromImage(image).scaled(760,520,Qt.AspectRatioMode.KeepAspectRatio,Qt.TransformationMode.SmoothTransformation));layout.addWidget(label);layout.addWidget(QLabel(f'{image.width()} × {image.height()} pixels • tijdelijk voorbeeld'));dialog.exec()
