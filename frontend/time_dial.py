"""Inline native clock, adapted from CIM2_Modifier's two-ring TimeDial.

Pointer track locking, angular rounding and keyboard/bounds semantics retain
the existing implementation. Styling and the editable center belong here.
"""
from __future__ import annotations
import math
import re

from PySide6.QtCore import QEvent,QPointF,QRect,QRectF,QSignalBlocker,QSize,Qt,Signal,QTimer,QVariantAnimation
from PySide6.QtGui import QColor,QFont,QFontMetrics,QKeySequence,QPainter,QPainterPath,QPen,QRegion
from PySide6.QtWidgets import QApplication,QLabel,QSizePolicy,QWidget
from qfluentwidgets import LineEdit,setCustomStyleSheet

import stats_tokens as tokens
from stats_typography import emphasis_font
from stats_motion import animations_enabled,entrance_easing
from native_pointer_surface import NativePointerSurface


class _TimePart(LineEdit):
    def __init__(self,owner,part,parent):
        super().__init__(parent);self.owner=owner;self.part=part
        self.setClearButtonEnabled(False);self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setFont(emphasis_font(22,QFont.Weight.Normal));self.setTextMargins(0,0,0,0)
        setCustomStyleSheet(self,'LineEdit { padding: 0px 6px; }','LineEdit { padding: 0px 6px; }')
        self._fresh_mouse_focus=False
        self.setAccessibleName('小时' if part=='hour' else '分钟')
        self.textEdited.connect(lambda text:owner._part_edited(part,text))
        self.returnPressed.connect(owner._commit_text)
    def paste(self):
        if self.part=='hour' and self.owner._paste_time(QApplication.clipboard().text()):return
        super().paste()
    def keyPressEvent(self,event):
        if event.matches(QKeySequence.StandardKey.Paste):self.paste();event.accept();return
        if self.part=='minute' and event.key()==Qt.Key.Key_Backspace and not self.text():
            self.owner.hour_edit.setFocus();self.owner.hour_edit.selectAll();event.accept();return
        super().keyPressEvent(event)
    def focusInEvent(self,event):
        super().focusInEvent(event);self.selectAll();self.owner._active=self.part;self.owner.update()
        self._fresh_mouse_focus=event.reason()==Qt.FocusReason.MouseFocusReason
    def mousePressEvent(self,event):
        fresh=not self.hasFocus() or self._fresh_mouse_focus;super().mousePressEvent(event)
        if fresh:self.selectAll()
        self._fresh_mouse_focus=False
    def focusOutEvent(self,event):
        super().focusOutEvent(event);QTimer.singleShot(0,self.owner._finish_input)


class _TimeReadout(QWidget):
    """Visible two-field group; text() exposes its current combined draft."""
    def __init__(self,owner):
        super().__init__(owner);self.owner=owner;self.setFont(emphasis_font(22,QFont.Weight.Normal))
    def text(self):return self.owner.hour_edit.text()+':'+self.owner.minute_edit.text()


