"""Native vector viewport; the parent MapCanvas owns data and interaction."""
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPainter
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from map_frame_layers import LayerFrames


class VectorMapViewport(QOpenGLWidget):
    """Draw retained world paths without scaling a previous raster frame."""

    def __init__(self, canvas):
        super().__init__(canvas)
        self.canvas = canvas
        self._painted_stamp = None
        self._context_generation = 0
        self._gpu_renderer = None
        self._layer_frames = LayerFrames()
        # OpenGL's path engine needs a multisampled framebuffer for smooth
        # primitive edges; QPainter's hint alone does not configure one.
        surface_format = self.format()
        surface_format.setSamples(4)
        surface_format.setStencilBufferSize(8)
        surface_format.setVersion(3,3)
        self.setFormat(surface_format)
        # Qt's discard mode invalidates the buffers between composition and
        # QWidget capture. Reuse a completed view during overlay composition;
        # a changed view is always drawn from its vector geometry.
        self.setUpdateBehavior(QOpenGLWidget.UpdateBehavior.PartialUpdate)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAutoFillBackground(False)

    def initializeGL(self):
        self._context_generation += 1
        self._painted_stamp = None
        self.canvas._vector_presented_key = self.canvas._vector_presented_view = None
        self.canvas._vector_context_ready = True
        self.canvas._vector_gl_failed = False
        self.canvas._vector_gl_error = None
        self.context().aboutToBeDestroyed.connect(self._release_gpu)
        self.canvas._notify_export_availability()

    def _release_gpu(self):
        layers=getattr(self,'_layer_frames',None)
        if self._gpu_renderer is not None or layers is not None:
            self.makeCurrent()
            if self._gpu_renderer is not None:
                self._gpu_renderer.destroy()
                self._gpu_renderer=None
            if layers is not None:layers.close()
            self.doneCurrent()
        self._painted_stamp=None
        self.canvas._vector_presented_key = self.canvas._vector_presented_view = None
        self.canvas._notify_export_availability()

    def resizeGL(self, width, height):
        self._painted_stamp = None

    def paintGL(self):
        canvas = self.canvas
        if canvas._index_closed:
            return
        key, view = canvas._render_key(), (*canvas.center, canvas.zoom)
        overlay = getattr(canvas, '_simulation_data_overlay', None)
        data_stamp = overlay.native_layer_stamp() if overlay is not None else None
        stamp = (key, view, self.defaultFramebufferObject(), self._context_generation, data_stamp)
        scene = canvas._gpu_scene
        ready = (canvas._vector_key == canvas._revision and canvas._vector_prepared is not None
                 and canvas._gpu_key == canvas._revision and scene is not None)
        if ready and self._painted_stamp == stamp:
            canvas._vector_presented(key, view)
            return
        self._painted_stamp = None
        painter = QPainter(self)
        try:
            if not painter.isActive():
                raise RuntimeError('Vector map paint device is unavailable')
            base = getattr(scene,'base',scene) if ready else canvas._retained_gpu_base()
            if base is None:
                from map_canvas import MAP_BACKGROUND
                from PySide6.QtGui import QColor
                painter.fillRect(self.rect(), QColor(MAP_BACKGROUND))
                return
            if self._gpu_renderer is None:
                from map_gpu_renderer import GpuMapRenderer
                self._gpu_renderer=GpuMapRenderer()
            painter.beginNativePainting()
            try:
                layers=getattr(self,'_layer_frames',None)
                ratio = self.devicePixelRatioF()
                # QOpenGLWidget allocates its FBO with Qt's QSize rounding.
                # Match it so a fractional-DPR viewport is copied edge to edge.
                pixels = QSize(canvas.width(), canvas.height()) * ratio
                width, height = pixels.width(), pixels.height()
                target=self.defaultFramebufferObject()
                decorated=('decorated',key,view,width,height)
                retained=ready and layers is not None and layers.restore(decorated,scene,width,height,target)
                if not retained:
                    base_key=('base',id(base),view,width,height)
                    if layers is None or not layers.restore(base_key,base,width,height,target):
                        self._gpu_renderer.paint(base,canvas.center,canvas.zoom,
                                                 canvas.width(),canvas.height(),ratio)
                        if layers is not None:layers.capture(base_key,base,width,height,target)
                    if ready and base is not scene:
                        self._gpu_renderer.paint_routes(scene.routes,canvas.center,canvas.zoom,
                                                        canvas.width(),canvas.height(),ratio)
            finally:
                painter.endNativePainting()
            if not ready:
                return
            if not retained:
                canvas._paint_gpu_annotations(painter)
                if layers is not None:
                    painter.beginNativePainting()
                    try:layers.capture(decorated,scene,width,height,target)
                    finally:painter.endNativePainting()
            if data_stamp is not None:
                overlay.paint_native_layer(painter)
        except Exception as error:
            canvas._vector_paint_failed(key, view, str(error))
            return
        finally:
            painter.end()
        self._painted_stamp = stamp
        canvas._vector_presented(key, view)
