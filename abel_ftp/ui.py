import json
import os
import posixpath
import uuid
from pathlib import Path
from datetime import datetime
from PySide6.QtCore import Qt,Signal,QMimeData,QTimer,QUrl,QEvent
from PySide6.QtGui import QDrag,QAction,QDesktopServices,QIcon
from PySide6.QtCore import QFileSystemWatcher,QItemSelectionModel
from PySide6.QtWidgets import (QApplication,QMainWindow,QWidget,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QLineEdit,QTableWidget,QTableWidgetItem,QSplitter,QComboBox,QDialog,QFormLayout,QSpinBox,QCheckBox,QDialogButtonBox,QMessageBox,QInputDialog,QHeaderView,QAbstractItemView,QPlainTextEdit,QProgressBar,QFileDialog,QTabWidget,QMenu)
from .models import Profile,Entry
from .migration import connection_fingerprint
from .trust import TrustStore
from .profiles import ProfileStore,Credentials,data_dir,edit_dir,atomic_json,storage_error_message
from .worker import SessionWorker,error_message
from .transfers import safe_name
from . import conveniences as conv

MIME='application/x-abel-ftp-paths'

def size_text(n):
    if n<1024:return f'{n} B'
    for unit in ('KB','MB','GB','TB'):
        n/=1024
        if n<1024:return f'{n:.1f} {unit}'.replace('.',',')
    return f'{n:.1f} TB'.replace('.',',')

_ICONS={}
def _std_icon(kind):
    if kind not in _ICONS:
        style=QApplication.style();_ICONS[kind]=style.standardIcon(getattr(style.StandardPixmap,kind))
    return _ICONS[kind]
def folder_icon():return _std_icon('SP_DirIcon')
def file_icon():return _std_icon('SP_FileIcon')

class SortItem(QTableWidgetItem):
    def __lt__(self,other):
        a=self.data(Qt.ItemDataRole.UserRole+1);b=other.data(Qt.ItemDataRole.UserRole+1)
        return a<b if a is not None and b is not None else super().__lt__(other)

class FileTable(QTableWidget):
    dropped=Signal(object)
    def __init__(self,panel):
        super().__init__(0,3);self.panel=panel
        self.setHorizontalHeaderLabels(['Naam','Grootte','Gewijzigd'])
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setDragEnabled(True);self.setAcceptDrops(True);self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.Stretch)
        self.setColumnWidth(1,110);self.setColumnWidth(2,160)
        self.verticalHeader().hide();self.verticalHeader().setDefaultSectionSize(25);self.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter);self.setShowGrid(False);self.setAlternatingRowColors(True);self.horizontalHeader().setHighlightSections(False);self.horizontalHeader().setSortIndicator(0,Qt.SortOrder.AscendingOrder);self.setSortingEnabled(True)
    def startDrag(self,actions):
        selected=self.panel.selected()
        if not selected:return
        payload={'session_id':getattr(self.panel,'session_id',None),'side':self.panel.side,'path':self.panel.current_path,'names':[e.name for e in selected]}
        mime=QMimeData();mime.setData(MIME,json.dumps(payload).encode())
        if self.panel.side=='local':mime.setUrls([QUrl.fromLocalFile(str(Path(self.panel.current_path)/e.name)) for e in selected])
        drag=QDrag(self);drag.setMimeData(mime);drag.exec(Qt.DropAction.CopyAction)
    def dragEnterEvent(self,event):
        if event.mimeData().hasFormat(MIME) or (self.panel.side=='remote' and event.mimeData().hasUrls()):event.acceptProposedAction()
        else:event.ignore()
    def dragMoveEvent(self,event):self.dragEnterEvent(event)
    def dropEvent(self,event):
        try:
            if event.mimeData().hasFormat(MIME):
                payload=json.loads(bytes(event.mimeData().data(MIME)))
                if payload.get('side')==self.panel.side:event.ignore();return
                if payload.get('side') not in ('local','remote') or not isinstance(payload.get('path'),str) or not isinstance(payload.get('names'),list):raise ValueError()
                for n in payload['names']:safe_name(n)
                self.dropped.emit(payload)
            elif self.panel.side=='remote' and event.mimeData().hasUrls():
                self.dropped.emit({'side':'external','paths':[u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]})
            else:event.ignore();return
            event.acceptProposedAction()
        except (ValueError,TypeError,KeyError):event.ignore()

class FilePanel(QWidget):
    navigate=Signal(str)
    problem=Signal(str)
    committed=Signal(str)
    def __init__(self,side,title):
        super().__init__();self.side=side;self.current_path='/' if side=='remote' else str(Path.home())
        box=QVBoxLayout(self);box.setContentsMargins(0,0,0,0)
        label=QLabel(title);label.setObjectName('panelTitle');head=QHBoxLayout();head.addWidget(label);head.addStretch();box.setSpacing(5)
        bar=QHBoxLayout();self.up=QPushButton('↑');self.up.setFixedWidth(36);self.up.setToolTip('Map omhoog (Backspace)');self.home=QPushButton('⌂');self.home.setFixedWidth(36);self.home.setToolTip('Naar je thuismap' if side=='remote' else 'Naar je gebruikersmap');self.path=QLineEdit('/' if side=='remote' else str(Path.home()));self.refresh=QPushButton('↻');self.refresh.setFixedWidth(36)
        bar.addWidget(self.up);bar.addWidget(self.home);bar.addWidget(self.path);bar.addWidget(self.refresh);box.addLayout(bar)
        self.filter=QLineEdit();self.filter.setPlaceholderText("Filter op bestandsnaam…");self.filter.setClearButtonEnabled(True);self.filter.setMaximumWidth(230);self.filter.setMinimumWidth(150);head.addWidget(self.filter);box.insertLayout(0,head)
        self.table=FileTable(self);self.table.setMinimumHeight(120);self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu);box.addWidget(self.table,1);self.filter.textChanged.connect(self.apply_filter)
        self.count=QLabel('');box.addWidget(self.count)
        self.up.clicked.connect(self.go_up);self.home.clicked.connect(self.go_home);self.table.installEventFilter(self);self.path.setPlaceholderText('Typ een pad en druk op Enter' + (' (~ = thuismap)' if side=='remote' else ''));self.path.returnPressed.connect(self.go_path);self.refresh.clicked.connect(self.go_path);self.table.cellDoubleClicked.connect(lambda row,col:self.open_row(row))
    def apply_filter(self):
        query = self.filter.text().casefold()
        total = self.table.rowCount()
        visible = 0
        for row in range(total):
            item = self.table.item(row, 0)
            hidden = item is None or query not in item.text().casefold()
            self.table.setRowHidden(row, hidden)
            visible += not hidden
        self.count.setText(f'{visible} van {total} items' if query else f'{total} items')
    def go_path(self):
        if self.side=='local':self.set_local_path(Path(self.path.text()))
        else:self.navigate.emit(self.path.text() or '/')
    def go_home(self):
        if self.side=='local':self.set_local_path(Path.home())
        else:self.navigate.emit('~')
    def eventFilter(self,obj,event):
        if obj is self.table and event.type()==QEvent.Type.KeyPress and not event.modifiers() & (Qt.KeyboardModifier.ControlModifier|Qt.KeyboardModifier.AltModifier):
            if event.key() in (Qt.Key.Key_Return,Qt.Key.Key_Enter):
                row=self.table.currentRow()
                if row>=0 and not self.table.isRowHidden(row):self.open_row(row)
                return True
            if event.key()==Qt.Key.Key_Backspace:self.go_up();return True
        return super().eventFilter(obj,event)
    def go_up(self):
        if self.side=='local':self.set_local_path(Path(self.current_path).parent)
        else:self.navigate.emit(posixpath.dirname(self.current_path.rstrip('/')) or '/')
    def open_row(self,row):
        item=self.table.item(row,0)
        if not item:return
        e=item.data(Qt.ItemDataRole.UserRole)
        if e.is_dir or e.is_link:
            # Gekoppelde mappen (symlinks) mogen worden geopend om te bladeren;
            # overdrachten blijven links weigeren zoals voorheen.
            if self.side=='local':
                target=Path(self.current_path)/e.name
                if target.is_dir():self.set_local_path(target)
            else:self.navigate.emit(posixpath.join(self.current_path,e.name))
    def selected(self):
        return [self.table.item(i.row(),0).data(Qt.ItemDataRole.UserRole) for i in self.table.selectionModel().selectedRows() if not self.table.isRowHidden(i.row())]
    def set_local_path(self,path):
        path=Path(path).expanduser().absolute()
        try:
            entries=[]
            for p in path.iterdir():
                try:
                    s=p.lstat();entries.append(Entry(p.name,p.is_dir(),s.st_size,s.st_mtime,p.is_symlink()))
                except OSError:continue
            self.set_entries(str(path),entries)
        except OSError:self.problem.emit('Deze lokale map kan niet worden geopend.')
    def set_entries(self,path,entries):
        keep={e.name for e in self.selected()} if str(path)==self.current_path else set();scroll=self.table.verticalScrollBar().value() if str(path)==self.current_path else 0
        self.current_path=str(path);self.path.setText(str(path));self.table.setUpdatesEnabled(False);self.table.setSortingEnabled(False);self.table.setRowCount(0)
        for e in sorted(entries,key=lambda e:(not e.is_dir,e.name.casefold())):
            row=self.table.rowCount();self.table.insertRow(row)
            name=SortItem(e.name);name.setData(Qt.ItemDataRole.UserRole,e);name.setData(Qt.ItemDataRole.UserRole+1,(not e.is_dir,e.name.casefold()))
            name.setIcon(folder_icon() if e.is_dir else file_icon())
            size=SortItem('Map' if e.is_dir else size_text(e.size));size.setData(Qt.ItemDataRole.UserRole+1,e.size)
            date=SortItem(datetime.fromtimestamp(e.modified).strftime('%d-%m-%Y %H:%M') if e.modified else '—');date.setData(Qt.ItemDataRole.UserRole+1,e.modified or 0)
            for c,item in enumerate((name,size,date)):self.table.setItem(row,c,item)
        self.table.setSortingEnabled(True)
        if keep:
            # Selectie en plek in de lijst behouden na verversen.
            model=self.table.selectionModel()
            for row in range(self.table.rowCount()):
                if self.table.item(row,0).data(Qt.ItemDataRole.UserRole).name in keep:model.select(self.table.model().index(row,0),QItemSelectionModel.SelectionFlag.Select|QItemSelectionModel.SelectionFlag.Rows)
        self.table.verticalScrollBar().setValue(scroll)
        self.table.setUpdatesEnabled(True);self.count.setText(f'{len(entries)} items');self.apply_filter();self.committed.emit(self.current_path)

