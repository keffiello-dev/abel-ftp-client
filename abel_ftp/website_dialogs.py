"""Website publication views; no writes occur in dialogs."""
import uuid
from dataclasses import replace
from datetime import datetime
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog,QVBoxLayout,QFormLayout,QLineEdit,QComboBox,QLabel,QTableWidget,QTableWidgetItem,QDialogButtonBox,QMessageBox,QHeaderView,QAbstractItemView
from .website_projects import WebsiteProject
from .migration import connection_fingerprint

class WebsiteProjectDialog(QDialog):
    def __init__(self,projects,profiles,parent=None):
        super().__init__(parent);self.setWindowTitle('Website kiezen');self.resize(660,340)
        self.projects=projects;self.profiles=profiles;self.new_id=uuid.uuid4().hex;layout=QVBoxLayout(self);form=QFormLayout();layout.addLayout(form)
        self.choose=QComboBox();self.choose.addItem('Nieuwe website',None)
        for p in projects:self.choose.addItem(p.name,p.id)
        self.profile=QComboBox()
        for p in profiles:self.profile.addItem(p.name,p.id)
        self.name=QLineEdit('Mijn website');self.local_root=QLineEdit(profiles[0].local_dir if profiles else '');self.remote_root=QLineEdit((profiles[0].publication_root or (profiles[0].remote_dir if profiles[0].remote_dir.startswith('/') else '')) if profiles else '/')
        self.exclude=QLineEdit('.env; .git/*; __pycache__/*; *.pyc')
        for title,w in [('Website',self.choose),('Verbinding',self.profile),('Naam',self.name),('Lokale map',self.local_root),('Servermap',self.remote_root),('Uitsluiten (puntkomma)',self.exclude)]:form.addRow(title,w)
        note=QLabel('Gewijzigde wortels of verbinding maken een nieuw websiteproject met een nieuwe basis.\nConfigureer privépublicatie via Verbinding bewerken vóór je uploads start.');note.setWordWrap(True);layout.addWidget(note)
        self.choose.currentIndexChanged.connect(self.fill)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel);buttons.accepted.connect(self.confirm);buttons.rejected.connect(self.reject);layout.addWidget(buttons)
    def fill(self):
        p=next((p for p in self.projects if p.id==self.choose.currentData()),None)
        if p:
            self.name.setText(p.name);self.local_root.setText(p.local_root);self.remote_root.setText(p.remote_root);self.exclude.setText('; '.join(p.exclude_patterns));self.profile.setCurrentIndex(self.profile.findData(p.profile_id))
    def project(self):
        profile=next((p for p in self.profiles if p.id==self.profile.currentData()),None)
        if profile is None:raise ValueError('Kies een bestaande verbinding.')
        old=next((p for p in self.projects if p.id==self.choose.currentData()),None)
        same=old and old.profile_id==profile.id and old.connection_fingerprint==connection_fingerprint(profile) and old.local_root==self.local_root.text().strip() and old.remote_root==self.remote_root.text().strip()
        p=WebsiteProject(old.id if same else self.new_id,self.name.text().strip(),profile.id,connection_fingerprint(profile),self.local_root.text().strip(),self.remote_root.text().strip(),tuple(p.strip() for p in self.exclude.text().split(';') if p.strip()))
        p.validate();return p
    def confirm(self):
        try:self.project();self.accept()
        except ValueError as exc:QMessageBox.warning(self,'Website controleren',str(exc))

ACTION_LABELS={'add':'Nieuw bestand','change':'Lokaal gewijzigd','equal':'Gelijke inhoud','conflict':'Conflict — server gewijzigd','unknown':'Beoordelen','mkdir':'Nieuwe map'}

class WebsiteProposalDialog(QDialog):
    def __init__(self,project,rows,parent=None):
        super().__init__(parent);self.setWindowTitle('Website bijwerken — '+project.name);self.resize(1050,580);self.rows=rows;layout=QVBoxLayout(self)
        note=QLabel('Alle bestanden zijn op inhoud gecontroleerd. Conflicten worden geblokkeerd.\nBij Beoordelen kun je een gecontroleerd bestaand bestand expliciet selecteren voor vervanging.\nDe server wordt opnieuw gecontroleerd vóór publicatie. Reservekopieën staan in de ingestelde privémap.');note.setWordWrap(True);layout.addWidget(note)
        self.table=QTableWidget(len(rows),3);self.table.setHorizontalHeaderLabels(['Bestand / selectie','Resultaat','Toelichting']);self.table.horizontalHeader().setSectionResizeMode(2,QHeaderView.ResizeMode.Stretch);self.table.setColumnWidth(0,300);self.table.setColumnWidth(1,220);self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);layout.addWidget(self.table)
        for i,r in enumerate(rows):
            item=QTableWidgetItem(r.relative_path);item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            allowed=r.action in ('add','change','mkdir') or r.action=='unknown' and r.local_sha256 is not None and (r.expected_absent or r.remote_sha256 is not None)
            if allowed:item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if r.selected and allowed else Qt.CheckState.Unchecked)
            self.table.setItem(i,0,item);self.table.setItem(i,1,QTableWidgetItem(ACTION_LABELS[r.action]));self.table.setItem(i,2,QTableWidgetItem(r.explanation))
        self.total=QLabel();layout.addWidget(self.total);self.table.itemChanged.connect(self.update_total);self.update_total()
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel);buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Geselecteerde publicatie starten');buttons.accepted.connect(self.accept);buttons.rejected.connect(self.reject);layout.addWidget(buttons)
    def selected_rows(self):
        return [replace(r,selected=True) for i,r in enumerate(self.rows) if self.table.item(i,0).flags() & Qt.ItemFlag.ItemIsUserCheckable and self.table.item(i,0).checkState()==Qt.CheckState.Checked]
    def update_total(self):
        chosen=self.selected_rows();size=sum(r.local_identity.size for r in chosen if r.local_identity and r.action!='mkdir')
        self.total.setText(f'{len(chosen)} geselecteerd • {size:,} uploadbytes • servercontrole kost extra downloadbytes')

