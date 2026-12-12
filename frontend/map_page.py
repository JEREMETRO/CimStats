"""Map page using the existing application shell and Fluent component language."""
from __future__ import annotations

import json
import time
from pathlib import Path
from copy import deepcopy
from dataclasses import dataclass
from PySide6.QtCore import QThread, Signal, Slot, Qt, QEvent, QTimer, QRectF, QVariantAnimation, QEasingCurve
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QListWidgetItem, QStackedWidget
from qfluentwidgets import SearchLineEdit, TransparentToolButton, PushButton, FluentIcon, ListWidget, setCustomStyleSheet, IndeterminateProgressBar, Pivot
import stats_tokens as tokens
from stats_typography import ui_font
from stats_controls import configure_navigation_pivot
from map_canvas import MapCanvas, ROAD_STYLES, MapSearchResult
from map_icon import MAP_ICON
from map_panels import MapPanelSet
from map_planning_ui import PlanningController
from map_docking import MapDockHost
from map_model import MapSnapshot, road_display_level
from map_query import MapQuery, stats_from_session, stats_input_from_session
from map_presets import PresetStore, PRESETS, valid_view
from map_visibility import route_has_geometry


def _json(value):
    return json.dumps(value, ensure_ascii=False, default=lambda v: sorted(v, key=str) if isinstance(v, set) else str(v))


@dataclass(frozen=True, slots=True)
class _SaveSearchResult(MapSearchResult):
    save_token: tuple[str, int]
    selectable: bool = True


class MapWorker(QThread):
    completed = Signal(int, object)
    failed = Signal(int, str)

    def __init__(self, generation, source, cache, parent=None):
        super().__init__(parent)
        self.generation, self.source, self.cache = generation, source, cache
        self.managed_root = None

    def run(self):
        from app_paths import retain_map_snapshots
        from map_geometry import MapGeometryService, MapCancelled
        from map_snapshot_store import load_snapshot
        from background_work import CooperativeCancellation
        cancelled = CooperativeCancellation(self.isInterruptionRequested)

        try:
            options = {'cache_dir': self.cache}
            if self.managed_root is not None:
                options['managed_root'] = self.managed_root
            snapshot = load_snapshot(MapGeometryService(**options), self.source, self.cache, cancelled)
            retain_map_snapshots(self.cache, snapshot)
            if not self.isInterruptionRequested():
                self.completed.emit(self.generation, snapshot)
        except MapCancelled:
            pass
        except Exception as error:
            if not self.isInterruptionRequested():
                self.failed.emit(self.generation, str(error))


class _MapStatsWorker(QThread):
    completed=Signal(int,object,object,object,float)
    failed=Signal(int,object,str)

    def __init__(self,generation,token,snapshot,session,parent=None):
        super().__init__(parent)
        self.generation,self.token,self.snapshot,self.session=generation,token,snapshot,session

    def run(self):
        started=time.perf_counter()
        try:
            if self.isInterruptionRequested():return
            from background_work import CooperativeCancellation
            stats=stats_from_session(self.session,self.snapshot.routes,
                                    cancelled=CooperativeCancellation(self.isInterruptionRequested))
            if not self.isInterruptionRequested():
                self.completed.emit(self.generation,self.token,self.snapshot,stats,time.perf_counter()-started)
        except Exception as error:
            if not self.isInterruptionRequested():self.failed.emit(self.generation,self.token,str(error))


class _MapLegendFooter(QWidget):
    """Reserve a separate strip and reuse the canvas's legend renderer."""
    def __init__(self,canvas,parent):
        super().__init__(parent);self.canvas=canvas
        self.setAccessibleName('地图图例')

    def paintEvent(self,event):
        painter=QPainter(self)
        try:self.canvas.paint_legend_strip(painter,QRectF(self.rect()))
        finally:painter.end()


