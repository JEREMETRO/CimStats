"""Stationary summary row that tracks a line table's section coordinates."""
from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtWidgets import QFrame, QHeaderView, QTableWidget
from qfluentwidgets import TableWidget, setCustomStyleSheet

from table_identity import FrozenIdentityColumn
import stats_tokens as tokens


class LineTotalsRow(QFrame):
    """One stationary row with the line table's section coordinates."""
    def __init__(self, source, padding, parent, *, delegate_factory, identity_column=2):
        super().__init__(parent)
        self.source = source
        self.table = table = TableWidget(self)
        table.setAccessibleName('总体')
        table.setProperty('lineTextPadding',padding)
        table.setObjectName('lineTotalsTable')
        table.setFrameShape(QFrame.Shape.NoFrame)
        table.setColumnCount(source.columnCount())
        table.setRowCount(1)
        table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        table.setWordWrap(False)
        table.setShowGrid(False)
        table.setHorizontalScrollMode(QTableWidget.ScrollMode.ScrollPerPixel)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.horizontalHeader().setMinimumSectionSize(42)
        table.horizontalHeader().setFixedHeight(0)
        table.horizontalHeader().hide()
        table.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        table.setVerticalHeaderLabels([''])
        row_height = source.verticalHeader().defaultSectionSize()
        table.setRowHeight(0,row_height)
        self.setFixedHeight(row_height)
        old_delegate = table.itemDelegate()
        table.setItemDelegate(delegate_factory(table))
        old_delegate.deleteLater()
        sheet = (f'QTableView#lineTotalsTable {{background:{tokens.CARD_BG};border-top:1px solid {tokens.BORDER};}} '
                 f'QTableView#lineTotalsTable::item {{padding-left:{padding}px;padding-right:{padding}px;}}')
        setCustomStyleSheet(table,sheet,sheet)
        self.pinned = FrozenIdentityColumn(table,identity_column,delegate_factory=delegate_factory,padding=padding)
        self.pinned.view.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.pinned.view.horizontalHeader().hide()
        self._sync_timer = QTimer(self, interval=0, singleShot=True)
        self._sync_timer.timeout.connect(self.sync)
        heading = source.horizontalHeader()
        heading.sectionMoved.connect(self.queue_sync)
        heading.sectionResized.connect(self.queue_sync)
        source.horizontalScrollBar().valueChanged.connect(self.queue_sync)
        source.verticalScrollBar().rangeChanged.connect(self.queue_sync)
        self._source_viewport=source.viewport()
        self._source_viewport.installEventFilter(self)
        self.hide()

    def queue_sync(self, *_):
        self._sync_timer.start()

    def eventFilter(self, watched, event):
        if watched is self._source_viewport and event.type() in (QEvent.Type.Resize,QEvent.Type.Show):
            self.queue_sync()
        return False

    def sync(self):
        source,table = self.source,self.table
        main,footer = source.horizontalHeader(),table.horizontalHeader()
        ordinal = source.verticalHeader()
        table.verticalHeader().setFixedWidth(ordinal.width() if ordinal.isVisible() else 0)
        bounds = source.viewport().geometry()
        table.setGeometry(source.x()-self.x()+bounds.x()-table.verticalHeader().width(),0,
                          bounds.width()+table.verticalHeader().width(),self.height())
        for position in range(source.columnCount()):
            column = main.logicalIndex(position)
            footer.moveSection(footer.visualIndex(column),position)
            hidden = source.isColumnHidden(column)
            table.setColumnHidden(column,hidden)
            if not hidden:
                table.setColumnWidth(column,source.columnWidth(column))
        table.horizontalScrollBar().setValue(source.horizontalScrollBar().value())
        footer.setOffset(main.offset())
        self.pinned._position()
        table.viewport().update()
