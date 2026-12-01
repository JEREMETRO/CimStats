"""The portable and simulation branches run this same native layer contract."""
import time
from PySide6.QtCore import QEventLoop,QTimer,Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication,QWidget,QStackedWidget,QVBoxLayout
import pytest


def test_hidden_first_frame_and_overlay_changes_reuse_exact_base(qt_application,monkeypatch,tmp_path):
    if QApplication.platformName()!='windows':pytest.skip('Native Windows GL required')
    from map_canvas import MapCanvas
    from map_model import MapRoad,MapSnapshot
    from map_gpu_renderer import GpuMapRenderer
    from startup_bootstrap import _dispose_window
    calls=[]
    original=GpuMapRenderer.paint
    def record(self,*args,**kwargs):
        calls.append(args[0]);return original(self,*args,**kwargs)
    monkeypatch.setattr(GpuMapRenderer,'paint',record)
    host=QStackedWidget();host.addWidget(QWidget());page=QWidget();host.addWidget(page)
    canvas=MapCanvas(page);canvas.resize(400,300)
    canvas.set_options(stops=False,stop_names=False,line_numbers=False)
    road=MapRoad(1,'street','ordinary',(((0.,0.,0.),(50.,0.,30.),(100.,0.,100.)),),
                 width=12.,road_class='ordinary',lanes_a=1,lanes_b=1)
    canvas.set_snapshot(MapSnapshot(roads=(road,),source_hash='source',bounds=(0.,0.,100.,100.)))
    canvas.fit_to_map();canvas._fit_pending=False
    host.resize(600,450);host.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating);host.show()
    def settle():
        loop=QEventLoop();QTimer.singleShot(20,loop.quit);loop.exec()
    def ready():
        deadline=time.monotonic()+10
        while not canvas.prepare_open_frame() and time.monotonic()<deadline:settle()
        assert canvas.can_export(),canvas._vector_gl_error
    try:
        ready()
        assert not canvas.isVisible()
        viewport=canvas._vector_viewport
        before=viewport.grabFramebuffer()
        count=len(calls)
        assert count>0 and not viewport._layer_frames._disabled
        class Overlay:
            revision=1
            def native_layer_stamp(self):return 1,self.revision
            def paint_native_layer(self,painter):painter.fillRect(20,20,30,30,QColor('red'))
        overlay=canvas._simulation_data_overlay=Overlay()
        painted=viewport.grabFramebuffer()
        overlay.revision=2
        viewport.grabFramebuffer()
        assert len(calls)==count,'A data-only update replayed the static base'
        assert painted!=before
        canvas._simulation_data_overlay=None
        assert viewport.grabFramebuffer()==before,'Cached base pixels changed or kept an old overlay'
        canvas.set_options(stop_names=True)
        ready()
        assert len(calls)==count,'Annotation options rebuilt or repainted the static base'
        canvas.center=(canvas.center[0]+10,canvas.center[1]);canvas._changed()
        ready()
        assert len(calls)>count
        canvas._vector_viewport.grabFramebuffer().save(str(tmp_path/'shared-map-native.png'))
        assert not viewport._layer_frames._disabled
    finally:
        canvas.close();_dispose_window(host)
