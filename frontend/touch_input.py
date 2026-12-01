"""One touchscreen owner: delayed taps, descendant scrolling and context holds.

Accepting TouchBegin prevents Qt from also synthesizing an early mouse press.
Text editors keep press/drag selection; native menus and sliders keep Qt's input path. Physical mouse,
wheel and keyboard events retain their input path. New widgets join on Polish, independent
of page layout or when a dialog/menu is constructed.
During a translated entrance, mapped mouse input keeps native controls aligned
with the visual position; the normal touch path resumes after the gesture.
"""
from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QTimer, Qt
from PySide6.QtGui import QContextMenuEvent, QEventPoint, QInputDevice, QMouseEvent, QPointingDevice, QWindow
from PySide6.QtWidgets import (QAbstractItemView, QAbstractScrollArea, QAbstractSlider, QAbstractSpinBox,
                              QApplication, QComboBox, QLineEdit, QMenu, QTextEdit,
                              QPlainTextEdit, QWidget)
from shiboken6 import isValid


def _alive(widget):
    return widget is not None and isValid(widget)


def _ancestors(widget):
    while _alive(widget):
        yield widget
        widget = widget.parentWidget()


def _native(widget, *, menu_view=False):
    from qfluentwidgets import ScrollBar
    return any(isinstance(parent, (QLineEdit, QAbstractSpinBox, QComboBox,
                                   QAbstractSlider, QTextEdit, QPlainTextEdit, ScrollBar))
               or isinstance(parent, QMenu) and not menu_view
               or parent.property('nativeTouchInput')
               for parent in _ancestors(widget))


def _menu_view(widget):
    if _alive(widget) and isinstance(widget.window(), QMenu):
        return next((parent for parent in _ancestors(widget) if isinstance(parent, QAbstractItemView)), None)
    return None


def _editor(widget):
    parents = tuple(_ancestors(widget))
    if any(isinstance(parent, QMenu) or parent.property('nativeTouchInput') for parent in parents):
        return None
    return next((parent for parent in parents
                 if isinstance(parent, (QLineEdit, QTextEdit, QPlainTextEdit))), None)


