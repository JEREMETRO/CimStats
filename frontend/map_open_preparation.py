"""One loading gate for the portable and simulation map presenters."""
from pathlib import Path


class MapOpenPreparation:
    def __init__(self,page):
        self.page=page
        self.required=False
        self.fraction=0.
        self.charts_ready=False
        self.error=None
        self._error_generation=None
        self._layout_state=None
        page.failed.connect(self._failed)

    def _failed(self,message):
        self.error=message
        self._error_generation=getattr(self.page,'_generation',None)

    def begin(self):
        page=self.page
        if self._error_generation!=getattr(page,'_generation',None):self.error=None
        self.fraction=0.;self.charts_ready=False
        self._layout_state=None
        self.required=(page.query is not None or getattr(page,'_prefetch_path',None) is not None
                       or Path(page.session.get('save_path','')).is_file())
        if self.required:page.ensure_loaded()

    def poll(self):
        if not self.required:return True
        if self.error:raise RuntimeError(self.error)
        page=self.page
        if page.query is None:return False
        source_pending=getattr(page,'map_preparation_pending',lambda:False)()
        canvas=page.canvas
        parent=page.parentWidget()
        viewport=parent.contentsRect().size() if parent is not None else page.size()
        pending=getattr(getattr(page,'dock',None),'_pending_layout',None)
        state=(id(page.query),id(canvas.snapshot),viewport,page.devicePixelRatioF(),id(pending))
        if state!=self._layout_state:
            page._prepare_hidden_layout()
            canvas.refit_if_unchanged()
            pending=getattr(getattr(page,'dock',None),'_pending_layout',None)
            self._layout_state=(id(page.query),id(canvas.snapshot),viewport,page.devicePixelRatioF(),id(pending))
        snapshot=canvas.snapshot
        if not any((snapshot.roads,snapshot.buildings,snapshot.routes,snapshot.stops)):
            self.fraction=.75 if source_pending else 1.
            return not source_pending
        self.fraction=.25 if not canvas._indexes_ready else .5 if canvas._vector_key!=canvas._revision else .75
        ready=canvas.prepare_open_frame()
        if ready and not source_pending:self.fraction=1.
        return ready and not source_pending

    def progress(self,percent,preparing):
        if preparing:return 85+round(14*(self.fraction+int(self.charts_ready))/2)
        return round(percent*.85) if percent is not None else None
