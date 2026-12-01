"""Shared virtual Fluent calendar for parsing and simulation selectors."""
from math import ceil
from PySide6.QtCore import QDate,QEasingCurve,QModelIndex,QPropertyAnimation,QParallelAnimationGroup,QStringListModel,QCoreApplication,QPoint,QSize,Qt,Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QWidget,QLabel,QListView,QHBoxLayout,QStackedWidget
from qfluentwidgets import CalendarPicker
from qfluentwidgets.components.date_time.calendar_picker import CalendarView
from qfluentwidgets.components.date_time.calendar_view import CalendarViewBase,DayCalendarView,DayScrollView,DayScrollItemDelegate,MonthCalendarView,YearCalendarView
from qfluentwidgets.components.widgets.scroll_bar import SmoothScrollBar
from qfluentwidgets.common.style_sheet import StyleSheetBase,FluentStyleSheet
from qfluentwidgets.common.config import Theme
import stats_tokens as tokens


class _AvailableDayDelegate(DayScrollItemDelegate):
    def paint(self,painter,option,index):
        if not index.flags() & Qt.ItemFlag.ItemIsEnabled:
            painter.save();painter.setFont(self.font);painter.setPen(QColor(tokens.TEXT_SECONDARY))
            painter.setOpacity(.35);painter.drawText(option.rect,Qt.AlignmentFlag.AlignCenter,str(index.data() or ''))
            painter.restore();return
        super().paint(painter,option,index)


class _CalendarDays(QStringListModel):
    """Keep row/index bookkeeping in Qt; compute dates and eligibility on demand.

    Empty string rows avoid both per-day items and Python rowCount callbacks
    during Qt's full icon-grid layout. No service calculation runs in layout.
    """
    def __init__(self,first,last,parent):
        super().__init__(parent);self.first=first;self.bias=first.dayOfWeek()-1;self.length=self.bias+first.daysTo(last)+1;self.predicate=None;self.picker=None;self._predicate=None;self.cache={};self.setStringList(['']*self.length)
    def day(self,row):return self.first.addDays(row-self.bias) if self.bias<=row<self.length else None
    def data(self,index,role=Qt.DisplayRole):
        if role==Qt.SizeHintRole:return QSize(44,44)
        if role not in (Qt.DisplayRole,Qt.UserRole):return None
        day=self.day(index.row())
        if day is not None:return str(day.day()) if role==Qt.DisplayRole else day
    def allowed(self,day):
        predicate=self.picker.predicate if self.picker is not None else self.predicate
        if predicate is not self._predicate:
            self._predicate=predicate;self.cache.clear()
        if predicate is None:return True
        key=day.toJulianDay()
        if key not in self.cache:self.cache[key]=_available(predicate,day)
        return self.cache[key]
    def flags(self,index):
        day=self.day(index.row()) if index.isValid() else None
        if day is None:return Qt.NoItemFlags
        if not self.allowed(day):return Qt.NoItemFlags
        return Qt.ItemIsEnabled|Qt.ItemIsSelectable

class _VirtualDayScrollView(QListView):
    pageChanged=Signal(int)
    itemClicked=Signal(QModelIndex)
    def __init__(self,parent=None):
        super().__init__(parent);self.cols=7;self.pageRows=4;self.currentPage=0
        self.currentDate=QDate.currentDate();self.date=QDate(self.currentDate)
        self.minYear=self.currentDate.year()-100;self.maxYear=self.currentDate.year()+100
        self.delegate=DayScrollItemDelegate(0,0)
        self.setUniformItemSizes(True);self.setSpacing(0);self.setMovement(QListView.Static)
        self.setGridSize(QSize(44,44));self.setItemDelegate(self.delegate);self.setViewMode(QListView.IconMode);self.setResizeMode(QListView.Adjust)
        self.setModel(_CalendarDays(QDate(self.minYear,1,1),QDate(self.maxYear,12,31),self))
        self.vScrollBar=SmoothScrollBar(Qt.Vertical,self);self.vScrollBar.setScrollAnimation(1)
        self.vScrollBar.ani.finished.connect(self._first_finished);self.vScrollBar.setForceHidden(True)
        self.setVerticalScrollMode(QListView.ScrollPerPixel);self.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff);self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.clicked.connect(self.itemClicked);self.activated.connect(self.itemClicked)
        self.delegate.setCurrentIndex(self.model().index(self._dateToRow(self.currentDate)))
        self.vBoxLayout=QHBoxLayout(self);self.weekDayGroup=QWidget(self);self.weekDayGroup.setObjectName('weekDayGroup')
        self.weekDayLayout=QHBoxLayout(self.weekDayGroup)
        for day in ('Mo','Tu','We','Th','Fr','Sa','Su'):
            label=QLabel(QCoreApplication.translate('DayScrollView',day),self);label.setObjectName('weekDayLabel');self.weekDayLayout.addWidget(label,1,Qt.AlignHCenter)
        self.setViewportMargins(0,38,0,0);self.vBoxLayout.setAlignment(Qt.AlignTop);self.vBoxLayout.setContentsMargins(0,0,0,0)
        self.weekDayLayout.setSpacing(0);self.weekDayLayout.setContentsMargins(3,12,3,12);self.vBoxLayout.addWidget(self.weekDayGroup)
        _CalendarDayStyle().apply(self)
        self.setDate(self.date)
    def _first_finished(self):
        self.vScrollBar.setScrollAnimation(300,QEasingCurve.OutQuad);self.vScrollBar.ani.finished.disconnect(self._first_finished)
    def count(self):return self.model().rowCount()
    def item(self,row):return self.model().index(row)
    def visualItemRect(self,item):return self.visualRect(item)
    def indexFromItem(self,item):return item
    def setCurrentRow(self,row):self.setCurrentIndex(self.model().index(row))
    def scrollUp(self):self.scrollToPage(self.currentPage-1)
    def scrollDown(self):self.scrollToPage(self.currentPage+1)
    setDate=DayScrollView.setDate
    scrollToDate=DayScrollView.scrollToDate
    scrollToPage=DayScrollView.scrollToPage
    currentPageRange=DayScrollView.currentPageRange
    _pageToDate=DayScrollView._pageToDate
    _dateToRow=DayScrollView._dateToRow
    def moveCursor(self,action,modifiers):
        model=self.model()
        if model is None or (model.picker is None and model.predicate is None):
            return super().moveCursor(action,modifiers)
        action_type=self.CursorAction
        page_rows=max(1,ceil(self.viewport().height()/44))*7
        search_days=62
        current=self.currentIndex();row=current.row()
        steps={action_type.MoveLeft:-1,action_type.MoveRight:1,
               action_type.MoveUp:-7,action_type.MoveDown:7,
               action_type.MoveNext:1,action_type.MovePrevious:-1}
        step=steps.get(action)
        if step is not None:first=row+step
        elif action==action_type.MoveHome:first,step=0,1
        elif action==action_type.MoveEnd:first,step=model.rowCount()-1,-1
        elif action==action_type.MovePageUp:first,step=row-page_rows,-1
        elif action==action_type.MovePageDown:first,step=row+page_rows,1
        else:return super().moveCursor(action,modifiers)
        # Qt otherwise scans every disabled day to the end of the 201-year
        # model. Check at most two months from the keyboard destination.
        # Month/year controls retain access to distant service dates.
        for offset in range(0,search_days,abs(step)):
            index=model.index(first+(offset if step>0 else -offset))
            if index.isValid() and index.flags()&Qt.ItemIsEnabled:return index
        return current

    def wheelEvent(self,event):
        if self.vScrollBar.ani.state()!=QPropertyAnimation.Running:
            self.scrollDown() if event.angleDelta().y()<0 else self.scrollUp()
    def mousePressEvent(self,event):
        super().mousePressEvent(event)
        if event.button()==Qt.LeftButton:
            self.delegate.setPressedIndex(self.currentIndex());self.viewport().update()
    def mouseReleaseEvent(self,event):
        super().mouseReleaseEvent(event)
        self.delegate.setPressedIndex(QModelIndex());self.delegate.setSelectedIndex(self.currentIndex());self.viewport().update()