class PublicationBatchesDialog(QDialog):
    def __init__(self,batches,parent=None):
        super().__init__(parent);self.setWindowTitle('Websitepublicaties');self.resize(930,520);self.batches=batches;layout=QVBoxLayout(self)
        layout.addWidget(QLabel('Selecteer een publicatie om reservekopieën te controleren en een herstelvoorstel te bekijken.'))
        self.table=QTableWidget(len(batches),4);self.table.setHorizontalHeaderLabels(['Datum','Website','Status','Bestanden']);self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows);self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection);self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);self.table.horizontalHeader().setSectionResizeMode(1,QHeaderView.ResizeMode.Stretch);self.table.setColumnWidth(0,180);self.table.setColumnWidth(2,140);layout.addWidget(self.table)
        for i,b in enumerate(batches):
            summary=f"{sum(f.result=='voltooid' for f in b.files)}/{len(b.files)} geverifieerd"
            if any(f.restored_order for f in b.files):
                restorable=sum(not f.is_dir and f.before_sha256 is not None for f in b.files)
                summary+=f"\n{sum(bool(f.restored_order) for f in b.files)}/{restorable} hersteld"
                manual=len(b.files)-restorable
                if manual:summary+=f" · {manual} handmatig"
                self.table.setRowHeight(i,56)
            values=[datetime.fromtimestamp(b.created_at).strftime('%d-%m-%Y %H:%M'),b.project_snapshot['name'],b.state,summary]
            for c,value in enumerate(values):self.table.setItem(i,c,QTableWidgetItem(value))
            detail='Historische herstelacties; geen garantie over de huidige serverinhoud.\n'+'\n'.join(f.relative_path+' — '+f.result+(' — hersteld' if f.restored_order else ' — handmatig verwijderen' if f.is_dir or f.before_sha256 is None else '') for f in b.files)
            self.table.item(i,0).setToolTip(detail);self.table.item(i,3).setToolTip(detail)
        self.table.setColumnWidth(2,175);self.table.setColumnWidth(3,240)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel);buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Herstelvoorstel bekijken');buttons.accepted.connect(self.accept);buttons.rejected.connect(self.reject);layout.addWidget(buttons)
    def selected_batch_id(self):
        row=self.table.currentRow()
        return self.batches[row].id if row>=0 else None

class RestoreProposalDialog(QDialog):
    def __init__(self,rows,parent=None):
        super().__init__(parent);self.setWindowTitle('Publicatie herstellen — eerst beoordelen');self.resize(950,500);self.rows=rows;layout=QVBoxLayout(self)
        note=QLabel('Herstel publiceert gecontroleerde reservekopieën opnieuw. Latere serverwijzigingen worden geblokkeerd.\nOntbrekende doelen moet je apart selecteren. Nieuwe bestanden worden nooit automatisch verwijderd.\nHerstel gebeurt per bestand; een publicatie is geen atomaire transactie.');note.setWordWrap(True);layout.addWidget(note)
        self.table=QTableWidget(len(rows),3);self.table.setHorizontalHeaderLabels(['Bestand / herstelselectie','Keuze','Toelichting']);self.table.setColumnWidth(0,260);self.table.setColumnWidth(1,130);self.table.horizontalHeader().setSectionResizeMode(2,QHeaderView.ResizeMode.Stretch);layout.addWidget(self.table)
        for i,r in enumerate(rows):
            item=QTableWidgetItem(r.relative_path);item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            if r.action in ('restore','restore_missing'):item.setFlags(item.flags()|Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if r.selected else Qt.CheckState.Unchecked);self.table.setItem(i,0,item);self.table.setItem(i,1,QTableWidgetItem({'restore':'Herstellen','restore_missing':'Doel ontbreekt','manual_remove':'Handmatig','blocked':'Geblokkeerd'}[r.action]));self.table.setItem(i,2,QTableWidgetItem(r.explanation))
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel);buttons.button(QDialogButtonBox.StandardButton.Ok).setText('Geselecteerd herstel voorbereiden');buttons.accepted.connect(self.accept);buttons.rejected.connect(self.reject);layout.addWidget(buttons)
    def selected_rows(self):
        return [replace(r,selected=True) for i,r in enumerate(self.rows) if r.action in ('restore','restore_missing') and self.table.item(i,0).checkState()==Qt.CheckState.Checked]
