"""Shared stationary ordinals and a pinned identity column for Fluent tables."""
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractButton, QFrame, QHeaderView, QLabel
from qfluentwidgets import TableView, setCustomStyleSheet
from shiboken6 import isValid

import stats_tokens as tokens


class OrdinalHeader(QHeaderView):
    """View-order row numbers, independent of sortable line identities."""
    def __init__(self, table):
        super().__init__(Qt.Orientation.Vertical, table)
        self.setSectionsClickable(False)
        self.setSectionsMovable(False)
        self.setHighlightSections(False)
        self.setFont(table.font())
        self.sectionCountChanged.connect(self._fit_width)
        self._fit_width()

    def _fit_width(self, *_):
        title = self.parentWidget().horizontalHeader().fontMetrics().horizontalAdvance('序号')
        digits = self.fontMetrics().horizontalAdvance(str(max(1, self.count())))
        self.setFixedWidth(max(title, digits) + 16)

    def paintSection(self, painter, rect, logical_index):
        painter.save()
        painter.setClipRect(rect)
        painter.fillRect(rect, QColor(tokens.CARD_BG))
        painter.setFont(self.font())
        painter.setPen(QColor(tokens.TEXT_SECONDARY))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, str(logical_index + 1))
        painter.restore()


class OrdinalCorner(QLabel):
    def __init__(self, corner, header):
        super().__init__('序号', corner)
        self.setFont(header.font())
        self.setStyleSheet(f'color:{tokens.TEXT_SECONDARY};background:{tokens.CARD_BG};')
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        corner.installEventFilter(self)
        self.setGeometry(corner.rect())

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize:
            self.setGeometry(watched.rect())
        return super().eventFilter(watched, event)


def install_ordinals(table):
    old = table.verticalHeader()
    section_size, minimum = old.defaultSectionSize(), old.minimumSectionSize()
    header = OrdinalHeader(table)
    table.setVerticalHeader(header)
    header.setDefaultSectionSize(section_size)
    header.setMinimumSectionSize(minimum)
    header.show()
    table.setCornerButtonEnabled(True)
    button = table.findChild(QAbstractButton, options=Qt.FindChildOption.FindDirectChildrenOnly)
    corner = OrdinalCorner(button, table.horizontalHeader()) if button is not None else None
    if corner is not None:
        corner.show()
    return header, corner


class FrozenIdentityColumn(QObject):
    """Pin a leading identity without altering the main model or selection."""
    def __init__(self, table, column, *, delegate_factory=None, header_factory=None,
                 tooltip_factory=None, padding=None, on_click=None):
        super().__init__(table)
        self.table = table
        self.column = column
        view = self.view = TableView(table)
        view.setObjectName('frozenTableIdentity')
        view.setFrameShape(QFrame.Shape.NoFrame)
        if header_factory is not None:
            view.setHorizontalHeader(header_factory(view))
        if delegate_factory is not None:
            old_delegate = view.itemDelegate()
            view.setItemDelegate(delegate_factory(view))
            old_delegate.deleteLater()
        view.setModel(table.model())
        view.setSelectionModel(table.selectionModel())
        selection = table.selectionModel()
        selection.selectionChanged.connect(view.updateSelectedRows)
        selection.selectionChanged.connect(table.updateSelectedRows)
        view.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        view.setSelectionBehavior(table.selectionBehavior())
        view.setSelectionMode(table.selectionMode())
        view.setEditTriggers(table.editTriggers())
        view.setAlternatingRowColors(table.alternatingRowColors())
        view.setWordWrap(table.wordWrap())
        view.setFont(table.font())
        view.verticalHeader().hide()
        view.verticalHeader().setDefaultSectionSize(table.verticalHeader().defaultSectionSize())
        view.verticalHeader().setMinimumSectionSize(table.verticalHeader().minimumSectionSize())
        view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        view.setVerticalScrollMode(table.verticalScrollMode())
        self._header = table.horizontalHeader()
        heading = view.horizontalHeader()
        heading.setFont(self._header.font())
        heading.setStyleSheet(self._header.styleSheet())
        heading.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        heading.setSectionsClickable(True)
        heading.sectionClicked.connect(self._sort_heading)
        view.clicked.connect(on_click if on_click is not None else table.clicked.emit)
        view.doubleClicked.connect(table.doubleClicked.emit)
        view.activated.connect(table.activated.emit)
        sheet = f'QTableView#frozenTableIdentity {{background-color:{tokens.CARD_BG};}}'
        if padding is not None:
            view.setProperty('lineTextPadding', padding)
            sheet += f'QTableView#frozenTableIdentity::item {{padding-left:{padding}px;padding-right:{padding}px;}}'
        setCustomStyleSheet(view, sheet, sheet)
        if tooltip_factory is not None:
            self._tooltip = tooltip_factory(view)
            view.viewport().installEventFilter(self._tooltip)

        source_scroll, pinned_scroll = table.verticalScrollBar(), view.verticalScrollBar()
        source_scroll.valueChanged.connect(pinned_scroll.setValue)
        pinned_scroll.valueChanged.connect(source_scroll.setValue)
        model = table.model()
        model.modelReset.connect(self._columns_changed)
        model.layoutChanged.connect(view.updateSelectedRows)
        model.columnsInserted.connect(self._columns_changed)
        model.columnsRemoved.connect(self._columns_changed)
        self._header.sectionResized.connect(self._position)
        self._header.sectionMoved.connect(self._leading)
        self._header.sortIndicatorChanged.connect(self._sync_sort)
        table.horizontalScrollBar().rangeChanged.connect(self._position)
        source_scroll.rangeChanged.connect(self._position)
        table.installEventFilter(self)
        table.viewport().installEventFilter(self)
        self._columns_changed()
        self._sync_sort(self._header.sortIndicatorSection(), self._header.sortIndicatorOrder())

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.LayoutRequest):
            self._position()
        return False

    def _columns_changed(self, *_):
        if not isValid(self.table) or not isValid(self.view):
            return
        for index in range(self.table.model().columnCount()):
            self.view.setColumnHidden(index, index != self.column)
        self._leading()

    def _leading(self, *_):
        if not isValid(self._header):
            return
        position = self._header.visualIndex(self.column)
        if position > 0:
            self._header.moveSection(position, 0)
        self._position()

    def _position(self, *_):
        table, view = self.table, self.view
        if not isValid(table) or not isValid(view) or not isValid(self._header):
            return
        if self.column >= table.model().columnCount() or table.isColumnHidden(self.column):
            view.hide()
            return
        width = table.columnWidth(self.column)
        bounds = table.viewport().geometry()
        if not width or not bounds.width():
            view.hide()
            return
        heading_height = self._header.height()
        view.horizontalHeader().setFixedHeight(heading_height)
        view.setColumnWidth(self.column, width)
        view.setGeometry(bounds.left(), self._header.geometry().top(), min(width, bounds.width()),
                         heading_height + bounds.height())
        view.show()
        view.raise_()

    def _sort_heading(self, _column):
        if not self.table.isSortingEnabled():
            return
        descending = (self._header.sortIndicatorSection() == self.column and
                      self._header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder)
        order = Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder
        self.table.sortByColumn(self.column, order)

    def _sync_sort(self, section, order):
        header = self.view.horizontalHeader()
        header.setSortIndicator(self.column, order)
        header.setSortIndicatorShown(section == self.column and self._header.isSortIndicatorShown())