class _VirtualDayView(DayCalendarView):
    def __init__(self,parent=None):
        CalendarViewBase.__init__(self,parent);self.setScrollView(_VirtualDayScrollView(self))

class VirtualCalendarView(CalendarView):
    """Retain Fluent's popup/month/year setup with a computed day list."""
    def __init__(self,parent=None):
        QWidget.__init__(self,parent);self.hBoxLayout=QHBoxLayout(self);self.date=QDate();self._isResetEnabled=False
        self.stackedWidget=QStackedWidget(self);self.yearView=YearCalendarView(self);self.monthView=MonthCalendarView(self);self.dayView=_VirtualDayView(self)
        self.opacityAni=QPropertyAnimation(self,b'windowOpacity',self);self.slideAni=QPropertyAnimation(self,b'geometry',self);self.aniGroup=QParallelAnimationGroup(self)
        self._CalendarView__initWidget()

    def _onDayItemClicked(self,day):
        if self.dayView.scrollView.model().allowed(day):super()._onDayItemClicked(day)


class _CalendarDayStyle(StyleSheetBase):
    def content(self,theme=Theme.AUTO):
        return FluentStyleSheet.CALENDAR_PICKER.content(theme).replace('ScrollViewBase','_VirtualDayScrollView')


class VirtualCalendarPicker(CalendarPicker):
    """The existing text picker, backed by computed day rows."""
    def _showCalendarView(self):
        view=VirtualCalendarView(self.window());self._calendar=view
        view.setResetEnabled(self.isRestEnabled())
        view.resetted.connect(self.reset);view.dateChanged.connect(self._onDateChanged)
        if self.date.isValid():view.setDate(self.date)
        view.exec(self.mapToGlobal(QPoint((self.width()-view.sizeHint().width())//2,self.height())))


class ServiceCalendarPicker(CalendarPicker):
    def __init__(self,parent=None):
        super().__init__(parent);self.predicate=lambda day:True
        self.setFixedSize(36,36);self.setAccessibleName('日期')
        self.dateChanged.connect(lambda _:self.setText(''))

    def _showCalendarView(self):
        view=VirtualCalendarView(self.window());self._calendar=view
        if self.date.isValid():view.setDate(self.date)
        scroll=view.dayView.scrollView
        old=scroll.itemDelegate();delegate=_AvailableDayDelegate(old.min,old.max)
        delegate.setParent(scroll)
        delegate.font=old.font
        delegate.setCurrentIndex(old.currentIndex);delegate.setSelectedIndex(old.selectedIndex)
        delegate.setPressedIndex(old.pressedIndex)
        scroll.setItemDelegate(delegate);scroll.delegate=delegate;old.deleteLater()
        scroll.model().picker=self
        def chosen(day):
            if scroll.model().allowed(day):self.setDate(day)
        view.dateChanged.connect(chosen)
        view.exec(self.mapToGlobal(QPoint((self.width()-view.sizeHint().width())//2,self.height())))


def _python_day(day):
    return day.toPython() if day.isValid() and 1<=day.year()<=9999 else None


def _available(predicate,day):
    value=_python_day(day)
    return value is not None and bool(predicate(value))


