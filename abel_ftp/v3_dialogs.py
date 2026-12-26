from datetime import datetime
from PySide6.QtCore import Qt,Signal
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QHBoxLayout,QLabel,QPlainTextEdit,QPushButton,QCheckBox,QLineEdit,QComboBox,QFormLayout,QSpinBox,QDialogButtonBox,QTableWidget,QTableWidgetItem)
from .v2_dialogs import CompareDialog,SearchDialog,ScanTask
from .workflow import UploadRules,apply_upload_rules

class TextPreviewDialog(QDialog):
    def __init__(self,preview,path,parent=None):
        super().__init__(parent);self.setWindowTitle('Tekstvoorbeeld • '+path);self.resize(900,650);layout=QVBoxLayout(self)
        layout.addWidget(QLabel(preview.encoding+' • alleen lezen'+(' • afgebroken bij 2 MiB' if preview.truncated else '')))
        self.editor=QPlainTextEdit();self.editor.setReadOnly(True);self.editor.setPlainText(preview.text);layout.addWidget(self.editor)

class UploadProposalDialog(CompareDialog):
    def __init__(self,rows,profile,parent=None):
        super().__init__(rows,parent);self.profile=profile;self.original=rows
        self.setWindowTitle('Upload controleren')
        self.layout().itemAt(0).widget().setText('Controleer bestanden en conflicten vóór upload. Er wordt niets automatisch verwijderd. '+('Privépublicatie bewaart het oude bestand. Het doel kan kort ontbreken; dit is niet atomair.' if profile.backup_replace else 'Aangevinkte bestaande bestanden worden vervangen door jouw versie.'))
        self.only_newer=QCheckBox('Alleen lokaal nieuwere bestanden');self.excludes=QLineEdit();self.excludes.setPlaceholderText('Uitsluiten, met komma: *~, *.swp, *.tmp (alleen na je keuze)')
        self.summary=QLabel();self.layout().insertWidget(1,self.summary);self.layout().insertWidget(2,self.only_newer);self.layout().insertWidget(3,self.excludes)
        self.only_newer.toggled.connect(self.rules_changed);self.excludes.textChanged.connect(self.rules_changed)
        self.table.verticalHeader().hide();self.table.setColumnWidth(0,300);self.table.setColumnWidth(1,150);self.table.setColumnWidth(2,150);self.table.horizontalHeader().setStretchLastSection(True)
        self.rules_changed()
        if profile.verify_sha256 or profile.backup_replace:self.layout().addWidget(QLabel('Inhoudscontrole leest bestanden opnieuw van de server: extra verkeer en tijd.'))
    def rules_changed(self):
        rules=UploadRules(self.only_newer.isChecked(),tuple(x.strip() for x in self.excludes.text().split(',') if x.strip()))
        selected=apply_upload_rules(self.original,rules);self.table.blockSignals(True)
        for i,row in enumerate(selected):self.table.item(i,0).setCheckState(Qt.CheckState.Checked if row.selected else Qt.CheckState.Unchecked)
        self.table.blockSignals(False);self.update_total()
        conflicts=sum(r.remote is not None and r.local is not None and r.category!='gelijk volgens metadata' for r in self.rows)
        self.summary.setText(f'{sum(not r.is_dir for r in self.rows)} bestanden • {sum(r.is_dir for r in self.rows)} mappen • {conflicts} verschillen/conflicten')

