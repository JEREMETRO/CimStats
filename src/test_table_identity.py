from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QTableWidgetItem
from qfluentwidgets import TableWidget

from table_identity import FrozenIdentityColumn, install_ordinals


def test_frozen_identity_shares_sorted_rows_clicks_and_selection(qt_application):
    table = TableWidget()
    table.resize(380, 280)
    table.setColumnCount(6)
    table.setRowCount(30)
    table.setHorizontalHeaderLabels(('公司','制式','线路名称','班次','客流','收入'))
    for row in range(table.rowCount()):
        for column in range(table.columnCount()):
            table.setItem(row,column,QTableWidgetItem(f'{row:02d}-{column}'))
    table.setSelectionBehavior(table.SelectionBehavior.SelectRows)
    table.setSortingEnabled(True)
    ordinal, corner = install_ordinals(table)
    clicks = []
    table.cellClicked.connect(lambda row,column: clicks.append((row,column)))
    identity = FrozenIdentityColumn(table, 2,
        on_click=lambda index: table.cellClicked.emit(index.row(),index.column()))
    table.show()
    QTest.qWait(30)
    try:
        table.horizontalScrollBar().setValue(table.horizontalScrollBar().maximum())
        table.verticalScrollBar().setValue(65)
        QTest.qWait(20)
        view = identity.view
        assert corner.isVisible() and ordinal.isVisible()
        assert view.geometry().left() == table.viewport().geometry().left()
        assert table.horizontalScrollBar().value() > 0
        assert view.verticalScrollBar().value() == table.verticalScrollBar().value() > 0
        index = view.indexAt(QPoint(35,95))
        assert index.isValid() and index.column() == 2
        QTest.mouseClick(view.viewport(),Qt.MouseButton.LeftButton,pos=QPoint(35,95))
        assert clicks == [(index.row(),2)]
        assert table.currentRow() == index.row()
        assert table.delegate.selectedRows == view.delegate.selectedRows == {index.row()}
        QTest.mouseClick(view.horizontalHeader().viewport(),Qt.MouseButton.LeftButton,pos=QPoint(30,10))
        assert table.horizontalHeader().sortIndicatorSection() == 2
    finally:
        table.close()
        table.deleteLater()
        qt_application.processEvents()