class TouchInputPolicy(QObject):
    def __init__(self, app):
        super().__init__(app)
        self._target = None
        self._device = None
        self._owned_device = None
        self._chart = self._scroll = self._inspector = None
        self._menu_list = False
        self._map = None
        self._map_points = {}
        self._editing = self._mouse_down = False
        self._motion_offset = QPointF()
        self._mode = 'idle'
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._hold)
        app.installEventFilter(self)
        for widget in app.allWidgets():
            self._enable(widget)

    @staticmethod
    def _enable(widget):
        transparent = any(parent.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                          for parent in _ancestors(widget))
        widget.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents, not transparent)

    def _reset(self):
        self._timer.stop()
        if _alive(self._target):
            self._target.destroyed.disconnect(self._target_destroyed)
        if self._mouse_down and _alive(self._target):
            # An interrupted edit/press receives a release outside its bounds,
            # avoiding a click while clearing the control's pressed state.
            self._mouse(QEvent.Type.MouseButtonRelease,
                        QPointF(self._target.mapToGlobal(QPoint(-100, -100))),
                        Qt.MouseButton.LeftButton)
        if _alive(self._chart):
            self._chart.touch_cancel()
        if _alive(self._inspector):
            self._inspector.touch_inspect_end()
        if _alive(self._map):
            self._map.touch_navigation_end()
        self._target = self._device = self._chart = self._scroll = self._inspector = None
        self._menu_list = False
        self._map = None
        self._map_points = {}
        self._mode = 'idle'
        self._editing = self._mouse_down = False
        self._motion_offset = QPointF()

    def _target_destroyed(self):
        self._reset()

    def _cancel_pending(self):
        self._timer.stop()
        self._mode = 'cancelled'
        if self._mouse_down and _alive(self._target):
            self._mouse(QEvent.Type.MouseButtonRelease,
                        QPointF(self._target.mapToGlobal(QPoint(-100, -100))),
                        Qt.MouseButton.LeftButton)
        if _alive(self._chart):
            self._chart.touch_cancel(clear_inspection=True)
        if _alive(self._inspector):
            self._inspector.touch_inspect_end()
        if _alive(self._map):
            self._map.touch_navigation_end()

    def _navigate_map(self, points):
        """Track logical coordinates; finger changes establish a fresh baseline."""
        positions = {point.id(): QPointF(point.globalPosition()) - self._motion_offset
                     for point in points}
        active = {point.id(): positions[point.id()] for point in points
                  if point.state() != QEventPoint.State.Released}
        previous = self._map_points
        if previous and previous.keys() <= positions.keys():
            ids = sorted(previous)[:2]
            before = sum((previous[i] for i in ids), QPointF()) / len(ids)
            after = sum((positions[i] for i in ids), QPointF()) / len(ids)
            if len(ids) == 2:
                old = previous[ids[1]] - previous[ids[0]]
                new = positions[ids[1]] - positions[ids[0]]
                old_length = (old.x() ** 2 + old.y() ** 2) ** .5
                new_length = (new.x() ** 2 + new.y() ** 2) ** .5
                factor = new_length / old_length if old_length and new_length else 1.
                self._map.touch_navigate(before, after, factor)
            elif (self._mode == 'map-pan'
                  or (after - self._start).manhattanLength() >= QApplication.startDragDistance()):
                self._timer.stop()
                self._mode = 'map-pan'
                self._map.touch_navigate(before, after, 1.)
        if len(active) > 1:
            self._timer.stop()
            self._mode = 'map-pan'
        # Preserve the original point until a one-finger drag passes the tap
        # threshold, so the first pan includes its complete displacement.
        if self._mode != 'pending' or active.keys() != previous.keys():
            self._map_points = active
        if self._point_id in positions:
            self._last = positions[self._point_id]

    def _mouse(self, kind, global_point, button=Qt.MouseButton.NoButton):
        target = self._target
        if not _alive(target):
            return
        local = QPointF(target.mapFromGlobal(global_point.toPoint()))
        if kind == QEvent.Type.MouseButtonPress:
            self._mouse_down = True
        elif kind == QEvent.Type.MouseButtonRelease:
            self._mouse_down = False
        buttons = Qt.MouseButton.LeftButton if self._mouse_down else Qt.MouseButton.NoButton
        event = QMouseEvent(kind, local, local, global_point, button, buttons,
                            Qt.KeyboardModifier.NoModifier,
                            Qt.MouseEventSource.MouseEventSynthesizedByApplication)
        if not self._motion_offset.isNull():
            from stats_motion import send_surface_input
            send_surface_input(target, event)
        else:
            QApplication.sendEvent(target, event)

    def _inspect(self, point):
        self._mouse(QEvent.Type.MouseMove, point)
        if _alive(self._inspector):
            self._inspector.touch_inspect(point)

    def _scroll_by(self, delta):
        """Scroll the nearest view, passing movement left at its edge to its container."""
        self._scroll_remainder += delta
        window = self._scroll.window()
        for vertical in (True, False):
            amount = self._scroll_remainder.y() if vertical else self._scroll_remainder.x()
            if not amount:
                continue
            for scroll in _ancestors(self._scroll):
                if scroll.window() != window:
                    amount = 0.
                    break
                if not isinstance(scroll, QAbstractScrollArea):
                    continue
                bar = scroll.verticalScrollBar() if vertical else scroll.horizontalScrollBar()
                edge = bar.minimum() if amount > 0. else bar.maximum()
                value = bar.value()
                if value == edge:
                    continue
                unit = self._scroll_unit(scroll, vertical)
                bar.setValue(value - int(amount / unit))
                amount -= (value - bar.value()) * unit
                if not amount or bar.value() != edge:
                    break
            else:
                amount = 0.
            if vertical:
                self._scroll_remainder.setY(amount)
            else:
                self._scroll_remainder.setX(amount)

    @staticmethod
    def _scroll_unit(scroll, vertical):
        if not isinstance(scroll, QAbstractItemView):
            return 1
        mode = scroll.verticalScrollMode() if vertical else scroll.horizontalScrollMode()
        if mode != QAbstractItemView.ScrollMode.ScrollPerItem:
            return 1
        viewport = scroll.viewport()
        point = QPoint(1, viewport.height() // 2) if vertical else QPoint(viewport.width() // 2, 1)
        index = scroll.indexAt(point)
        if not index.isValid() and scroll.model() is not None:
            index = scroll.model().index(0, 0, scroll.rootIndex())
        rect = scroll.visualRect(index)
        return max(1, rect.height() if vertical else rect.width())

    def _hold(self):
        if self._mode != 'pending' or not _alive(self._target):
            return
        self._mode = 'held'
        if self._menu_list:
            return
        target = self._target
        point = self._last.toPoint()
        if self._mouse_down:
            self._mouse(QEvent.Type.MouseButtonRelease, self._last, Qt.MouseButton.LeftButton)
        if not _alive(target):
            return
        # QWidget propagates ignored context events to its parents, just as
        # physical right-click does. No new menu or context action is invented.
        event = QContextMenuEvent(QContextMenuEvent.Reason.Mouse,
                                  target.mapFromGlobal(point), point)
        QApplication.sendEvent(target, event)

    def eventFilter(self, watched, event):
        kind = event.type()
        if (kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                     QEvent.Type.MouseButtonDblClick, QEvent.Type.MouseMove)
                and event.source() in (Qt.MouseEventSource.MouseEventSynthesizedBySystem,
                                       Qt.MouseEventSource.MouseEventSynthesizedByQt)
                and _alive(self._owned_device)
                and event.pointingDevice() == self._owned_device
                and self._owned_device.type() == QInputDevice.DeviceType.TouchScreen
                and self._owned_device.pointerType() == QPointingDevice.PointerType.Finger):
            # Windows promotes touch to a separate mouse stream, including
            # messages queued after TouchEnd. The accepted gesture already
            # owns this device; our Application mouse pair remains untouched.
            event.accept()
            return True
        if (kind == QEvent.Type.TouchBegin
                and event.device().type() == QInputDevice.DeviceType.TouchScreen):
            # Popup touch can stop at QWindow before Qt promotes it to mouse.
            # Decide ownership afresh there as well as for QWidget receivers;
            # other device types cannot revoke a touchscreen's ownership.
            self._owned_device = None
        if kind == QEvent.Type.Polish and isinstance(watched, QWidget):
            self._enable(watched)
        if kind in (QEvent.Type.ApplicationDeactivate, QEvent.Type.WindowDeactivate):
            if self._mode != 'idle':
                self._cancel_pending()
                self._reset()
        if kind == QEvent.Type.Hide and self._mode != 'idle':
            if watched in _ancestors(self._target):
                self._cancel_pending()
                self._reset()
        if kind not in (QEvent.Type.TouchBegin, QEvent.Type.TouchUpdate,
                        QEvent.Type.TouchEnd, QEvent.Type.TouchCancel):
            return False
        if event.device().type() != QInputDevice.DeviceType.TouchScreen:
            return False
        if not isinstance(watched, (QWidget, QWindow)):
            return False
        if (isinstance(watched, QWindow) and kind != QEvent.Type.TouchBegin
                and (not self._menu_list or not _alive(self._target)
                     or self._target.window().windowHandle() != watched)):
            return False
        if kind == QEvent.Type.TouchBegin:
            points = event.points()
            if not points:
                return False
            from stats_motion import take_surface_touch_transform
            motion_target, motion_offset = take_surface_touch_transform(event)
            if _alive(motion_target): watched = motion_target
            point = points[0].globalPosition() - motion_offset
            # Check the hit widget as well as receiver: ignored native touches
            # can propagate to a passive parent before Qt synthesizes its mouse.
            hit = QApplication.widgetAt(point.toPoint())
            hit_menu_view = _menu_view(hit)
            if isinstance(watched, QWindow):
                # A popup can receive touch solely at its window before Qt
                # promotes it to mouse input. Claim its item view here.
                if hit_menu_view is None or hit_menu_view.window().windowHandle() != watched:
                    return False
                watched = hit
            menu_view = hit_menu_view or _menu_view(watched)
            if any(parent.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                   for parent in _ancestors(watched)):
                return False
            editing = _editor(hit or watched) is not None
            in_menu_list = menu_view is not None
            native = _native(watched, menu_view=in_menu_list) or _native(hit, menu_view=in_menu_list)
            if not editing and native and motion_target is None:
                return False
            if self._mode != 'idle':
                self._reset()
            if in_menu_list:
                watched = hit if hit_menu_view is not None else menu_view.viewport()
            self._target, self._device = watched, event.device()
            self._menu_list = in_menu_list
            self._owned_device = event.pointingDevice()
            watched.destroyed.connect(self._target_destroyed)
            self._motion_offset = QPointF(motion_offset)
            self._editing = editing or bool(native and motion_target is not None)
            self._start = self._last = QPointF(point)
            self._scroll_remainder = QPointF()
            self._point_id = points[0].id()
            self._scroll = next((parent for parent in _ancestors(watched)
                                 if isinstance(parent, QAbstractScrollArea)), None)
            self._chart = next((parent for parent in _ancestors(watched)
                                if callable(getattr(parent, 'touch_pan', None))), None)
            self._inspector = next((parent for parent in _ancestors(watched)
                                    if callable(getattr(parent, 'touch_inspect', None))), None)
            # The transparent render child routes to the canvas itself. Actual
            # child controls keep their own tap/scroll semantics.
            self._map = watched if callable(getattr(watched, 'touch_navigate', None)) else None
            self._mode = 'pending' if len(points) == 1 else 'map-pan' if self._map else 'cancelled'
            if self._map is not None:
                self._map_points = {p.id(): QPointF(p.globalPosition()) - self._motion_offset
                                    for p in points if p.state() != QEventPoint.State.Released}
            if self._mode == 'pending':
                if not self._menu_list:
                    self._inspect(point)
                if self._editing:
                    self._mouse(QEvent.Type.MouseButtonPress, point, Qt.MouseButton.LeftButton)
                self._timer.start(QApplication.styleHints().mousePressAndHoldInterval())
        elif event.device() != self._device:
            return False
        elif kind == QEvent.Type.TouchCancel:
            self._cancel_pending()
            self._reset()
        else:
            points = event.points()
            if _alive(self._map) and self._mode not in ('cancelled', 'held'):
                self._navigate_map(points)
            elif len(points) != 1 or points[0].id() != self._point_id or not _alive(self._target):
                self._cancel_pending()
            elif self._mode != 'cancelled' and (self._mode != 'held' or self._menu_list):
                point = QPointF(points[0].globalPosition()) - self._motion_offset
                distance = point - self._start
                if self._mode in ('pending', 'held') and distance.manhattanLength() >= QApplication.startDragDistance():
                    self._timer.stop()
                    horizontal = abs(distance.x()) > abs(distance.y())
                    self._mode = ('editing' if self._editing else
                                  'chart-pan' if horizontal and _alive(self._chart)
                                  and self._chart.touch_pan(self._start, point)
                                  else 'scroll-pan')
                    if self._mode == 'scroll-pan' and _alive(self._chart):
                        self._chart.touch_cancel(clear_inspection=True)
                    if self._mode == 'scroll-pan':
                        self._last = self._start
                if self._mode == 'editing' or self._editing and self._mode == 'pending':
                    self._mouse(QEvent.Type.MouseMove, point)
                elif self._mode == 'chart-pan':
                    self._chart.touch_pan(self._start, point)
                elif self._mode == 'scroll-pan' and _alive(self._scroll):
                    delta = point - self._last
                    self._scroll_by(delta)
                elif self._mode == 'pending' and not self._menu_list:
                    self._inspect(point)
                self._last = point
            if kind == QEvent.Type.TouchEnd:
                self._timer.stop()
                if self._editing and self._mode in ('pending', 'editing'):
                    self._mouse(QEvent.Type.MouseButtonRelease, self._last, Qt.MouseButton.LeftButton)
                elif self._mode == 'pending' and _alive(self._target):
                    self._inspect(self._last)
                    self._mouse(QEvent.Type.MouseButtonPress, self._last, Qt.MouseButton.LeftButton)
                    self._mouse(QEvent.Type.MouseButtonRelease, self._last, Qt.MouseButton.LeftButton)
                self._reset()
        event.accept()
        return True


def install_touch_input(app=None):
    """Idempotent app-wide policy; theme initialization owns installation."""
    app = app or QApplication.instance()
    if app is not None and not hasattr(app, '_cimstats_touch_input'):
        policy = TouchInputPolicy(app)
        app._cimstats_touch_input = policy
    return getattr(app, '_cimstats_touch_input', None)