class _MapSurface(QWidget):
    def __init__(self, canvas, parent=None, search=None, focus=None, defer_search=None):
        super().__init__(parent)
        self._layout_ready=False
        self.canvas = canvas
        self._search_provider = search or canvas.search
        self._focus_provider = focus or canvas.focus_result
        self._defer_search = defer_search
        self._compact_search = True
        self._search_animation = None
        self._search_progress = 0.
        self._search_target_expanded = False
        self._search_leave_timer = QTimer(self)
        self._search_leave_timer.setSingleShot(True)
        self._search_leave_timer.setInterval(120)
        self._search_leave_timer.timeout.connect(self._collapse_search_if_idle)
        canvas.setParent(self)
        self.loading = IndeterminateProgressBar(self)
        self.loading.setAccessibleName('正在加载地图')
        self.loading.stop()
        self.loading.hide()
        self.search = SearchLineEdit(self)
        self.search.setPlaceholderText('搜索单条线路')
        self.search.setAccessibleName('搜索单条线路')
        self.search.setFixedHeight(36)
        self.search.setObjectName("mapSearchInput")
        setCustomStyleSheet(self.search, f'SearchLineEdit#mapSearchInput, SearchLineEdit#mapSearchInput:hover, SearchLineEdit#mapSearchInput:focus, SearchLineEdit#mapSearchInput:disabled {{ background: {tokens.CARD_BG}; color: {tokens.TEXT_PRIMARY}; }}', f'SearchLineEdit#mapSearchInput, SearchLineEdit#mapSearchInput:hover, SearchLineEdit#mapSearchInput:focus, SearchLineEdit#mapSearchInput:disabled {{ background: {tokens.CARD_BG}; color: {tokens.TEXT_PRIMARY}; }}')
        self.results = ListWidget(self)
        self.results.setObjectName('mapSearchResults')
        result_style=f'ListWidget#mapSearchResults {{ background:{tokens.CARD_BG}; color:{tokens.TEXT_PRIMARY}; border:1px solid {tokens.BORDER}; border-radius:{tokens.RADIUS_CONTROL}px; }}'
        setCustomStyleSheet(self.results,result_style,result_style)
        self.results.setFont(ui_font(tokens.FONT_SIZE_BODY))
        self.results.hide()
        self.search_button = TransparentToolButton(FluentIcon.SEARCH, self)
        self.search_button.setFixedSize(36,36)
        self.search_button.setAccessibleName('搜索单条线路')
        self.search_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.search_button.setStyleSheet(f'background:{tokens.CARD_BG};border-radius:6px;')
        self.search_button.hide()
        self.search_button.clicked.connect(self._activate_search)
        self._search_widgets=(self.search_button,self.search,self.results,
                              *self.search.findChildren(QWidget),*self.results.findChildren(QWidget))
        for widget in self._search_widgets:
            widget.installEventFilter(self)
        self.search.searchSignal.connect(self._submit_search)
        self.search.returnPressed.connect(self._submit_search)
        self.search.clearSignal.connect(self._clear_search)
        self.results.itemClicked.connect(self._focus)
        self.results.itemActivated.connect(self._focus)
        self.controls = QWidget(self)
        column = QVBoxLayout(self.controls)
        column.setContentsMargins(0,0,0,0)
        column.setSpacing(2)
        for icon, name, callback in ((FluentIcon.ADD,'放大',canvas.zoom_in),
                                     (FluentIcon.REMOVE,'缩小',canvas.zoom_out),
                                     (FluentIcon.HOME,'复位视图',canvas.reset_view)):
            button = TransparentToolButton(icon,self.controls)
            button.setFixedSize(34,34)
            button.setAccessibleName(name)
            button.clicked.connect(callback)
            column.addWidget(button)
        self.controls.setStyleSheet(f'background:{tokens.CARD_BG};border-radius:6px;')
        self.legend_strip=_MapLegendFooter(canvas,self)
        canvas.legend_changed.connect(self._legend_changed)
        self._layout_ready=True
        canvas.set_options(legend_external=True)
        self.relayout()
        self._collapse_search()

    def resizeEvent(self,event):
        super().resizeEvent(event)
        self.relayout()

    def hideEvent(self,event):
        self._search_leave_timer.stop()
        self._finish_search_transition()
        super().hideEvent(event)

    def event(self,event):
        result=super().event(event)
        if (event.type() in (QEvent.Type.DevicePixelRatioChange,QEvent.Type.FontChange,QEvent.Type.StyleChange)
                and getattr(self,'_layout_ready',False)):
            self.relayout()
        return result

    def _legend_changed(self):
        self.relayout();self.legend_strip.update()

    def relayout(self):
        strip_height=self.canvas.legend_strip_height(self.width())
        plot_height=max(0,self.height()-strip_height)
        self.canvas.setGeometry(0,0,self.width(),plot_height)
        planning_overlay = getattr(self.canvas, '_planning_overlay', None)
        if planning_overlay is not None:
            planning_overlay.setGeometry(self.canvas.geometry())
        self.legend_strip.setGeometry(0,plot_height,self.width(),strip_height)
        self.legend_strip.setVisible(strip_height>0)
        self.loading.setGeometry(0,0,self.width(),min(4,plot_height))
        self.loading.raise_()
        self._layout_search()
        self.results.setGeometry(14,54,min(320,max(150,self.width()-75)),min(250,max(0,plot_height-130)))
        self.controls.setGeometry(max(0,self.width()-48),max(0,plot_height-130),34,min(106,plot_height))

    def _layout_search(self):
        # Only the input changes size during motion. The map and result list
        # retain their geometry, avoiding map frame preparation on every tick.
        full_width=min(320,max(150,self.width()-75))
        width=round(36+(full_width-36)*self._search_progress)
        self.search.setGeometry(14,14,width,36)
        self.search_button.setGeometry(14,14,36,36)

    def _finish_search_transition(self):
        animation=self._search_animation
        self._search_animation=None
        if animation is not None:
            animation.stop()
            animation.deleteLater()
        self._search_progress=1. if self._search_target_expanded else 0.
        self._layout_search()
        self.search.setVisible(self._search_target_expanded)
        self.search_button.setVisible(not self._search_target_expanded)
        (self.search if self._search_target_expanded else self.search_button).raise_()

    def _set_search_expanded(self,expanded,*,animate=True):
        from stats_motion import animations_enabled
        expanded=bool(expanded)
        if expanded==self._search_target_expanded and animate and self._search_animation is not None:
            return
        self._search_target_expanded=expanded
        if self._search_animation is not None:
            self._search_animation.stop()
            self._search_animation.deleteLater()
            self._search_animation=None
        target=1. if expanded else 0.
        if not animate or not self.isVisible() or not animations_enabled() or self._search_progress==target:
            self._finish_search_transition()
            return
        self.search_button.hide()
        self.search.show()
        self.search.raise_()
        animation=QVariantAnimation(self)
        self._search_animation=animation
        animation.setStartValue(self._search_progress)
        animation.setEndValue(target)
        animation.setDuration(250 if expanded else 167)
        animation.setEasingCurve(QEasingCurve.Type.OutCubic if expanded else QEasingCurve.Type.InCubic)
        animation.valueChanged.connect(self._search_motion_step)
        animation.finished.connect(self._finish_search_transition)
        animation.start()

    def _search_motion_step(self,value):
        self._search_progress=float(value)
        self._layout_search()

    def set_compact_search(self, active):
        active=bool(active)
        if active==self._compact_search:return
        self._compact_search=active
        if active:self._collapse_search()
        else:self._expand_search()

    def _expand_search(self):
        self._search_leave_timer.stop()
        self._set_search_expanded(True)

    def _activate_search(self):
        self._expand_search()
        self.search.setFocus()

    def _collapse_search(self,*,animate=False):
        if not self._compact_search:return
        self._search_leave_timer.stop()
        self.search.clearFocus()
        self.results.clearFocus()
        self.results.hide()
        self._set_search_expanded(False,animate=animate)

    def _collapse_search_if_idle(self):
        focus=QApplication.focusWidget()
        if any(widget.isVisible() and (widget is focus or widget.isAncestorOf(focus) or widget.underMouse())
               for widget in self._search_widgets):
            return
        self._collapse_search(animate=True)

    def eventFilter(self, watched, event):
        if watched in getattr(self,'_search_widgets',()):
            if event.type() in (QEvent.Type.Enter,QEvent.Type.FocusIn):
                self._search_leave_timer.stop()
                if watched is self.search_button and event.type()==QEvent.Type.Enter:self._expand_search()
            elif event.type() in (QEvent.Type.Leave,QEvent.Type.FocusOut):
                self._search_leave_timer.start()
        return super().eventFilter(watched,event)

    def _search(self,*_):
        self._expand_search()
        self.results.clear()
        for result in self._search_provider(self.search.text()):
            item=QListWidgetItem(result.label)
            item.setData(Qt.ItemDataRole.UserRole,result)
            if not getattr(result,'selectable',True):
                item.setData(Qt.ItemDataRole.AccessibleDescriptionRole,'无地图路径')
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEnabled & ~Qt.ItemFlag.ItemIsSelectable)
            self.results.addItem(item)
        self.results.setVisible(bool(self.results.count()))
        self.results.raise_()

    def _clear_search(self):
        self.results.clear()
        self.results.hide()
        if self._defer_search is not None:self._defer_search('')

    def _submit_search(self,*_):
        text=self.search.text().strip()
        if not text:
            self._clear_search()
            return
        if self._defer_search is not None and self._defer_search(text):
            self.results.clear()
            self.results.hide()
            return
        self._search()
        if self.results.count()==1 and self.results.item(0).flags() & Qt.ItemFlag.ItemIsEnabled:
            self._focus(self.results.item(0))
        elif self.results.count():
            for index in range(self.results.count()):
                if self.results.item(index).flags() & Qt.ItemFlag.ItemIsEnabled:
                    self.results.setCurrentRow(index)
                    self.results.setFocus()
                    break

    def set_loading(self, active):
        if active:
            self.loading.start()
            self.loading.show()
            self.loading.raise_()
        else:
            self.loading.stop()
            self.loading.hide()

    def _focus(self,item):
        if item is None or not item.flags() & Qt.ItemFlag.ItemIsEnabled:return
        self._focus_provider(item.data(Qt.ItemDataRole.UserRole))
        self.results.hide()
        self._collapse_search()