class TimeDial(QWidget):
    """Outer 24 hours, inner 60 minutes; drag keeps its original component."""
    valueChanged=Signal(int)
    dayShifted=Signal(int)
    inputAccepted=Signal()
    inputRejected=Signal()

    def __init__(self,initial_minutes=0,minimum=0,maximum=1439,parent=None):
        super().__init__(parent)
        if not 0<=minimum<=maximum<=1439:
            raise ValueError('TimeDial bounds must be within 0..1439')
        self.minimum,self.maximum=minimum,maximum
        self._value=max(minimum,min(maximum,int(initial_minutes)))
        self._active='hour';self._dragging=False
        self._last_component=None
        self._touch_id=None;self._keyboard_active=False
        self._reveal={'hour':0.,'minute':0.};self._animations={};self._targets={'hour':0.,'minute':0.}
        self.setObjectName('timeDial')
        self.setAccessibleName('时间')
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(256,256)
        self.setMaximumSize(296,296)
        policy=QSizePolicy(QSizePolicy.Policy.Preferred,QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True);self.setSizePolicy(policy)
        self._ring_input=NativePointerSurface(self,active=lambda:self._dragging)
        self._draft_dirty=False
        self.readout=_TimeReadout(self)
        self.hour_edit=_TimePart(self,'hour',self.readout)
        self.minute_edit=_TimePart(self,'minute',self.readout)
        self.separator=QLabel(':',self.readout);self.separator.setFont(emphasis_font(20,QFont.Weight.Normal))
        self.separator.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.edit=self.hour_edit
        self.readout.setFocusProxy(self.hour_edit)
        QWidget.setTabOrder(self.hour_edit,self.minute_edit)
        self.readout.setObjectName('timeDialReadout')
        self.readout.setAccessibleName('时间')
        self._update_readout()
        self._layout_readout()

    def sizeHint(self):return QSize(296,296)
    def minimumSizeHint(self):return QSize(256,256)
    def heightForWidth(self,width):return max(256,min(296,width))
    def value(self):return self._value
    def timeText(self):return f'{self._value//60:02d}:{self._value%60:02d}'

    def setValue(self,value):
        value=max(self.minimum,min(self.maximum,int(value)))
        changed=value!=self._value
        self._value=value
        self._update_readout()
        if changed:
            self.update();self.valueChanged.emit(value)

    def _update_readout(self):
        for edit,text in ((self.hour_edit,f'{self._value//60:02d}'),(self.minute_edit,f'{self._value%60:02d}')):
            with QSignalBlocker(edit):edit.setText(text)
        self._draft_dirty=False
        self.setAccessibleDescription(self.timeText())

    def _parse_text(self):
        text=self.readout.text()
        if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',text):return None
        hour,minute=map(int,text.split(':'));value=hour*60+minute
        return value if self.minimum<=value<=self.maximum else None

    def _part_edited(self,part,text):
        self._draft_dirty=True
        if part=='hour' and re.fullmatch(r'(?:[01][0-9]|2[0-3])',text):
            self.minute_edit.setFocus();self.minute_edit.selectAll()
        elif part=='minute' and len(text)==2:
            value=self._parse_text()
            if value is not None:self.setValue(value);self.inputAccepted.emit()

    def _paste_time(self,text):
        if re.fullmatch(r'[0-9]{4}',text):text=text[:2]+':'+text[2:]
        if not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',text):return False
        hour,minute=map(int,text.split(':'));value=hour*60+minute
        if not self.minimum<=value<=self.maximum:return False
        self.setValue(value);self.inputAccepted.emit();self.minute_edit.setFocus();self.minute_edit.selectAll()
        return True

    def _finish_input(self):
        focused=QApplication.focusWidget()
        if focused is not None and (focused is self.readout or self.readout.isAncestorOf(focused)):return
        if self._draft_dirty:self._commit_text()

    def _commit_text(self):
        if not self._draft_dirty:return
        value=self._parse_text()
        if value is None:
            self._update_readout();self.inputRejected.emit()
        else:self.setValue(value);self.inputAccepted.emit()

    def _layout_readout(self):
        metrics=self.hour_edit.fontMetrics();margins=self.hour_edit.textMargins()
        field_width=max(metrics.horizontalAdvance(f'{n:02d}') for n in range(60))+margins.left()+margins.right()+16
        separator_width=self.separator.fontMetrics().horizontalAdvance(':')+2
        width=2*field_width+separator_width+6
        height=max(38,metrics.height()+10)
        self.readout.setGeometry((self.width()-width)//2,(self.height()-height)//2,width,height)
        self.hour_edit.setFixedHeight(height);self.minute_edit.setFixedHeight(height)
        self.hour_edit.setGeometry(0,0,field_width,height)
        self.separator.setGeometry(field_width+3,0,separator_width,height)
        self.minute_edit.setGeometry(field_width+separator_width+6,0,field_width,height)

    def resizeEvent(self,event):
        super().resizeEvent(event);self._layout_readout();self._layout_ring_input()

    def _geometry(self):
        return QPointF(self.width()/2,self.height()/2),min(self.width(),self.height())/2

    @staticmethod
    def _point(center,radius,value,count):
        angle=value*math.tau/count-math.pi/2
        return center+QPointF(math.cos(angle)*radius,math.sin(angle)*radius)

    @staticmethod
    def _track_scale(ring):return .875 if ring=='hour' else .62

    def _label_layout(self,ring=None):
        center,radius=self._geometry()
        rows=[]
        # Explicit rings expose complete potential geometry. At rest retain
        # primary numerals; only the operated ring fills in secondary ones.
        if ring is None:
            rings=('hour','minute');suppress=True
        else:rings=(ring,);suppress=False
        for key in rings:
            expanded=not suppress or key==self._active and self._reveal[key]>.60
            count=24 if key=='hour' else 60
            step=(1 if expanded else 2) if key=='hour' else (5 if expanded else 15)
            metrics=QFontMetrics(self._label_font(key,False));blocked=QPainterPath()
            _,handle,ink=next(row for row in self._handle_layout() if row[0]==key)
            clearance=1 if key=='hour' else 3
            blocked.addEllipse(handle,ink+clearance,ink+clearance)
            for value in range(0,count,step):
                p=self._point(center,radius*self._track_scale(key),value,count)
                text=f'{value:02d}';width=metrics.horizontalAdvance(text)+2;height=metrics.height()
                rect=QRectF(p.x()-width/2,p.y()-height/2,width,height)
                if not suppress or not blocked.intersects(rect):rows.append((key,value,rect))
        return tuple(rows)

    @staticmethod
    def _label_font(ring,selected):
        size=tokens.FONT_SIZE_BODY if ring=='hour' else tokens.FONT_SIZE_CAPTION
        return emphasis_font(size)

    @staticmethod
    def _ring_color(ring):
        color=QColor(tokens.ACCENT)
        return color if ring=='hour' else color.lighter(125)

    def _handle_layout(self):
        center,radius=self._geometry();hour,minute=divmod(self._value,60)
        return tuple((ring,self._point(center,radius*self._track_scale(ring),value,count),
                      11.25+3.75*self._reveal[ring])
                     for ring,count,value in (('hour',24,hour),('minute',60,minute)))

    def _band_width(self,ring):return 1.25+((30 if ring=='hour' else 28)-1.25)*self._reveal[ring]

    def _set_expanded(self,ring,*,animate=True):
        instant=not animate or not animations_enabled() or not self.isVisible()
        for key in ('hour','minute'):
            target=1. if ring==key else 0.
            old=self._animations.get(key)
            if self._targets[key]==target and (not instant and old is not None or old is None and self._reveal[key]==target):continue
            self._targets[key]=target
            if old is not None:old.stop();old.deleteLater();self._animations.pop(key,None)
            if instant:
                self._reveal[key]=target;self.update();continue
            animation=QVariantAnimation(self);animation.setDuration(250 if target else 167)
            animation.setEasingCurve(entrance_easing())
            animation.setStartValue(self._reveal[key]);animation.setEndValue(target)
            animation.valueChanged.connect(lambda value,k=key:self._advance_ring(k,float(value)))
            animation.finished.connect(lambda k=key,a=animation:self._finish_ring(k,a))
            self._animations[key]=animation;animation.start()

    def _advance_ring(self,ring,value):self._reveal[ring]=value;self.update()

    def _finish_ring(self,ring,animation):
        if self._animations.get(ring) is animation:
            self._animations.pop(ring,None);self._reveal[ring]=self._targets[ring];self.update()
        animation.deleteLater()

    def _layout_ring_input(self):
        self._ring_input.setGeometry(self.rect());center,radius=self._geometry();region=QRegion()
        for ring,slop in (('hour',16),('minute',16)):
            track=radius*self._track_scale(ring)
            def circle(r):return QRegion(QRect(round(center.x()-r),round(center.y()-r),round(2*r),round(2*r)),QRegion.RegionType.Ellipse)
            region=region.united(circle(track+slop).subtracted(circle(track-slop)))
        self._ring_input.setMask(region);self.readout.raise_()

    def paintEvent(self,event):
        painter=QPainter(self);painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(),QColor(tokens.SURFACE_SUBTLE))
        center,radius=self._geometry();hour,minute=divmod(self._value,60)
        for ring,count,selected in (('hour',24,hour),('minute',60,minute)):
            track=radius*self._track_scale(ring);progress=self._reveal[ring]
            color=self._ring_color(ring);color.setAlpha(28 if progress else 90)
            if not self.isEnabled():color=QColor(tokens.BORDER_STRONG)
            painter.setPen(QPen(color,self._band_width(ring)));painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(center,track,track)
            for value in range(count):
                major=value%(6 if ring=='hour' else 5)==0
                available=(self.minimum<=value*60+minute<=self.maximum if ring=='hour'
                           else self.minimum<=hour*60+value<=self.maximum)
                color=self._ring_color(ring) if major and available and self.isEnabled() else QColor(tokens.BORDER_STRONG)
                painter.setPen(QPen(color,1.5 if major else 1))
                p=self._point(center,track,value,count)
                inner=self._point(center,track-(4 if major else 2)*(1-progress),value,count)
                painter.drawLine(inner,p)
        for ring,p,_ in self._handle_layout():
            progress=self._reveal[ring];color=self._ring_color(ring)
            if not self.isEnabled():color=QColor(tokens.BORDER_STRONG)
            painter.setPen(QPen(color,1.5+.5*progress));painter.setBrush(color)
            marker=10.5+3.5*progress
            painter.drawEllipse(p,marker,marker)
        painter.save()
        for ring,value,rect in self._label_layout():
            progress=self._reveal[ring]
            primary=value%(2 if ring=='hour' else 15)==0
            painter.setOpacity(1. if primary else max(0.,min(1.,(progress-.60)/.40)))
            # Leave a same-surface break in the idle hairline under each
            # numeral; the break fades naturally into the growing blue band.
            painter.save();painter.setOpacity(1-progress)
            painter.setPen(Qt.PenStyle.NoPen);painter.setBrush(QColor(tokens.SURFACE_SUBTLE))
            painter.drawRoundedRect(rect.adjusted(-2,-1,2,1),3,3);painter.restore()
            available=(self.minimum<=value*60+minute<=self.maximum if ring=='hour'
                       else self.minimum<=hour*60+value<=self.maximum)
            painter.setFont(self._label_font(ring,False));color=self._ring_color(ring)
            if not available or not self.isEnabled():color=QColor(tokens.BORDER_STRONG)
            painter.setPen(color)
            painter.drawText(rect,Qt.AlignmentFlag.AlignCenter,f'{value:02d}')
        painter.setOpacity(1.)
        for ring,p,_ in self._handle_layout():
            painter.setFont(self._label_font(ring,True));metrics=painter.fontMetrics()
            value=hour if ring=='hour' else minute;text=f'{value:02d}'
            rect=QRectF(p.x()-metrics.horizontalAdvance(text)/2,p.y()-metrics.height()/2,
                        metrics.horizontalAdvance(text),metrics.height())
            painter.setPen(QColor(tokens.CARD_BG));painter.drawText(rect,Qt.AlignmentFlag.AlignCenter,text)
        painter.restore()

    def _step_minutes(self,delta):
        if self.minimum==0 and self.maximum==1439:
            days,value=divmod(self._value+delta,1440)
        else:
            days=0;value=max(self.minimum,min(self.maximum,self._value+delta))
        changed=value!=self._value
        self._value=value;self._update_readout();self.update()
        # The date observer sees the final time, before the time notification.
        if days:self.dayShifted.emit(days)
        if changed:self.valueChanged.emit(value)

    def _set_from_position(self,position):
        center,_=self._geometry();dx,dy=position.x()-center.x(),position.y()-center.y()
        if math.hypot(dx,dy)<10:return
        angle=(math.atan2(dy,dx)+math.pi/2)%math.tau
        count=24 if self._active=='hour' else 60
        component=int(math.floor(angle/math.tau*count+.5))%count
        if self._last_component is None or (self.minimum,self.maximum)!=(0,1439):
            hour,minute=divmod(self._value,60)
            self.setValue(component*60+minute if self._active=='hour' else hour*60+component)
        else:
            delta=component-self._last_component
            if delta>count/2:delta-=count
            elif delta<-count/2:delta+=count
            self._step_minutes(delta*(60 if self._active=='hour' else 1))
        self._last_component=component
        self.inputAccepted.emit()

    def mousePressEvent(self,event):
        if event.button()!=Qt.MouseButton.LeftButton:
            super().mousePressEvent(event);return
        ring=self._ring_at(event.position())
        if ring is not None:
            self._commit_text()
            self._last_component=None
            self._active=ring;self._keyboard_active=False
            self._dragging=True;self.setFocus(Qt.FocusReason.MouseFocusReason);self._set_expanded(ring)
            self._set_from_position(event.position());self.update();event.accept()
        else:super().mousePressEvent(event)

    def mouseMoveEvent(self,event):
        if self._dragging:self._set_from_position(event.position());event.accept()
        else:super().mouseMoveEvent(event)

    def mouseReleaseEvent(self,event):
        if event.button()==Qt.MouseButton.LeftButton and self._dragging:
            self._set_from_position(event.position());self._dragging=False;event.accept()
            self._last_component=None
            self._set_expanded(None)
        else:super().mouseReleaseEvent(event)

    def _ring_at(self,position):
        center,radius=self._geometry();distance=math.hypot(position.x()-center.x(),position.y()-center.y())
        choices=[(abs(distance-radius*self._track_scale(ring)),ring,slop) for ring,slop in (('hour',16),('minute',16))]
        delta,ring,slop=min(choices)
        return ring if delta<=slop else None

    def _cancel_interaction(self):
        self._dragging=False;self._keyboard_active=False;self._touch_id=None
        self._last_component=None
        self._set_expanded(None,animate=False)

    def _touch_event(self,event):
        kind=event.type()
        if kind not in (QEvent.Type.TouchBegin,QEvent.Type.TouchUpdate,QEvent.Type.TouchEnd,QEvent.Type.TouchCancel):return False
        if kind==QEvent.Type.TouchCancel:
            if self._touch_id is None:return False
            self._cancel_interaction();event.accept();return True
        points=event.points()
        if kind==QEvent.Type.TouchBegin:
            if len(points)!=1:return False
            ring=self._ring_at(points[0].position())
            if ring is None:return False
            self._commit_text()
            self._last_component=None
            self._touch_id=points[0].id();self._active=ring;self._dragging=True;self._keyboard_active=False
            self.setFocus(Qt.FocusReason.MouseFocusReason);self._set_expanded(ring)
        elif self._touch_id is None:return False
        if len(points)!=1 or points[0].id()!=self._touch_id:
            self._cancel_interaction();event.accept();return True
        self._set_from_position(points[0].position())
        if kind==QEvent.Type.TouchEnd:
            self._touch_id=None;self._dragging=False;self._set_expanded(None)
            self._last_component=None
        event.accept();return True

    def event(self,event):
        if hasattr(self,'_touch_id') and self._touch_event(event):return True
        if event.type()==QEvent.Type.WindowDeactivate and hasattr(self,'_reveal'):self._cancel_interaction()
        return super().event(event)

    def keyPressEvent(self,event):
        key=event.key()
        if key in (Qt.Key.Key_Left,Qt.Key.Key_Right):
            self._active='hour' if key==Qt.Key.Key_Left else 'minute';self.update()
        elif key in (Qt.Key.Key_Up,Qt.Key.Key_Down):
            self._commit_text()
            step=60 if self._active=='hour' else 1
            self._step_minutes(step if key==Qt.Key.Key_Up else -step);self.inputAccepted.emit()
        elif key==Qt.Key.Key_Home:self.setValue(self.minimum);self.inputAccepted.emit()
        elif key==Qt.Key.Key_End:self.setValue(self.maximum);self.inputAccepted.emit()
        else:super().keyPressEvent(event);return
        self._keyboard_active=True;self._set_expanded(self._active)
        event.accept()

    def focusInEvent(self,event):super().focusInEvent(event);self.update()
    def focusOutEvent(self,event):
        super().focusOutEvent(event);self._cancel_interaction();self.update()

    def hideEvent(self,event):
        self._cancel_interaction();super().hideEvent(event)