class ProfileDialog(QDialog):
    def __init__(self,profile=None,parent=None):
        super().__init__(parent);self.setWindowTitle('Verbinding instellen');self.setMinimumWidth(640);self.profile_id=profile.id if profile else uuid.uuid4().hex
        layout=QVBoxLayout(self);form=QFormLayout();layout.addLayout(form)
        self.name=QLineEdit();self.host=QLineEdit();self.username=QLineEdit();self.password=QLineEdit();self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.protocol=QComboBox();self.protocol.addItems(['FTPS','SFTP','FTP']);self.port=QSpinBox();self.port.setRange(1,65535);self.port.setValue(21)
        self.local_dir=QLineEdit(str(Path.home()));self.remote_dir=QLineEdit('~');self.remote_dir.setPlaceholderText('~ = je thuismap op de server');self.remember=QCheckBox('Wachtwoord onthouden op deze Windows-pc');self.remember.setEnabled(os.name=='nt')
        for label,widget in [('Naam',self.name),('Serveradres',self.host),('Protocol',self.protocol),('Poort',self.port),('Gebruikersnaam',self.username),('Wachtwoord',self.password),('Lokale startmap',self.local_dir),('Serverstartmap (~ = thuismap)',self.remote_dir)]:form.addRow(label,widget)
        form.addRow('',self.remember)
        self.advanced=QCheckBox('Uitgebreid: publiceren met reservekopie en inhoudscontrole');form.addRow('',self.advanced);advanced_rows=form.rowCount()
        self.backup_replace=QCheckBox('Publiceren met privéreservekopie (niet atomair)')
        self.publication_root=QLineEdit();self.private_dir=QLineEdit()
        self.private_confirmed=QCheckBox('Ik bevestig: privémap is NIET bereikbaar via HTTP')
        self.verify_sha256=QCheckBox('SHA256 controleren door bestand opnieuw te downloaden')
        for label,widget in [('',self.backup_replace),('Publicatiewortel',self.publication_root),('Privémap',self.private_dir),('',self.private_confirmed),('',self.verify_sha256)]:form.addRow(label,widget)
        if profile:
            self.backup_replace.setChecked(profile.backup_replace);self.publication_root.setText(profile.publication_root);self.private_dir.setText(profile.private_dir);self.private_confirmed.setChecked(profile.private_confirmed);self.verify_sha256.setChecked(profile.verify_sha256)
        def show_advanced(on):
            for row in range(advanced_rows,form.rowCount()):form.setRowVisible(row,on)
            QTimer.singleShot(0,self.adjustSize)
        self.advanced.toggled.connect(show_advanced);self.advanced.setChecked(bool(profile and (profile.backup_replace or profile.verify_sha256 or profile.private_dir)));show_advanced(self.advanced.isChecked())
        helptext=QLabel('Vul het serveradres uit je hostinggegevens in.\nFTPS en SFTP versleutelen de verbinding. FTP doet dat niet.\nEen leeg wachtwoordveld gebruikt een eventueel bewaard wachtwoord.');helptext.setWordWrap(True);layout.addWidget(helptext)
        self.protocol.currentTextChanged.connect(lambda p:self.port.setValue(22 if p=='SFTP' else 21))
        if profile:
            self.name.setText(profile.name);self.host.setText(profile.host);self.username.setText(profile.username);self.protocol.setCurrentText(profile.protocol);self.port.setValue(profile.port);self.local_dir.setText(profile.local_dir);self.remote_dir.setText(profile.remote_dir);self.remember.setChecked(profile.remember and os.name=='nt')
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Save|QDialogButtonBox.StandardButton.Cancel);buttons.accepted.connect(self.validate_accept);buttons.rejected.connect(self.reject);layout.addWidget(buttons)
    def profile(self):
        p=Profile(self.profile_id,self.name.text().strip(),self.host.text().strip(),self.port.value(),self.protocol.currentText(),self.username.text(),self.local_dir.text(),self.remote_dir.text().strip() or '~',self.remember.isChecked(),self.publication_root.text(),self.private_dir.text(),self.private_confirmed.isChecked(),self.backup_replace.isChecked(),self.verify_sha256.isChecked());p.validate();return p
    def validate_accept(self):
        try:self.profile();self.accept()
        except ValueError as e:QMessageBox.warning(self,'Gegevens controleren',str(e))