class RecoveryDialog(QDialog):
    def __init__(self,decisions,parent=None):
        super().__init__(parent);self.decisions=decisions;self.action=None;self.setWindowTitle('Publicatieherstel controleren');self.resize(850,460);layout=QVBoxLayout(self)
        layout.addWidget(QLabel('Nieuwe serverwijzigingen blijven geblokkeerd totdat openstaand herstel is afgehandeld.'))
        self.table=QTableWidget(len(decisions),3);self.table.setHorizontalHeaderLabels(['Journal','Toestand','Uitleg']);self.table.setColumnWidth(0,200);self.table.setColumnWidth(1,160);self.table.setColumnWidth(2,440)
        for i,d in enumerate(decisions):
            for col,value in enumerate((d.record_id,d.status,d.explanation)):self.table.setItem(i,col,QTableWidgetItem(value))
        layout.addWidget(self.table);bar=QHBoxLayout();self.restore_button=QPushButton('Ontbrekend doel herstellen');self.finish_button=QPushButton('Publicatie gecontroleerd afronden');leave=QPushButton('Bewaren voor handmatige controle')
        for b in (self.restore_button,self.finish_button,leave):bar.addWidget(b)
        layout.addLayout(bar);self.restore_button.clicked.connect(lambda:self.choose('restore'));self.finish_button.clicked.connect(lambda:self.choose('finish'));leave.clicked.connect(self.reject)
        self.table.itemSelectionChanged.connect(self.update_buttons)
        if decisions:self.table.selectRow(0)
        self.update_buttons()
    def selected(self):
        row=self.table.currentRow();return self.decisions[row] if 0<=row<len(self.decisions) else None
    def update_buttons(self):
        d=self.selected();self.restore_button.setEnabled(bool(d and d.status=='safe_restore'));self.finish_button.setEnabled(bool(d and d.status in ('already_published','restored')))
    def choose(self,action):self.action=action;self.accept()

class LiveSearchDialog(SearchDialog):
    def __init__(self,parent=None):
        super().__init__([],False,parent);self.setWindowTitle('Live zoeken op server');self.summary=self.layout().itemAt(0).widget();self.scanning=True;self.task=None
        self.stop=QPushButton('Zoekactie stoppen');self.layout().addWidget(self.stop);self.stop.clicked.connect(self.cancel_scan)
        self.buttons=self.findChild(QDialogButtonBox);self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
    def add_hit(self,path,entry):
        if len(self.results)>=10000:return
        self.results.append((path,entry));i=self.table.rowCount();self.table.insertRow(i);self.table.setItem(i,0,QTableWidgetItem(path+(' /' if entry.is_dir else '')))
        self.summary.setText(f'{len(self.results)} treffers • zoeken…')
    def done(self,result):
        self.scanning=False;self.stop.setEnabled(False);self.summary.setText(f'{len(self.results)} treffers'+(' • limiet bereikt' if result[1] else ' • voltooid'));self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(True)
    def cancel_scan(self):
        if self.task:self.task.cancel()
        self.scanning=False;self.stop.setEnabled(False);self.buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(True);self.summary.setText(f'{len(self.results)} treffers • gestopt')
    def reject(self):self.cancel_scan();super().reject()

class LiveSearchTask(ScanTask):
    hit=Signal(str,object)


class HistoryDialog(QDialog):
    def __init__(self,records,backup_action,parent=None):
        super().__init__(parent);self.setWindowTitle('Geschiedenis en herstelkeuzes');self.resize(1100,520);layout=QVBoxLayout(self)
        layout.addWidget(QLabel('Profiel-ID, paden, archief-/journalmoment en toestand. Reservekopieën blijven behouden tot expliciete verwijdering.'))
        self.table=QTableWidget(len(records),5);self.table.setHorizontalHeaderLabels(['Profiel','Lokaal / reservekopie','Serverdoel','Moment','Status / herstelkeuze'])
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for i,r in enumerate(records):
            values=(r.get('profile_id',''),r.get('local_path',''),r.get('remote_path',''),datetime.fromtimestamp(r['time']).strftime('%d-%m-%Y %H:%M:%S') if r.get('time') else 'onbekend',r.get('state',''))
            for col,value in enumerate(values):self.table.setItem(i,col,QTableWidgetItem(str(value)))
        self.table.setColumnWidth(0,150);self.table.setColumnWidth(1,270);self.table.setColumnWidth(2,270);self.table.setColumnWidth(3,160);self.table.setColumnWidth(4,160);layout.addWidget(self.table)
        button=QPushButton('Reservekopie controleren / terugzetten / verwijderen');button.clicked.connect(backup_action);layout.addWidget(button)
