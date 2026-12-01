"""Context-owned, bounded, exact-view images of shared map layers."""
from collections import OrderedDict
import logging


class _GlFrames:
    def __init__(self):
        from PySide6.QtGui import QOpenGLContext
        from PySide6.QtOpenGL import QOpenGLTextureBlitter
        self.gl=QOpenGLContext.currentContext().extraFunctions()
        self.blitter=QOpenGLTextureBlitter()
        if not self.blitter.create():
            raise RuntimeError('Cannot prepare map layer compositor')

    def capture(self,width,height,target):
        from PySide6.QtOpenGL import QOpenGLFramebufferObject,QOpenGLFramebufferObjectFormat
        fmt=QOpenGLFramebufferObjectFormat()
        fmt.setSamples(0)
        frame=QOpenGLFramebufferObject(width,height,fmt)
        try:
            if not frame.isValid():raise RuntimeError('Cannot retain map layer')
            self.gl.glDisable(0x0C11)  # SCISSOR_TEST: copy the full exact viewport.
            self.gl.glBindFramebuffer(0x8CA8,target)  # READ_FRAMEBUFFER
            self.gl.glBindFramebuffer(0x8CA9,frame.handle())  # DRAW_FRAMEBUFFER
            self.gl.glBlitFramebuffer(0,0,width,height,0,0,width,height,0x4000,0x2600)
            return frame
        finally:
            self.gl.glBindFramebuffer(0x8D40,target)

    def show(self,frame,width,height,target):
        from PySide6.QtGui import QMatrix4x4
        from PySide6.QtOpenGL import QOpenGLTextureBlitter
        gl=self.gl
        gl.glBindFramebuffer(0x8D40,target)
        gl.glViewport(0,0,width,height)
        for state in (0x0B71,0x0B44,0x0C11,0x0B90,0x0BE2):gl.glDisable(state)
        gl.glColorMask(True,True,True,True)
        self.blitter.bind()
        try:
            self.blitter.blit(frame.texture(),QMatrix4x4(),QOpenGLTextureBlitter.Origin.OriginBottomLeft)
        finally:
            self.blitter.release()

    @staticmethod
    def release(frame):
        from shiboken6 import delete
        delete(frame)

    def close(self):self.blitter.destroy()


class LayerFrames:
    """Keep pixels on the GPU; owners prevent identity reuse across sources."""
    def __init__(self,*,backend=None,byte_limit=128*1024**2,max_entries=3):
        self._backend=backend
        self._frames=OrderedDict()
        self._bytes=0
        self._byte_limit=byte_limit
        self._max_entries=max_entries
        self._disabled=False

    def _engine(self):
        if self._backend is None:self._backend=_GlFrames()
        return self._backend

    def _drop(self,key):
        owner,width,height,frame=self._frames.pop(key)
        self._bytes-=width*height*4
        self._backend.release(frame)

    def _failed(self):
        logging.getLogger(__name__).warning('Map layer retention unavailable',exc_info=True)
        self.close()
        self._disabled=True

    def restore(self,key,owner,width,height,target):
        record=self._frames.get(key)
        if self._disabled or record is None or record[0] is not owner or record[1:3]!=(width,height):return False
        try:self._engine().show(record[3],width,height,target)
        except Exception:
            self._failed();return False
        self._frames.move_to_end(key)
        return True

    def capture(self,key,owner,width,height,target):
        size=width*height*4
        if self._disabled or size>self._byte_limit or width<=0 or height<=0:return False
        try:
            # Only the current decorated frame is needed; base views share LRU.
            for old in tuple(self._frames):
                if old==key or key[0]=='decorated' and old[0]=='decorated':self._drop(old)
            while self._frames and (self._bytes+size>self._byte_limit or len(self._frames)>=self._max_entries):
                self._drop(next(iter(self._frames)))
            frame=self._engine().capture(width,height,target)
            self._frames[key]=owner,width,height,frame
            self._bytes+=size
            return True
        except Exception:
            self._failed();return False

    def close(self):
        for key in tuple(self._frames):self._drop(key)
        if self._backend is not None:self._backend.close()
        self._backend=None