class MapPage(QWidget):
    ready = Signal()
    failed = Signal(str)
    route_details_requested = Signal(object, object)
    statistics_preparation_started=Signal()
    statistics_preparation_finished=Signal(object)
    export_context_changed=Signal()

    def __init__(self, settings, parent=None, cache_dir=None):
        super().__init__(parent)
        self.settings=settings
        self.cache_dir=Path(cache_dir) if cache_dir is not None else None
        self.session={}
        self.query=None
        self.result=None
        self._generation=0
        self._session_generation=0
        self._pending_route=None
        self._pending_search=None
        self._switching=True
        self._snapshot=None
        self._panel_catalogs={}
        self._presentation_source=None
        self._presentation_stats=None
        self._presentation_companies=None
        self._presentation_routes=()
        self._planning_options=None
        self._awaiting_frame=False
        self._panel_presentation=None
        self._prefetch_path=None
        self._prefetch_snapshot=None
        self._prefetch_error=None
        self.workers=[]
        self._route_export_dialog=None
        self._stats_worker=None
        self._requested=False
        self.setMinimumWidth(0)
        layout=QVBoxLayout(self)
        layout.setContentsMargins(0,0,0,8)
        layout.setSpacing(0)
        self.canvas=MapCanvas()
        if self.cache_dir is not None and self.cache_dir.name == 'map-snapshots':
            self.canvas._runtime_scene_cache = self.cache_dir.parent / 'map-render'
        if hasattr(self.canvas, 'frame_ready'):
            self.canvas.frame_ready.connect(self._frame_ready)
        if hasattr(self.canvas, 'render_failed'):
            self.canvas.render_failed.connect(self._render_failed)
        self.surface=_MapSurface(self.canvas, search=self.search, focus=self._focus_search, defer_search=self._defer_search)
        self.planning=PlanningController(self)
        building_clicked=getattr(self.canvas,'buildingClicked',None)
        if building_clicked is not None:building_clicked.connect(self.show_building)
        self.panel_set=MapPanelSet(self)
        self._network_defaults=self.panel_set.state()
        for key in ('manual_line_ids','company_ids','modes','layer_modes','road_levels','building_classes','building_uses','profit_statuses'):
            self._network_defaults[key]=None
        self.presets=PresetStore(settings,self._network_defaults)
        self._view_save_timer=QTimer(self)
        self._view_save_timer.setSingleShot(True)
        self._view_save_timer.setInterval(300)
        self._view_save_timer.timeout.connect(self._flush_view_save)
        self.preset='network'
        self.dock=MapDockHost(self.surface,self.panel_set.panels,self)
        self.docks={'network':self.dock}
        self._placeholders={'network':QWidget(self)}
        self.dock_stack=QStackedWidget(self)
        self.dock_stack.addWidget(self.dock)
        self.preset_pivot=Pivot(self)
        for key,title in [('single','单线'),('network','线网'),('planning','规划')]:
            self.preset_pivot.addItem(key,title)
        configure_navigation_pivot(self.preset_pivot,{
            'single':FluentIcon.BUS,'network':MAP_ICON,'planning':FluentIcon.EDIT})
        self.preset_pivot.setCurrentItem('network')
        self.preset_pivot.currentItemChanged.connect(self.set_preset)
        layout.addWidget(self.preset_pivot)
        layout.addWidget(self.dock_stack,1)
        footer=QHBoxLayout()
        footer.setContentsMargins(12,3,6,0)
        self.status=QLabel()
        self.status.setFont(ui_font(tokens.FONT_SIZE_CAPTION))
        self.status.setStyleSheet(f'color:{tokens.TEXT_SECONDARY};background:transparent;')
        footer.addWidget(self.status,1)
        self.reset_layout=PushButton('恢复默认布局',self)
        self.reset_layout.setFixedHeight(28)
        self.reset_layout.clicked.connect(lambda:self.dock.reset_layout())
        footer.addWidget(self.reset_layout)
        layout.addLayout(footer)
        self.panel_set.stateChanged.connect(self.apply_state)
        self.dock.layoutChanged.connect(lambda state:self._save_layout('network',state))
        self.canvas.view_changed.connect(self._save_view)
        saved=self.presets.state('network')['layout']
        if saved:self.dock.restore_layout(saved)
        self._switching=False
        self.set_preset(self.presets.current)

    @property
    def save_token(self):
        return (str(self.session.get('save_key') or self.session.get('session_key') or ''),
                self._session_generation)

    def _save_layout(self,preset,state):
        if not self._switching:
            self.presets.update(preset,layout=state)
            if preset=='network':self.settings.setValue('map/layout',_json(state))

    def _save_view(self,x,z,zoom):
        if not self._switching and self.query is not None:
            self.presets.update(self.preset,view=[x,z,zoom],persist=False)
            self._view_save_timer.start()

    def _flush_view_save(self):
        self._view_save_timer.stop()
        self.presets.flush()

    def _ensure_dock(self,preset):
        if preset in self.docks:return self.docks[preset]
        from map_preset_panels import SingleLinePanel, PlanningPanel
        if preset=='single':
            from map_preset_panels import SingleLineListPanel
            self.single_list_panel=SingleLineListPanel(self)
            self.single_list_panel.routeSelected.connect(lambda identity:self.show_route(identity,self.save_token))
            self.single_panel=SingleLinePanel(self)
            self.single_panel.routeSelected.connect(lambda identity:self.show_route(identity,self.save_token))
            self.single_panel.detailRequested.connect(
                lambda identity: self.route_details_requested.emit(identity, self.save_token))
            self.single_panel.directionChanged.connect(lambda value:self._preset_changed('single',direction=value))
            self.single_panel.deadheadChanged.connect(lambda value:self._preset_changed('single',deadhead=value))
            panels={'lines':self.single_list_panel,'single':self.single_panel}
        else:
            self.planning_panel=PlanningPanel(self)
            self.planning_panel.set_popup_host(self.surface)
            self.planning.bind_panel(self.planning_panel)
            self.planning_panel.selectionChanged.connect(lambda value:self._preset_changed('planning',selected_ids=set(value)))
            self.planning_panel.buildingViewChanged.connect(lambda value:self._preset_changed('planning',building_view=value))
            self.planning_panel.buildingClassesChanged.connect(lambda value:self._preset_changed('planning',building_classes=set(value)))
            self.planning_panel.buildingEmphasisChanged.connect(lambda value:self._preset_changed('planning',building_emphasis=value))
            panels={'planning':self.planning_panel}
        placeholder=QWidget(self)
        self._placeholders[preset]=placeholder
        host=MapDockHost(placeholder,panels,self)
        self.docks[preset]=host
        self.dock_stack.addWidget(host)
        host.layoutChanged.connect(lambda state,key=preset:self._save_layout(key,state))
        saved=self.presets.state(preset)['layout']
        if saved:host.restore_layout(saved)
        elif preset=='single' and self.presets.state('single')['query']['route_id'] is not None:
            host.activate_panel('single')
        return host

    def set_preset(self,preset):
        if preset not in PRESETS:raise ValueError('Unknown map preset: '+str(preset))
        if preset==self.preset:return
        self._flush_view_save()
        if self.query is not None:
            self.presets.update(self.preset,view=[*self.canvas.center,self.canvas.zoom])
        host=self._ensure_dock(preset)
        self._switching=True
        try:
            if hasattr(self,'planning_panel') and hasattr(self.planning_panel,'building_menu'):
                menu=self.planning_panel.building_menu
                if menu is not None:menu.hide()
            self.dock.set_content(self._placeholders[self.preset])
            self.preset=preset
            self.planning.set_active(preset=='planning')
            self.dock=host
            host.set_content(self.surface)
            self.dock_stack.setCurrentWidget(host)
            self.preset_pivot.blockSignals(True)
            self.preset_pivot.setCurrentItem(preset)
            self.preset_pivot.blockSignals(False)
            self.presets.activate(preset)
            self.surface.search.setPlaceholderText('搜索单条线路')
            self.surface.search.setAccessibleName(self.surface.search.placeholderText())
            self.surface.results.hide()
            self.surface.set_compact_search(True)
            self._sync_preset_panels()
            if self.query is not None:
                self._apply_current()
                self._restore_view()
                self._wait_for_current_frame()
        finally:self._switching=False
        self.export_context_changed.emit()

    def _restore_view(self):
        view=valid_view(self.presets.state(self.preset)['view'])
        if view is not None:
            self.canvas.center=tuple(view[:2])
            self.canvas.zoom=view[2]
            self.canvas._changed()
        else:self.canvas.fit_to_map()
        self.canvas._fit_pending=False

    def _preset_changed(self,preset,**values):
        self.presets.update(preset,query=values)
        if self.query is not None and self.preset==preset:self._apply_current()

    def _sync_preset_panels(self):
        if self.query is None:self.panel_set.set_result_count(0)
        routes=self._presentation_catalog()
        if hasattr(self,'single_list_panel'):
            state=self.presets.state('single')['query']
            if self._panel_catalogs.get('lines') is not routes:
                self.single_list_panel.set_routes(routes)
                self._panel_catalogs['lines']=routes
            self.single_list_panel.set_state({'selected_route_id':state['route_id']})
            if state['route_id'] is None and self._pending_route is None:
                self.docks['single'].activate_panel('lines')
        if hasattr(self,'single_panel'):
            state=self.presets.state('single')['query']
            if self._panel_catalogs.get('single') is not routes:
                self.single_panel.set_routes(routes)
                self._panel_catalogs['single']=routes
            self.single_panel.set_state(dict(state,selected_route_id=state['route_id']))
            if self.query is None:self.single_panel.set_route(None,None,None,None)
        if hasattr(self,'planning_panel'):
            state=self.presets.state('planning')['query']
            self.planning_panel.set_state(state)
            if self._panel_catalogs.get('planning') is not routes:
                self.planning_panel.set_routes(routes,state['selected_ids'])
                self._panel_catalogs['planning']=routes
            if self.query is not None and self._planning_options is not self._panel_options:
                self.planning_panel.set_options(self._panel_options)
                self._planning_options=self._panel_options

    def _current_state(self,preset=None):
        preset=preset or self.preset
        if preset=='network':return self.panel_set.state()
        state=deepcopy(self._network_defaults)
        own=self.presets.state(preset)['query']
        if preset=='single':
            state.update(manual_line_ids=[] if own['route_id'] is None else [own['route_id']],
                         direction=own['direction'],deadhead=own['deadhead'],distinguish_directions=True)
        else:
            state.update(manual_line_ids=own['selected_ids'],building_view=own['building_view'],
                         building_classes=own['building_classes'],building_emphasis=own['building_emphasis'])
        return state

    def _prepare_preset_base(self,preset,query,*,cache_only=False):
        if preset==self.preset:return
        state=self._current_state(preset)
        result=query.select(state)
        options=dict(self.canvas.options)
        options.update((key,value) for key,value in state.items() if key in options)
        options.update(building_colors=result.building_colors,building_classes=None,building_uses=None)
        self.canvas.prepare_background_base(result.snapshot,options,cache_only=cache_only)

    def _presentation_catalog(self):
        """One save-local catalog for every search, independent of map filters."""
        from report_model import display_company
        routes=self.query.snapshot.routes if self.query is not None else ()
        companies={str(row['公司标识']):display_company(row.get('公司名称',''))
                   for row in self.session.get('companies',()) if row.get('公司标识') is not None}
        names=tuple(sorted(companies.items()))
        stats=self.query.stats if self.query is not None else None
        if (self._presentation_source is routes and self._presentation_companies==names
                and self._presentation_stats is stats):
            return self._presentation_routes
        self._presentation_source=routes
        self._presentation_stats=stats
        self._presentation_companies=names
        self._presentation_routes=tuple(dict(id=route.id,name=route.name,
            search_name=route.name,number=route.number,
            company_id=route.company_id,company_name=display_company(companies.get(str(route.company_id),route.company_name)),
            mode=route.mode,selectable=route_has_geometry(route),
            passengers=getattr(self.query.stats.get(route.id),'passengers',None),
            opened_at=getattr(self.query.stats.get(route.id),'opened_at',None),
            scheduled_departures=getattr(self.query.stats.get(route.id),'scheduled_departures',None)) for route in routes)
        for route in self._presentation_routes:route['display_label']=self.query.line_labels[route['id']]
        return self._presentation_routes

    def search(self,text):
        if self.query is None:return []
        from line_search import line_matches_search
        needle=str(text).strip().casefold()
        if not needle:return []
        results=[]
        for route in self._presentation_catalog():
            identity=route['display_label']
            if not line_matches_search(text,route):continue
            results.append(_SaveSearchResult('route',route['id'],identity,self.query.snapshot.bounds,
                                            self.save_token,route['selectable']))
        return results

    def _search_token(self):
        # Statistics handoff changes save_token but continues this exact prefetch.
        # Its source and worker generation remain stable until cancellation.
        if self._prefetch_path is not None:
            return ('prefetch',str(self._prefetch_path),self._generation)
        return ('session',*self.save_token)

    def _defer_search(self,text):
        self._pending_search=(self._search_token(),text) if text and self.query is None else None
        return self._pending_search is not None

    def _consume_pending_search(self):
        pending=self._pending_search
        self._pending_search=None
        if pending is None:return
        token,text=pending
        if token==self._search_token() and text==self.surface.search.text().strip():
            self.surface._submit_search()

    def _focus_search(self,result):
        if getattr(result,'save_token',self.save_token)!=self.save_token:return False
        if result.kind=='route':
            return self.show_route(result.id,self.save_token)
        return self.canvas.focus_result(result)

    def show_route(self,route_id,save_key=None):
        if save_key is not None:
            if isinstance(save_key,(tuple,list)):
                if tuple(save_key)!=self.save_token:return False
            elif str(save_key)!=self.save_token[0]:return False
        try:route_id=int(route_id)
        except (TypeError,ValueError):return False
        if self.query is not None and not route_has_geometry(next(
                (r for r in self.query.snapshot.routes if r.id==route_id),None)):return False
        if (self.query is not None and self.preset=='single'
                and self.presets.state('single')['query']['route_id']==route_id):
            self.docks['single'].activate_panel('single')
            return True
        self._pending_route=(self.save_token,route_id)
        self.set_preset('single')
        self.docks['single'].activate_panel('single')
        if self.query is not None:self._consume_pending_route()
        else:self.ensure_loaded()
        return True

    def _consume_pending_route(self):
        if self._pending_route is None or self.query is None:return
        token,identity=self._pending_route
        self._pending_route=None
        if token!=self.save_token:return
        route=next((r for r in self.query.snapshot.routes if r.id==identity),None)
        if not route_has_geometry(route):return
        self.presets.update('single',query={'route_id':identity})
        if self.preset=='single':
            self._sync_preset_panels()
            self._apply_current()
            self.canvas.focus_result(MapSearchResult('route',identity,'',self.query.snapshot.bounds))

    def show_building(self,building_id,global_pos):
        if self.preset!='planning' or self._snapshot is None:return False
        building=self.planning.building(building_id)
        if building is None:return False
        source=getattr(building,'service_lines',None)
        known=bool(source is not None and source.known)
        catalog=self._presentation_catalog()
        if getattr(self,'_building_menu_catalog',None) is not catalog:
            self._building_menu_catalog=catalog
            self._building_menu_routes={route['id']:route for route in catalog}
        route_by_id=self._building_menu_routes
        ids=tuple(dict.fromkeys(source.route_ids)) if known else ()
        candidates=[route_by_id[identity] for identity in ids if identity in route_by_id] if known else None
        unresolved=tuple(getattr(source,'unresolved_refs',()))+tuple(identity for identity in ids if identity not in route_by_id)
        self.planning_panel.open_building_menu(building,candidates,
            self.presets.state('planning')['query']['selected_ids'],global_pos,
            source_known=known,unresolved_refs=unresolved,planning_available=self.planning.available,
            building_name=self.planning.building_name(building_id))
        return True

    def _close_building_menu(self):
        if hasattr(self,'planning_panel') and self.planning_panel.building_menu is not None:
            self.planning_panel.building_menu.hide()

    def set_session(self, session):
        self._flush_view_save()
        self.canvas.cancel_base_preparation()
        self.planning.set_session(session or {})
        if self._route_export_dialog is not None:
            self._route_export_dialog.reject()
        self._close_building_menu()
        if self._stats_worker is not None:self._stats_worker.requestInterruption()
        self._stats_worker=None
        self.surface.results.clear()
        self.surface.results.hide()
        self._session_generation+=1
        self._pending_route=None
        self._switching=True
        source=Path(session.get('save_path','')) if session else None
        attached=bool(source and self._prefetch_path == source)
        if not attached:self.surface._collapse_search()
        if not attached:
            self.canvas.cancel_static_indexes()
            self.canvas.cancel_static_gpu_base()
            self._generation+=1
            for worker in self.workers:worker.requestInterruption()
            self._prefetch_path=None
            self._prefetch_snapshot=None
            self._prefetch_error=None
        self.session=session or {}
        self._snapshot=None
        self.query=None
        self.result=None
        self._requested=attached
        self._awaiting_frame=False
        self._panel_presentation=None
        self.canvas.set_snapshot(MapSnapshot())
        self.canvas.set_options(legend_items=(),route_labels={})
        self.surface.set_loading(False)
        self.status.clear()
        self.presets.load(self.save_token[0])
        self.panel_set.set_state(self._network_defaults)
        self.panel_set.set_state(self.presets.state('network')['query'])
        self._sync_preset_panels()
        self._switching=False
        if attached and self._prefetch_snapshot is not None:
            snapshot=self._prefetch_snapshot
            self._prefetch_snapshot=None
            self._loaded(self._generation,snapshot)
        elif attached and self._prefetch_error is not None:
            message=self._prefetch_error
            self._prefetch_error=None
            self._failed(self._generation,message)
        elif attached:
            if self.isVisible():self.surface.set_loading(True)
        elif self.isVisible():self.ensure_loaded()

    def start_prefetch(self, source, *, managed_root=None):
        """Read the map alongside the statistics parser for this save."""
        self.cancel_prefetch()
        self._prefetch_path=Path(source)
        self._requested=True
        if self._prefetch_path.is_file():
            self.planning.prefetch_save(self._prefetch_path, managed_root)
        if self.isVisible():self.surface.set_loading(True)
        worker=MapWorker(self._generation,self._prefetch_path,self.cache_dir,self)
        worker.managed_root=managed_root
        self.workers.append(worker)
        worker.completed.connect(self._loaded)
        worker.failed.connect(self._failed)
        worker.finished.connect(self._worker_finished)
        worker.start()

    def cancel_prefetch(self):
        self._close_building_menu()
        self.canvas.cancel_base_preparation()
        self.canvas.cancel_static_indexes()
        self.canvas.cancel_static_gpu_base()
        self.planning.set_session({})
        self.surface._collapse_search()
        self._stats_worker=None
        self.surface.results.clear()
        self.surface.results.hide()
        self._session_generation+=1
        self._pending_route=None
        self._snapshot=None
        self._generation+=1
        for worker in self.workers:worker.requestInterruption()
        self._prefetch_path=None
        self._prefetch_snapshot=None
        self._prefetch_error=None
        self.session={}
        self.query=None
        self.result=None
        self._requested=False
        self._awaiting_frame=False
        self._panel_presentation=None
        self.canvas.set_snapshot(MapSnapshot())
        self.canvas.set_options(legend_items=(),route_labels={})
        self._sync_preset_panels()
        self.surface.set_loading(False)
        self.status.clear()

    def ensure_loaded(self):
        if self._requested or not self.session:return
        source=Path(self.session.get('save_path',''))
        if not source.is_file():return
        self._requested=True
        self.surface.set_loading(True)
        worker=MapWorker(self._generation,source,self.cache_dir,self)
        worker.managed_root=self.session.get('managed_root')
        self.workers.append(worker)
        worker.completed.connect(self._loaded)
        worker.failed.connect(self._failed)
        worker.finished.connect(self._worker_finished)
        worker.start()

    def map_preparation_pending(self):
        # Route planning and other presets can continue independently after
        # the current map has a complete first frame.
        return False

    @Slot()
    def _worker_finished(self):
        worker=self.sender()
        if worker is None:return
        if worker in self.workers:self.workers.remove(worker)
        worker.deleteLater()

    def _loaded(self,generation,snapshot):
        if generation!=self._generation:return
        if len(snapshot.roads)+len(snapshot.buildings)+len(snapshot.junctions)>1000:
            self.canvas.prepare_static_indexes(snapshot)
            self.canvas.prepare_static_gpu_base(snapshot,cache_only=False)
        if self._prefetch_path is not None and not self.session:
            self._prefetch_snapshot=snapshot
            return
        if any((snapshot.roads,snapshot.buildings,snapshot.routes,snapshot.stops)):
            self.surface.set_loading(True)
        if self.session.get('lines'):
            if self._stats_worker is not None:self._stats_worker.requestInterruption()
            started=time.perf_counter()
            self.statistics_preparation_started.emit()
            try:captured=stats_input_from_session(self.session)
            except Exception as error:
                self._failed(generation,str(error));return
            worker=_MapStatsWorker(generation,self.save_token,snapshot,captured,self)
            worker.started_at=started
            worker.input_seconds=time.perf_counter()-started
            self._stats_worker=worker
            self.workers.append(worker)
            worker.completed.connect(self._statistics_loaded)
            worker.failed.connect(self._statistics_failed)
            worker.finished.connect(self._worker_finished)
            worker.start()
        else:self._finish_snapshot_loading(snapshot)

    def _statistics_loaded(self,generation,token,snapshot,stats,seconds):
        worker=self.sender()
        if (worker is not self._stats_worker or generation!=self._generation
                or token!=self.save_token):return
        self._stats_worker=None
        self.statistics_preparation_finished.emit(dict(input_seconds=worker.input_seconds,
            compute_seconds=seconds,total_seconds=time.perf_counter()-worker.started_at))
        self._finish_snapshot_loading(snapshot,stats)

    def _statistics_failed(self,generation,token,message):
        if (self.sender() is not self._stats_worker or generation!=self._generation
                or token!=self.save_token):return
        self._stats_worker=None
        self._failed(generation,message)

    def _finish_snapshot_loading(self,snapshot,stats=None):
        try:
            self.set_snapshot(snapshot,stats=stats)
            if not self.canvas.isVisible():
                self.canvas._fit_pending=not isinstance(self.parentWidget(),QStackedWidget)
            self.canvas.prepare_frame()
        except Exception as error:
            # Qt completion slots do not propagate back into the worker's
            # exception handler. Release the request so revisiting can retry.
            self._switching=False
            self._snapshot=self.query=self.result=None
            self._failed(self._generation,str(error))
            return
        self.ready.emit()

    def _prepare_hidden_layout(self):
        """Resolve the actual viewport before fitting a hidden snapshot."""
        parent=self.parentWidget()
        if self.isVisible():return
        if isinstance(parent,QStackedWidget):self.resize(parent.contentsRect().size())
        self.ensurePolished()
        self.layout().setGeometry(self.rect())
        self.dock_stack.layout().setGeometry(self.dock_stack.rect())
        self.dock.setGeometry(self.dock_stack.contentsRect())
        self.dock.layout().setGeometry(self.dock.rect())
        if self.dock._pending_layout is not None:
            saved=self.dock._pending_layout
            self.dock._pending_layout=None
            self.dock._apply_layout(saved)
            self.dock.layout().setGeometry(self.dock.rect())
        self.surface.relayout()

    def _failed(self,generation,message):
        if generation==self._generation:
            if self._prefetch_path is not None and not self.session:
                self._prefetch_error=message
                return
            self._awaiting_frame=False
            self.surface.set_loading(False)
            self._requested=False
            self.status.setText('地图读取失败：'+str(message).splitlines()[0] if message else '地图读取失败')
            self.failed.emit(message)

    def set_snapshot(self,snapshot,*,stats=None):
        self._prepare_hidden_layout()
        self._snapshot=snapshot
        self.planning.set_snapshot(snapshot)
        self._switching=True
        self._awaiting_frame=self._requested and any((snapshot.roads,snapshot.buildings,snapshot.routes,snapshot.stops))
        if not self._awaiting_frame:
            self.surface.set_loading(False)
        self.query=MapQuery(snapshot,stats_from_session(self.session,snapshot.routes) if stats is None else stats,
                            company_ids=(str(company['公司标识']) for company in self.session.get('companies',())
                                         if company.get('公司标识') is not None),
                            lines=self.session.get('lines') or ())
        options=self.query.panel_options(self.session,self.panel_set.state())
        names={'express':'高速路／快速路','arterial':'主干路','secondary':'次干路','local':'支路',
               'pedestrian':'步行道路','track':'独立轨道','unknown':'未分类'}
        present={road_display_level(road) for road in snapshot.roads}
        options['road_levels']=[{'id':key,'name':name,'color':ROAD_STYLES[key][0]}
                                for key,name in names.items() if key in present]
        options['simulated_datetime']=self.session.get('simulation_time')
        self._panel_options=options
        self.panel_set.set_options(options)
        self._panel_presentation=self._network_presentation(self.panel_set.state(),options['building_emphasis_effective'])
        self.presets.update('network',query=self.panel_set.state())
        self._sync_preset_panels()
        self._apply_current()
        self._restore_view()
        self._switching=False
        for preset in ('single','network','planning'):
            self._prepare_preset_base(preset,self.query,cache_only=preset!='planning')
        self._consume_pending_route()
        self._consume_pending_search()

    def _frame_ready(self):
        if self._awaiting_frame:
            # A queued hidden-preparation signal may arrive after this page opens.
            ready=self.canvas.can_export() if self.isVisible() else self.canvas.is_prepared()
            if not ready:return
            self._awaiting_frame=False
            self.surface.set_loading(False)

    def _wait_for_current_frame(self):
        snapshot=self.canvas.snapshot
        self._awaiting_frame=bool(any((snapshot.roads,snapshot.buildings,snapshot.routes,
            snapshot.stops,snapshot.junctions)) and not self.canvas.can_export())
        self.surface.set_loading(self._awaiting_frame)

    def _render_failed(self, message):
        self._failed(self._generation,message)

    def abort_open_preparation(self, message):
        """Retire timed-out map work so reopening can retry the current save."""
        self._generation += 1
        for worker in self.workers:
            worker.requestInterruption()
        self._stats_worker = None
        self.canvas.cancel_base_preparation()
        self.canvas.cancel_static_indexes()
        self.canvas.cancel_static_gpu_base()
        self._failed(self._generation, message)

    def apply_state(self,state):
        if state!=self.panel_set.state():self.panel_set.set_state(state)
        self.presets.update('network',query=self.panel_set.state())
        if self.save_token[0]:self.settings.setValue('map/query/'+self.save_token[0],_json(self.panel_set.state()))
        if self.query is not None and self.preset=='network':self._apply_current()

    @staticmethod
    def _network_presentation(state,emphasis):
        return (emphasis,state.get('color_by','mode'),state.get('service_time_mode','off'),
                state.get('service_start'),state.get('service_end'),state.get('interval_mode','daytime'))

    def _apply_current(self):
        state=self._current_state()
        self.result=self.query.select(state)
        self.surface.set_compact_search(True)
        self.canvas.set_snapshot(self.result.snapshot)
        options={key:value for key,value in state.items() if key in self.canvas.options}
        options.update(route_colors=self.result.route_colors,building_colors=self.result.building_colors,
                       route_labels=self.query.line_labels,
                       legend_items=self.query.legend_items(state,self.result),
                       building_classes=None,building_uses=None)
        self.canvas.set_options(**options)
        self.canvas.prepare_open_gpu()
        if self.preset=='network':
            presentation=self._network_presentation(state,self.result.building_emphasis)
            if presentation!=self._panel_presentation:
                self._panel_options.update(self.query.panel_options(self.session,state,self.result))
                self.panel_set.set_options(self._panel_options)
                self._panel_presentation=presentation
            self.panel_set.set_result_count(len(self.result.routes))
        elif self.preset=='single':
            from map_line_facts import line_facts
            from map_line_presentation import line_information
            from map_route_metrics import selected_route_metrics
            from map_service_time import session_line
            from line_query_page import line_display_value
            from map_query import optional_number
            identity=self.presets.state('single')['query']['route_id']
            route=next((r for r in self.query.snapshot.routes if r.id==identity),None)
            facts=line_facts(self.session,identity) if route is not None else None
            line=session_line(self.session,identity)
            lines=self.session.get('lines',())
            metrics=(selected_route_metrics(route,state['direction'],state['deadhead'],
                whole_duration_minutes=optional_number(line_display_value(line,'单程时间',lines)) if line else None,
                whole_length_km=optional_number(line_display_value(line,'地图里程',lines)) if line else None,
                waypoint_ids=self.query.non_passenger_stop_ids)
                if route is not None else None)
            self.single_panel.set_state(dict(self.presets.state('single')['query'],selected_route_id=identity))
            self.single_panel.set_route(route,facts,
                metrics.operating_km if metrics else None,metrics.deadhead_km if metrics else None,
                information=line_information(self.session,identity,direction_metrics=metrics,route=route,sidebar=True))
        else:
            self.planning_panel.set_state(self.presets.state('planning')['query'])

        city=self.session.get('metadata',{}).get('地图名称','')
        day=(self._panel_options['passenger_date'] if self.preset=='network' else
             str(self.session.get('simulation_time') or '')[:10])
        modes=state.get('layer_modes')
        visible=sum(1 for route in self.result.routes if state.get('routes',True) and (modes is None or route.mode in modes))
        self.status.setText('   ·   '.join(str(v) for v in (city,day,f'显示 {visible} 条线路',f'已选 {len(self.result.routes)} 条') if v))
        self._wait_for_current_frame()
        self.export_context_changed.emit()

    def showEvent(self,event):
        super().showEvent(event)
        if (self.query is not None and self.canvas._vector_viewport is not None
                and not self.canvas.can_export()):
            self._awaiting_frame=True
        if self._awaiting_frame or (self._prefetch_path is not None and self._requested and self.query is None):
            self.surface.set_loading(True)
        self.ensure_loaded()

    def stop_workers(self):
        self.canvas.cancel_base_preparation()
        self.canvas.cancel_static_indexes()
        self.canvas.cancel_static_gpu_base()
        planning_done = self.planning.close()
        self._flush_view_save()
        if self._route_export_dialog is not None:
            self._route_export_dialog.reject()
        for worker in self.workers:worker.requestInterruption()
        return planning_done and not any(worker.isRunning() for worker in self.workers)

    def closeEvent(self,event):
        self.planning.close()
        self._flush_view_save()
        super().closeEvent(event)

    def can_export(self):
        if self.result is None or not self.canvas.can_export():return False
        if self.preset!='single':return True
        from map_service_time import session_line
        from map_visibility import usable_paths,operating_paths
        state=self.presets.state('single')['query']
        identity=state['route_id']
        if identity is None or self.query is None or session_line(self.session,identity) is None:return False
        matches=tuple(route for route in self.query.snapshot.routes if route.id==identity)
        return len(matches)==1 and usable_paths(operating_paths(matches[0],state['direction']))

    def route_export_request(self,options=None):
        from route_export_model import ExportOptions,build_export_request,ExportError
        if self.preset!='single' or not self.can_export():
            raise ExportError('请选择已加载的单条线路')
        state=self.presets.state('single')['query']
        options=options or ExportOptions(direction=state['direction'],include_deadhead=state['deadhead'],
                                        show_stops=bool(self.canvas.options.get('stops',True)))
        return build_export_request(self.session,self.query.snapshot,state['route_id'],options)

    def open_route_export(self,parent=None):
        if not self.can_export() or self.preset!='single':return None
        from route_export_dialog import RouteExportDialog
        from route_export_model import build_export_request
        request=self.route_export_request()
        # The dialog keeps this save's immutable map and source model; new saves
        # invalidate the dialog before replacing the page's session.
        session,snapshot,identity=self.session,self.query.snapshot,request.route_id
        dialog=RouteExportDialog(request,parent or self.window(),
            request_builder=lambda options:build_export_request(session,snapshot,identity,options))
        if self._route_export_dialog is not None:self._route_export_dialog.reject()
        self._route_export_dialog=dialog
        dialog.exported.connect(lambda result:self.status.setText(f'已导出：{result.path}'))
        def closed(_):
            if self._route_export_dialog is dialog:self._route_export_dialog=None
            dialog.deleteLater()
        dialog.finished.connect(closed)
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.show()
        return dialog

    def export_image(self,path):
        return self.canvas.export_image(path)