class MainWindow(QMainWindow):
    def __init__(self,data_root=None):
        super().__init__();self.setWindowTitle('ABEL FTP Client • 4.1 Pro');self._fit_window();self.connected=False;self.closing=False;self.rows={};self.session_passwords={}
        root=Path(data_root) if data_root else data_dir();self.root=root;self.store=ProfileStore(root/'profiles.json');self.credentials=Credentials();self.settings_path=root/'settings-v2.json'
        try:self.settings=json.loads(self.settings_path.read_text())
        except (OSError,ValueError):self.settings={}
        try:self.profiles=self.store.load()
        except ValueError as e:self.profiles=[];QTimer.singleShot(0,lambda message=str(e):self.show_error(message));self.store_blocked=True
        else:self.store_blocked=False
        main=QWidget();self.setCentralWidget(main);layout=QVBoxLayout(main);layout.setContentsMargins(16,12,16,12);layout.setSpacing(8)
        title=QLabel('ABEL FTP Client');title.setObjectName('title');subtitle=QLabel('Jouw bestanden. Jouw verbinding.');subtitle.setObjectName('subtitle');layout.addWidget(title);layout.addWidget(subtitle)
        toolbar=QHBoxLayout();self.profile_combo=QComboBox();self.profile_combo.setMinimumWidth(180);self.profile_combo.setPlaceholderText('Nog geen verbinding');toolbar.addWidget(self.profile_combo)
        self.new_button=QPushButton('+ Verbinding');self.edit_button=QPushButton('Bewerken');self.delete_profile_button=QPushButton('Verwijderen');self.connect_button=QPushButton('Verbinden');self.connect_button.setObjectName('primary');self.disconnect_button=QPushButton('Verbreken')
        for b in (self.new_button,self.edit_button,self.delete_profile_button,self.connect_button,self.disconnect_button):toolbar.addWidget(b)
        toolbar.addStretch();layout.addLayout(toolbar)
        self.status=QLabel('Niet verbonden • voeg een verbinding toe om te beginnen');self.status.setObjectName('status');layout.addWidget(self.status)
        splitter=QSplitter();self.local=FilePanel('local','OP DEZE PC');self.remote=FilePanel('remote','OP DE SERVER');splitter.addWidget(self.local);splitter.addWidget(self.remote);splitter.setSizes([560,560]);self.tabs=QTabWidget();self.tabs.setTabsClosable(True);self.tabs.addTab(splitter,"Nieuwe sessie");layout.addWidget(self.tabs,1)
        actions=QHBoxLayout();self.upload_button=QPushButton('Uploaden →');self.upload_button.setObjectName('primary');self.download_button=QPushButton('← Downloaden');self.mkdir_button=QPushButton('Nieuwe servermap');self.rename_button=QPushButton('Hernoemen');self.remove_button=QPushButton('Verwijderen')
        for b in (self.upload_button,self.download_button,self.mkdir_button,self.rename_button,self.remove_button):actions.addWidget(b)
        actions.addStretch();layout.addLayout(actions)
        queuebar=QHBoxLayout();queuebar.addWidget(QLabel('OVERDRACHTEN'));self.queue_summary=QLabel('0 taken • 0 B');queuebar.addWidget(self.queue_summary);queuebar.addStretch();self.cancel_button=QPushButton('Actieve overdracht annuleren');self.clear_button=QPushButton('Voltooide regels wissen');queuebar.addWidget(self.cancel_button);queuebar.addWidget(self.clear_button);layout.addLayout(queuebar)
        self.queue=QTableWidget(0,5);self.queue.setHorizontalHeaderLabels(['Bestand','Richting','Voortgang','Status','Toelichting']);self.queue.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);self.queue.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.Stretch);self.queue.horizontalHeader().setSectionResizeMode(4,QHeaderView.ResizeMode.Stretch);self.queue.verticalHeader().hide();self.queue.verticalHeader().setDefaultSectionSize(25);self.queue.setShowGrid(False);self.queue.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft|Qt.AlignmentFlag.AlignVCenter);self.queue.horizontalHeader().setHighlightSections(False);self.queue.setMaximumHeight(120);layout.addWidget(self.queue)
        self.log=QPlainTextEdit();self.log.setReadOnly(True);self.log.setMaximumBlockCount(150);self.log.setMaximumHeight(60);self.log.setPlaceholderText('Verbindingsmeldingen verschijnen hier.');layout.addWidget(self.log)
        from .scheduler import Scheduler
        from .publication import PublicationJournal
        self.journal=PublicationJournal(root/'publication')
        self.scheduler=Scheduler(root,self.job_connection,parent=self,profile_resolver=lambda ident:next((p for p in self.profiles if p.id==ident),None),journal=self.journal);self.background=[]
        self.scheduler.added.connect(self.add_task);self.scheduler.status.connect(self.task_status);self.scheduler.progress.connect(self.job_progress);self.scheduler.question.connect(self.on_question);self.scheduler.notice.connect(self.show_error);self.scheduler.finished.connect(self.worker_finished)
        self.worker=SessionWorker(data_root=root,scheduler=self.scheduler);self.worker.task_added.connect(self.add_task);self.worker.task_status.connect(self.task_status);self.worker.progress.connect(self.on_progress);self.worker.error.connect(self.show_error);self.worker.finished.connect(self.worker_finished)
        self.new_button.clicked.connect(lambda:self.edit_profile(False));self.edit_button.clicked.connect(lambda:self.edit_profile(True));self.delete_profile_button.clicked.connect(self.delete_profile);self.connect_button.clicked.connect(self.connect_profile);self.disconnect_button.clicked.connect(lambda:self.worker.submit('disconnect'))
        
        self.upload_button.clicked.connect(self.upload_selected);self.download_button.clicked.connect(self.download_selected);self.mkdir_button.clicked.connect(self.mkdir_remote);self.rename_button.clicked.connect(self.rename_remote);self.remove_button.clicked.connect(self.remove_remote);self.cancel_button.clicked.connect(self.cancel_selected);self.clear_button.clicked.connect(self.clear_finished)
        
        extras=QHBoxLayout();self.compare_button=QPushButton('Vergelijken');self.search_button=QPushButton('Zoeken op server');self.preview_button=QPushButton('Servervoorbeeld');self.local_preview_button=QPushButton('Lokaal voorbeeld');self.stop_scan=QPushButton('Zoekactie stoppen')
        self.pause_button=QPushButton('Pauzeren');self.resume_button=QPushButton('Hervatten');self.group_cancel=QPushButton('Groep annuleren');self.parallel=QSpinBox();self.parallel.setRange(1,4);self.parallel.setValue(self.settings.get("parallelism",2) if self.settings.get("parallelism",2) in range(1,5) else 2)
        for b in (self.compare_button,self.search_button,self.preview_button,self.local_preview_button,self.stop_scan,self.pause_button,self.resume_button,self.group_cancel):extras.addWidget(b)
        extras.addWidget(QLabel('Parallel'));extras.addWidget(self.parallel);layout.insertLayout(4,extras)
        self.compare_button.clicked.connect(self.compare_folders);self.search_button.clicked.connect(self.search_server);self.preview_button.clicked.connect(self.preview_selected);self.local_preview_button.clicked.connect(self.preview_local);self.stop_scan.clicked.connect(self.cancel_scans)
        self.pause_button.clicked.connect(lambda:self.queue_action(self.scheduler.pause));self.resume_button.clicked.connect(lambda:self.queue_action(self.scheduler.resume));self.group_cancel.clicked.connect(lambda:self.cancel_selected(True));self.parallel.valueChanged.connect(self.set_parallelism);self.scheduler.set_parallelism(self.parallel.value())
        self.compare_button.setToolTip('Lokale map en servermap vergelijken');self.remove_button.setToolTip('Selectie op de server verwijderen');self.cancel_button.setText('Selectie annuleren');self.queue.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.welcome=QLabel('Begin met + Verbinding. Gebruik je hostinggegevens voor Vimexx of je eigen server. Kies FTPS of SFTP.');self.welcome.setWordWrap(True);layout.insertWidget(2,self.welcome);self.welcome.setVisible(not self.settings.get("onboarded",False) and not self.profiles)
        self.quick=QHBoxLayout();layout.insertLayout(3,self.quick)
        # Voltooide taken gaan bij het starten naar de geschiedenis (ze blijven daar terug te vinden).
        if not self.scheduler.broken_store:
            try:self.scheduler.archive_completed()
            except (OSError,ValueError):pass
        for job in self.scheduler.jobs:self.add_task(job);self.task_status(job,job.state,job.message)
        if self.scheduler.broken_store:self.show_error("Herstelwachtrij beschadigd; het bestand blijft bewaard. Herstel het vóór je taken toevoegt.")
        from .scheduler import TERMINAL
        if any(j.state not in TERMINAL for j in self.scheduler.jobs):self.show_error('Opgeslagen wachtrij hersteld. Verbind met het benodigde profiel en kies Hervatten.')
        self.summary_timer=QTimer(self);self.summary_timer.timeout.connect(self.update_queue_summary);self.summary_timer.start(500)
        from .workspace import WorkspaceController,SessionContext
        self.workspace=WorkspaceController(self.scheduler,lambda p:SessionWorker(data_root=root,scheduler=self.scheduler))
        first=SessionContext(uuid.uuid4().hex,None,self.worker,local=self.local,remote=self.remote,widget=splitter)
        self.workspace.sessions[first.id]=first;self.active_context=first;self.bind_session(first)
        first.worker.question.connect(lambda q:self.session_question(first,q));first.worker.refresh.connect(lambda:self.refresh_session(first))
        self.tabs.currentChanged.connect(self.activate_tab);self.tabs.tabCloseRequested.connect(self.close_tab)
        self.workflow_store=__import__('abel_ftp.workflow',fromlist=['WorkflowStore']).WorkflowStore(root/'workflow.json')
        tools=QHBoxLayout();layout.addLayout(tools);self.tool_buttons={};self.speed_spins={}
        for text,callback in [('Bookmark opslaan',self.save_bookmark),('Bookmark openen',self.open_bookmark),('Herstel controleren',self.review_recovery),('Geschiedenis / reservekopieën',self.show_history),('Mislukte opnieuw',self.retry_selected),('Archiveren',self.archive_queue)]:
            button=QPushButton(text);button.clicked.connect(callback);tools.addWidget(button);self.tool_buttons[text]=button
        self.linked=QCheckBox('Gekoppeld bladeren');tools.addWidget(self.linked);self.linked.toggled.connect(lambda value:setattr(self.active_context,'linked',value))
        self.priority=QComboBox();self.priority.addItems(['Laag','Normaal','Hoog']);self.priority.setCurrentIndex(1);tools.addWidget(self.priority);self.priority.activated.connect(self.change_priority)
        speeds=QHBoxLayout();layout.addLayout(speeds)
        self.website_button=QPushButton('Website bijwerken');self.publications_button=QPushButton('Publicaties')
        speeds.addWidget(self.website_button);speeds.addWidget(self.publications_button)
        self.website_button.clicked.connect(self.publish_website);self.publications_button.clicked.connect(self.show_publications)
        for direction,title in [('upload','Upload'),('download','Download')]:
            speeds.addWidget(QLabel(title+' KiB/s (0 = onbeperkt)'));spin=QSpinBox();spin.setRange(0,1048576);self.speed_spins[direction]=spin;spin.valueChanged.connect(lambda value,d=direction:self.scheduler.set_speed_limit(d,value*1024));speeds.addWidget(spin)
        self.tab_button=QPushButton('+ Servertab');toolbar.addWidget(self.tab_button);self.tab_button.clicked.connect(lambda:self.new_tab())
        self._compact_layout()
        self.setStyleSheet(STYLE);self.fill_profiles();self.set_connected_controls();self.worker.start()
        self._cleanup_edit_folders()
        self.edit_sessions={};self.edit_watcher=QFileSystemWatcher(self);self.edit_watcher.fileChanged.connect(self._edited_file_changed)
        # Eerst het venster tonen, daarna pas de lokale map inlezen.
        QTimer.singleShot(0,lambda:self.local.set_local_path(Path.home()) if self.local.table.rowCount()==0 else None)
    def _fit_window(self):
        """Past altijd op het scherm, ook op een kleine laptop of met vergrote weergave."""
        screen=QApplication.primaryScreen();area=screen.availableGeometry() if screen else None
        if area is None:self.resize(1380,920);return
        width=min(1380,area.width()-24);height=min(920,area.height()-56);self.resize(width,height)
        self.move(area.x()+(area.width()-width)//2,area.y()+max(0,(area.height()-height)//2-14))
    def show_about(self):
        from . import __version__
        QMessageBox.about(self,'Over ABEL FTP Client',f'<h3>ABEL FTP Client {__version__}</h3><p>Bestanden overzetten via FTPS, SFTP en FTP.<br>Uitgever: Abel Software</p>'
            '<p><b>Privacy</b><br>Je verbindingen en instellingen blijven op deze pc. Wachtwoorden bewaart de app alleen als je dat aanvinkt, in Windows Referentiebeheer. '
            'De app verbindt uitsluitend met de servers die jij instelt en verstuurt geen gebruiksgegevens.</p>'
            '<p><b>Onderdelen van derden</b><br>Python (PSF-licentie), Qt en PySide6 (LGPLv3), Paramiko (LGPL 2.1). De licentieteksten zitten in de programmamap.</p>')
    # ---------- 4.1: rechtermuisknopmenu, bewerken op server, rechten ----------
    def panel_menu(self,c,side,pos):
        if c is not self.active_context:return
        panel=c.local if side=='local' else c.remote
        # Rechtsklik op een regel die nog niet geselecteerd is: die regel selecteren (zoals in Verkenner).
        row=panel.table.rowAt(pos.y())
        if row>=0 and not panel.table.item(row,0).isSelected():panel.table.selectRow(row)
        menu=QMenu(self);selected=panel.selected();one=len(selected)==1
        def add(text,callback,enabled=True):
            action=menu.addAction(text);action.triggered.connect(callback);action.setEnabled(enabled);return action
        if side=='local':
            add('Uploaden naar de server →',self.upload_selected,self.connected and bool(selected))
            if one and selected[0].is_dir:add('Map openen',lambda:panel.set_local_path(Path(panel.current_path)/selected[0].name))
            menu.addSeparator()
            folder=Path(panel.current_path)/selected[0].name if (one and selected[0].is_dir) else Path(panel.current_path)
            add('Map openen in Verkenner',lambda:QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))))
            add('Pad kopiëren',lambda:self._copy_paths([str(Path(panel.current_path)/e.name) for e in selected] or [panel.current_path]))
            add('Vernieuwen',panel.go_path)
        else:
            connected=self.connected
            add('← Downloaden naar deze pc',self.download_selected,connected and bool(selected))
            if one and not selected[0].is_dir and not selected[0].is_link:add('Bewerken (openen en na opslaan terugzetten)',self.edit_remote_file,connected)
            if one and (selected[0].is_dir or selected[0].is_link):
                target=selected[0].name
                add('Map openen',lambda:panel.navigate.emit(posixpath.join(panel.current_path,target)),connected)
            menu.addSeparator()
            add('Hernoemen…',self.rename_remote,connected and one)
            add('Rechten wijzigen (chmod)…',self.chmod_remote,connected and bool(selected) and not any(e.is_link for e in selected))
            add('Nieuwe servermap…',self.mkdir_remote,connected)
            add('Verwijderen op server…',self.remove_remote,connected and bool(selected))
            menu.addSeparator()
            add('Pad kopiëren',lambda:self._copy_paths([posixpath.join(panel.current_path,e.name) for e in selected] or [panel.current_path]))
            add('Vernieuwen',panel.go_path,connected)
        menu.exec(panel.table.viewport().mapToGlobal(pos))
    def _cleanup_edit_folders(self,days=7):
        import shutil,time
        root=edit_dir()
        try:
            for folder in root.iterdir():
                if folder.is_dir() and time.time()-folder.stat().st_mtime>days*86400:shutil.rmtree(folder,ignore_errors=True)
        except OSError:pass
    def _copy_paths(self,paths):
        QApplication.clipboard().setText('\n'.join(paths));self.status.setText('Pad gekopieerd naar het klembord.')
    def _remote_double_click(self,c,index):
        if c is not self.active_context or not self.connected:return
        item=c.remote.table.item(index.row(),0)
        e=item.data(Qt.ItemDataRole.UserRole) if item else None
        if e and not e.is_dir and not e.is_link:self.edit_remote_file()
    def chmod_remote(self):
        selected=[(p,e) for p,e in self.selected_remote() if not e.is_link]
        if not selected or not self.connected:return
        first=selected[0][1]
        text,ok=QInputDialog.getText(self,'Rechten wijzigen',f'Nieuwe rechten voor {len(selected)} item(s), als drie cijfers.\nGebruikelijk: 644 voor bestanden, 755 voor mappen.',text=conv.mode_text(first.mode,first.is_dir))
        if not ok:return
        try:mode=conv.parse_mode(text)
        except ValueError as e:self.show_error(str(e));return
        self.worker.submit('chmod',([p for p,e in selected],mode))
    def edit_remote_file(self):
        selected=self.selected_remote()
        if len(selected)!=1 or not self.connected or not self.worker.profile:return
        remote_path,entry=selected[0];problem=conv.editable_entry(entry)
        if problem:self.show_error(problem);return
        folder=edit_dir()/uuid.uuid4().hex
        try:folder.mkdir(parents=True)
        except OSError as e:self.show_error(storage_error_message(e));return
        local=folder/entry.name
        session={'local':str(local),'remote_dir':self.remote.current_path,'profile_id':self.worker.profile.id,'context':self.active_context,'asked':False,'opened':False,'tries':0}
        self.edit_sessions[str(local)]=session
        self.worker.submit('download',([(remote_path,entry)],folder))
        self.status.setText(f'{entry.name} wordt opgehaald om te bewerken…')
        self._wait_for_edit_download(str(local))
    def _wait_for_edit_download(self,key):
        s=self.edit_sessions.get(key)
        if not s or s['opened']:return
        local=Path(key)
        if local.exists():
            s['opened']=True;s['mtime']=local.stat().st_mtime
            self.edit_watcher.addPath(key);QDesktopServices.openUrl(QUrl.fromLocalFile(key))
            self.status.setText(f'{local.name} is geopend. Na opslaan vraag ik of de wijziging naar de server moet.');return
        s['tries']+=1
        if s['tries']>240:self.show_error(f'{local.name} kon niet worden opgehaald om te bewerken.');self.edit_sessions.pop(key,None);return
        QTimer.singleShot(500,lambda:self._wait_for_edit_download(key))
    def _edited_file_changed(self,key):
        # Veel editors slaan op via 'nieuw bestand + hernoemen'; daarom opnieuw volgen.
        QTimer.singleShot(800,lambda:self._ask_upload_edit(key))
    def _ask_upload_edit(self,key):
        s=self.edit_sessions.get(key);local=Path(key)
        if not s or not local.exists():return
        if key not in self.edit_watcher.files():self.edit_watcher.addPath(key)
        mtime=local.stat().st_mtime
        if mtime==s.get('mtime') or s['asked']:return
        s['asked']=True
        try:
            answer=QMessageBox.question(self,'Wijziging opslaan op server',f'Je hebt {local.name} aangepast.\nWil je deze versie op de server zetten in\n{s["remote_dir"]}?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.Yes)
            if answer!=QMessageBox.StandardButton.Yes:s['mtime']=mtime;return
            if s['context'] is not self.active_context or not self.connected or not self.worker.profile or self.worker.profile.id!=s['profile_id']:
                self.show_error('Ga terug naar het tabblad met dezelfde verbinding en sla het bestand nog een keer op om te uploaden.');return
            s['mtime']=mtime;self.propose_upload([local],s['remote_dir'])
        finally:s['asked']=False
    def _menu_button(self,text,entries):
        """Knop met uitklapmenu. Elke regel is (tekst, verborgen knop) of (tekst, functie) of None voor een scheidingslijn."""
        button=QPushButton(text);menu=QMenu(button);synced=[]
        for entry in entries:
            if entry is None:menu.addSeparator();continue
            label,target=entry;action=menu.addAction(label)
            if isinstance(target,QPushButton):
                action.triggered.connect(target.click);synced.append((action,target))
            else:action.triggered.connect(target)
        menu.aboutToShow.connect(lambda:[a.setEnabled(b.isEnabled()) for a,b in synced])
        button.setMenu(menu);return button
    def _settings_dialog(self):
        if not hasattr(self,'speed_dialog'):
            d=QDialog(self);d.setWindowTitle('Overdrachtsinstellingen');form=QFormLayout(d)
            form.addRow('Gelijktijdige overdrachten (1–4)',self.parallel)
            form.addRow('Uploadlimiet in KiB/s (0 = onbeperkt)',self.speed_spins['upload'])
            form.addRow('Downloadlimiet in KiB/s (0 = onbeperkt)',self.speed_spins['download'])
            for w in (self.parallel,*self.speed_spins.values()):w.show()
            buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Close);buttons.rejected.connect(d.close);form.addRow(buttons)
            self.speed_dialog=d
        self.speed_dialog.show();self.speed_dialog.raise_()
    def _compact_layout(self):
        """Rustigere indeling: de dagelijkse knoppen blijven zichtbaar, de rest zit in menu's.
        Alle bestaande knoppen en hun functies blijven bestaan; er verandert niets aan de logica."""
        old=self.centralWidget();main=QWidget();layout=QVBoxLayout(main);layout.setContentsMargins(16,10,16,10);layout.setSpacing(6)
        title=old.findChild(QLabel,'title');subtitle=old.findChild(QLabel,'subtitle')
        head=QHBoxLayout();head.addWidget(title);head.addSpacing(12);head.addWidget(subtitle);head.addStretch();layout.addLayout(head)
        layout.addWidget(self.welcome)
        self.quick=QHBoxLayout();layout.addLayout(self.quick)
        hidden=[]
        def keep_hidden(*widgets):
            for w in widgets:w.setParent(main);w.hide();hidden.append(w)
        keep_hidden(self.preview_button,self.local_preview_button,self.stop_scan,self.priority,self.parallel,*self.speed_spins.values(),*self.tool_buttons.values())
        more=self._menu_button('Meer',[('Servervoorbeeld van selectie',self.preview_button),('Lokaal voorbeeld van selectie',self.local_preview_button),('Zoekactie stoppen',self.stop_scan),None,
            ('Bookmark opslaan',self.tool_buttons['Bookmark opslaan']),('Bookmark openen',self.tool_buttons['Bookmark openen']),None,
            ('Herstel controleren',self.tool_buttons['Herstel controleren']),('Geschiedenis / reservekopieën',self.tool_buttons['Geschiedenis / reservekopieën']),None,
            ('Overdrachtsinstellingen (snelheid, parallel)…',self._settings_dialog),None,('Publicaties',self.publications_button),None,('Over ABEL FTP Client…',self.show_about)])
        self.more_button=more
        toolbar=QHBoxLayout();toolbar.addWidget(self.profile_combo)
        for b in (self.new_button,self.edit_button,self.delete_profile_button,self.connect_button,self.disconnect_button):toolbar.addWidget(b)
        toolbar.addStretch()
        keep_hidden(self.publications_button)
        for b in (self.website_button,self.tab_button,more):toolbar.addWidget(b)
        layout.addLayout(toolbar)
        layout.addWidget(self.status)
        files=QWidget();outer=layout;layout=QVBoxLayout(files);layout.setContentsMargins(0,0,0,0);layout.setSpacing(6)
        layout.addWidget(self.tabs,1)
        actions=QHBoxLayout()
        for b in (self.upload_button,self.download_button,self.mkdir_button,self.rename_button,self.remove_button):actions.addWidget(b)
        actions.addStretch()
        for w in (self.compare_button,self.search_button,self.linked):actions.addWidget(w)
        layout.addLayout(actions)
        transfers=QWidget();layout=QVBoxLayout(transfers);layout.setContentsMargins(0,0,0,0);layout.setSpacing(6)
        queuebar=QHBoxLayout();caption=QLabel('OVERDRACHTEN');caption.setObjectName('panelTitle');queuebar.addWidget(caption);queuebar.addWidget(self.queue_summary);queuebar.addStretch()
        queue_menu=self._menu_button('Wachtrij',[('Mislukte opnieuw proberen',self.tool_buttons['Mislukte opnieuw']),('Archiveren',self.tool_buttons['Archiveren']),None,
            ('Groep annuleren',self.group_cancel),('Voltooide regels wissen',self.clear_button),None,
            ('Prioriteit: Laag',lambda:self.change_priority(0)),('Prioriteit: Normaal',lambda:self.change_priority(1)),('Prioriteit: Hoog',lambda:self.change_priority(2))])
        keep_hidden(self.group_cancel,self.clear_button)
        for b in (self.pause_button,self.resume_button,self.cancel_button,queue_menu):queuebar.addWidget(b)
        layout.addLayout(queuebar)
        self.queue.setMaximumHeight(16777215);self.queue.setMinimumHeight(58);self.log.setMinimumHeight(26);self.log.setMaximumHeight(46)
        layout.addWidget(self.queue,1);layout.addWidget(self.log)
        # Sleep de scheidingslijn om de wachtrij groter of kleiner te maken.
        self.work_split=QSplitter(Qt.Orientation.Vertical);self.work_split.addWidget(files);self.work_split.addWidget(transfers);self.work_split.setChildrenCollapsible(False)
        self.work_split.setStretchFactor(0,1);self.work_split.setStretchFactor(1,0);self.work_split.setSizes([620,185]);outer.addWidget(self.work_split,1)
        self._hidden_controls=hidden
        self.setCentralWidget(main)
    def publish_website(self):
        from .website_projects import ProjectStore
        from .website_dialogs import WebsiteProjectDialog,WebsiteProposalDialog
        from .publication_batches import submit_batch
        from .publication_plan import scan_project
        from .rate_limit import LimitedAdapter
        context=self.active_context;profile=context.worker.profile
        if not profile:return
        try:
            store=ProjectStore(self.root/'website-projects.json');projects=store.load()
            dialog=WebsiteProjectDialog([p for p in projects if p.profile_id==profile.id],[profile],self)
            if dialog.choose.count()==1:
                dialog.local_root.setText(context.local.current_path);dialog.remote_root.setText(context.remote.current_path)
            if dialog.exec()!=QDialog.DialogCode.Accepted:return
            project=dialog.project()
            store.save([p for p in projects if p.id!=project.id]+[project])
            baseline=self.scheduler.batch_store.baselines.load(project.id)
        except (ValueError,OSError) as exc:self.show_error(str(exc));return
        def scan(adapter,cancel,report):
            return self.scheduler.recovery_action(profile,lambda:scan_project(project,LimitedAdapter(adapter,self.scheduler.rate_limiter,cancel),baseline,cancel,report))
        def done(rows):
            d=WebsiteProposalDialog(project,rows,self)
            if d.exec()!=QDialog.DialogCode.Accepted:return
            if context.id not in self.workspace.sessions or self.closing:return
            try:
                batch=submit_batch(project,d.selected_rows(),self.scheduler,self.scheduler.batch_store,context.id)
                context.job_ids.update(f.job_id for f in batch.files)
                self.log.appendPlainText('Websitepublicatie gestart: '+project.name)
            except (ValueError,OSError) as exc:self.show_error(str(exc))
        task=self.run_profile_scan(profile,scan,done,context);task.activity.connect(self.status.setText)
    def show_publications(self):
        from .website_dialogs import PublicationBatchesDialog,RestoreProposalDialog
        from .publication_batches import plan_batch_restore,prepare_restore_jobs,submit_restore_batch,validate_binding
        from .website_projects import WebsiteProject
        from .rate_limit import LimitedAdapter
        try:
            batches=self.scheduler.batch_store.list()
            dialog=PublicationBatchesDialog(batches,self)
            if dialog.exec()!=QDialog.DialogCode.Accepted:return
            ident=dialog.selected_batch_id()
            if ident is None:return
            batch=self.scheduler.batch_store.load(ident);project=WebsiteProject(**batch.project_snapshot)
            profile=next((p for p in self.profiles if p.id==project.profile_id),None);validate_binding(project,profile,check_local=False)
        except (ValueError,OSError) as exc:self.show_error(str(exc));return
        context=self.active_context
        def inspect(adapter,cancel,report):
            limited=LimitedAdapter(adapter,self.scheduler.rate_limiter,cancel)
            return self.scheduler.recovery_action(profile,lambda:plan_batch_restore(batch,self.journal.records(),limited,cancel))
        def proposal(rows):
            d=RestoreProposalDialog(rows,self)
            if d.exec()!=QDialog.DialogCode.Accepted:return
            selected=d.selected_rows()
            if not selected:self.show_error('Geen herstelbestanden geselecteerd.');return
            def prepare(adapter,cancel,report):
                limited=LimitedAdapter(adapter,self.scheduler.rate_limiter,cancel)
                return self.scheduler.recovery_action(profile,lambda:prepare_restore_jobs(batch,selected,profile,limited,self.root/'restore-cache',cancel))
            def ready(jobs):
                if QMessageBox.question(self,'Gecontroleerd herstel starten',f'{len(jobs)} reservekopieën zijn gecontroleerd. Nu opnieuw publiceren?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
                if context.id not in self.workspace.sessions or self.closing:return
                try:
                    restored=submit_restore_batch(batch,jobs,self.scheduler,self.scheduler.batch_store,context.id)
                    context.job_ids.update(f.job_id for f in restored.files);self.log.appendPlainText('Publicatieherstel gestart.')
                except (ValueError,OSError) as exc:self.show_error(str(exc))
            self.run_profile_scan(profile,prepare,ready,context)
        self.run_profile_scan(profile,inspect,proposal,context)
    def propose_upload(self,paths,remote=None):
        from .compare import CompareRow,plan_upload
        from .transfers import expand_upload
        from .recovery import local_identity,entry_identity
        from .v3_dialogs import UploadProposalDialog
        if not self.worker.profile:return
        profile=self.worker.profile;context=self.active_context;remote=remote or self.remote.current_path
        # The selected roots share a parent for deterministic relative destinations.
        base=Path(os.path.commonpath([str(Path(p).parent) for p in paths]))
        def scan(a,c,report):
            rows=[]
            for path in paths:
                for task in expand_upload(path,remote,cancel=c):
                    rel=Path(task.local_path).relative_to(base).as_posix();target=posixpath.join(remote,rel)
                    e=a.stat(target);identity=local_identity(task.local_path)
                    is_dir=task.direction=='remote_mkdir'
                    category='typeconflict' if e and (e.is_link or e.is_dir!=is_dir) else 'alleen lokaal' if e is None else 'afwijkende grootte' if e.size!=identity.size else 'afwijkende datum'
                    rows.append(CompareRow(rel,category,identity,entry_identity(e),category!='typeconflict',is_dir));report(rel)
            return rows
        def done(rows):
            if self.closing:return
            d=UploadProposalDialog(rows,profile,self)
            if d.exec()==QDialog.DialogCode.Accepted:
                try:self.submit_bound(plan_upload(rows,profile.id,str(base),remote),profile,context.id)
                except (ValueError,OSError) as exc:self.show_error(str(exc))
        self.run_profile_scan(profile,scan,done)
    def show_backup_history(self):
        from .publication import PublicationRecovery,remote_hash
        from .v2_dialogs import ScanTask
        if not self.worker.profile:return
        profile=self.worker.profile
        try:
            records=[r for r in self.journal.records() if r.profile_id==profile.id and r.old_sha256 is not None]
            history=self.scheduler.history.records()
        except (ValueError,OSError) as exc:self.show_error(str(exc));return
        if not records:
            self.show_error(f'{len(history)} gearchiveerde overdrachten; geen reservekopieën.');return
        labels=[r.id+' • '+r.target_path+' • '+r.phase for r in records]
        label,ok=QInputDialog.getItem(self,'Geschiedenis / reservekopieën',f'{len(history)} gearchiveerde overdrachten. Kies reservekopie:',labels,0,False)
        if not ok:return
        record=records[labels.index(label)]
        action,ok=QInputDialog.getItem(self,'Reservekopie','Actie:', ['Bekijken / controleren','Terugzetten als nieuwe upload','Reservekopie expliciet verwijderen'],0,False)
        if not ok:return
        from .migration import connection_fingerprint
        if record.connection_fingerprint!=connection_fingerprint(profile):self.show_error('Profiel gewijzigd; reservekopie blijft behouden.');return
        if action=='Bekijken / controleren':
            self.run_profile_scan(profile,lambda a,c,p:PublicationRecovery(self.journal).inspect(record,a,c),lambda d:self.show_error(d.explanation));return
        if QMessageBox.question(self,'Reservekopieactie bevestigen',action+'? Het doel wordt opnieuw gecontroleerd; bewaar bij twijfel de reservekopie.',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        def prepare(a,c,report):
            if self.journal.pending_connection(connection_fingerprint(profile)):raise ValueError('Los eerst openstaand publicatieherstel op.')
            if remote_hash(a,record.backup_path,c)!=record.old_sha256:raise ValueError('Reservekopie gewijzigd; actie geblokkeerd.')
            if action=='Reservekopie expliciet verwijderen':
                with self.scheduler.condition:
                    if self.scheduler.connection_jobs(profile):raise ValueError('Stop of voltooi eerst de taken van dit profiel.')
                    a.remove(record.backup_path,False)
                return None
            if not profile.backup_replace:raise ValueError('Schakel privépublicatie in voor herstel als upload.')
            job=self.scheduler.history.restore_job(record,profile)
            cache=Path(job.local_path);cache.parent.mkdir(parents=True,exist_ok=True)
            from .recovery import ensure_local_safe,local_identity,entry_identity
            ensure_local_safe(cache)
            with cache.open('wb') as sink:a.read(record.backup_path,sink,lambda n:None)
            from .publication import local_hash
            if local_hash(cache,c)!=record.old_sha256:raise ValueError('Reservekopiecontrole mislukt.')
            job.expected_source=local_identity(cache);job.expected_target=entry_identity(a.stat(job.remote_path));job.target_checked=True;job.overwrite=job.expected_target is not None
            job.restore_expected_sha256=remote_hash(a,job.remote_path,c);job.state='wachtend';return job
        def done(job):
            if job is None:self.show_error('Reservekopie verwijderd na expliciete bevestiging.');return
            if QMessageBox.question(self,'Herstelupload starten','Reservekopie gecontroleerd. Als nieuwe upload publiceren? Een gewijzigd doel blokkeert deze taak.',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes:
                self.queue_action(lambda:self.scheduler.submit([job]))
        self.run_profile_scan(profile,prepare,done)
    def selected_jobs(self):
        rows={i.row() for i in self.queue.selectedIndexes()};return [j for j in self.scheduler.jobs if self.rows.get(j.id) in rows]
    def change_priority(self,index):self.queue_action(lambda:self.scheduler.set_priority([j.id for j in self.selected_jobs()],index-1))
    def retry_selected(self):self.queue_action(lambda:self.scheduler.retry_failed([j.id for j in self.selected_jobs()]))
    def archive_queue(self):
        if self.queue_action(self.scheduler.archive_completed):
            self.queue.setRowCount(0);self.rows={}
            for j in self.scheduler.jobs:self.add_task(j);self.task_status(j,j.state,j.message)
    def save_bookmark(self):
        if not self.worker.profile:return
        name,ok=QInputDialog.getText(self,'Bookmark opslaan','Naam:')
        if not ok or not name.strip():return
        from .workflow import Bookmark
        self.queue_action(lambda:self.workflow_store.save_bookmark(self.worker.profile.id,name,Bookmark(self.local.current_path,self.remote.current_path)))
    def open_bookmark(self):
        if not self.worker.profile:return
        try:bookmarks=self.workflow_store.bookmarks(self.worker.profile.id)
        except ValueError as exc:self.show_error(str(exc));return
        if not bookmarks:return
        name,ok=QInputDialog.getItem(self,'Bookmark openen','Lokale en servermap:',list(bookmarks),0,False)
        if not ok:return
        bookmark=bookmarks[name];self.active_context.bookmark=bookmark;self.local.set_local_path(bookmark.local_path);self.worker.submit('list',bookmark.remote_path)
    def review_recovery(self):
        if not self.worker.profile:return
        from .publication import PublicationRecovery
        from .v3_dialogs import RecoveryDialog
        p=self.worker.profile;context=self.active_context
        try:records=self.journal.pending_connection(connection_fingerprint(p))
        except ValueError as exc:self.show_error(str(exc));return
        if not records:self.show_error('Geen openstaand publicatieherstel.');return
        if any(r.connection_fingerprint!=connection_fingerprint(p) for r in records):self.show_error('Herstelprofiel gewijzigd; handmatige controle nodig.');return
        recovery=PublicationRecovery(self.journal)
        def done(decisions):
            if self.closing:return
            d=RecoveryDialog(decisions,self)
            if d.exec()!=QDialog.DialogCode.Accepted:return
            chosen=d.selected();record=next(r for r in records if r.id==chosen.record_id)
            if QMessageBox.question(self,'Herstel bevestigen','Deze herstelkeuze uitvoeren? Serverbestanden worden opnieuw gecontroleerd.',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
            def perform(a,c,report):
                def change():
                    if d.action=='restore':recovery.restore(record,a,c)
                    else:
                        decision=recovery.inspect(record,a,c)
                        if decision.status not in ('already_published','restored'):raise ValueError('Servertoestand veranderde; herstel blijft geblokkeerd.')
                        record.phase='restored' if decision.status=='restored' else 'verified';self.journal.save(record)
                    return True
                return self.scheduler.recovery_action(p,change)
            self.run_profile_scan(p,perform,lambda ok:self.show_error('Herstelkeuze uitgevoerd. Controleer overige journalen voordat je hervat.'),context)
        self.run_profile_scan(p,lambda a,c,r:[recovery.inspect(record,a,c) for record in records],done,context)
    def run_profile_scan(self,profile,operation,callback,context=None):
        context=context or self.active_context
        from .v2_dialogs import ScanTask
        from .migration import connection_fingerprint
        fingerprint=connection_fingerprint(profile)
        def factory(ident,cancel):
            current=next((p for p in self.profiles if p.id==ident),None)
            if current is None or connection_fingerprint(current)!=fingerprint:raise ValueError('Profielverbinding gewijzigd tijdens controle.')
            return self.job_connection(ident,cancel)
        task=ScanTask(factory,profile.id,operation,self);self.background.append(task);context.scans.append(task)
        task.result.connect(lambda result:callback(result) if context.id in self.workspace.sessions and not self.closing else None);task.problem.connect(self.show_error);task.finished.connect(self.worker_finished);task.start();return task
    def show_history(self):
        from .v3_dialogs import HistoryDialog
        try:
            records=self.scheduler.history.records()
            for r in self.journal.records():
                records.append({'profile_id':r.profile_id,'local_path':'privéreservekopie: '+r.backup_path,'remote_path':r.target_path,'time':(self.journal.root/(r.id+'.json')).stat().st_mtime,'state':r.phase})
        except (ValueError,OSError) as exc:self.show_error(str(exc));return
        HistoryDialog(records,self.show_backup_history,self).exec()
    def bind_session(self,c):
        c.local.session_id=c.id;c.remote.session_id=c.id;c.worker.session_id=c.id
        c.worker.connection.connect(lambda ok,message,c=c:self.session_connection(c,ok,message))
        c.worker.listing.connect(lambda path,entries,c=c:self.session_listing(c,path,entries))
        c.remote.navigate.connect(lambda path,c=c:c.worker.submit('list',path) if c.connected else None)
        c.local.problem.connect(self.show_error);c.local.committed.connect(lambda path,c=c:self.session_local_path(c,path))
        c.remote.table.dropped.connect(lambda payload,c=c:self.session_drop(c,payload,True))
        c.local.table.dropped.connect(lambda payload,c=c:self.session_drop(c,payload,False))
        c.local.table.customContextMenuRequested.connect(lambda pos,c=c:self.panel_menu(c,'local',pos))
        c.remote.table.customContextMenuRequested.connect(lambda pos,c=c:self.panel_menu(c,'remote',pos))
        c.remote.table.doubleClicked.connect(lambda index,c=c:self._remote_double_click(c,index))
    def new_tab(self):
        c=self.workspace.open(None);split=QSplitter();c.local=FilePanel('local','OP DEZE PC');c.remote=FilePanel('remote','OP DE SERVER');c.widget=split
        split.addWidget(c.local);split.addWidget(c.remote);c.local.set_local_path(Path.home());self.bind_session(c)
        c.worker.question.connect(lambda q,c=c:self.session_question(c,q));c.worker.error.connect(self.show_error);c.worker.finished.connect(self.worker_finished)
        c.worker.refresh.connect(lambda c=c:self.refresh_session(c))
        self.tabs.addTab(split,'Nieuwe sessie');self.tabs.setCurrentWidget(split);c.worker.start();return c
    def activate_tab(self,index):
        widget=self.tabs.widget(index)
        c=next((c for c in self.workspace.sessions.values() if c.widget is widget),None)
        if c is None:return
        self.active_context=c;self.linked.blockSignals(True);self.linked.setChecked(c.linked);self.linked.blockSignals(False);self.local=c.local;self.remote=c.remote;self.worker=c.worker;self.connected=c.connected
        self.status.setText(c.message);self.set_connected_controls()
        if c.profile_id:self.profile_combo.setCurrentIndex(self.profile_combo.findData(c.profile_id))
    def _profile_of(self,c):
        p=getattr(c.worker,'profile',None)
        return p.id if (p and c.connected) else None
    def _remember(self,c,side,path):
        ident=self._profile_of(c)
        try:
            if conv.remember_dir(self.settings,ident,side,path):atomic_json(self.settings_path,self.settings)
        except (OSError,ValueError):pass
    def session_local_path(self,c,path):
        c.local_path=path;self._remember(c,'local',path)
        if not c.connected or not c.linked or c.updating_paths or not hasattr(c,'bookmark'):return
        from .workflow import linked_paths
        try:
            relative=Path(path).relative_to(Path(c.bookmark.local_path)).as_posix()
            local,remote=linked_paths(c.bookmark,'' if relative=='.' else relative)
            if remote!=c.remote.current_path:c.worker.submit('list',remote)
        except ValueError:
            c.linked=False
            if c is self.active_context:self.linked.setChecked(False)
            self.show_error('Gekoppeld bladeren gestopt: lokale map verlaat bookmark.')
    def session_listing(self,c,path,entries):
        c.remote.set_entries(path,entries);c.remote_path=path;self._remember(c,'remote',path)
        if c.linked and not c.updating_paths and hasattr(c,'bookmark'):
            from .workflow import linked_paths
            relative=posixpath.relpath(path,c.bookmark.remote_path)
            try:
                local,remote=linked_paths(c.bookmark,'' if relative=='.' else relative)
                c.updating_paths=True
                try:c.local.set_local_path(local)
                finally:c.updating_paths=False
            except ValueError:c.linked=False;self.linked.setChecked(False);self.show_error('Gekoppeld bladeren gestopt: pad verlaat bookmark.')
    def session_connection(self,c,ok,message):
        was=c.connected;c.connected=ok;c.message=message
        if ok and not was:
            ident=self._profile_of(c);local=conv.remembered_local_dir(self.settings,ident) if ident else None
            if local and local!=c.local.current_path:c.local.set_local_path(local)
        if ok and c is self.active_context:
            try:
                if self.journal.pending(c.profile_id):QTimer.singleShot(0,self.review_recovery)
            except ValueError as exc:self.show_error(str(exc))
        if c is self.active_context:self.on_connection(ok,message)
        if not ok:c.remote.set_entries(c.remote.current_path,[])
    def session_question(self,c,q):
        if q['kind']=='trust':
            answer=QMessageBox.question(self,'Serversleutel controleren',q['fingerprint']+'\nVertrouw deze sleutel alleen na controle bij de beheerder.',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
            c.worker.answer('accept' if answer==QMessageBox.StandardButton.Yes else 'cancel')
        else:c.worker.answer('cancel')
    def session_drop(self,c,payload,remote):
        # A delayed drop belongs to the panel that emitted it, never active-tab state.
        if c is not self.active_context:return
        (self.drop_remote if remote else self.drop_local)(payload)
    def refresh_session(self,c):
        if self.closing:return
        c.local.set_local_path(c.local.current_path)
        if c.connected:c.worker.submit('list',c.remote.current_path)
    def close_tab(self,index):
        c=next((c for c in self.workspace.sessions.values() if c.widget is self.tabs.widget(index)),None)
        if not c:return
        jobs=[j for j in self.scheduler.jobs if j.session_id==c.id and j.state not in ('voltooid','geannuleerd','overgeslagen')]
        c.job_ids.update(j.id for j in jobs)
        action='keep'
        if jobs:
            choice,ok=QInputDialog.getItem(self,'Servertab sluiten','Overdrachten:', ['Door laten gaan','Pauzeren','Annuleren'],0,False)
            if not ok:return
            action={'Door laten gaan':'keep','Pauzeren':'pause','Annuleren':'cancel'}[choice]
        try:self.workspace.close(c.id,action)
        except (ValueError,OSError) as exc:self.show_error(str(exc));return
        self.tabs.removeTab(index)
        if not self.tabs.count():self.new_tab()
    def submit_bound(self,jobs,profile,session_id=None):
        from .migration import connection_fingerprint
        for job in jobs:job.session_id=session_id or self.active_context.id;job.connection_fingerprint=connection_fingerprint(profile);job.verify_sha256=profile.verify_sha256
        self.scheduler.submit(jobs)
    def queue_action(self,operation):
        try:operation();return True
        except OSError as e:self.show_error(storage_error_message(e));return False
        except ValueError as e:self.show_error(str(e));return False
    def set_parallelism(self,value):
        self.scheduler.set_parallelism(value);self.settings['parallelism']=value
        try:atomic_json(self.settings_path,self.settings)
        except OSError:self.show_error('Instelling kon niet worden bewaard.')
    def quick_connect(self,ident):
        if self.connected:return
        self.profile_combo.setCurrentIndex(self.profile_combo.findData(ident));self.connect_profile()
    def job_connection(self,ident,cancel):
        from .adapters import connect
        p=next((p for p in self.profiles if p.id==ident),None)
        if not p:raise ValueError('Profiel ontbreekt. Voeg de verbinding opnieuw toe.')
        password=self.session_passwords.get(ident)
        if password is None and p.remember:password=self.credentials.get(ident)
        if password is None:raise ValueError('Verbind eerst met dit profiel om het wachtwoord in te voeren.')
        return connect(p,password,trust=TrustStore(self.root/"known-hosts.json"),cancel=cancel)
    def update_queue_summary(self):
        with self.scheduler.condition:
            jobs=[j for j in self.scheduler.jobs if j.direction in ('upload','download')]
            done=sum(j.state=='voltooid' for j in jobs);total=sum(j.size for j in jobs);received=sum(j.size if j.state=='voltooid' else min(j.bytes_done,j.size) for j in jobs)
        self.queue_summary.setText(f'{done}/{len(jobs)} voltooid • {size_text(received)} / {size_text(total)}')
    def job_progress(self,ident,current,total,speed,eta):
        self.on_progress(ident,current,total)
        if ident in self.rows:
            item=self.queue.item(self.rows[ident],2);item.setText(item.text()+f' · {size_text(speed)}/s'+(f' · {int(eta)} s' if eta>=0 else ''))
    def cancel_selected(self,group=False):
        selected={i.row() for i in self.queue.selectedIndexes()};jobs=[j for j in self.scheduler.jobs if self.rows.get(j.id) in selected]
        if group:
            groups={j.group_id for j in jobs};jobs=[j for j in self.scheduler.jobs if j.group_id in groups]
        if not jobs:return
        box=QMessageBox(self);box.setWindowTitle('Overdracht stoppen');box.setText('Hervatbare taken bewaren, of annuleren en eigen tijdelijke bestanden opruimen?')
        keep=box.addButton('Bewaren voor hervatten',QMessageBox.ButtonRole.AcceptRole);clean=box.addButton('Annuleren en opruimen',QMessageBox.ButtonRole.DestructiveRole);box.addButton('Terug',QMessageBox.ButtonRole.RejectRole);box.setDefaultButton(keep);box.exec()
        if box.clickedButton()==keep:self.queue_action(lambda:self.scheduler.pause_jobs([j.id for j in jobs]))
        elif box.clickedButton()==clean:
            for j in jobs:
                if not self.queue_action(lambda j=j:self.scheduler.cancel(job_id=j.id)):return
            self.pending_cleanup=getattr(self,'pending_cleanup',set())|{j.id for j in jobs};QTimer.singleShot(100,self.cleanup_cancelled)
    def cleanup_cancelled(self):
        pending=getattr(self,'pending_cleanup',set())
        for ident in list(pending):
            if ident in self.scheduler.active:continue
            job=next(j for j in self.scheduler.jobs if j.id==ident);pending.remove(ident)
            if self.scheduler.engine.store.load(job) is None:continue
            if job.direction=='download':
                try:self.scheduler.engine.cleanup(job,None)
                except Exception as e:self.show_error(error_message(e))
            elif job.direction=='upload':
                from .v2_dialogs import ScanTask
                task=ScanTask(self.job_connection,job.profile_id,lambda a,c,p,j=job:self.scheduler.engine.cleanup(j,a),self);self.background.append(task);task.problem.connect(self.show_error);task.finished.connect(self.worker_finished);task.start()
        if pending and not self.closing:QTimer.singleShot(100,self.cleanup_cancelled)
    def cancel_scans(self):
        for task in self.background:
            if task.isRunning():task.cancel()
    def run_scan(self,operation,callback):
        if not self.connected or not self.worker.profile:return
        from .v2_dialogs import ScanTask
        task=ScanTask(self.job_connection,self.worker.profile.id,operation,self);self.background.append(task)
        self.active_context.scans.append(task)
        task.result.connect(callback);task.activity.connect(lambda message:self.status.setText("Controleren: "+message));task.problem.connect(self.show_error);task.finished.connect(self.worker_finished);task.start()
        self.status.setText('Bezig met controleren… Je kunt de zoekactie stoppen.')
    def compare_folders(self):
        from .compare import compare_trees,plan_upload
        from .v3_dialogs import UploadProposalDialog
        local=self.local.current_path;remote=self.remote.current_path;profile=self.worker.profile;context=self.active_context
        if not profile:return
        def done(rows):
            if self.closing:return
            dialog=UploadProposalDialog(rows,profile,self)
            if dialog.exec()==QDialog.DialogCode.Accepted:
                try:self.submit_bound(plan_upload(rows,profile.id,local,remote),profile,context.id)
                except Exception as e:self.show_error(error_message(e))
        self.run_scan(lambda a,c,p:compare_trees(local,remote,a,c,p),done)
    def search_server(self):
        from .search import search_remote,SearchFilters
        from .v3_dialogs import LiveSearchDialog,LiveSearchTask
        if not self.worker.profile:return
        profile=self.worker.profile;context=self.active_context;root=self.remote.current_path;local=Path(self.local.current_path)
        query,ok=QInputDialog.getText(self,'Server doorzoeken','Bestandsnaam bevat:')
        if not ok:return
        kind,ok=QInputDialog.getItem(self,'Zoekfilter','Type:',['Alle items','Bestanden','Mappen'],0,False)
        if not ok:return
        size,ok=QInputDialog.getText(self,'Zoekfilter','Bytes min:max (leeg = alles):')
        if not ok:return
        date,ok=QInputDialog.getText(self,'Zoekfilter','Datum vanaf:tot, YYYY-MM-DD (leeg = alles):')
        if not ok:return
        try:
            bounds=size.split(':') if size else ['',''];dates=date.split(':') if date else ['','']
            if len(bounds)!=2 or len(dates)!=2:raise ValueError()
            minimum=int(bounds[0]) if bounds[0] else None;maximum=int(bounds[1]) if bounds[1] else None
            after=datetime.fromisoformat(dates[0]).timestamp() if dates[0] else None;before=datetime.fromisoformat(dates[1]).timestamp()+86399 if dates[1] else None
            if minimum is not None and minimum<0 or maximum is not None and maximum<0:raise ValueError()
            filters=SearchFilters(kind={'Alle items':'any','Bestanden':'file','Mappen':'directory'}[kind],min_size=minimum,max_size=maximum,after=after,before=before)
        except ValueError:self.show_error('Ongeldige grootte- of datumfilter.');return
        d=LiveSearchDialog(self)
        task=LiveSearchTask(self.job_connection,profile.id,lambda a,c,p:search_remote(a,root,query,c,filters=filters,on_hit=lambda path,e:task.hit.emit(path,e),progress=p),self)
        d.task=task;self.background.append(task);context.scans.append(task);task.hit.connect(d.add_hit);task.result.connect(d.done);task.activity.connect(d.summary.setText);task.problem.connect(self.show_error);task.finished.connect(self.worker_finished);task.start()
        if d.exec()!=QDialog.DialogCode.Accepted:return
        from .jobs import Job
        from .recovery import entry_identity,ensure_local_safe
        group=uuid.uuid4().hex;jobs=[]
        try:
            for path,entry in d.selected():
                relative=posixpath.relpath(path,root)
                if relative.startswith('../') or relative=='..':raise ValueError('Zoekpad verlaat de zoekwortel.')
                target=local/relative;ensure_local_safe(target);target.parent.mkdir(parents=True,exist_ok=True)
                jobs.append(Job(uuid.uuid4().hex,group,profile.id,'download',str(target.absolute()),path,entry_identity(entry)))
            self.submit_bound(jobs,profile,context.id)
        except (ValueError,OSError) as exc:self.show_error(str(exc))
    def preview_local(self):
        from .preview import download_preview
        from .v2_dialogs import ScanTask,show_image
        from .recovery import ensure_local_safe
        selected=self.local.selected()
        if len(selected)!=1 or selected[0].is_dir or selected[0].is_link:return
        path=str(Path(self.local.current_path)/selected[0].name)
        class LocalReader:
            def read_from(self,path,sink,offset,progress):
                ensure_local_safe(path)
                with open(path,'rb') as source:
                    while data:=source.read(65536):sink.write(data);progress(len(data))
            def close(self):pass
            def abort(self):pass
        task=ScanTask(lambda p,c:LocalReader(),None,lambda a,c,p:download_preview(a,path,c),self);self.background.append(task)
        task.result.connect(lambda image:show_image(image,path,self) if not self.closing else None);task.problem.connect(self.show_error);task.finished.connect(self.worker_finished);task.start()
    def preview_selected(self):
        from .preview import download_preview,download_text_preview
        from .v2_dialogs import show_image
        from .v3_dialogs import TextPreviewDialog
        selected=self.selected_remote()
        if len(selected)!=1 or selected[0][1].is_dir or selected[0][1].is_link:return
        path=selected[0][0]
        if Path(path).suffix.lower() in ('.jpg','.jpeg','.png','.webp','.bmp'):
            self.run_scan(lambda a,c,p:download_preview(a,path,c),lambda image:show_image(image,path,self) if not self.closing else None)
        else:self.run_scan(lambda a,c,p:download_text_preview(a,path,c),lambda result:TextPreviewDialog(result,path,self).exec() if not self.closing else None)

    def fill_profiles(self):
        if hasattr(self,'quick'):
            while self.quick.count():
                item=self.quick.takeAt(0)
                if item.widget():item.widget().deleteLater()
            for p in self.profiles:
                button=QPushButton(p.name);button.clicked.connect(lambda checked=False,ident=p.id:self.quick_connect(ident));self.quick.addWidget(button);button.setVisible(not self.connected)
            self.quick.addStretch();self.welcome.setVisible(not self.settings.get("onboarded",False) and not self.profiles)
        current=self.profile_combo.currentData();self.profile_combo.clear()
        for p in self.profiles:self.profile_combo.addItem(f'{p.name}  ·  {p.protocol}',p.id)
        idx=self.profile_combo.findData(current)
        if idx>=0:self.profile_combo.setCurrentIndex(idx)
        elif self.profiles:self.profile_combo.setCurrentIndex(0)
        for b in (self.edit_button,self.delete_profile_button):b.setEnabled(bool(self.profiles))
    def current_profile(self):return next((p for p in self.profiles if p.id==self.profile_combo.currentData()),None)
    def edit_profile(self,editing):
        if self.store_blocked:self.show_error('Herstel eerst het beschadigde profielbestand; het wordt niet overschreven.');return
        old=self.current_profile() if editing else None
        if old and any(j.profile_id==old.id and j.state not in ("voltooid","geannuleerd","overgeslagen") for j in self.scheduler.jobs):self.show_error("Stop of voltooi eerst de taken van dit profiel voordat je de servergegevens verandert.");return
        if editing and not old:return
        d=ProfileDialog(old,self)
        if d.exec()!=QDialog.DialogCode.Accepted:return
        p=d.profile();password=d.password.text();d.password.clear()
        try:
            if p.remember and password:self.credentials.set(p.id,password)
            if old and old.remember and not p.remember:self.credentials.delete(p.id)
            updated=[p if x.id==p.id else x for x in self.profiles] if old else self.profiles+[p]
            self.store.save(updated);self.profiles=updated
            if password:self.session_passwords[p.id]=password
            self.settings["onboarded"]=True;atomic_json(self.settings_path,self.settings)
            self.fill_profiles();self.profile_combo.setCurrentIndex(self.profile_combo.findData(p.id))
        except Exception:self.show_error('De verbinding of het wachtwoord kon niet worden opgeslagen.')
    def delete_profile(self):
        p=self.current_profile()
        if p and any(j.profile_id==p.id and j.state not in ("voltooid","geannuleerd","overgeslagen") for j in self.scheduler.jobs):self.show_error("Stop of voltooi eerst de taken van dit profiel.");return
        if not p or self.store_blocked:return
        if QMessageBox.question(self,'Verbinding verwijderen',f'Verbinding “{p.name}” verwijderen?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        try:
            if p.remember:self.credentials.delete(p.id)
            updated=[x for x in self.profiles if x.id!=p.id];self.store.save(updated);self.profiles=updated;self.session_passwords.pop(p.id,None);self.fill_profiles()
        except Exception:self.show_error('De verbinding kon niet worden verwijderd.')
    def connect_profile(self):
        p=self.current_profile()
        if not p:self.edit_profile(False);return
        force=p.id in self.scheduler.blocked_profiles
        password=None if force else self.session_passwords.get(p.id)
        if password is None and p.remember and not force:
            try:password=self.credentials.get(p.id)
            except Exception:
                self.log.appendPlainText('Het bewaarde wachtwoord kan niet worden gelezen. Voer het opnieuw in voor deze sessie.')
                password=None
        if password is None:
            password,ok=QInputDialog.getText(self,'Inloggen',f'Wachtwoord voor {p.name}:',QLineEdit.EchoMode.Password)
            if not ok:return
            self.session_passwords[p.id]=password
            if p.remember:
                try:self.credentials.set(p.id,password)
                except Exception:self.log.appendPlainText('Wachtwoord kon niet worden onthouden. Deze verbinding gebruikt het alleen voor deze sessie.')
        self.active_context.profile_id=p.id
        self.tabs.setTabText(self.tabs.currentIndex(),p.name)
        if p.local_dir:self.local.set_local_path(p.local_dir)
        self.worker.preferred_dir=conv.remembered_dir(self.settings,p.id,'remote')
        self.connect_button.setEnabled(False);self.status.setText('Verbinding maken…');self.remote.set_entries(p.remote_dir or '~',[]);self.worker.submit('connect',(p,password))
    def on_connection(self,ok,message):
        self.connected=ok;self.status.setText(message);self.log.appendPlainText(message);self.set_connected_controls()
        if not ok:self.remote.set_entries(self.remote.current_path,[])
    def set_connected_controls(self):
        for b in (self.upload_button,self.download_button,self.mkdir_button,self.rename_button,self.remove_button,self.disconnect_button):b.setEnabled(self.connected)
        self.connect_button.setEnabled(not self.connected and not self.closing);self.remote.table.setEnabled(self.connected);self.remote.path.setEnabled(self.connected);self.remote.home.setEnabled(self.connected)
        for b in (self.compare_button,self.search_button):b.setEnabled(self.connected)
        for b in (self.remote.up,self.remote.refresh):b.setEnabled(self.connected)
        has_profile=bool(self.profiles)
        for i in range(self.quick.count()):
            button=self.quick.itemAt(i).widget()
            if button:button.setVisible(not self.connected)
        for b in (self.edit_button,self.delete_profile_button):b.setEnabled(has_profile)
        if hasattr(self,'website_button'):self.website_button.setEnabled(self.connected and not self.closing)
    def selected_remote(self):return [(posixpath.join(self.remote.current_path,e.name),e) for e in self.remote.selected()]
    def upload_selected(self):
        paths=[Path(self.local.current_path)/e.name for e in self.local.selected()]
        if self.connected and paths:self.propose_upload(paths)
    def download_selected(self):
        selected=self.selected_remote()
        if self.connected and selected:self.worker.submit('download',(selected,Path(self.local.current_path)))
    def drop_remote(self,payload):
        if not self.connected:return
        paths=[Path(p) for p in payload.get('paths',[])] if payload['side']=='external' else [Path(payload['path'])/n for n in payload['names']]
        if paths:self.propose_upload(paths)
    def drop_local(self,payload):
        if not self.connected or payload.get('side')!='remote':return
        # Only accept entries from the currently displayed remote directory.
        if payload['path']!=self.remote.current_path or payload.get('session_id') not in (None,self.active_context.id):return
        entries=[self.remote.table.item(i,0).data(Qt.ItemDataRole.UserRole) for i in range(self.remote.table.rowCount())]
        selected=[(posixpath.join(payload['path'],e.name),e) for e in entries if e.name in payload['names']]
        if selected:self.worker.submit('download',(selected,Path(self.local.current_path)))
    def mkdir_remote(self):
        name,ok=QInputDialog.getText(self,'Nieuwe servermap','Mapnaam:')
        if not ok:return
        try:safe_name(name);self.worker.submit('mkdir',posixpath.join(self.remote.current_path,name))
        except ValueError as e:self.show_error(str(e))
    def rename_remote(self):
        selected=self.selected_remote()
        if len(selected)!=1:return
        source,e=selected[0];name,ok=QInputDialog.getText(self,'Hernoemen','Nieuwe naam:',text=e.name)
        if not ok:return
        try:safe_name(name);self.worker.submit('rename',(source,posixpath.join(self.remote.current_path,name)))
        except ValueError as e:self.show_error(str(e))
    def remove_remote(self):
        selected=self.selected_remote()
        if not selected:return
        if QMessageBox.question(self,'Verwijderen op server',f'{len(selected)} geselecteerde items op de server verwijderen?\nDit kan niet worden teruggedraaid. Niet-lege mappen worden niet recursief verwijderd.',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        for path,e in selected:self.worker.submit('remove',(path,e.is_dir and not e.is_link))
    def add_task(self,task):
        row=self.queue.rowCount();self.queue.insertRow(row);self.rows[task.id]=row
        text=Path(task.local_path).name or task.remote_path
        for c,value in enumerate((text,{'upload':'Upload','download':'Download','remote_mkdir':'Servermap','local_mkdir':'Lokale map'}[task.direction],'0%','wachtend','')):self.queue.setItem(row,c,QTableWidgetItem(value))
    def task_status(self,task,status,message):
        if task.id not in self.rows:self.add_task(task)
        row=self.rows[task.id];self.queue.item(row,3).setText(status);self.queue.item(row,4).setText(message)
        if status=='voltooid':self.queue.item(row,2).setText('100%');self.refresh_panels()
        if message:self.log.appendPlainText(message)
    def on_progress(self,task_id,current,total):
        if task_id in self.rows:self.queue.item(self.rows[task_id],2).setText(f'{min(100,int(current*100/total))}% · {size_text(current)}' if total else size_text(current))
    def on_question(self,q):
        if self.closing:
            if 'request_id' in q:self.scheduler.answer(q['request_id'],'cancel')
            else:self.worker.answer('cancel')
            return
        if q['kind']=='trust':
            choice=QMessageBox.question(self,'Serversleutel controleren',f'Nieuwe SFTP-server: {q["host"]}:{q["port"]}\n\n{q["fingerprint"]}\n\nVergelijk deze vingerafdruk met de serverbeheerder.\nDeze sleutel vertrouwen en verder verbinden?',QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
            self.worker.answer('accept' if choice==QMessageBox.StandardButton.Yes else 'cancel')
        else:
            box=QMessageBox(self);box.setWindowTitle('Bestand bestaat al');box.setText('Het doelbestand bestaat al:\n'+q['name']);overwrite=box.addButton('Overschrijven',QMessageBox.ButtonRole.DestructiveRole);skip=box.addButton('Overslaan',QMessageBox.ButtonRole.AcceptRole);cancel=box.addButton('Annuleren',QMessageBox.ButtonRole.RejectRole);box.setDefaultButton(skip);box.exec();answer='overwrite' if box.clickedButton()==overwrite else 'skip' if box.clickedButton()==skip else 'cancel'
            if 'request_id' in q:self.scheduler.answer(q['request_id'],answer)
            else:self.worker.answer(answer)
    def refresh_panels(self):
        # Bij veel bestanden na elkaar: één keer verversen in plaats van na ieder bestand.
        if self.closing or getattr(self,'_refresh_pending',False):return
        self._refresh_pending=True;QTimer.singleShot(700,self._refresh_now)
    def _refresh_now(self):
        self._refresh_pending=False
        if self.closing:return
        self.local.set_local_path(self.local.current_path)
        if self.connected:self.worker.submit('list',self.remote.current_path)
    def clear_finished(self):
        statuses=('voltooid','geannuleerd','overgeslagen')
        for row in range(self.queue.rowCount()-1,-1,-1):
            if self.queue.item(row,3).text() in statuses:
                removed=[k for k,v in self.rows.items() if v==row]
                for k in removed:del self.rows[k]
                self.queue.removeRow(row);self.rows={k:(v-1 if v>row else v) for k,v in self.rows.items()}
    def show_error(self,message):
        self.log.appendPlainText(message);self.status.setText(message)
    def worker_finished(self):
        if self.closing:QTimer.singleShot(0,self.close)
    def closeEvent(self,event):
        self.closing=True;self.cancel_scans();self.scheduler.shutdown();self.workspace.shutdown()
        if self.workspace.stopped() and self.scheduler.wait(100) and all(not t.isRunning() for t in self.background):self.session_passwords.clear();event.accept()
        else:self.status.setText('Actieve verbinding wordt veilig afgesloten…');self.setEnabled(False);event.ignore()

_ASSETS=Path(__file__).with_name('assets').as_posix()
STYLE='''
QMainWindow, QDialog { background:#dce6f2; }
QWidget { font-family: "Segoe UI", sans-serif; font-size:13px; color:#20344d; }
QLabel#title { font-size:24px; font-weight:700; color:#153a60; }
QLabel#subtitle { color:#425b76; }
QLabel#panelTitle { font-size:12px; font-weight:700; color:#244a70; padding:6px 0; }
QLabel#status { background:#bfd0e5; border:1px solid #91abc8; border-radius:7px; padding:7px 10px; color:#183c61; }
QPushButton { background:#ffffff; border:1px solid #98afc8; border-radius:6px; padding:6px 10px; }
QPushButton:hover { background:#d1e0f2; border-color:#34679a; }
QPushButton:pressed { background:#b9cfe8; }
QPushButton:focus { border:2px solid #245f9e; padding:5px 9px; }
QPushButton:disabled { color:#65768a; background:#d8e0ea; border-color:#b4c2d2; }
QPushButton#primary { background:#245f9e; color:white; border-color:#245f9e; font-weight:600; }
QPushButton#primary:hover { background:#174e88; }
QPushButton#primary:pressed { background:#123e6c; }
QPushButton#primary:disabled { color:#f4f7fb; background:#718ba8; border-color:#718ba8; }
QLineEdit, QComboBox, QSpinBox { background:white; border:1px solid #98afc8; border-radius:5px; padding:7px; selection-background-color:#34679a; selection-color:white; }
QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border:1px solid #245f9e; }
QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled { background:#d8e0ea; color:#65768a; }
QComboBox QAbstractItemView { background:white; color:#20344d; selection-background-color:#34679a; selection-color:white; border:1px solid #98afc8; }
QTableWidget, QPlainTextEdit { background:white; alternate-background-color:#eef3f9; border:1px solid #98afc8; border-radius:7px; gridline-color:#d8e2ee; selection-background-color:#34679a; selection-color:white; }
QTableWidget::item:selected { background:#34679a; color:white; }
QHeaderView::section { background:#244a70; color:white; padding:5px 7px; border:0; border-right:1px solid #537496; font-weight:600; }
QTableCornerButton::section { background:#244a70; border:0; }
QTabWidget::pane { border:1px solid #98afc8; background:#dce6f2; border-radius:5px; }
QTabBar::tab { background:#bfd0e5; color:#203f61; border:1px solid #98afc8; padding:8px 16px; margin-right:3px; border-top-left-radius:5px; border-top-right-radius:5px; }
QTabBar::tab:selected { background:#244a70; color:white; border-color:#244a70; }
QTabBar::tab:hover:!selected { background:#aabfda; }
QProgressBar { background:white; border:1px solid #98afc8; border-radius:4px; text-align:center; color:#173b60; }
QProgressBar::chunk { background:#a4bedc; }
QComboBox::drop-down { border:0; width:26px; }
QComboBox::down-arrow { image:url("@/pijl.png"); width:12px; height:12px; }
QTabBar::close-button { image:url("@/sluiten.png"); width:14px; height:14px; margin:3px; }
QTabBar::close-button:hover { background:#6f8fb0; border-radius:3px; }
QSplitter::handle:vertical { height:7px; }
QMenu { background:white; color:#20344d; border:1px solid #98afc8; padding:4px; }
QMenu::item { padding:6px 18px; }
QMenu::item:selected { background:#34679a; color:white; }
QMenu::item:disabled { color:#65768a; }
QToolTip { background:#193d61; color:white; border:1px solid #537496; padding:6px; }
QSplitter::handle { background:#dce6f2; width:14px; }
QCheckBox:disabled, QLabel:disabled { color:#65768a; }
'''.replace('@',_ASSETS)
