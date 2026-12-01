"""Native pointer ownership for a widget's interactive track or ring."""
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QWidget


class NativePointerSurface(QWidget):
    def __init__(self, owner, *, active, forward_wheel=False):
        super().__init__(owner)
        self._owner = owner
        self._active = active
        self._forward_wheel = forward_wheel
        self.setProperty('nativeTouchInput', True)
        self.setAttribute(Qt.WidgetAttribute.WA_AcceptTouchEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def event(self, event):
        if self._owner._touch_event(event):
            return True
        if event.type() == QEvent.Type.UngrabMouse and self._active():
            self._owner._cancel_interaction()
        return super().event(event)

    def mousePressEvent(self, event):
        self._owner.mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self._owner.mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._owner.mouseReleaseEvent(event)

    def wheelEvent(self, event):
        if self._forward_wheel:
            self._owner.wheelEvent(event)
        else:
            super().wheelEvent(event)
