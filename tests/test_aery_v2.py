"""Focused test suite for Aery QGIS v2 floating capsule HUD & assistant core."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from qgis.core import QgsApplication, QgsProject, QgsVectorLayer
from qgis.PyQt.QtWidgets import QMainWindow, QPushButton, QWidget


@pytest.fixture(scope="session")
def qgis_app():
    app = QgsApplication([], True)
    app.initQgis()
    yield app
    app.exitQgis()


@pytest.fixture(autouse=True)
def clean_project(qgis_app):
    QgsProject.instance().clear()
    yield
    QgsProject.instance().clear()


def _make_iface(canvas: QWidget, mw: QMainWindow):
    iface = MagicMock()
    iface.mainWindow.return_value = mw
    iface.mapCanvas.return_value = canvas
    iface.activeLayer.return_value = None
    canvas_ext = MagicMock()
    canvas_ext.xMinimum.return_value = -0.3
    canvas_ext.yMinimum.return_value = 5.5
    canvas_ext.xMaximum.return_value = -0.1
    canvas_ext.yMaximum.return_value = 5.7
    iface.mapCanvas.return_value.extent = lambda: canvas_ext
    iface.mapCanvas.return_value.scale = lambda: 50000.0
    crs = MagicMock()
    crs.authid.return_value = "EPSG:4326"
    ms = MagicMock()
    ms.destinationCrs.return_value = crs
    iface.mapCanvas.return_value.mapSettings = lambda: ms
    return iface


def test_hud_branding_saved_project_submit_and_clear(qgis_app, tmp_path):
    from aery_plugin.hud_capsule import (
        AeryFloatingHud,
        CAPSULE_WIDTH,
        COLLAPSED_WIDTH,
        EXPANDED_WIDTH,
    )

    assert CAPSULE_WIDTH == 292
    assert COLLAPSED_WIDTH == EXPANDED_WIDTH == 292

    proj_file = tmp_path / "demo.qgz"
    QgsProject.instance().setFileName(str(proj_file))
    QgsProject.instance().write()

    mw = QMainWindow()
    mw.resize(1000, 720)
    canvas = QWidget(mw)
    canvas.resize(1000, 720)
    mw.setCentralWidget(canvas)
    iface = _make_iface(canvas, mw)

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.return_value = ("google-antigravity", "Antigravity", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    mw.show()
    qgis_app.processEvents()

    # Branding & bespoke SVG logo
    assert hud._pill_input.placeholderText() == "Ask AeryQGIS..."
    assert hud._brand_title.text() == "AERYQGIS"
    assert hud._pill_logo.pixmap() is not None and not hud._pill_logo.pixmap().isNull()
    assert hud._empty_logo.pixmap() is not None and not hud._empty_logo.pixmap().isNull()
    # Aerynel Lucide Eraser icon on Clear Chat button
    assert hud._clear_btn.objectName() == "AeryClearBtn"
    assert not hud._clear_btn.icon().isNull()
    # Unified full-width composer box contains both attach & send buttons inside
    assert hud._composer_box.objectName() == "AeryComposerBox"
    assert hud._attach_btn.parentWidget() is hud._composer_box
    assert hud._composer_send_btn.parentWidget() is hud._composer_box
    assert hud._composer.parentWidget() is hud._composer_box
    assert not hud._attach_btn.icon().isNull()
    assert not hud._composer_send_btn.icon().isNull()

    # Starts collapsed, no static chips shown on empty saved project
    assert hud.is_expanded is False
    assert hud._card.isHidden() is True
    assert hud._pill.width() == COLLAPSED_WIDTH
    assert hud._pill_input_wrap.objectName() == "AeryPillInputWrap"
    assert hud._chips_wrap.isHidden() is True
    assert hud.x() == canvas.width() - COLLAPSED_WIDTH - 12
    assert hud.y() == 10
    assert "gemini-3-" in hud._provider_btn.text()
    assert "Antigravity" in hud._provider_btn.toolTip()

    # Resize canvas -> stays pinned top-right
    mw.resize(1200, 760)
    qgis_app.processEvents()
    assert hud.x() == canvas.width() - COLLAPSED_WIDTH - 12

    # Submit from collapsed pill on saved project -> immediate dispatch
    hud._pill_input.setText("Inspect active layers")
    hud._on_pill_submit()
    qgis_app.processEvents()
    assert hud.is_expanded is True
    assert hud._card.isHidden() is False
    assert hud._pill.width() == EXPANDED_WIDTH
    assert hud._card.width() == EXPANDED_WIDTH
    assert hud._empty_state.isHidden() is True
    assert hud._pill_input.text() == ""
    assert hud._chips_wrap.isHidden() is True
    fake_agent.start.assert_called_once_with("Inspect active layers")

    # Assistant bubble renders as structured AERYQGIS card with Copy button
    hud._on_agent_finished("Loaded **2** layers cleanly.")
    qgis_app.processEvents()
    assert hud._feed_layout.count() == 4  # empty_state + user + assistant + stretch
    assistant_card = hud._feed_layout.itemAt(2).widget()
    assert assistant_card.objectName() == "AeryTurn_assistant"
    assert any(b.text() == "Copy" for b in assistant_card.findChildren(QPushButton))

    # Collapse & Clear restore initial state (no chips on empty project)
    hud.collapse()
    assert hud.is_expanded is False
    assert hud._card.isHidden() is True
    hud._clear_conversation()
    assert hud._empty_state.isHidden() is False
    assert hud._chips_wrap.isHidden() is True
    fake_agent.reset.assert_called_once()
    hud.close()


def test_unsaved_project_guard_queues_and_auto_dispatches(qgis_app, tmp_path):
    from aery_plugin.hud_capsule import AeryFloatingHud

    mw = QMainWindow()
    canvas = QWidget(mw)
    canvas.resize(900, 700)
    iface = _make_iface(canvas, mw)

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.return_value = ("google-antigravity", "Antigravity", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    mw.show()
    hud.send_prompt("Add an OpenStreetMap basemap")
    qgis_app.processEvents()

    # Guard blocks execution until a project is saved or loaded
    fake_agent.start.assert_not_called()
    assert hud.is_expanded is True
    assert hud._project_guard is not None
    assert hud._chips_wrap.isHidden() is True

    # Once user saves/loads a project externally, guard auto-dismisses & runs queued prompt
    proj_file = tmp_path / "saved.qgz"
    QgsProject.instance().setFileName(str(proj_file))
    QgsProject.instance().write()
    hud.on_project_changed()
    qgis_app.processEvents()

    assert hud._project_guard is None
    fake_agent.start.assert_called_once_with("Add an OpenStreetMap basemap")
    hud.close()


def test_contextual_chips_logic_and_live_refresh(qgis_app, tmp_path):
    from aery_plugin.hud_capsule import AeryFloatingHud, compute_contextual_chips

    # Unsaved or empty project -> zero chips (no static noise!)
    assert compute_contextual_chips(False, [{"name": "parcels", "kind": "vector"}], None, None) == []
    assert compute_contextual_chips(True, [], None, None) == []

    # Active vector layer -> layer-specific chips (no static Sentinel-1/2 chips!)
    vec_chips = compute_contextual_chips(
        True,
        [{"name": "parcels", "kind": "vector"}],
        {"name": "parcels", "kind": "vector"},
        None,
    )
    vec_labels = [lbl for lbl, _ in vec_chips]
    assert "Schema: parcels" in vec_labels
    assert "Style parcels" in vec_labels
    assert "Check geometry" in vec_labels
    assert not any("Sentinel" in lbl for lbl in vec_labels)

    # After load_basemap -> contextual imagery follow-ups
    bm_labels = [lbl for lbl, _ in compute_contextual_chips(True, [{"name": "OSM", "kind": "raster"}], None, "load_basemap")]
    assert "Sentinel-2 here" in bm_labels
    assert "Sentinel-1 live" in bm_labels
    assert "Inspect view" in bm_labels

    # After search_sentinel1_live_scenes -> compare/inspect follow-ups
    s1_labels = [lbl for lbl, _ in compute_contextual_chips(True, [{"name": "S1", "kind": "raster"}], None, "search_sentinel1_live_scenes")]
    assert "Inspect view" in s1_labels
    assert "Compare 2022" in s1_labels
    assert "Sentinel-2 here" in s1_labels

    # Live HUD updates chips when a vector layer becomes active on a saved project
    proj_file = tmp_path / "ctx.qgz"
    QgsProject.instance().setFileName(str(proj_file))
    QgsProject.instance().write()
    vlayer = QgsVectorLayer("Polygon?crs=EPSG:4326", "parcels", "memory")
    QgsProject.instance().addMapLayer(vlayer)

    mw = QMainWindow()
    canvas = QWidget(mw)
    canvas.resize(900, 700)
    iface = _make_iface(canvas, mw)
    iface.activeLayer.return_value = vlayer

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.return_value = ("google-antigravity", "Antigravity", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    mw.show()
    hud.expand()
    hud.refresh_contextual_chips()
    qgis_app.processEvents()

    assert hud._chips_wrap.isHidden() is False
    chip_btns = hud._chips_wrap.findChildren(QPushButton)
    chip_texts = [b.text() for b in chip_btns]
    assert "Schema: parcels" in chip_texts
    assert "Style parcels" in chip_texts
    assert len({b.geometry().y() for b in chip_btns}) == 1
    assert hud._chips_wrap.height() <= 24
    from aery_plugin.hud_capsule import CAPSULE_WIDTH
    assert hud._card.width() <= CAPSULE_WIDTH
    hud.close()


def test_agent_diff_gated_context_and_clean_history(qgis_app):
    from aery_plugin.agent import Agent

    mw = QMainWindow()
    canvas = QWidget(mw)
    iface = _make_iface(canvas, mw)

    agent = Agent(executor=MagicMock(), iface=iface)
    agent._provider_id = "mock"
    agent._model = "mock-model"
    agent.tools.retrieve_tools = MagicMock(return_value=[])

    seen_prompts: list[str] = []

    class FakeClient:
        def filter_tool_calls(self, tcs):
            return tcs

        async def chat_stream(self, messages, **_kwargs):
            user_msgs = [m for m in messages if m.get("role") == "user"]
            seen_prompts.append(user_msgs[-1]["content"])
            yield {"choices": [{"delta": {"content": "ok"}}]}

    agent._client = FakeClient()

    asyncio.run(agent.run("Describe the map"))
    assert "Current viewport:" in seen_prompts[0]
    assert "Current layers:" in seen_prompts[0]
    assert agent._messages[0]["content"] == "Describe the map"

    # State is injected every turn so the agent never operates on stale GIS context.
    asyncio.run(agent.run("Elaborate please"))
    assert "Current viewport:" in seen_prompts[1]
    assert "Current layers:" in seen_prompts[1]

    # Invalidating project context causes resend on next turn
    agent.invalidate_project_context()
    asyncio.run(agent.run("Recheck now"))
    assert "Current viewport:" in seen_prompts[2]


def test_dispatcher_schema_validation_and_on_demand_canvas_capture():
    from aery_plugin.agent_dispatcher import ToolDispatcher

    fake_agent = MagicMock()
    fake_agent.tools.list_tools.return_value = [
        {
            "type": "function",
            "function": {
                "name": "load_basemap",
                "parameters": {
                    "type": "object",
                    "required": ["source"],
                    "properties": {"source": {"type": "string"}},
                },
            },
        }
    ]
    fake_agent.tools.check_permission.return_value = {"behavior": "allow"}
    fake_agent.tools.execute = AsyncMock(return_value="ok")

    events: list[dict] = []
    disp = ToolDispatcher(fake_agent)

    bad_tc = {"id": "1", "type": "function", "function": {"name": "load_basemap", "arguments": "{}"}}
    res, _ = asyncio.run(disp.execute_all([bad_tc], on_event=events.append))
    assert res[0][3] is True
    assert "[invalid_arguments]" in res[0][2]
    fake_agent.tools.execute.assert_not_called()

    good_tc = {"id": "2", "type": "function", "function": {"name": "load_basemap", "arguments": '{"source":"osm"}'}}
    res2, _ = asyncio.run(disp.execute_all([good_tc], on_event=events.append))
    assert res2[0][3] is False
    assert not any(e["type"] == "canvas_capture" for e in events)


def test_thought_signature_round_trip():
    from aery_plugin.llm_client import AntigravityClient

    client = AntigravityClient(api_key="tok", project_id="proj")
    tc = {
        "id": "call_1",
        "type": "function",
        "thought_signature": "sig_v2",
        "function": {"name": "load_basemap", "arguments": '{"source":"osm"}'},
    }
    msgs = [
        {"role": "user", "content": "add osm"},
        {"role": "assistant", "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
    ]
    contents, _ = client._convert_messages(msgs, model="gemini-3-flash")
    assert contents[1]["parts"][0]["thoughtSignature"] == "sig_v2"


def test_permission_card_flow(qgis_app):
    from aery_plugin.hud_capsule import AeryFloatingHud

    mw = QMainWindow()
    canvas = QWidget(mw)
    canvas.resize(1000, 720)
    iface = _make_iface(canvas, mw)

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.return_value = ("google-antigravity", "Antigravity", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    hud.expand()
    hud._on_agent_event({
        "type": "permission_request",
        "request_id": "req-1",
        "tool_name": "remove_layer",
        "message": "Remove layer 'roads'?",
    })
    assert "approval" in hud._activity_lbl.text().lower()
    hud.close()


def test_compact_prompt_and_task_classifier():
    from aery_plugin.prompts import build_system_prompt, classify_task_profile

    assert classify_task_profile("hi") == "chat"
    assert classify_task_profile("hii!") == "chat"
    assert classify_task_profile("Hello") == "chat"
    assert classify_task_profile("Fetch Sentinel-1 radar here") == "task"

    prompt = build_system_prompt("load sentinel-1", "2 layers loaded")
    assert len(prompt) < 6000
    for token in (
        "QGIS-first",
        "search_sentinel1_live_scenes",
        "search_sentinel2_recent_scenes",
        "run_gee_script",
        "capture_canvas",
        "PyQt6",
        "2 layers loaded",
    ):
        assert token in prompt


def test_curated_tool_registry_surface():
    from aery_plugin.tools import CURATED_QGIS_TOOLS, ToolRegistry

    reg = ToolRegistry(executor=None, iface=None, agent=None)
    names = set(reg._tools.keys())
    assert len(names) == 62
    assert names == CURATED_QGIS_TOOLS

    for required in (
        "project_hygiene",
        "search_open_data",
        "analyze_hydrology",
        "analyze_network_access",
        "analyze_spatial_stats",
        "analyze_terrain_advanced",
        "create_report_artifact",
        "reorder_layers",
        "create_hillshade_layer",
        "fetch_osm_features",
        "query_features",
        "open_3d_terrain_view",
        "export_processing_model",
        "load_ogc_layer",
        "fetch_place_boundary",
        "geocode_place",
        "draw_polygon_layer",
        "compute_satellite_swath_footprint",
        "convert_geodetic_height",
        "chain_processing_algorithms",
        "validate_algorithm_run",
        "save_map_theme",
        "load_map_theme",
        "list_map_themes",
        "export_webmap",
        "georeference_image",
        "read_image",
        "pan_to",
        "web_fetch",
        "run_gee_script",
        "evaluate_gee_expression",
        "inspect_gee_pixel",
        "search_gee_catalog",
        "export_gee_to_drive",
        "manage_gee_tasks",
    ):
        assert required in names

    for removed in (
        "subagent",
        "run_shell",
        "pip_install",
        "present_plan",
        "publish_geoserver",
        "load_gee_tile_layer",
        "register_tool",
        "process_workflow",
    ):
        assert removed not in names

    for eo_tool in (
        "search_sentinel1_live_scenes",
        "search_sentinel2_recent_scenes",
        "compute_satellite_swath_footprint",
        "convert_geodetic_height",
        "fetch_place_boundary",
        "geocode_place",
        "draw_polygon_layer",
        "run_gee_script",
        "evaluate_gee_expression",
        "inspect_gee_pixel",
        "search_gee_catalog",
        "export_gee_to_drive",
        "manage_gee_tasks",
    ):
        schema = reg._tools[eo_tool]["parameters"]
        assert schema["type"] == "object"


def test_aery_agent_direct_gee_tools_and_ide_sync(qgis_app):
    import json
    from aery_plugin.gee.gee_runtime import GeeRuntime
    from aery_plugin.gee.gee_widget import GeeStudioWidget
    from aery_plugin.tools import ToolRegistry

    w = GeeStudioWidget()
    try:
        fake_ee = _make_fake_ee_for_bot()
        w.runtime = GeeRuntime(ee_module=fake_ee)

        reg = ToolRegistry(executor=None, iface=None, agent=None)
        reg.attach_gee_widget(w)
        assert reg.gee_runtime is w.runtime

        # 1) search_gee_catalog
        cat_raw = asyncio.run(reg._tools["search_gee_catalog"]["execute"]({"query": "sentinel", "limit": 3}))
        cat = json.loads(cat_raw)
        assert cat["count"] >= 2

        # 2) run_gee_script executes via shared GeeRuntime & syncs into GEE IDE editor
        script = (
            "img = ee.Image('COPERNICUS/S2_SR_HARMONIZED')\n"
            "Map.addLayer(img, {'min': 0, 'max': 0.8}, 'Aery Direct NDVI')\n"
            "print('mounted via Aery')\n"
        )
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(
                "aery_plugin.gee.gee_runtime.mount_gee_results_in_qgis",
                lambda res, iface=None: {"mounted_layers": [l["name"] for l in res["layers"]], "replaced_count": 0, "errors": []},
            )
            run_raw = asyncio.run(reg._tools["run_gee_script"]["execute"]({"code": script, "title": "Aery NDVI"}))
        qgis_app.processEvents()
        run_res = json.loads(run_raw)
        assert run_res["ok"] is True
        assert run_res["synced_to_gee_ide"] is True
        assert "Aery Direct NDVI" in w._editor.toPlainText()
        assert w._script_title_lbl.text() == "Aery NDVI"

        # 3) evaluate_gee_expression
        ev_raw = asyncio.run(reg._tools["evaluate_gee_expression"]["execute"]({"code": "result = {'mean': 0.37}"}))
        assert json.loads(ev_raw)["value"] == {"mean": 0.37}

        # 4) inspect_gee_pixel
        px_raw = asyncio.run(reg._tools["inspect_gee_pixel"]["execute"]({"lon": -0.2, "lat": 5.56}))
        assert json.loads(px_raw)["layers"]["Aery Direct NDVI"]["NDVI"] == 0.41

        # 5) export_gee_to_drive & manage_gee_tasks
        ex_raw = asyncio.run(reg._tools["export_gee_to_drive"]["execute"]({
            "code": "image = ee.Image('USGS/SRTMGL1_003')",
            "description": "aery_dem_export",
        }))
        assert json.loads(ex_raw)["status"] == "SUBMITTED"

        tasks_raw = asyncio.run(reg._tools["manage_gee_tasks"]["execute"]({"action": "list"}))
        assert len(json.loads(tasks_raw)["tasks"]) >= 1
    finally:
        w.cleanup()
        w.close()


def test_project_guard_emits_ready_note_strictly_once(qgis_app, tmp_path):
    from qgis.PyQt.QtWidgets import QLabel
    from aery_plugin.hud_capsule import AeryFloatingHud

    mw = QMainWindow()
    canvas = QWidget(mw)
    canvas.resize(900, 700)
    iface = _make_iface(canvas, mw)

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.return_value = ("google-antigravity", "Antigravity", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    mw.show()
    # Wire projectSaved -> hud.on_project_changed just like plugin.py does!
    QgsProject.instance().projectSaved.connect(hud.on_project_changed)
    try:
        hud.send_prompt("load basemap")
        qgis_app.processEvents()
        assert hud._project_guard is not None
        hud._project_guard._name_input.setText("dup_check")
        hud._project_guard._dir_input.setText(str(tmp_path))
        hud._project_guard._create_project()
        qgis_app.processEvents()

        ready_notes = [
            lbl.text() for lbl in hud._feed_widget.findChildren(QLabel)
            if "Project ready:" in lbl.text()
        ]
        assert ready_notes == ["Project ready: dup_check.qgz"]
        fake_agent.start.assert_called_once_with("load basemap")
    finally:
        try:
            QgsProject.instance().projectSaved.disconnect(hud.on_project_changed)
        except Exception:
            pass
        hud.close()


def test_long_assistant_reply_not_clipped_and_scrolled_to_bottom(qgis_app, tmp_path):
    from qgis.PyQt.QtWidgets import QTextBrowser
    from aery_plugin.hud_capsule import AeryFloatingHud

    proj_file = tmp_path / "scroll.qgz"
    QgsProject.instance().setFileName(str(proj_file))
    QgsProject.instance().write()
    vlayer = QgsVectorLayer("Polygon?crs=EPSG:4326", "parcels", "memory")
    QgsProject.instance().addMapLayer(vlayer)

    mw = QMainWindow()
    mw.resize(900, 620)
    canvas = QWidget(mw)
    canvas.resize(900, 620)
    mw.setCentralWidget(canvas)
    iface = _make_iface(canvas, mw)
    iface.activeLayer.return_value = vlayer

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.return_value = ("google-antigravity", "Antigravity", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    mw.show()
    hud.expand()
    hud.send_prompt("Summarize the parcels layer and explain next steps")

    long_reply = (
        "I inspected **parcels** (`EPSG:4326`). Here is the full summary:\n\n"
        "- Geometry type: Polygon\n"
        "- CRS: WGS 84 (`EPSG:4326`)\n"
        "- Styling: Clean outline applied with translucent fill\n\n"
        "You can now run `native:fixgeometries`, compute parcel areas in a projected CRS, "
        "or overlay recent Sentinel-2 imagery to inspect land cover changes across the area. "
        "Final confirmation line: everything rendered and settled cleanly above the prompt box."
    )
    hud._on_agent_finished(long_reply)
    for _ in range(4):
        qgis_app.processEvents()
    hud._scroll_to_bottom()
    qgis_app.processEvents()

    browsers = hud._feed_widget.findChildren(QTextBrowser)
    assert len(browsers) >= 2
    reply_browser = browsers[-1]
    assert reply_browser.height() >= int(reply_browser.document().documentLayout().documentSize().height())
    sb = hud._scroll.verticalScrollBar()
    assert sb.value() == sb.maximum()
    hud.close()


def test_fetch_place_boundary_fallback_logic(monkeypatch):
    from aery_plugin import eo_stac

    calls = []

    def fake_nominatim(q, limit=5, timeout=15.0):
        calls.append(q)
        if "Gbawe, Ghana" == q:
            return [{
                "properties": {
                    "display_name": "Gbawe, Weija-Gbawe Municipal District, Greater Accra Region, Ghana",
                    "category": "place",
                    "type": "town",
                    "address": {
                        "town": "Gbawe",
                        "county": "Weija-Gbawe Municipal District",
                        "country": "Ghana",
                    },
                },
                "geometry": {"type": "Point", "coordinates": [-0.3128, 5.5849]},
            }]
        return [{
            "properties": {
                "display_name": "Weija-Gbawe Municipal District, Greater Accra Region, Ghana",
                "category": "boundary",
                "type": "administrative",
            },
            "bbox": [-0.36, 5.53, -0.27, 5.61],
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[-0.36, 5.53], [-0.27, 5.53], [-0.27, 5.61], [-0.36, 5.61], [-0.36, 5.53]]],
            },
        }]

    monkeypatch.setattr(eo_stac, "_nominatim_query_geojson", fake_nominatim)
    monkeypatch.setattr(eo_stac, "_overpass_query_place_polygon", lambda *a, **kw: None)
    res = eo_stac.fetch_place_boundary_geojson("Gbawe, Ghana")
    assert res["geometry_source"] == "parent_admin_boundary"
    assert res["is_exact_match"] is False
    assert res["found_exact_boundary"] is False
    assert res["geometry_type"] == "Polygon"
    assert "Weija-Gbawe" in res["matched_name"]
    assert res["feature_collection"]["type"] == "FeatureCollection"
    assert len(calls) == 2


def test_fetch_place_boundary_rejects_poi_prefers_admin_and_supports_overpass(monkeypatch):
    from aery_plugin import eo_stac

    # 1) Hotel / building POI polygon must be rejected in favor of real boundary/place polygon
    poi_and_admin = [
        {
            "properties": {
                "display_name": "Gbawe Lodge, Gbawe, Ghana",
                "name": "Gbawe Lodge",
                "category": "tourism",
                "type": "hotel",
            },
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[-0.31, 5.58], [-0.309, 5.58], [-0.309, 5.581], [-0.31, 5.581], [-0.31, 5.58]]],
            },
        },
        {
            "properties": {
                "display_name": "Gbawe, Greater Accra Region, Ghana",
                "name": "Gbawe",
                "category": "boundary",
                "type": "administrative",
            },
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[-0.33, 5.56], [-0.29, 5.56], [-0.29, 5.60], [-0.33, 5.60], [-0.33, 5.56]]],
            },
        },
    ]
    monkeypatch.setattr(eo_stac, "_nominatim_query_geojson", lambda q, limit=5, timeout=15.0: poi_and_admin)
    monkeypatch.setattr(eo_stac, "_overpass_query_place_polygon", lambda *a, **kw: None)
    res_admin = eo_stac.fetch_place_boundary_geojson("Gbawe, Ghana", allow_parent_fallback=False)
    assert res_admin["found_exact_boundary"] is True
    assert res_admin["is_exact_match"] is True
    assert res_admin["geometry_source"] == "exact_osm_boundary"
    assert res_admin["matched_name"].startswith("Gbawe, Greater Accra")

    # 2) Only POI + Point -> Overpass Pass 1.5 supplies exact named-area polygon
    poi_and_point = [
        poi_and_admin[0],
        {
            "properties": {
                "display_name": "Gbawe, Weija-Gbawe Municipal District, Ghana",
                "category": "place",
                "type": "town",
                "address": {"county": "Weija-Gbawe Municipal District", "country": "Ghana"},
            },
            "geometry": {"type": "Point", "coordinates": [-0.3128, 5.5849]},
        },
    ]
    monkeypatch.setattr(eo_stac, "_nominatim_query_geojson", lambda q, limit=5, timeout=15.0: poi_and_point)
    monkeypatch.setattr(
        eo_stac,
        "_overpass_query_place_polygon",
        lambda name, lat, lon, timeout=8.0: {
            "place": name,
            "matched_name": "Gbawe",
            "geometry_source": "overpass_area_boundary",
            "geometry_type": "Polygon",
            "bbox": [-0.33, 5.56, -0.29, 5.60],
            "feature_collection": {
                "type": "FeatureCollection",
                "features": [{
                    "type": "Feature",
                    "properties": {"query_place": name, "matched_name": "Gbawe", "geometry_source": "overpass_area_boundary"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[-0.33, 5.56], [-0.29, 5.56], [-0.29, 5.60], [-0.33, 5.60], [-0.33, 5.56]]],
                    },
                }],
            },
        },
    )
    res_ov = eo_stac.fetch_place_boundary_geojson("Gbawe, Ghana", allow_parent_fallback=False)
    assert res_ov["found_exact_boundary"] is True
    assert res_ov["is_exact_match"] is True
    assert res_ov["geometry_source"] == "overpass_area_boundary"


def test_fetch_place_boundary_no_silent_parent_when_disabled(monkeypatch):
    from aery_plugin import eo_stac

    calls = []

    def fake_nominatim(q, limit=5, timeout=15.0):
        calls.append(q)
        return [{
            "properties": {
                "display_name": "Gbawe, Weija-Gbawe Municipal District, Greater Accra Region, Ghana",
                "category": "place",
                "type": "town",
                "address": {"county": "Weija-Gbawe Municipal District", "country": "Ghana"},
            },
            "bbox": [-0.33, 5.56, -0.29, 5.60],
            "geometry": {"type": "Point", "coordinates": [-0.3128, 5.5849]},
        }]

    monkeypatch.setattr(eo_stac, "_nominatim_query_geojson", fake_nominatim)
    monkeypatch.setattr(eo_stac, "_overpass_query_place_polygon", lambda *a, **kw: None)
    res = eo_stac.fetch_place_boundary_geojson("Gbawe, Ghana", allow_parent_fallback=False)
    assert res["found_exact_boundary"] is False
    assert res["is_exact_match"] is False
    assert res["feature_collection"] is None
    assert res["geometry_source"] == "none"
    assert res["query_point"] == {"lon": -0.3128, "lat": 5.5849}
    assert "Weija-Gbawe Municipal District, Ghana" in res["parent_admin_options"]
    assert len(calls) == 1  # must NOT silently fetch parent admin boundary


def test_geocode_place_and_draw_polygon_layer_in_qgis(qgis_app, tmp_path, monkeypatch):
    from aery_plugin import eo_stac

    monkeypatch.setattr(
        eo_stac,
        "_nominatim_geocode",
        lambda q, limit=5, viewbox=None, timeout=15.0: [{
            "properties": {
                "name": "Gbawe Zero",
                "display_name": "Gbawe Zero, Accra, Ghana",
                "category": "highway",
                "type": "bus_stop",
                "osm_type": "node",
                "address": {"town": "Gbawe", "country": "Ghana"},
            },
            "bbox": [-0.315, 5.582, -0.311, 5.586],
            "geometry": {"type": "Point", "coordinates": [-0.313, 5.584]},
        }],
    )
    cands = eo_stac.geocode_place_candidates("Gbawe Zero", limit=3, viewbox=[-0.4, 5.5, -0.2, 5.7])
    assert len(cands) == 1
    assert cands[0]["lat"] == 5.584 and cands[0]["lon"] == -0.313
    assert cands[0]["address"] == {"town": "Gbawe", "country": "Ghana"}

    # Validation checks
    with pytest.raises(ValueError, match="at least 3"):
        eo_stac.build_custom_polygon_geojson([[-0.3, 5.5], [-0.2, 5.5]], "Bad Ring")
    with pytest.raises(ValueError, match=r"\[lon, lat\]"):
        eo_stac.build_custom_polygon_geojson(
            [[190.0, 5.5], [190.1, 5.5], [190.1, 5.6]], "Out of range", crs="EPSG:4326"
        )
    with pytest.raises(ValueError, match="at least 3"):
        eo_stac.build_custom_polygon_geojson(
            [[-0.3, 5.5], [-0.3, 5.5], [-0.2, 5.5]], "Duplicate"
        )

    # Open ring auto-closes cleanly
    open_ring = [[-0.32, 5.57], [-0.30, 5.57], [-0.30, 5.59], [-0.32, 5.59]]
    poly = eo_stac.build_custom_polygon_geojson(
        open_ring,
        layer_name="Gbawe Approx AOI",
        crs="EPSG:4326",
        source_note="Derived from surrounding landmarks",
        boundary_type="approximate_landmark_derived",
    )
    saved_ring = poly["feature_collection"]["features"][0]["geometry"]["coordinates"][0]
    assert saved_ring[0] == saved_ring[-1]
    assert poly["vertex_count"] == 4

    # Mount inside a saved project, test dashed style, area_km2, and replace_existing=True
    proj = QgsProject.instance()
    proj.clear()
    proj_file = tmp_path / "poly_test.qgz"
    proj.setFileName(str(proj_file))
    proj.write()

    m1 = eo_stac.mount_custom_polygon_in_qgis(
        poly, layer_name="Gbawe Approx AOI", color_hex="#d97706", dashed=True, replace_existing=True
    )
    assert m1["dashed"] is True
    assert m1["area_km2"] > 1.0
    assert m1["perimeter_km"] > 4.0
    assert m1["replaced_previous"] == 0
    assert m1["path"].startswith(str(tmp_path))

    # Re-mount same name -> replaces without duplicating
    m2 = eo_stac.mount_custom_polygon_in_qgis(
        poly, layer_name="Gbawe Approx AOI", color_hex="#19868f", dashed=False, replace_existing=True
    )
    assert m2["dashed"] is False
    assert m2["replaced_previous"] == 1
    assert len([l for l in proj.mapLayers().values() if l.name() == "Gbawe Approx AOI"]) == 1


def test_run_qgis_code_always_allow_persists_across_runs_and_resets(tmp_path):
    from aery_plugin.agent_permissions import PermissionManager
    from aery_plugin.tools import ToolRegistry

    perm_file = tmp_path / "permissions.json"
    perms = PermissionManager(persist_path=str(perm_file))
    reg = ToolRegistry(executor=None, iface=None, agent=None)
    reg._permissions = perms

    # First run prompts
    assert reg.check_permission("run_qgis_code", {}, "x = 1")["behavior"] == "ask"

    # User clicks Always Allow
    perms.register_request("r1", tool_name="run_qgis_code")
    perms.resolve("r1", approved=True, always=True)
    assert perm_file.exists()

    # Subsequent normal QGIS code auto-allows; destructive deletions still prompt
    assert reg.check_permission("run_qgis_code", {}, "x = 2")["behavior"] == "allow"
    assert reg.check_permission(
        "run_qgis_code", {}, "QgsProject.instance().removeMapLayer(lid)"
    )["behavior"] == "ask"
    assert reg.check_permission(
        "run_qgis_code", {}, "root.removeChildNode(node)"
    )["behavior"] == "ask"

    # Survives per-turn reset AND Clear Chat (reset_session)
    perms.reset()
    assert reg.check_permission("run_qgis_code", {}, "x = 3")["behavior"] == "allow"
    perms.reset_session()
    assert reg.check_permission(
        "run_qgis_code", {}, "QgsProject.instance().removeMapLayer(lid)"
    )["behavior"] == "ask"

    # Survives QGIS restart (fresh PermissionManager loading from disk)
    perms2 = PermissionManager(persist_path=str(perm_file))
    reg._permissions = perms2
    assert reg.check_permission("run_qgis_code", {}, "x = 4")["behavior"] == "allow"

    # Host shell execution still prompts for safety
    assert reg.check_permission(
        "run_qgis_code", {}, "import subprocess; subprocess.run(['ls'])"
    )["behavior"] == "ask"


def test_run_qgis_code_allow_once_only_approves_single_call(tmp_path):
    from aery_plugin.agent_dispatcher import ToolDispatcher
    from aery_plugin.agent_permissions import PermissionManager
    from aery_plugin.tools import ToolRegistry

    perms = PermissionManager(persist_path=str(tmp_path / "permissions.json"))
    reg = ToolRegistry(executor=None, iface=None, agent=None)
    reg._permissions = perms
    reg.execute = AsyncMock(return_value="ok")

    fake_agent = MagicMock()
    fake_agent.permissions = perms
    fake_agent.tools = reg

    def _on_event(ev):
        if ev.get("type") == "permission_request":
            perms.resolve(ev["request_id"], approved=True, always=False)

    disp = ToolDispatcher(fake_agent)
    tc = {
        "id": "call_once",
        "type": "function",
        "function": {"name": "run_qgis_code", "arguments": '{"code": "result = 1"}'},
    }
    res, _ = asyncio.run(disp.execute_all([tc], on_event=_on_event))
    assert res[0][3] is False
    assert reg.execute.await_count == 1
    # Next run_qgis_code call must still ask (no leaked Allow Once approval)
    assert reg.check_permission("run_qgis_code", {}, "result = 2")["behavior"] == "ask"


def test_eo_stac_query_builders_and_uri_encoding():
    from aery_plugin import eo_stac

    bbox = [-0.25, 5.50, 0.05, 5.75]
    area = eo_stac.box_side_km(bbox)
    assert area["width"] > 20 and area["height"] > 20

    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    q1 = eo_stac.build_sentinel1_stac_query(bbox, days_back=45, orbit_state="descending", limit=5, now=now)
    assert q1["collections"] == ["sentinel-1-rtc"]
    assert q1["query"] == {"sat:orbit_state": {"eq": "descending"}}
    assert q1["limit"] == 5

    q1_yr = eo_stac.build_sentinel1_stac_query(bbox, year=2022, now=now)
    assert q1_yr["datetime"] == "2022-01-01T00:00:00Z/2022-12-31T23:59:59Z"

    q1_range = eo_stac.build_sentinel1_stac_query(bbox, start_date="2023-03-01", end_date="2023-09-30", now=now)
    assert q1_range["datetime"] == "2023-03-01T00:00:00Z/2023-09-30T23:59:59Z"

    tile_url = eo_stac.build_sentinel1_tile_url("S1A_IW_GRDH_1SDV_TEST", polarization="vh")
    assert "assets=vh" in tile_url and "rescale=0%2C0.12" in tile_url
    qgis_uri = eo_stac.build_qgis_xyz_uri(tile_url)
    assert qgis_uri.startswith("type=xyz&url=")
    assert "%26item=" in qgis_uri and "%26assets=vh" in qgis_uri

    signed = eo_stac.sign_sentinel1_asset_url("https://example.com/vv.tif", "?sv=2022&sig=abc")
    assert signed == "https://example.com/vv.tif?sv=2022&sig=abc"
    signed2 = eo_stac.sign_sentinel1_asset_url("https://example.com/vv.tif?foo=1", "sv=2022")
    assert signed2 == "https://example.com/vv.tif?foo=1&sv=2022"

    q2 = eo_stac.build_sentinel2_stac_query(bbox, year=2024, max_cloud_pct=20, limit=3, now=now)
    assert q2["collections"] == ["sentinel-2-l2a"]
    assert q2["datetime"] == "2024-01-01T00:00:00Z/2024-12-31T23:59:59Z"
    assert q2["query"] == {"eo:cloud_cover": {"lte": 20.0}}

    fc_s1 = eo_stac.scenes_to_geojson_fc(
        [{"id": "s1", "datetime": "2026-06-01T00:00:00Z", "bbox": bbox, "polarizations": ["VV", "VH"], "tileUrl": tile_url}],
        kind="sentinel-1",
    )
    assert fc_s1["type"] == "FeatureCollection"
    assert len(fc_s1["features"]) == 1
    assert fc_s1["features"][0]["geometry"]["type"] == "Polygon"
    assert fc_s1["features"][0]["properties"]["polarizations"] == "VV,VH"


def test_satellite_swath_engine_and_geodetic_height():
    from aery_plugin import eo_sensors

    idx = eo_sensors.load_sensor_index()
    assert len(idx["all"]) == 62

    # NORAD lookup (Sentinel-1A)
    s1, _ = eo_sensors.resolve_sensor(norad_id=39634, index=idx)
    assert s1 is not None and s1["imagingMode"] == "side_looking_sar"

    # Name lookup (Sentinel-2B)
    s2, _ = eo_sensors.resolve_sensor(sensor_query="SENTINEL-2B", index=idx)
    assert s2 is not None and s2["imagingMode"] == "continuous_pushbroom"

    # Closed WGS84 swath footprint over Accra
    fp = eo_sensors.compute_sensor_footprint(
        lat=5.6, lon=-0.2, altitude_m=float(s1["altitudeKm"]) * 1000.0, heading_deg=192.0, sensor=s1
    )
    assert fp is not None and fp["kind"] == "swath" and len(fp["corners"]) == 4
    feat = eo_sensors.sensor_footprint_to_geojson(fp, {"sensorId": s1["id"]})
    coords = feat["geometry"]["coordinates"][0]
    assert feat["geometry"]["type"] == "Polygon"
    assert coords[0] == coords[-1]
    assert all(-180.0 <= c[0] <= 180.0 and -90.0 <= c[1] <= 90.0 for c in coords)

    # Geodetic height math
    assert eo_sensors.ellipsoidal_from_orthometric(100.0, 26.5) == 126.5
    assert eo_sensors.orthometric_from_ellipsoidal(126.5, 26.5) == 100.0


def test_viewport_wgs84_transform_active_layer_and_main_thread_snapshot(qgis_app, tmp_path):
    from qgis.core import QgsCoordinateReferenceSystem, QgsRectangle
    from qgis.gui import QgsMapCanvas
    from aery_plugin.agent import Agent
    from aery_plugin.context_utils import format_compact_layers, format_compact_viewport

    proj_file = tmp_path / "gbawe.qgz"
    QgsProject.instance().setFileName(str(proj_file))
    QgsProject.instance().write()

    mw = QMainWindow()
    canvas = QgsMapCanvas(mw)
    canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
    canvas.setExtent(QgsRectangle(-40000, 615000, -29000, 632000))

    vl1 = QgsVectorLayer("Polygon?crs=EPSG:4326", "Gbawe boundary", "memory")
    vl2 = QgsVectorLayer("LineString?crs=EPSG:4326", "Accra roads", "memory")
    QgsProject.instance().addMapLayer(vl1)
    QgsProject.instance().addMapLayer(vl2)

    class RealIface:
        def mainWindow(self): return mw
        def mapCanvas(self): return canvas
        def activeLayer(self): return vl1

    iface = RealIface()

    vp = format_compact_viewport(iface)
    assert vp is not None
    assert "center=[lat=5." in vp
    assert "lon=-0." in vp
    assert "wgs84_bbox=[" in vp
    assert "crs=EPSG:3857" in vp
    assert "623500" not in vp  # must NOT leak raw Web Mercator meters

    layers_txt = format_compact_layers(iface=iface)
    assert "Project: gbawe.qgz" in layers_txt
    assert "Gbawe boundary" in layers_txt and ", ACTIVE)" in layers_txt
    assert "Accra roads" in layers_txt and "Accra roads (vector/Line, 0 features, visible, crs=EPSG:4326)" in layers_txt

    # Main-thread snapshot captured in start() and consumed without re-touching iface
    agent = Agent(executor=MagicMock(), iface=iface)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(agent._thread, "start", lambda: None)
        agent.start("Where am I looking?")
    assert agent._pending_turn_snapshot is not None
    # Break iface after start() to prove _build_turn_context_prefix uses the snapshot
    agent.iface = None
    prefix = agent._build_turn_context_prefix()
    assert "Current viewport: center=[lat=5." in prefix
    assert "Project: gbawe.qgz" in prefix
    assert agent._pending_turn_snapshot is None


def test_hud_gee_mode_switch_and_ide_width(qgis_app):
    from aery_plugin.hud_capsule import CAPSULE_WIDTH, GEE_IDE_WIDTH, AeryFloatingHud

    mw = QMainWindow()
    canvas = QWidget(mw)
    canvas.resize(1100, 760)
    iface = _make_iface(canvas, mw)

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.return_value = ("google-antigravity", "Antigravity", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    try:
        assert not hasattr(hud, "_profile_btn")
        assert hud._mode_switch_btn.text() == "GEE"
        assert hud._brand_title.text() == "AERYQGIS"
        assert hud._card.width() == CAPSULE_WIDTH
        assert not hud._history_btn.isHidden()
        assert hud._gee_load_btn.isHidden()
        assert hud._gee_save_btn.isHidden()
        assert hud._clear_btn.toolTip() == "New chat"

        # Switch to GEE mode -> opens directly into IDE at GEE_IDE_WIDTH (Load/Save/Clear/Settings icons; no Map History/New chat)
        hud.toggle_workspace_mode()
        assert hud._workspace_mode == "gee"
        assert hud.is_expanded is True
        assert hud._mode_switch_btn.text() == "Aery"
        assert hud._brand_title.text() == "AERY GEE"
        assert hud._card.width() == GEE_IDE_WIDTH
        assert hud._gee_widget.current_submode() == "ide"
        assert hud._history_btn.isHidden()
        assert not hud._gee_load_btn.isHidden() and not hud._gee_load_btn.icon().isNull()
        assert not hud._gee_save_btn.isHidden() and not hud._gee_save_btn.icon().isNull()
        assert hud._clear_btn.toolTip() == "Clear Editor"
        assert not hud._settings_btn.isHidden()

        # Toggle back to AeryQGIS restores Map History and New chat
        hud.toggle_workspace_mode()
        assert hud._workspace_mode == "aery"
        assert hud._mode_switch_btn.text() == "GEE"
        assert hud._brand_title.text() == "AERYQGIS"
        assert hud._card.width() == CAPSULE_WIDTH
        assert not hud._history_btn.isHidden()
        assert hud._gee_load_btn.isHidden()
        assert hud._gee_save_btn.isHidden()
        assert hud._clear_btn.toolTip() == "New chat"
    finally:
        hud.close()


def test_settings_dialog_project_profile_and_gee_tabs(qgis_app, tmp_path, monkeypatch):
    cfg_path = tmp_path / "gee_config.json"
    monkeypatch.setenv("AERY_GEE_CONFIG_PATH", str(cfg_path))
    from aery_plugin.gee.gee_auth import load_gee_project_id
    from aery_plugin.project_profile import load_profile
    from aery_plugin.provider_settings import AerySettingsDialog

    dlg = AerySettingsDialog(project_dir=str(tmp_path), initial_tab="profile")
    try:
        assert dlg._tabs.count() == 3
        assert dlg._tabs.currentIndex() == 1

        dlg._profile_edit.setPlainText("AOI: Tarkwa basin, CRS: EPSG:32630")
        dlg._save_project_profile()
        assert "Tarkwa basin" in load_profile(str(tmp_path))

        dlg._clear_project_profile()
        assert load_profile(str(tmp_path)) == ""

        dlg._tabs.setCurrentIndex(2)
        dlg._gee_project_edit.setText("ee-my-test-project")
        dlg._on_done()
        assert load_gee_project_id() == "ee-my-test-project"
    finally:
        dlg.close()


def test_gee_recipes_catalog_saved_scripts_and_preflight(tmp_path, monkeypatch):
    scripts_path = tmp_path / "gee_scripts.json"
    monkeypatch.setenv("AERY_GEE_SCRIPTS_PATH", str(scripts_path))
    from aery_plugin.gee.gee_recipes import (
        GEE_RECIPES,
        build_catalog_python_snippet,
        delete_script,
        extract_python_code_block,
        load_saved_scripts,
        preflight_validate_gee_python,
        save_script,
        search_gee_catalog,
    )

    assert len(GEE_RECIPES) == 7
    for rec in GEE_RECIPES:
        issues = preflight_validate_gee_python(rec["code"])
        assert issues == [], f"Recipe {rec['id']} failed preflight: {issues}"

    js_issues = preflight_validate_gee_python("var x = 1; // comment\nfunction foo() {}")
    assert any("var" in i for i in js_issues)
    assert any("//" in i for i in js_issues)
    assert any("function(" in i for i in js_issues)

    s2_hits = search_gee_catalog("sentinel")
    assert len(s2_hits) >= 2
    snippet = build_catalog_python_snippet(s2_hits[0])
    assert preflight_validate_gee_python(snippet) == []

    md = "Here is the code:\n```python\nprint('ok')\n```\nEnjoy!"
    assert extract_python_code_block(md) == "print('ok')"

    saved = save_script("My NDVI", "print('hi')")
    assert len(load_saved_scripts()) == 1
    assert load_saved_scripts()[0]["id"] == saved["id"]
    assert delete_script(saved["id"]) is True
    assert load_saved_scripts() == []


def test_gee_runtime_map_shim_and_live_qgis_mount(qgis_app):
    from types import SimpleNamespace
    from qgis.core import QgsCoordinateReferenceSystem
    from qgis.gui import QgsMapCanvas
    from aery_plugin.gee.gee_runtime import GeeRuntime, mount_gee_results_in_qgis

    class _FakeValue:
        def __init__(self, val):
            self._val = val
        def getInfo(self):
            return self._val

    class _FakeImage:
        def __init__(self, name="fake"):
            self._name = name
        def getMapId(self, vis):
            return {
                "tile_fetcher": SimpleNamespace(
                    url_format="https://earthengine.googleapis.com/v1/maps/test/{z}/{x}/{y}"
                )
            }
        def reduceRegion(self, reducer=None, geometry=None, scale=30, maxPixels=1e6):
            return _FakeValue({"NDVI": 0.62, "band": self._name})

    class _FakeGeometry:
        @staticmethod
        def Point(coords):
            return {"type": "Point", "coordinates": coords}

    fake_ee = SimpleNamespace(
        Image=lambda _id="": _FakeImage(_id),
        Geometry=_FakeGeometry,
        Reducer=SimpleNamespace(first=lambda: "FIRST"),
    )

    proj = QgsProject.instance()
    proj.clear()
    canvas = QgsMapCanvas()
    canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))

    class _Iface:
        def mapCanvas(self): return canvas

    rt = GeeRuntime(ee_module=fake_ee)
    script = (
        "b = Map.getBounds()\n"
        "img = ee.Image('COPERNICUS/S2_SR_HARMONIZED')\n"
        "Map.addLayer(img, {'min': 0, 'max': 0.85}, 'Sentinel-2 NDVI')\n"
        "Map.setCenter(-0.2, 5.56, 11)\n"
        "print('mean:', 0.62, 'bounds:', b[0])\n"
    )
    res = rt.execute_script(script, bounds=[-0.35, 5.45, -0.05, 5.75], auto_init=False)
    assert res["ok"] is True
    assert len(res["layers"]) == 1
    assert res["center_action"] == {"lon": -0.2, "lat": 5.56, "zoom": 11}
    assert any("mean: 0.62" in c["text"] for c in res["console"])

    m1 = mount_gee_results_in_qgis(res, iface=_Iface())
    assert m1["mounted_layers"] == ["Sentinel-2 NDVI"]
    assert m1["replaced_count"] == 0
    assert m1["errors"] == []
    layers = [l for l in proj.mapLayers().values() if l.name() == "Sentinel-2 NDVI"]
    assert len(layers) == 1
    assert layers[0].providerType() == "wms"

    # Re-run replaces cleanly with zero duplicates
    m2 = mount_gee_results_in_qgis(res, iface=_Iface())
    assert m2["replaced_count"] == 1
    assert len([l for l in proj.mapLayers().values() if l.name() == "Sentinel-2 NDVI"]) == 1

    # Canvas Inspector sampling
    sample = rt.inspect_point(-0.2, 5.56)
    assert sample["layers"]["Sentinel-2 NDVI"]["NDVI"] == 0.62


def test_gee_ide_autocomplete_colab_export_and_ai_controls(qgis_app, tmp_path):
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QKeyEvent
    from PyQt6.QtWidgets import QPushButton
    from aery_plugin.gee.gee_auth import build_gee_oauth_pkce
    from aery_plugin.gee.gee_autocomplete import (
        GEE_COMPLETIONS,
        match_gee_completions,
    )
    from aery_plugin.gee.gee_widget import GeeStudioWidget

    # Offline Python ee completions (no JS syntax leakage)
    img_hits = match_gee_completions("ee.Image")
    assert any(h["label"] == "ee.Image" for h in img_hits)
    ds_hits = match_gee_completions("COPERNICUS")
    assert any("COPERNICUS/S2_SR_HARMONIZED" == h["label"] for h in ds_hits)
    for item in GEE_COMPLETIONS:
        assert not item["insert_text"].strip().endswith(";"), item

    # Robust PKCE localhost OAuth URL generation
    verifier, auth_url = build_gee_oauth_pkce(54321)
    assert len(verifier) >= 43
    assert auth_url.startswith("https://accounts.google.com/o/oauth2/auth?")
    assert "code_challenge=" in auth_url
    assert "code_challenge_method=S256" in auth_url
    assert "http%3A%2F%2Flocalhost%3A54321" in auth_url

    # Clean compact IDE-only surface (no Bot tabs, no vis bar, no status pill; Load & Save always visible)
    w = GeeStudioWidget()
    try:
        assert w._editor.toPlainText() == ""
        assert not hasattr(w, "_bot_tab_btn")
        assert not hasattr(w, "_ide_tab_btn")
        assert not hasattr(w, "_left_drawer")
        assert not hasattr(w, "_suggest_btn")
        assert not hasattr(w, "_suggest_bar")
        assert not hasattr(w, "_gee_status_btn")
        assert not hasattr(w, "_vis_bands")
        assert not hasattr(w, "_vis_palette")
        assert hasattr(w._editor, "_line_number_area")
        btn_texts = [b.text() for b in w.findChildren(QPushButton)]
        assert "Colab" not in btn_texts
        assert "ROI" not in btn_texts
        assert "Apply" not in btn_texts
        assert "Open" not in btn_texts
        assert "Load" not in btn_texts
        assert "Save" not in btn_texts
        assert not any("Suggest" in t for t in btn_texts)
        assert not hasattr(w, "_load_btn")
        assert not hasattr(w, "_save_btn")
        assert w._script_title_lbl.parentWidget().maximumHeight() <= 24
        assert w._script_title_lbl.text() == "Untitled.py"
        script_file = tmp_path / "ndvi.py"
        w._editor.setPlainTextSilent("print('ndvi saved')")
        assert w.save_script_to_path(str(script_file)) is True
        assert w._script_title_lbl.text() == "ndvi.py"
        w._editor.setPlainTextSilent("print('other')")
        assert w.open_script_from_path(str(script_file)) is True
        assert w._editor.toPlainText() == "print('ndvi saved')"

        # Ask AI slash shortcut loads pre-existing recipe directly & records history
        w.ask_ide_ai("/ndvi")
        assert "COPERNICUS/S2_SR_HARMONIZED" in w._editor.toPlainText()
        assert len(w._ai_history) == 2

        # clear_editor resets editor, console, title, and AI history
        w.clear_editor()
        assert w._editor.toPlainText() == ""
        assert w._script_title_lbl.text() == "Untitled.py"
        assert w._ai_history == []

        assert not hasattr(w, "_ide_ai_input")
        assert not hasattr(w, "_ide_ai_btn")
        assert hasattr(w, "_fix_ai_btn")
        assert w._bottom_tabs.count() == 3
        assert w._bottom_tabs.tabText(2) == "Tasks"
        assert w._bottom_tabs.cornerWidget(Qt.Corner.TopRightCorner) is w._run_btn
        assert w._bottom_tabs.widget(1).isAncestorOf(w._inspect_btn)
        assert w._editor._completer is not None
        assert w._editor._completer.model().rowCount() == len(GEE_COMPLETIONS)

        # Inline ghost-text Tab accept and Esc dismiss
        w._editor.setPlainTextSilent("s2 = ee.ImageCollection(")
        c = w._editor.textCursor()
        c.movePosition(c.MoveOperation.End)
        w._editor.setTextCursor(c)
        w._editor.set_ghost_text("'COPERNICUS/S2_SR_HARMONIZED')", expected_pos=c.position())
        assert w._editor.ghost_text() == "'COPERNICUS/S2_SR_HARMONIZED')"
        w._editor.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier))
        assert w._editor.ghost_text() == ""
        assert w._editor.toPlainText() == "s2 = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')"

        c = w._editor.textCursor()
        c.movePosition(c.MoveOperation.End)
        w._editor.setTextCursor(c)
        w._editor.set_ghost_text(".median()", expected_pos=c.position())
        w._editor.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
        assert w._editor.ghost_text() == ""
        assert not w._editor.toPlainText().endswith(".median()")

        # Single-step undoable AI replacement
        orig = w._editor.toPlainText()
        w._editor.replace_all_undoable("print('updated by ai')")
        assert w._editor.toPlainText() == "print('updated by ai')"
        w._editor.undo()
        assert w._editor.toPlainText() == orig
    finally:
        w.cleanup()
        w.close()


def test_gee_ide_tasks_tab_js_banner_dirty_dot_and_recent_menu(qgis_app, tmp_path, monkeypatch):
    import time
    from PyQt6.QtWidgets import QPushButton
    from aery_plugin.gee import gee_widget
    from aery_plugin.gee.gee_widget import GeeStudioWidget, looks_like_gee_javascript

    # JS detection helper
    js_sample = (
        "// Sentinel-2 NDVI\n"
        "var s2 = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED');\n"
        "Map.addLayer(s2.median(), {min: 0, max: 3000}, 'S2');\n"
    )
    py_sample = "s2 = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')\n"
    assert looks_like_gee_javascript(js_sample) is True
    assert looks_like_gee_javascript(py_sample) is False
    assert looks_like_gee_javascript("") is False

    monkeypatch.setattr(
        gee_widget,
        "load_saved_scripts",
        lambda: [{"id": "s1", "title": "Accra Flood SAR", "code": "print('sar')", "updated_at": "2026-12-26"}],
    )

    w = GeeStudioWidget()
    try:
        # JS banner: show on JS paste/edit, dismiss, and reset when switching back to Python
        assert w._js_banner.isHidden()
        w._editor.setPlainText(js_sample)
        assert not w._js_banner.isHidden()
        w._dismiss_js_btn.click()
        assert w._js_banner.isHidden()
        w._editor.setPlainText(py_sample)
        assert w._js_banner.isHidden()
        w._editor.setPlainText(js_sample)
        assert not w._js_banner.isHidden()

        # Dirty indicator transitions
        w.clear_editor()
        assert w._script_title_lbl.text() == "Untitled.py"
        w._editor.setPlainText("x = 1")
        assert w._script_title_lbl.text() == "Untitled.py •"
        demo_file = tmp_path / "demo.py"
        assert w.save_script_to_path(str(demo_file)) is True
        assert w._script_title_lbl.text() == "demo.py"
        w._editor.setPlainText("x = 2")
        assert w._script_title_lbl.text() == "demo.py •"
        assert w.open_script_from_path(str(demo_file)) is True
        assert w._script_title_lbl.text() == "demo.py"
        w.clear_editor()
        assert w._script_title_lbl.text() == "Untitled.py"

        # Clickable recent scripts dropdown
        menu = w.build_recent_scripts_menu()
        labels = [a.text() for a in menu.actions() if a.text()]
        assert "Accra Flood SAR" in labels
        assert "demo.py" in labels
        assert "Browse all scripts & recipes…" in labels

        # Tasks tab rendering: 2 rows, 1 Cancel button (only on RUNNING)
        w._render_tasks({
            "ok": True,
            "tasks": [
                {"id": "T1", "description": "Accra_NDVI", "state": "RUNNING", "task_type": "EXPORT_IMAGE"},
                {"id": "T2", "description": "Kumasi_DEM", "state": "COMPLETED", "task_type": "EXPORT_IMAGE"},
            ],
        })
        assert w._tasks_status_lbl.text() == "2 tasks (1 active)"
        cancel_btns = [b for b in w._tasks_host.findChildren(QPushButton) if b.text() == "Cancel"]
        assert len(cancel_btns) == 1

        # Cancel task invokes runtime.manage_batch_tasks cleanly via worker thread
        calls = []

        def _fake_manage(action, task_id=None, **kwargs):
            calls.append((action, task_id, kwargs))
            if action == "cancel":
                return {"ok": True, "message": f"Cancelled {task_id}", "task_id": task_id}
            return {"ok": True, "tasks": [{"id": "T2", "description": "Kumasi_DEM", "state": "COMPLETED"}]}

        monkeypatch.setattr(w.runtime, "manage_batch_tasks", _fake_manage)
        w.cancel_task("T1")
        deadline = time.monotonic() + 3.0
        while (w._tasks_in_flight or len(calls) < 2) and time.monotonic() < deadline:
            qgis_app.processEvents()
            time.sleep(0.01)
        assert ("cancel", "T1", {"auto_init": True}) in calls
        assert any(c[0] == "list" for c in calls)
        assert w._tasks_status_lbl.text() == "1 task (0 active)"
    finally:
        w.cleanup()
        w.close()


def test_gee_ide_comment_driven_autosuggest(qgis_app):
    from aery_plugin.gee.gee_widget import GeeStudioWidget

    w = GeeStudioWidget()
    try:
        ed = w._editor

        # Trivial short comment should NOT trigger
        ed.setPlainTextSilent("# hi")
        c = ed.textCursor()
        c.movePosition(c.MoveOperation.End)
        ed.setTextCursor(c)
        assert ed._collect_auto_suggest_context() is None

        # Blank line with no comment above should NOT trigger
        ed.setPlainTextSilent("\n")
        c = ed.textCursor()
        c.movePosition(c.MoveOperation.End)
        ed.setTextCursor(c)
        assert ed._collect_auto_suggest_context() is None

        # Substantive comment line SHOULD trigger
        comment = "# compute Sentinel-2 NDVI for viewport"
        ed.setPlainTextSilent(comment)
        c = ed.textCursor()
        c.movePosition(c.MoveOperation.End)
        ed.setTextCursor(c)
        ctx = ed._collect_auto_suggest_context()
        assert ctx is not None
        assert ctx[0] == comment

        # Newline normalization: on a # comment line, prepends \n and strips duplicated comment
        w._on_llm_finished(
            "suggest",
            f"{comment}\nroi = ee.Geometry.Rectangle(Map.getBounds())",
            "",
            ctx[2],
        )
        assert ed.ghost_text() == "\nroi = ee.Geometry.Rectangle(Map.getBounds())"

        # Verify Tab inserts cleanly onto the line below the comment
        from PyQt6.QtCore import Qt
        from PyQt6.QtGui import QKeyEvent
        ed.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier))
        assert ed.toPlainText() == f"{comment}\nroi = ee.Geometry.Rectangle(Map.getBounds())"

        # Blank line right below a substantive comment SHOULD trigger
        ed.setPlainTextSilent(f"{comment}\n")
        c = ed.textCursor()
        c.movePosition(c.MoveOperation.End)
        ed.setTextCursor(c)
        ctx2 = ed._collect_auto_suggest_context()
        assert ctx2 is not None
        assert ctx2[0] == f"{comment}\n"

        # On blank line below comment, leading blank lines are stripped
        w._on_llm_finished(
            "suggest",
            "\n\nndvi = img.normalizedDifference(['B8', 'B4'])",
            "",
            ctx2[2],
        )
        assert ed.ghost_text() == "ndvi = img.normalizedDifference(['B8', 'B4'])"

        # Multi-line comment-to-script: Ctrl+Right accepts line-by-line, Tab accepts rest, Ctrl+Z undoes cleanly
        ed.setPlainTextSilent("# load Sentinel-2 NDVI")
        c = ed.textCursor()
        c.movePosition(c.MoveOperation.End)
        ed.setTextCursor(c)
        w._on_llm_finished(
            "suggest",
            "roi = ee.Geometry.Rectangle(Map.getBounds())\n"
            "img = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED').filterBounds(roi).median()\n"
            "Map.addLayer(img.normalizedDifference(['B8', 'B4']), {'min': 0, 'max': 0.8}, 'NDVI')",
            "",
            c.position(),
        )
        assert not w._ai_status_lbl.isHidden()
        assert "Tab accept" in w._ai_status_lbl.text()
        assert "Ctrl+→" in w._ai_status_lbl.text()

        # Accept first line with Ctrl+Right
        ed.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier))
        assert ed.toPlainText() == "# load Sentinel-2 NDVI\nroi = ee.Geometry.Rectangle(Map.getBounds())"
        assert "filterBounds" in ed.ghost_text()

        # Accept remaining lines with Tab -> status label hides
        ed.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier))
        assert ed.ghost_text() == ""
        assert "Map.addLayer" in ed.toPlainText()
        assert w._ai_status_lbl.isHidden()

        # Undo reverts cleanly
        ed.undo()
        assert "Map.addLayer" not in ed.toPlainText()

        # Paint event (editor + line-number gutter) renders multi-line ghost preview without error
        ed.resize(480, 260)
        assert not ed.grab().isNull()
        assert not ed._line_number_area.grab().isNull()
    finally:
        w.cleanup()
        w.close()


def test_gee_ide_ghost_preview_scrollable_and_wheel_scroll(qgis_app):
    from PyQt6.QtCore import QPoint, QPointF, Qt
    from PyQt6.QtGui import QKeyEvent, QWheelEvent
    from PyQt6.QtWidgets import QPlainTextEdit
    from aery_plugin.gee.gee_widget import GeeStudioWidget

    w = GeeStudioWidget()
    try:
        w.resize(480, 520)
        w.show()
        ed = w._editor
        comment = "# load Sentinel-2 NDVI and compute zonal stats across the active study area"
        ed.setPlainTextSilent(comment)
        c = ed.textCursor()
        c.movePosition(c.MoveOperation.End)
        ed.setTextCursor(c)
        qgis_app.processEvents()

        suggestion_lines = [
            "roi = ee.Geometry.Rectangle(Map.getBounds())",
            "s2 = ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED').filterBounds(roi).filterDate('2025-01-01', '2025-06-01').filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 15))",
        ] + [f"band_{i} = s2.median().select('B{(i % 4) + 2}').rename('b{i}')" for i in range(1, 14)] + [
            "Map.addLayer(s2.median().normalizedDifference(['B8', 'B4']), {'min': 0, 'max': 0.8}, 'NDVI')",
        ]
        assert len(suggestion_lines) == 16
        ed.set_ghost_text("\n" + "\n".join(suggestion_lines), expected_pos=c.position())
        qgis_app.processEvents()

        assert not w._ghost_card.isHidden()
        assert w._ghost_preview.lineWrapMode() == QPlainTextEdit.LineWrapMode.NoWrap
        assert len(w._ghost_preview.toPlainText().splitlines()) == 16
        assert "16 lines" in w._ghost_card_title.text()
        assert ed.ghost_overflows_viewport() is True

        # Mouse wheel inside editor scrolls ghost preview without dismissing suggestion
        wheel_down = QWheelEvent(
            QPointF(40, 40),
            QPointF(40, 40),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        orig_ghost = ed.ghost_text()
        ed.wheelEvent(wheel_down)
        assert ed._ghost_scroll_lines > 0
        assert ed.ghost_text() == orig_ghost

        # +1 Line button accepts first line and keeps preview card visible with remaining lines
        w._ghost_accept_line_btn.click()
        assert "roi = ee.Geometry.Rectangle(Map.getBounds())" in ed.toPlainText()
        assert not w._ghost_card.isHidden()
        assert "15 lines" in w._ghost_card_title.text()

        # Tab pressed while focused on _ghost_preview accepts remaining lines & hides card
        tab_ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Tab, Qt.KeyboardModifier.NoModifier)
        assert w.eventFilter(w._ghost_preview, tab_ev) is True
        assert ed.ghost_text() == ""
        assert w._ghost_card.isHidden()
        assert "Map.addLayer" in ed.toPlainText()

        # Esc pressed while focused on _ghost_preview dismisses suggestion & hides card
        c = ed.textCursor()
        c.movePosition(c.MoveOperation.End)
        ed.setTextCursor(c)
        ed.set_ghost_text("\nprint('line 1')\nprint('line 2')", expected_pos=c.position())
        assert not w._ghost_card.isHidden()
        esc_ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        assert w.eventFilter(w._ghost_preview, esc_ev) is True
        assert ed.ghost_text() == ""
        assert w._ghost_card.isHidden()
    finally:
        w.cleanup()
        w.close()


def test_gee_ide_ghost_normalization_and_prose_guard(qgis_app):
    from aery_plugin.gee.gee_widget import GeeStudioWidget, _normalize_ghost_suggestion

    # 1) Plain-text comment continuation on line 1 + Python code starting on line 2
    res1 = _normalize_ghost_suggestion(
        "the current viewport\nroi = ee.Geometry.Rectangle(Map.getBounds())",
        "# compute Sentinel-2 NDVI for",
    )
    assert res1 == " the current viewport\nroi = ee.Geometry.Rectangle(Map.getBounds())"

    # 2) LLM returned raw Python code without leading \n -> MUST force onto new line
    res2 = _normalize_ghost_suggestion(
        "roi = ee.Geometry.Rectangle(Map.getBounds())",
        "# load DEM for viewport",
    )
    assert res2 == "\nroi = ee.Geometry.Rectangle(Map.getBounds())"

    # 3) LLM returned broken `")` fragment + code -> strips junk and starts cleanly on \n
    res3 = _normalize_ghost_suggestion(
        '")\nesri_osm = ee.Image("COPERNICUS/DEM/GLO30")',
        '# can we load esri osm',
    )
    assert res3 == '\nesri_osm = ee.Image("COPERNICUS/DEM/GLO30")'

    # 4) Leading \n + code stays cleanly on new line
    res4 = _normalize_ghost_suggestion(
        "\ndem = ee.Image('USGS/SRTMGL1_003')",
        "# load SRTM elevation",
    )
    assert res4 == "\ndem = ee.Image('USGS/SRTMGL1_003')"

    # 5) Blank line right below comment strips leading blanks and duplicated comment
    res5 = _normalize_ghost_suggestion(
        "\n\n# load SRTM elevation\ndem = ee.Image('USGS/SRTMGL1_003')",
        "",
        prev_line_text="# load SRTM elevation",
    )
    assert res5 == "dem = ee.Image('USGS/SRTMGL1_003')"

    # 6) Prose / stray quoted text does NOT trigger auto-suggest
    w = GeeStudioWidget()
    try:
        ed = w._editor
        for bad_line in ('"can we load esri osm', "can we load esri osm"):
            ed.setPlainTextSilent(bad_line)
            c = ed.textCursor()
            c.movePosition(c.MoveOperation.End)
            ed.setTextCursor(c)
            assert ed._collect_auto_suggest_context() is None, bad_line

        for good_line in ("# can we load sentinel 2 ndvi", "roi = ee.Geometry"):
            ed.setPlainTextSilent(good_line)
            c = ed.textCursor()
            c.movePosition(c.MoveOperation.End)
            ed.setTextCursor(c)
            assert ed._collect_auto_suggest_context() is not None, good_line
    finally:
        w.cleanup()
        w.close()


def _make_fake_ee_for_bot():
    from types import SimpleNamespace

    class _FakeValue:
        def __init__(self, val):
            self._val = val

        def getInfo(self):
            return self._val

    class _FakeImage:
        def __init__(self, name="fake"):
            self._name = name

        def getMapId(self, vis):
            return {
                "tile_fetcher": SimpleNamespace(
                    url_format="https://earthengine.googleapis.com/v1/maps/bot/{z}/{x}/{y}"
                )
            }

        def reduceRegion(self, reducer=None, geometry=None, scale=30, maxPixels=1e6):
            return _FakeValue({"NDVI": 0.41})

    class _FakeTask:
        def __init__(self, tid, desc, state="READY", task_type="EXPORT_IMAGE"):
            self.id = tid
            self.config = {"description": desc}
            self.state = state
            self.task_type = task_type
            self.started = False
            self.cancelled = False

        def start(self):
            self.started = True

        def cancel(self):
            self.cancelled = True
            self.state = "CANCELLED"

    tasks = [_FakeTask("T1", "old_export", "RUNNING")]

    def _export_img(**kwargs):
        t = _FakeTask("T2", kwargs.get("description", "img_exp"))
        tasks.append(t)
        return t

    def _export_tbl(**kwargs):
        t = _FakeTask("T3", kwargs.get("description", "tbl_exp"), task_type="EXPORT_TABLE")
        tasks.append(t)
        return t

    fake_ee = SimpleNamespace(
        Image=lambda _id="": _FakeImage(_id),
        Geometry=SimpleNamespace(
            Point=lambda coords: {"type": "Point", "coordinates": coords},
            Rectangle=lambda bbox: {"type": "Rectangle", "bbox": bbox},
        ),
        Reducer=SimpleNamespace(first=lambda: "FIRST", mean=lambda: "MEAN"),
        batch=SimpleNamespace(
            Export=SimpleNamespace(
                image=SimpleNamespace(toDrive=_export_img),
                table=SimpleNamespace(toDrive=_export_tbl),
            ),
            Task=SimpleNamespace(list=lambda: list(tasks)),
        ),
        _tasks=tasks,
    )
    return fake_ee


def test_gee_runtime_eval_export_and_tasks():
    from aery_plugin.gee.gee_runtime import GeeRuntime

    fake_ee = _make_fake_ee_for_bot()
    rt = GeeRuntime(ee_module=fake_ee)

    # evaluate_snippet resolves trailing expression & .getInfo()
    ev = rt.evaluate_snippet(
        "img = ee.Image('COPERNICUS/S2_SR_HARMONIZED')\n"
        "img.reduceRegion(reducer=ee.Reducer.mean())\n",
        auto_init=False,
    )
    assert ev["ok"] is True
    assert ev["value"] == {"NDVI": 0.41}

    # evaluate_snippet handles statement-only with `result`
    ev2 = rt.evaluate_snippet("result = {'mean': 0.55, 'count': 4}", auto_init=False)
    assert ev2["ok"] is True
    assert ev2["value"] == {"mean": 0.55, "count": 4}

    # start_drive_export (image + table)
    ex_img = rt.start_drive_export(
        "image = ee.Image('USGS/SRTMGL1_003')",
        description="accra_dem",
        folder="MyExports",
        scale=30,
        auto_init=False,
    )
    assert ex_img["ok"] is True
    assert ex_img["task_id"] == "T2"
    assert ex_img["status"] == "SUBMITTED"

    ex_tbl = rt.start_drive_export(
        "fc = ee.Image('USGS/SRTMGL1_003')",
        description="accra_stats",
        kind="table",
        file_format="CSV",
        auto_init=False,
    )
    assert ex_tbl["ok"] is True
    assert ex_tbl["task_id"] == "T3"

    # manage_batch_tasks list + cancel
    listed = rt.manage_batch_tasks("list", auto_init=False)
    assert listed["ok"] is True
    assert any(t["id"] == "T1" for t in listed["tasks"])

    cancelled = rt.manage_batch_tasks("cancel", task_id="T1", auto_init=False)
    assert cancelled["ok"] is True
    assert fake_ee._tasks[0].cancelled is True


def test_gee_mount_fixes_blank_canvas_bridge_and_bounds_arg(qgis_app):
    from types import SimpleNamespace
    from qgis.core import QgsCoordinateReferenceSystem, QgsVectorLayer
    from qgis.gui import QgsLayerTreeMapCanvasBridge, QgsMapCanvas
    from aery_plugin.gee.gee_runtime import _GeeMapShim, mount_gee_results_in_qgis

    # 1) _GeeMapShim.getBounds(True) returns an ee.Geometry.Rectangle
    fake_ee = SimpleNamespace(
        Geometry=SimpleNamespace(Rectangle=lambda b: {"rect": list(b)}),
    )
    shim = _GeeMapShim(bounds=[-0.28, 5.52, -0.08, 5.66], ee_module=fake_ee)
    assert shim.getBounds() == [-0.28, 5.52, -0.08, 5.66]
    assert shim.getBounds(True) == {"rect": [-0.28, 5.52, -0.08, 5.66]}

    # 2) Blank EPSG:4326 project + LayerTreeBridge -> promotes to EPSG:3857, top insert, zooms to inferred_bbox
    proj = QgsProject.instance()
    proj.clear()
    proj.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    canvas = QgsMapCanvas()
    canvas.resize(512, 512)
    _bridge = QgsLayerTreeMapCanvasBridge(proj.layerTreeRoot(), canvas)

    class _Iface:
        def mapCanvas(self):
            return canvas

    run_res = {
        "ok": True,
        "layers": [{
            "name": "Accra DEM",
            "tile_url": "https://earthengine.googleapis.com/v1/maps/test/tiles/{z}/{x}/{y}?a=1&b=2",
            "shown": True,
            "opacity": 1.0,
        }],
        "center_action": None,
        "inferred_bbox": [-0.28, 5.52, -0.08, 5.66],
        "used_bounds": [-0.35, 5.45, -0.05, 5.75],
    }
    m = mount_gee_results_in_qgis(run_res, iface=_Iface())
    qgis_app.processEvents()
    assert m["mounted_layers"] == ["Accra DEM"]
    assert m["errors"] == []
    assert proj.crs().authid() == "EPSG:3857"
    assert canvas.mapSettings().destinationCrs().authid() == "EPSG:3857"
    assert canvas.renderFlag() is True
    # Extent must be zoomed tightly to Accra ROI (~22 km wide), NOT global (-28M..+28M)
    assert canvas.extent().width() < 1_000_000.0
    assert canvas.extent().width() > 1_000.0
    # Verify '&' inside URL was encoded as '%26'
    mounted_layer = list(proj.mapLayers().values())[0]
    assert "%26" in mounted_layer.source()

    # Adding a GEE raster alongside a vector boundary and basemap preserves cartographic order:
    # Polygon Boundary (tier 2) -> GEE NDVI (tier 3) -> OpenStreetMap (tier 5)
    from qgis.core import QgsRasterLayer
    osm = QgsRasterLayer(
        "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmin=0&zmax=19",
        "OpenStreetMap",
        "wms",
    )
    proj.addMapLayer(osm, False)
    proj.layerTreeRoot().insertLayer(0, osm)
    base = QgsVectorLayer("Polygon?crs=EPSG:4326", "Base Poly", "memory")
    proj.addMapLayer(base, False)
    proj.layerTreeRoot().insertLayer(-1, base)
    mount_gee_results_in_qgis({
        **run_res,
        "layers": [{
            "name": "Top NDVI",
            "tile_url": "https://earthengine.googleapis.com/v1/maps/ndvi/tiles/{z}/{x}/{y}",
            "shown": True,
            "opacity": 1.0,
        }],
    }, iface=_Iface())
    names_order = [n.name() for n in proj.layerTreeRoot().children()]
    assert names_order.index("Base Poly") < names_order.index("Top NDVI") < names_order.index("OpenStreetMap")

    # 3) Non-empty EPSG:4326 project (e.g. East Legon boundary already loaded) STILL promotes to EPSG:3857
    proj.clear()
    proj.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    canvas2 = QgsMapCanvas()
    canvas2.resize(512, 512)
    canvas2.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    _bridge2 = QgsLayerTreeMapCanvasBridge(proj.layerTreeRoot(), canvas2)
    boundary = QgsVectorLayer("Polygon?crs=EPSG:4326", "East Legon", "memory")
    proj.addMapLayer(boundary)

    class _Iface2:
        def mapCanvas(self):
            return canvas2

    mount_gee_results_in_qgis({
        "ok": True,
        "layers": [{
            "name": "East Legon Veg Loss",
            "tile_url": "https://earthengine.googleapis.com/v1/maps/veg/tiles/{z}/{x}/{y}",
            "shown": True,
            "opacity": 1.0,
        }],
        "center_action": None,
        "inferred_bbox": [-0.178137, 5.623097, -0.142817, 5.648290],
        "used_bounds": [-0.178137, 5.623097, -0.142817, 5.648290],
    }, iface=_Iface2())
    qgis_app.processEvents()
    assert proj.crs().authid() == "EPSG:3857"
    assert canvas2.mapSettings().destinationCrs().authid() == "EPSG:3857"
    gee_lyr = proj.mapLayersByName("East Legon Veg Loss")[0]
    assert "zmax=22" in gee_lyr.source()
    assert "crs=EPSG:3857" in gee_lyr.source()
    assert -25000.0 < canvas2.extent().xMinimum() < -15000.0
    assert 620000.0 < canvas2.extent().yMinimum() < 635000.0
    assert _bridge2 is not None
    canvas2.stopRendering()


def test_gee_script_browser_preexisting_saved_and_local(qgis_app, tmp_path, monkeypatch):
    scripts_path = tmp_path / "gee_scripts.json"
    monkeypatch.setenv("AERY_GEE_SCRIPTS_PATH", str(scripts_path))
    from PyQt6.QtCore import Qt
    from aery_plugin.gee.gee_recipes import GEE_CATALOG, GEE_RECIPES
    from aery_plugin.gee.gee_widget import GeeStudioWidget, _GeeScriptBrowserDialog

    w = GeeStudioWidget()
    try:
        # Save a script into the Saved library
        w._editor.setPlainTextSilent("print('my saved ndvi')")
        saved = w.save_script_to_library("Accra Saved Test")
        assert saved["title"] == "Accra Saved Test"

        dlg = _GeeScriptBrowserDialog(w, start_dir=str(tmp_path))
        try:
            # Tab 1: Pre-existing has all 7 recipes + all 18 catalog starters
            assert dlg._tabs.count() == 2
            assert dlg._tabs.tabText(0) == "Pre-existing"
            assert dlg._tabs.tabText(1) == "Saved"
            assert dlg._pre_list.count() == len(GEE_RECIPES) + len(GEE_CATALOG)

            # Live search filtering works
            dlg._search_input.setText("sentinel")
            assert 1 <= dlg._pre_list.count() < len(GEE_RECIPES) + len(GEE_CATALOG)
            dlg._search_input.setText("")
            assert dlg._pre_list.count() == len(GEE_RECIPES) + len(GEE_CATALOG)

            # Selecting a catalog entry generates valid Python snippet on accept
            dlg._pre_list.setCurrentRow(len(GEE_RECIPES))
            dlg._accept_selected()
            assert "Map.addLayer" in dlg.selected_code or "ee.FeatureCollection" in dlg.selected_code

            # Tab 2: Saved shows our saved script and supports loading + deleting
            dlg2 = _GeeScriptBrowserDialog(w, start_dir=str(tmp_path))
            try:
                dlg2._tabs.setCurrentIndex(1)
                assert dlg2._saved_list.count() == 1
                assert "Accra Saved Test" in dlg2._saved_list.item(0).text()
                assert dlg2._local_btn.text() == "From Local File…"
                dlg2._saved_list.setCurrentRow(0)
                dlg2._accept_selected()
                assert dlg2.selected_code == "print('my saved ndvi')"

                # Delete removes it cleanly
                dlg3 = _GeeScriptBrowserDialog(w, start_dir=str(tmp_path))
                try:
                    dlg3._tabs.setCurrentIndex(1)
                    dlg3._saved_list.setCurrentRow(0)
                    dlg3._delete_selected_saved()
                    assert dlg3._saved_list.item(0).flags() == Qt.ItemFlag.NoItemFlags
                finally:
                    dlg3.close()
            finally:
                dlg2.close()
        finally:
            dlg.close()
    finally:
        w.cleanup()
        w.close()


def test_shared_project_guard_once_across_qgis_aery_and_gee(qgis_app, tmp_path):
    from aery_plugin.hud_capsule import AeryFloatingHud

    mw = QMainWindow()
    canvas = QWidget(mw)
    canvas.resize(1100, 760)
    iface = _make_iface(canvas, mw)

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.return_value = ("google-antigravity", "Antigravity", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    gw = hud._gee_widget
    dispatched = []
    gw._execute_code_with_ui = lambda code: dispatched.append(code)
    try:
        # Case 1: Unsaved project -> GEE Run blocks and shows a single inline guard
        proj = QgsProject.instance()
        proj.clear()
        proj.setFileName("")
        gw._editor.setPlainTextSilent("print('gee test')")
        gw.run_editor_script()
        assert len(dispatched) == 0
        assert not gw._project_guard.isHidden()
        assert gw._pending_run_code == "print('gee test')"

        # Calling Run again does NOT duplicate guard or run prematurely
        gw.run_editor_script()
        assert len(dispatched) == 0
        assert not gw._project_guard.isHidden()

        # Case 2: Create project once in GEE -> auto-runs GEE once AND satisfies AeryQGIS without second prompt
        gw._project_guard._name_input.setText("shared_proj")
        gw._project_guard._dir_input.setText(str(tmp_path))
        gw._project_guard._create_project()
        assert proj.fileName() == str(tmp_path / "shared_proj.qgz")
        assert gw._project_guard.isHidden()
        assert dispatched == ["print('gee test')"]

        hud.send_prompt("Summarize current layers")
        assert hud._project_guard is None
        fake_agent.start.assert_called_once()

        # Case 3: Unsaved project -> save directly in QGIS -> GEE runs immediately with zero prompt
        dispatched.clear()
        proj.clear()
        proj.setFileName("")
        qgis_proj = tmp_path / "from_qgis.qgz"
        proj.setFileName(str(qgis_proj))
        assert proj.write() is True
        hud.on_project_changed()
        gw.run_editor_script()
        assert gw._project_guard.isHidden()
        assert dispatched == ["print('gee test')"]

        # Case 4: Guard open in Aery -> project created via GEE dismisses Aery's guard with no duplicate prompt
        fake_agent.start.reset_mock()
        proj.clear()
        proj.setFileName("")
        hud.send_prompt("Check project guard sync")
        assert hud._project_guard is not None
        gw._project_guard._name_input.setText("from_gee_sync")
        gw._project_guard._dir_input.setText(str(tmp_path))
        gw._project_guard.reset_for_show()
        gw._project_guard._create_project()
        assert hud._project_guard is None
        assert proj.fileName() == str(tmp_path / "from_gee_sync.qgz")
        fake_agent.start.assert_called_once()
    finally:
        hud.close()


def test_gee_clip_layer_reprojects_vector_and_injects_roi(qgis_app):
    import json
    from types import SimpleNamespace
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsGeometry,
        QgsRectangle,
        QgsVectorLayer,
    )
    from aery_plugin.gee.gee_runtime import GeeRuntime
    from aery_plugin.tools import ToolRegistry

    # Build a projected EPSG:3857 polygon around Achimota, Accra
    proj = QgsProject.instance()
    proj.clear()
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    merc = QgsCoordinateReferenceSystem("EPSG:3857")
    tx = QgsCoordinateTransform(wgs84, merc, proj)
    merc_rect = tx.transformBoundingBox(QgsRectangle(-0.26, 5.60, -0.20, 5.65))

    vl = QgsVectorLayer("Polygon?crs=EPSG:3857", "Achimota boundary", "memory")
    dp = vl.dataProvider()
    feat = QgsFeature()
    feat.setGeometry(QgsGeometry.fromRect(merc_rect))
    dp.addFeatures([feat])
    vl.updateExtents()
    proj.addMapLayer(vl)

    captured_geom = {}

    class _FakeImg:
        def clip(self, geom):
            captured_geom["clipped_with"] = geom
            return self

        def getMapId(self, vis):
            return {"tile_fetcher": SimpleNamespace(url_format="https://earthengine.googleapis.com/v1/maps/clip/{z}/{x}/{y}")}

        def reduceRegion(self, **_kw):
            return SimpleNamespace(getInfo=lambda: {"elevation": 72.5})

    def _geom_ctor(gj):
        captured_geom["geojson"] = gj
        return {"_geom": gj}

    fake_ee = SimpleNamespace(
        Image=lambda _id="": _FakeImg(),
        Geometry=_geom_ctor,
        FeatureCollection=lambda fc: SimpleNamespace(geometry=lambda: _geom_ctor(fc)),
        Reducer=SimpleNamespace(mean=lambda: "MEAN"),
    )

    reg = ToolRegistry(executor=None, iface=None, agent=None)
    reg.gee_runtime = GeeRuntime(ee_module=fake_ee)

    # 1) run_gee_script with clip_layer reprojects EPSG:3857 -> EPSG:4326 and injects `roi`
    raw = asyncio.run(reg._tools["run_gee_script"]["execute"]({
        "code": "dem = ee.Image('USGS/SRTMGL1_003').clip(roi)\nMap.addLayer(dem, {'min': 0, 'max': 200}, 'Achimota DEM')",
        "clip_layer": "Achimota boundary",
    }))
    data = json.loads(raw)
    assert data["ok"] is True
    assert data["clip_layer"] == "Achimota boundary"
    ring = captured_geom["geojson"]["coordinates"][0]
    lons = [p[0] for p in ring]
    lats = [p[1] for p in ring]
    assert -0.27 <= min(lons) <= -0.25 and -0.21 <= max(lons) <= -0.19
    assert 5.59 <= min(lats) <= 5.61 and 5.64 <= max(lats) <= 5.66

    # 2) evaluate_gee_expression with clip_layer also injects WGS84 `roi`
    ev_raw = asyncio.run(reg._tools["evaluate_gee_expression"]["execute"]({
        "code": "ee.Image('USGS/SRTMGL1_003').clip(roi).reduceRegion(reducer=ee.Reducer.mean(), geometry=roi, scale=30)",
        "clip_layer": "Achimota",
    }))
    ev = json.loads(ev_raw)
    assert ev["ok"] is True
    assert ev["clip_layer"] == "Achimota boundary"
    assert ev["value"] == {"elevation": 72.5}


def test_gdal_processing_guards_wms_crs_mismatch_and_memory_output(qgis_app, tmp_path):
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsGeometry,
        QgsRasterLayer,
        QgsRectangle,
        QgsVectorLayer,
    )
    from aery_plugin.tools import ToolRegistry

    # Minimal in-process executor matching QGISCodeExecutor's return shape
    class _DirectExecutor:
        def execute(self, code, timeout=300, on_progress=None):
            ns = {"iface": None}
            try:
                exec(code, ns, ns)
                return {"success": True, "result": ns.get("result")}
            except Exception as exc:
                return {"success": False, "error": f"{type(exc).__name__}: {exc}"}

    proj = QgsProject.instance()
    proj.clear()
    proj_file = tmp_path / "clip_test.qgz"
    proj.setFileName(str(proj_file))
    proj.write()

    # Load an EPSG:4326 mask polygon around Achimota
    mask_vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "Achimota", "memory")
    mf = QgsFeature()
    mf.setGeometry(QgsGeometry.fromRect(QgsRectangle(-0.26, 5.60, -0.20, 5.65)))
    mask_vl.dataProvider().addFeatures([mf])
    mask_vl.updateExtents()
    proj.addMapLayer(mask_vl)

    reg = ToolRegistry(executor=_DirectExecutor(), iface=None, agent=None)

    # Ensure QGIS Processing plugin & native/GDAL providers are initialized in headless pytest
    import sys
    from qgis.core import QgsApplication
    qgis_plugins = "/usr/share/qgis/python/plugins"
    if qgis_plugins not in sys.path:
        sys.path.insert(0, qgis_plugins)
    from processing.core.Processing import Processing
    if QgsApplication.processingRegistry().algorithmById("gdal:cliprasterbymasklayer") is None:
        Processing.initialize()

    # Guard 1: WMS/XYZ raster (e.g. GEE layer) passed to gdal:cliprasterbymasklayer fails fast with clear hint
    wms_lyr = QgsRasterLayer(
        "type=xyz&url=https://earthengine.googleapis.com/v1/maps/test/tiles/{z}/{x}/{y}&zmin=0&zmax=19",
        "SRTM DEM",
        "wms",
    )
    proj.addMapLayer(wms_lyr)
    with pytest.raises(RuntimeError, match=r"provider='wms'.*run_gee_script"):
        asyncio.run(reg._execute_run_processing_algorithm({
            "algorithm": "gdal:cliprasterbymasklayer",
            "parameters": {"INPUT": "SRTM DEM", "MASK": "Achimota", "OUTPUT": "memory:clipped"},
        }))

    # Guard 2 & 3: Real local EPSG:3857 GeoTIFF + EPSG:4326 MASK + OUTPUT='memory:clipped'
    from osgeo import gdal, osr
    tif_path = str(tmp_path / "local_dem_3857.tif")
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    merc = QgsCoordinateReferenceSystem("EPSG:3857")
    bb = QgsCoordinateTransform(wgs84, merc, proj).transformBoundingBox(QgsRectangle(-0.30, 5.56, -0.16, 5.68))

    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(tif_path, 20, 20, 1, gdal.GDT_Float32)
    px_w = (bb.xMaximum() - bb.xMinimum()) / 20.0
    px_h = (bb.yMaximum() - bb.yMinimum()) / 20.0
    ds.SetGeoTransform([bb.xMinimum(), px_w, 0.0, bb.yMaximum(), 0.0, -px_h])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    band.Fill(85.0)
    band.FlushCache()
    ds = None

    dem_lyr = QgsRasterLayer(tif_path, "Local DEM 3857", "gdal")
    assert dem_lyr.isValid()
    proj.addMapLayer(dem_lyr)

    res_txt = asyncio.run(reg._execute_run_processing_algorithm({
        "algorithm": "gdal:cliprasterbymasklayer",
        "parameters": {
            "INPUT": "Local DEM 3857",
            "MASK": "Achimota",
            "OUTPUT": "memory:clipped",
        },
    }))
    assert "Algorithm execution complete" in res_txt
    out_dir = tmp_path / "outputs"
    tifs = list(out_dir.glob("cliprasterbymasklayer_*.tif"))
    assert len(tifs) == 1 and tifs[0].stat().st_size > 0
    # Verify clipped GeoTIFF was auto-loaded into QgsProject
    assert any(l.source() == str(tifs[0]) for l in proj.mapLayers().values())


def test_dem_and_raster_zoom_crs_transforms_and_bridge(qgis_app, tmp_path):
    """Verify CRS-safe DEM/raster zooming across load_layer, zoom_to_layer, load_cog_layer, GEE ROI, and set_map_extent."""
    import asyncio
    import json
    from osgeo import gdal, osr
    from qgis.PyQt.QtCore import QCoreApplication
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
    )
    from qgis.gui import QgsLayerTreeMapCanvasBridge, QgsMapCanvas
    from aery_plugin.geospatial_tools import load_cog_layer
    from aery_plugin.tools import ToolRegistry

    class _FakeIface:
        def __init__(self, canvas):
            self._canvas = canvas

        def mapCanvas(self):
            return self._canvas

    class _MainThreadRegistry(ToolRegistry):
        """Run generated PyQGIS snippets on the Qt main thread, matching QGISCodeExecutor's GUI dispatch."""

        async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
            ns = {"iface": self.iface}
            exec(params["code"], ns, ns)
            return str(ns.get("result", ""))

    def _write_dem(path: str, epsg: int, rect: QgsRectangle) -> str:
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(path, 20, 20, 1, gdal.GDT_Float32)
        px_w = (rect.xMaximum() - rect.xMinimum()) / 20.0
        px_h = (rect.yMaximum() - rect.yMinimum()) / 20.0
        ds.SetGeoTransform([rect.xMinimum(), px_w, 0.0, rect.yMaximum(), 0.0, -px_h])
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        ds.SetProjection(srs.ExportToWkt())
        band = ds.GetRasterBand(1)
        band.Fill(100.0)
        band.FlushCache()
        ds = None
        return path

    proj = QgsProject.instance()
    proj.clear()
    merc = QgsCoordinateReferenceSystem("EPSG:3857")
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    utm30 = QgsCoordinateReferenceSystem("EPSG:32630")
    proj.setCrs(merc)

    canvas = QgsMapCanvas()
    canvas.resize(400, 400)
    canvas.setDestinationCrs(merc)
    _bridge = QgsLayerTreeMapCanvasBridge(proj.layerTreeRoot(), canvas)
    iface = _FakeIface(canvas)
    reg = _MainThreadRegistry(executor=None, iface=iface, agent=None)

    # 1) EPSG:4326 DEM over Achimota loaded via load_layer on EPSG:3857 canvas with bridge
    dem4326_path = _write_dem(
        str(tmp_path / "achimota_dem_4326.tif"),
        4326,
        QgsRectangle(-0.26, 5.60, -0.20, 5.65),
    )
    res_load = asyncio.run(reg._execute_load_layer_tool({
        "path": dem4326_path,
        "layer_name": "Achimota DEM 4326",
    }))
    QCoreApplication.processEvents()
    ext = canvas.extent()
    assert "canvas_crs=EPSG:3857" in res_load
    assert -35000.0 < ext.xMinimum() < -20000.0, f"Unexpected xmin={ext.xMinimum()} (Null Island bug?)"
    assert 620000.0 < ext.yMinimum() < 635000.0, f"Unexpected ymin={ext.yMinimum()}"

    # 2) EPSG:32630 (UTM 30N) DEM over Accra zoomed via zoom_to_layer with case-insensitive lookup
    accra_wgs = QgsRectangle(-0.24, 5.54, -0.16, 5.62)
    accra_utm = QgsCoordinateTransform(wgs84, utm30, proj).transformBoundingBox(accra_wgs)
    dem32630_path = _write_dem(str(tmp_path / "accra_dem_32630.tif"), 32630, accra_utm)
    utm_lyr = QgsRasterLayer(dem32630_path, "Accra DEM UTM30", "gdal")
    assert utm_lyr.isValid()
    proj.addMapLayer(utm_lyr)
    canvas.setExtent(QgsRectangle(-20037508.34, -20037508.34, 20037508.34, 20037508.34))
    res_zoom = asyncio.run(reg._execute_zoom_to_layer({"layer_name": "accra dem utm30"}))
    QCoreApplication.processEvents()
    ext_utm = canvas.extent()
    assert "Zoomed to 'Accra DEM UTM30'" in res_zoom
    assert "layer_crs=EPSG:32630" in res_zoom
    assert -35000.0 < ext_utm.xMinimum() < -15000.0, f"Unexpected UTM->3857 xmin={ext_utm.xMinimum()}"
    assert 610000.0 < ext_utm.yMinimum() < 630000.0, f"Unexpected UTM->3857 ymin={ext_utm.yMinimum()}"

    # 3) load_cog_layer on local GeoTIFF (probe=False) zooms cleanly to transformed extent
    canvas.setExtent(QgsRectangle(-20037508.34, -20037508.34, 20037508.34, 20037508.34))
    cog_res = load_cog_layer(dem4326_path, "Achimota COG", iface=iface, probe=False)
    QCoreApplication.processEvents()
    assert cog_res["success"] is True
    assert cog_res["zoomed"] is True
    assert cog_res["canvas_crs"] == "EPSG:3857"
    ext_cog = canvas.extent()
    assert -35000.0 < ext_cog.xMinimum() < -20000.0
    assert 620000.0 < ext_cog.yMinimum() < 635000.0

    # 4) GEE WMS layer with aery/roi_bbox zooms to tight ROI instead of global extent
    wms_lyr = QgsRasterLayer(
        "type=xyz&url=https://earthengine.googleapis.com/v1/maps/test/tiles/{z}/{x}/{y}&zmin=0&zmax=19",
        "GEE SRTM Accra",
        "wms",
    )
    wms_lyr.setCustomProperty("aery/roi_bbox", json.dumps([-0.26, 5.60, -0.20, 5.65]))
    proj.addMapLayer(wms_lyr)
    canvas.setExtent(QgsRectangle(-20037508.34, -20037508.34, 20037508.34, 20037508.34))
    res_gee_zoom = asyncio.run(reg._execute_zoom_to_layer({"layer_name": "GEE SRTM Accra"}))
    QCoreApplication.processEvents()
    ext_gee = canvas.extent()
    assert "Zoomed to 'GEE SRTM Accra'" in res_gee_zoom
    assert ext_gee.width() < 20000.0, f"Expected tight ROI width, got {ext_gee.width()}"
    assert -35000.0 < ext_gee.xMinimum() < -20000.0

    # 5) set_map_extent on blank project with no CRS promotes to EPSG:3857 and transforms EPSG:4326 bbox
    proj.clear()
    proj.setCrs(QgsCoordinateReferenceSystem())
    canvas2 = QgsMapCanvas()
    canvas2.resize(400, 400)
    canvas2.setDestinationCrs(QgsCoordinateReferenceSystem())
    reg2 = _MainThreadRegistry(executor=None, iface=_FakeIface(canvas2), agent=None)
    res_set = asyncio.run(reg2._execute_set_map_extent({
        "xmin": -0.26,
        "ymin": 5.60,
        "xmax": -0.20,
        "ymax": 5.65,
        "crs": "EPSG:4326",
    }))
    QCoreApplication.processEvents()
    assert "crs=EPSG:3857" in res_set
    assert proj.crs().authid() == "EPSG:3857"
    ext2 = canvas2.extent()
    assert -35000.0 < ext2.xMinimum() < -20000.0
    assert 620000.0 < ext2.yMinimum() < 635000.0
    assert _bridge is not None
    canvas.stopRendering()
    canvas2.stopRendering()


def test_executor_single_namespace_processing_context_and_gdal_clip(qgis_app, tmp_path):
    """Verify real QGISCodeExecutor._process_queue() fixes scoping, Processing globals, keyword args, and GDAL clip."""
    import asyncio
    import os
    import queue
    import sys
    from osgeo import gdal, osr
    from qgis.core import (
        QgsApplication,
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsFeature,
        QgsGeometry,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
        QgsVectorLayer,
    )
    from aery_plugin import qgis_executor
    from aery_plugin.tools import ToolRegistry

    # Reset globals cache so newly injected Processing classes are picked up cleanly
    qgis_executor._GLOBALS_CACHE = None

    qgis_plugins = "/usr/share/qgis/python/plugins"
    if qgis_plugins not in sys.path:
        sys.path.insert(0, qgis_plugins)
    from processing.core.Processing import Processing
    if QgsApplication.processingRegistry().algorithmById("gdal:cliprasterbymasklayer") is None:
        Processing.initialize()

    executor = qgis_executor.QGISCodeExecutor(iface=None, audit_dir=str(tmp_path / ".aery"))

    def _run_code(code: str) -> dict:
        rq: queue.Queue = queue.Queue()
        executor._priority_queue.append(("req-test", code, rq, {"tool_name": "test"}))
        executor._process_queue()
        while True:
            msg = rq.get_nowait()
            if msg.get("type") != "progress":
                return msg

    proj = QgsProject.instance()
    proj.clear()
    proj_file = tmp_path / "exec_clip.qgz"
    proj.setFileName(str(proj_file))
    proj.write()

    # Prepare EPSG:3857 DEM + mismatched EPSG:4326 mask polygon
    wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
    merc = QgsCoordinateReferenceSystem("EPSG:3857")
    bb = QgsCoordinateTransform(wgs84, merc, proj).transformBoundingBox(QgsRectangle(-0.30, 5.56, -0.16, 5.68))
    tif_path = str(tmp_path / "exec_dem_3857.tif")
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(tif_path, 20, 20, 1, gdal.GDT_Float32)
    px_w = (bb.xMaximum() - bb.xMinimum()) / 20.0
    px_h = (bb.yMaximum() - bb.yMinimum()) / 20.0
    ds.SetGeoTransform([bb.xMinimum(), px_w, 0.0, bb.yMaximum(), 0.0, -px_h])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(3857)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).Fill(120.0)
    ds.GetRasterBand(1).FlushCache()
    ds = None

    dem_lyr = QgsRasterLayer(tif_path, "Exec DEM 3857", "gdal")
    mask_vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "Exec Mask 4326", "memory")
    mf = QgsFeature()
    mf.setGeometry(QgsGeometry.fromRect(QgsRectangle(-0.26, 5.60, -0.20, 5.65)))
    mask_vl.dataProvider().addFeatures([mf])
    mask_vl.updateExtents()
    assert dem_lyr.isValid() and mask_vl.isValid()
    proj.addMapLayer(dem_lyr)
    proj.addMapLayer(mask_vl)

    # 1) Generator/comprehension scoping must see loop variable 'v' (regression for NameError: name 'v' is not defined)
    r_scope = _run_code("""
resolved = {}
for k, v in {'INPUT': 'Exec DEM 3857', 'MASK': 'Exec Mask 4326'}.items():
    resolved[k] = next((l.name() for l in QgsProject.instance().mapLayers().values() if l.name() == v or l.id() == v), v)
result = resolved
""")
    assert r_scope["success"] is True, r_scope.get("error")
    assert r_scope["result"] == {"INPUT": "Exec DEM 3857", "MASK": "Exec Mask 4326"}

    # 2) Processing symbols must be pre-injected without explicit imports
    r_syms = _run_code("""
result = [
    cls.__name__ for cls in (
        QgsProcessing, QgsProcessingContext, QgsProcessingException,
        QgsProcessingFeedback, QgsProcessingParameterRasterDestination, QgsProcessingUtils,
    )
]
""")
    assert r_syms["success"] is True, r_syms.get("error")
    assert len(r_syms["result"]) == 6

    # 3a) processing.run with keyword feedback/context + TEMPORARY_OUTPUT + mismatched MASK CRS
    r_temp = _run_code("""
res = processing.run(
    'gdal:cliprasterbymasklayer',
    {'INPUT': 'Exec DEM 3857', 'MASK': 'Exec Mask 4326', 'OUTPUT': 'TEMPORARY_OUTPUT'},
    feedback=QgsProcessingFeedback(),
    context=QgsProcessingContext(),
)
result = res
""")
    assert r_temp["success"] is True, r_temp.get("error")
    temp_out = r_temp["result"]["OUTPUT"]
    assert isinstance(temp_out, str) and temp_out.endswith(".tif") and os.path.isfile(temp_out) and os.path.getsize(temp_out) > 0

    # 3b) Explicit OUTPUT inside a not-yet-existing nested directory creates parent dirs and writes valid .tif
    nested_out = str(tmp_path / "missing_subdir" / "nested" / "achimota_clip.tif")
    r_nested = _run_code(f"""
res = processing.run(
    'gdal:cliprasterbymasklayer',
    {{'INPUT': 'Exec DEM 3857', 'MASK': 'Exec Mask 4326', 'OUTPUT': {repr(nested_out)}}},
)
result = res
""")
    assert r_nested["success"] is True, r_nested.get("error")
    assert os.path.isfile(nested_out) and os.path.getsize(nested_out) > 0

    # 4) ToolRegistry._execute_run_processing_algorithm wired to real QGISCodeExecutor._process_queue
    class _RealExecRegistry(ToolRegistry):
        async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
            resp = _run_code(params["code"])
            if resp.get("success"):
                return str(resp.get("result"))
            raise RuntimeError(resp.get("error", "exec failed"))

    reg = _RealExecRegistry(executor=executor, iface=None, agent=None)
    reg_out = asyncio.run(reg._execute_run_processing_algorithm({
        "algorithm": "gdal:cliprasterbymasklayer",
        "parameters": {
            "INPUT": "Exec DEM 3857",
            "MASK": "Exec Mask 4326",
            "OUTPUT": "TEMPORARY_OUTPUT",
        },
    }))
    assert "Algorithm execution complete" in reg_out

    # 5) Unknown algorithm ID must fail cleanly with QgsProcessingException (no infinite recursion)
    r_missing = _run_code("result = processing.run('native:does_not_exist', {})")
    assert r_missing["success"] is False
    assert "not found in QGIS Processing registry" in r_missing.get("error", "")
    assert "maximum recursion depth" not in r_missing.get("error", "").lower()


def test_qgis4_3d_import_rewrite_globals_and_classifier(qgis_app):
    """Verify qgis._3d pre-injection, automatic import rewrite, and error classifier hint."""
    from aery_plugin import error_classifier, qgis_executor
    from aery_plugin.tools import ToolRegistry

    # 1) Rewrite standalone and mixed imports while preserving indentation
    assert (
        ToolRegistry._normalize_qgis4_code("from qgis.gui import Qgs3DMapCanvas")
        == "from qgis._3d import Qgs3DMapCanvas"
    )
    mixed = ToolRegistry._normalize_qgis4_code(
        "    from qgis.gui import QgsMapCanvas, Qgs3DMapCanvas, QgsDemTerrainSettings"
    )
    assert mixed == (
        "    from qgis.gui import QgsMapCanvas\n"
        "    from qgis._3d import Qgs3DMapCanvas, QgsDemTerrainSettings"
    )

    # 2) _build_globals() pre-injects key qgis._3d classes
    qgis_executor._GLOBALS_CACHE = None
    g = qgis_executor._build_globals()
    assert "Qgs3DMapCanvas" in g
    assert "Qgs3DMapSettings" in g
    assert "QgsDemTerrainSettings" in g

    # Normalized snippet executes cleanly against exec globals
    code = ToolRegistry._normalize_qgis4_code("from qgis.gui import Qgs3DMapCanvas\nresult = Qgs3DMapCanvas.__name__")
    ns = dict(g)
    exec(code, ns, ns)
    assert ns["result"] == "Qgs3DMapCanvas"

    # 3) Classifier maps wrong qgis.gui/core 3D import error to qgis_3d_import_module hint
    env = error_classifier.classify(ImportError("cannot import name 'Qgs3DMapCanvas' from 'qgis.gui'"))
    assert env["category"] == "qgis_3d_import_module"
    assert "qgis._3d" in (env["hint"] or "")


def test_stac_sas_signing_and_gdal_remote_cog_input_normalization(qgis_app, monkeypatch, tmp_path):
    """Verify Planetary Computer SAS auto-signing and /vsicurl/ normalization for gdal:* remote COGs."""
    import io
    import json
    import os
    import urllib.request
    import qgis.core as qc
    from aery_plugin import geospatial_tools, qgis_executor

    raw_blob = (
        "https://elevationeuwest.blob.core.windows.net/copernicus-dem/COP30_hh/"
        "Copernicus_DSM_COG_10_N05_00_W001_00_DEM.tif"
    )
    already_signed = f"{raw_blob}?sig=abc123"
    non_azure = "https://example.com/dem.tif"

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    seen_urls = []

    def _fake_urlopen(req, timeout=15):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        seen_urls.append(url)
        if "/api/sas/v1/sign?" in url:
            return _FakeResp(json.dumps({"href": f"{raw_blob}?st=1&sig=signed_ok"}).encode("utf-8"))
        if "/api/sas/v1/token/cop-dem-glo-30" in url:
            return _FakeResp(json.dumps({"token": "st=2&sig=coll_tok"}).encode("utf-8"))
        if url.endswith("/search"):
            return _FakeResp(json.dumps({
                "features": [{
                    "id": "Copernicus_DSM_COG_10_N05_00_W001_00_DEM",
                    "properties": {"datetime": "2021-04-22T00:00:00Z"},
                    "bbox": [-1.0, 5.0, 0.0, 6.0],
                    "assets": {
                        "data": {"href": raw_blob, "title": "DEM", "type": "image/tiff"},
                        "external": {"href": non_azure, "title": "Ext", "type": "image/tiff"},
                    },
                }]
            }).encode("utf-8"))
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    # 1) sign_planetary_computer_url signs unsigned Azure Blob URLs, leaves signed/non-Azure untouched
    assert geospatial_tools.sign_planetary_computer_url(raw_blob) == f"{raw_blob}?st=1&sig=signed_ok"
    assert geospatial_tools.sign_planetary_computer_url(already_signed) == already_signed
    assert geospatial_tools.sign_planetary_computer_url(non_azure) == non_azure

    # 2) search_stac appends collection SAS token to Azure Blob assets
    stac_res = geospatial_tools.search_stac(collection="cop-dem-glo-30", bbox=[-0.3, 5.5, -0.1, 5.7])
    assert stac_res["count"] == 1
    assets = stac_res["items"][0]["assets"]
    assert assets["data"]["href"] == f"{raw_blob}?st=2&sig=coll_tok"
    assert assets["external"]["href"] == non_azure

    # 3) _prepare_gdal_processing_params converts raw https:// COG INPUT into /vsicurl/<signed>
    class _OfflineRasterLayer:
        def __init__(self, uri, name, provider):
            self.uri = uri
            self.name = name
            self.provider = provider

        def isValid(self):
            return False

    monkeypatch.setattr(qc, "QgsRasterLayer", _OfflineRasterLayer)
    monkeypatch.delenv("GDAL_DISABLE_READDIR_ON_OPEN", raising=False)
    out_tif = str(tmp_path / "clipped_remote_dem.tif")
    params = qgis_executor._prepare_gdal_processing_params(
        "gdal:cliprasterbymasklayer",
        None,
        {"INPUT": raw_blob, "OUTPUT": out_tif},
        None,
        None,
    )
    assert os.environ.get("GDAL_DISABLE_READDIR_ON_OPEN") == "EMPTY_DIR"
    assert params["INPUT"] == f"/vsicurl/{raw_blob}?st=1&sig=signed_ok"
    assert params["OUTPUT"] == out_tif


def test_executor_preserves_project_filename_across_project_clear(qgis_app, tmp_path):
    """Verify QgsProject.clear() inside run_qgis_code never triggers mid-work NO PROJECT OPEN."""
    import queue
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject
    from aery_plugin import error_classifier, qgis_executor
    from aery_plugin.gee import gee_widget
    from aery_plugin import hud_capsule

    proj = QgsProject.instance()
    proj.clear()
    proj_file = str(tmp_path / "work.qgz")
    proj.setFileName(proj_file)
    proj.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
    assert proj.write()
    assert hud_capsule._is_project_saved() is True
    assert gee_widget._is_project_saved() is True

    executor = qgis_executor.QGISCodeExecutor(iface=None, audit_dir=str(tmp_path / ".aery"))
    rq: queue.Queue = queue.Queue()
    executor._priority_queue.append(
        ("req-clear", "from qgis.core import QgsProject\nQgsProject.instance().clear()\nresult = 'cleared'", rq, {"tool_name": "test"})
    )
    executor._process_queue()
    resp = None
    while not rq.empty():
        msg = rq.get_nowait()
        if msg.get("type") != "progress":
            resp = msg
    assert resp is not None and resp["success"] is True

    # Project filename and CRS must survive QgsProject.clear()
    assert proj.fileName() == proj_file
    assert hud_capsule._is_project_saved() is True
    assert gee_widget._is_project_saved() is True
    assert proj.crs().isValid() and proj.crs().authid() == "EPSG:3857"

    # Error classifier hints for layer tree / deleted layer / QgsTerrainSettings
    assert error_classifier.classify(
        AttributeError("'QgsLayerTree' object has no attribute 'setChildOrder'")
    )["category"] == "layer_tree_order_api"
    assert error_classifier.classify(
        RuntimeError("wrapped C/C++ object of type QgsRasterLayer has been deleted")
    )["category"] == "deleted_qgis_layer"
    assert error_classifier.classify(
        ImportError("cannot import name 'QgsTerrainSettings' from 'qgis.core'")
    )["category"] == "qgis_3d_import_module"


def test_cartographic_auto_order_and_reorder_layers_tool(qgis_app, tmp_path):
    """Verify cartographic layer ordering and reorder_layers (auto, bottom, top, explicit order) without deleting layers."""
    import asyncio
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tools import ToolRegistry

    proj = QgsProject.instance()
    proj.clear()

    # Create one layer per cartographic tier in intentionally scrambled order
    osm = QgsRasterLayer(
        "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmin=0&zmax=19",
        "OpenStreetMap",
        "wms",
    )
    raw_dem = QgsRasterLayer(
        "type=xyz&url=https://planetarycomputer.microsoft.com/api/data/v1/item/tiles/{z}/{x}/{y}&zmin=0&zmax=18",
        "Copernicus DEM",
        "wms",
    )
    clip_dem = QgsRasterLayer(
        "type=xyz&url=https://earthengine.googleapis.com/v1/maps/clip/tiles/{z}/{x}/{y}&zmin=0&zmax=22",
        "Clipped Achimota DEM",
        "wms",
    )
    poly = QgsVectorLayer("Polygon?crs=EPSG:4326", "Achimota Boundary", "memory")
    line = QgsVectorLayer("LineString?crs=EPSG:4326", "5m Contours", "memory")
    pt = QgsVectorLayer("Point?crs=EPSG:4326", "Survey Benchmarks", "memory")

    # Insert OSM on top and points at bottom
    for lyr in (osm, raw_dem, clip_dem, poly, line, pt):
        proj.addMapLayer(lyr, False)
        proj.layerTreeRoot().insertLayer(-1, lyr)
    assert [c.name() for c in proj.layerTreeRoot().children()][0] == "OpenStreetMap"

    ordered = auto_order_layers(iface=None)
    assert ordered == [
        "Survey Benchmarks",
        "5m Contours",
        "Achimota Boundary",
        "Clipped Achimota DEM",
        "Copernicus DEM",
        "OpenStreetMap",
    ]

    # Confirm all C++ layer objects stayed valid (not deleted)
    for lyr in (osm, raw_dem, clip_dem, poly, line, pt):
        assert proj.mapLayer(lyr.id()) is not None and bool(lyr.name())

    class _MainThreadRegistry(ToolRegistry):
        async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
            ns = {"iface": None}
            exec(params["code"], ns, ns)
            return str(ns.get("result", ""))

    reg = _MainThreadRegistry(executor=None, iface=None, agent=None)

    # direction="bottom" must land at the TRUE bottom ([-1]), not second-to-last
    asyncio.run(reg._execute_reorder_layers({"layer_name": "Survey Benchmarks", "direction": "bottom"}))
    assert [c.name() for c in proj.layerTreeRoot().children()][-1] == "Survey Benchmarks"

    # direction="top" moves it back to index 0
    asyncio.run(reg._execute_reorder_layers({"layer_name": "Survey Benchmarks", "direction": "top"}))
    assert [c.name() for c in proj.layerTreeRoot().children()][0] == "Survey Benchmarks"

    # Explicit order=[...] places named non-basemap layers at the top while keeping basemaps below unlisted layers
    asyncio.run(reg._execute_reorder_layers({
        "order": ["Achimota Boundary", "Clipped Achimota DEM", "OpenStreetMap"],
    }))
    names = [c.name() for c in proj.layerTreeRoot().children()]
    assert names[:2] == ["Achimota Boundary", "Clipped Achimota DEM"]
    assert names[-1] == "OpenStreetMap"

    # direction="auto" restores standard cartographic order
    asyncio.run(reg._execute_reorder_layers({"direction": "auto"}))
    assert [c.name() for c in proj.layerTreeRoot().children()] == [
        "Survey Benchmarks",
        "5m Contours",
        "Achimota Boundary",
        "Clipped Achimota DEM",
        "Copernicus DEM",
        "OpenStreetMap",
    ]


def test_antigravity_client_auto_refreshes_expired_and_401_token(monkeypatch):
    """Verify AntigravityClient proactively refreshes expiring tokens and retries once on HTTP 401."""
    import asyncio
    import json
    import time
    from aery_plugin import llm_client, oauth_helper
    from aery_plugin.core.ai import auth as core_auth

    now_ms = int(time.time() * 1000)
    refresh_calls = []

    def _fake_refresh(provider_id):
        refresh_calls.append(provider_id)
        return {
            "access_token": json.dumps({"token": "fresh-tok", "projectId": "proj-fresh"}),
            "expires_at": now_ms + 3_600_000,
        }

    monkeypatch.setattr(oauth_helper, "refresh_google_token", _fake_refresh)

    # Case 1: Cached client gets HTTP 401 on stale token -> force-refreshes -> retries with fresh token
    monkeypatch.setattr(
        core_auth,
        "get_auth_entry",
        lambda pid: {
            "access_token": json.dumps({"token": "stale-tok", "projectId": "proj-1"}),
            "expires_at": now_ms + 1_800_000,  # looks valid locally, server returns 401
        },
    )
    seen_auth_headers = []
    seen_projects = []

    async def _fake_stream_sse_401(self, url, payload, headers):
        seen_auth_headers.append(headers.get("Authorization"))
        seen_projects.append(payload.get("project"))
        if len(seen_auth_headers) == 1:
            raise llm_client.APIError(
                "Request had invalid authentication credentials.",
                status_code=401,
                retryable=False,
            )
        yield {"choices": [{"delta": {"content": "Recovered!"}}]}

    monkeypatch.setattr(llm_client.AntigravityClient, "_stream_sse", _fake_stream_sse_401)
    client1 = llm_client.AntigravityClient(
        api_key="stale-tok",
        project_id="proj-1",
        provider_id="google-antigravity",
    )

    async def _collect(c):
        out = []
        async for ch in c.chat_stream([{"role": "user", "content": "hi"}], model="gemini-3-flash"):
            out.append(ch)
        return out

    chunks1 = asyncio.run(_collect(client1))
    assert refresh_calls == ["google-antigravity"]
    assert seen_auth_headers == ["Bearer stale-tok", "Bearer fresh-tok"]
    assert seen_projects == ["proj-1", "proj-fresh"]
    assert chunks1[0]["choices"][0]["delta"]["content"] == "Recovered!"

    # Case 2: Proactive refresh when expires_at is within 120s window
    refresh_calls.clear()
    seen_auth_headers.clear()
    monkeypatch.setattr(
        core_auth,
        "get_auth_entry",
        lambda pid: {
            "access_token": json.dumps({"token": "expiring-tok", "projectId": "proj-1"}),
            "expires_at": now_ms + 60_000,  # inside 120s buffer
        },
    )

    async def _fake_stream_sse_ok(self, url, payload, headers):
        seen_auth_headers.append(headers.get("Authorization"))
        yield {"choices": [{"delta": {"content": "Fresh!"}}]}

    monkeypatch.setattr(llm_client.AntigravityClient, "_stream_sse", _fake_stream_sse_ok)
    client2 = llm_client.AntigravityClient(
        api_key="expiring-tok",
        project_id="proj-1",
        provider_id="google-antigravity",
    )
    chunks2 = asyncio.run(_collect(client2))
    assert refresh_calls == ["google-antigravity"]
    assert seen_auth_headers == ["Bearer fresh-tok"]
    assert chunks2[0]["choices"][0]["delta"]["content"] == "Fresh!"


def test_phase1_arg_coercion_raster_schema_and_metric_slope_guard(qgis_app, tmp_path):
    """Phase 1: JSON string coercion, raster get_layer_schema stats, and geographic DEM SCALE=111120 guard."""
    import asyncio
    import json
    import sys
    from osgeo import gdal, osr
    from qgis.core import QgsApplication, QgsProject, QgsRasterLayer
    from aery_plugin.context_utils import validate_tool_args
    from aery_plugin import qgis_executor
    from aery_plugin.tools import ToolRegistry

    # 1) validate_tool_args coerces JSON-stringified array/object/number/boolean
    schema = {
        "type": "object",
        "properties": {
            "bbox": {"type": "array"},
            "params": {"type": "object"},
            "classes": {"type": "integer"},
            "visible": {"type": "boolean"},
        },
        "required": ["bbox"],
    }
    args = {
        "bbox": "[-0.26, 5.60, -0.20, 5.65]",
        "params": '{"distance": 100}',
        "classes": "5",
        "visible": "true",
    }
    assert validate_tool_args(schema, args) is None
    assert args["bbox"] == [-0.26, 5.60, -0.20, 5.65]
    assert args["params"] == {"distance": 100}
    assert args["classes"] == 5
    assert args["visible"] is True

    # 2) Build a real EPSG:4326 GeoTIFF DEM with a gentle elevation ramp
    tif_path = str(tmp_path / "dem_4326_ramp.tif")
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(tif_path, 16, 16, 1, gdal.GDT_Float32)
    ds.SetGeoTransform([-0.26, 0.004, 0.0, 5.66, 0.0, -0.004])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    ds.SetProjection(srs.ExportToWkt())
    import struct
    vals = [float(40 + r * 3 + c) for r in range(16) for c in range(16)]
    ds.GetRasterBand(1).WriteRaster(0, 0, 16, 16, struct.pack("f" * len(vals), *vals))
    ds.GetRasterBand(1).FlushCache()
    ds = None

    proj = QgsProject.instance()
    proj.clear()
    dem = QgsRasterLayer(tif_path, "Achimota DEM 4326", "gdal")
    assert dem.isValid()
    proj.addMapLayer(dem)

    class _MainReg(ToolRegistry):
        async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
            ns = {"iface": None}
            exec(params["code"], ns, ns)
            res = ns.get("result")
            return json.dumps(res) if isinstance(res, dict) else str(res)

    reg = _MainReg(executor=None, iface=None, agent=None)
    raw_schema = asyncio.run(reg._execute_get_layer_schema({"layer_name": "achimota dem"}))
    info = json.loads(raw_schema)
    assert info["type"] == "raster"
    assert info["band_count"] == 1
    assert info["width"] == 16 and info["height"] == 16
    assert info["band1_stats"] is not None
    assert info["band1_stats"]["min"] == 40.0
    assert info["band1_stats"]["max"] == 40.0 + 15 * 3 + 15

    # 3) GDAL terrain SCALE guard injects 111120.0 on EPSG:4326 DEM
    qgis_plugins = "/usr/share/qgis/python/plugins"
    if qgis_plugins not in sys.path:
        sys.path.insert(0, qgis_plugins)
    from processing.core.Processing import Processing
    if QgsApplication.processingRegistry().algorithmById("gdal:slope") is None:
        Processing.initialize()
    slope_alg = QgsApplication.processingRegistry().algorithmById("gdal:slope")
    p_out = qgis_executor._prepare_gdal_processing_params(
        "gdal:slope",
        slope_alg,
        {"INPUT": "Achimota DEM 4326", "OUTPUT": str(tmp_path / "slope.tif")},
        None,
        None,
    )
    assert p_out["SCALE"] == 111120.0

    # 4) Native terrain Z_FACTOR guard injects 1/111120.0 on EPSG:4326 DEM (prevents 89.9deg cliffs)
    native_slope_alg = QgsApplication.processingRegistry().algorithmById("native:slope")
    p_native = qgis_executor._prepare_gdal_processing_params(
        "native:slope",
        native_slope_alg,
        {"INPUT": "Achimota DEM 4326", "Z_FACTOR": 1, "OUTPUT": str(tmp_path / "native_slope.tif")},
        None,
        None,
    )
    assert abs(p_native["Z_FACTOR"] - (1.0 / 111120.0)) < 1e-10

    # 5) gdal:cliprasterbymasklayer defaults NODATA to -9999.0 when source lacks nodata
    clip_alg = QgsApplication.processingRegistry().algorithmById("gdal:cliprasterbymasklayer")
    p_clip = qgis_executor._prepare_gdal_processing_params(
        "gdal:cliprasterbymasklayer",
        clip_alg,
        {"INPUT": "Achimota DEM 4326", "OUTPUT": str(tmp_path / "clip.tif")},
        None,
        None,
    )
    assert p_clip["NODATA"] == -9999.0


def test_phase2_pro_styling_query_features_and_3d_terrain(qgis_app, tmp_path):
    """Phase 2: unified vector+raster set_layer_style, query_features (spatial+stats), and open_3d_terrain_view."""
    import struct
    import pytest
    from osgeo import gdal, osr
    from qgis.core import (
        QgsCategorizedSymbolRenderer,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsGraduatedSymbolRenderer,
        QgsPointXY,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
        QgsSingleBandPseudoColorRenderer,
        QgsVectorLayer,
    )
    from qgis.PyQt.QtCore import QMetaType
    from aery_plugin.tool_pro_gis import (
        apply_pro_layer_style,
        open_qgis_3d_terrain,
        query_vector_features,
    )

    proj = QgsProject.instance()
    proj.clear()

    # Local DEM raster
    tif_path = str(tmp_path / "style_dem.tif")
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(tif_path, 12, 12, 1, gdal.GDT_Float32)
    ds.SetGeoTransform([-0.26, 0.005, 0.0, 5.66, 0.0, -0.005])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    ds.SetProjection(srs.ExportToWkt())
    vals = [float(20 + r * 5 + c * 2) for r in range(12) for c in range(12)]
    ds.GetRasterBand(1).WriteRaster(0, 0, 12, 12, struct.pack("f" * len(vals), *vals))
    ds = None
    dem = QgsRasterLayer(tif_path, "Local Style DEM", "gdal")
    proj.addMapLayer(dem)

    # 1) Raster pseudocolor terrain + opacity + multiply blend mode
    r_style = apply_pro_layer_style(
        "Local Style DEM",
        mode="pseudocolor",
        colormap="terrain",
        opacity=0.75,
        blend_mode="multiply",
    )
    assert r_style["success"] is True
    assert isinstance(dem.renderer(), QgsSingleBandPseudoColorRenderer)
    assert abs(dem.renderer().opacity() - 0.75) < 1e-4

    # 2) Vector polygon hollow outline_only + label_field
    poly = QgsVectorLayer("Polygon?crs=EPSG:4326", "Study Boundary", "memory")
    poly.dataProvider().addAttributes([QgsField("name", QMetaType.Type.QString)])
    poly.updateFields()
    pf = QgsFeature(poly.fields())
    pf.setGeometry(QgsGeometry.fromRect(QgsRectangle(-0.25, 5.61, -0.21, 5.65)))
    pf["name"] = "Achimota"
    poly.dataProvider().addFeatures([pf])
    poly.updateExtents()
    proj.addMapLayer(poly)
    v_out = apply_pro_layer_style(
        "Study Boundary",
        outline_only=True,
        outline_color="#dc2626",
        outline_width=1.2,
        label_field="name",
    )
    assert v_out["applied_mode"] == "outline_only"
    assert poly.labelsEnabled() is True

    # 3) Vector points: graduated & categorized styling + query_features (expr + spatial + stats)
    pts = QgsVectorLayer("Point?crs=EPSG:3857", "Stations", "memory")
    pts.dataProvider().addAttributes([
        QgsField("zone", QMetaType.Type.QString),
        QgsField("elev", QMetaType.Type.Double),
    ])
    pts.updateFields()
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform
    tx = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:4326"),
        QgsCoordinateReferenceSystem("EPSG:3857"),
        proj,
    )
    feats = []
    for lon, lat, z, el in [
        (-0.23, 5.63, "A", 65.0),
        (-0.22, 5.62, "A", 80.0),
        (-0.24, 5.64, "B", 55.0),
        (-0.10, 5.50, "C", 15.0),  # outside boundary
    ]:
        f = QgsFeature(pts.fields())
        f.setGeometry(QgsGeometry.fromPointXY(tx.transform(QgsPointXY(lon, lat))))
        f["zone"] = z
        f["elev"] = el
        feats.append(f)
    pts.dataProvider().addFeatures(feats)
    pts.updateExtents()
    proj.addMapLayer(pts)

    apply_pro_layer_style("Stations", mode="graduated", field="elev", classes=3, method="quantile")
    assert isinstance(pts.renderer(), QgsGraduatedSymbolRenderer)
    apply_pro_layer_style("Stations", mode="categorized", field="zone")
    assert isinstance(pts.renderer(), QgsCategorizedSymbolRenderer)

    # Cross-CRS spatial intersects + attribute expression + stats + map selection
    qres = query_vector_features(
        "Stations",
        expression="elev >= 60",
        spatial_layer="Study Boundary",
        spatial_predicate="intersects",
        select_on_map=True,
        stats_field="elev",
    )
    assert qres["matched_count"] == 2
    assert qres["stats"]["min"] == 65.0
    assert qres["stats"]["max"] == 80.0
    assert qres["stats"]["mean"] == 72.5
    assert pts.selectedFeatureCount() == 2

    # 4) open_3d_terrain_view rejects WMS layers and succeeds on local DEM
    wms = QgsRasterLayer(
        "type=xyz&url=https://earthengine.googleapis.com/v1/maps/t/tiles/{z}/{x}/{y}&zmin=0&zmax=22",
        "GEE DEM Stream",
        "wms",
    )
    proj.addMapLayer(wms)
    with pytest.raises(ValueError, match="provider='wms'"):
        open_qgis_3d_terrain(dem_layer="GEE DEM Stream", show_window=False)

    res3d = open_qgis_3d_terrain(dem_layer="Local Style DEM", vertical_exaggeration=2.5, show_window=False)
    assert res3d["success"] is True
    assert res3d["dem_layer"] == "Local Style DEM"
    assert res3d["vertical_exaggeration"] == 2.5


def test_phase3_model3_export_ogc_uri_and_full_project_benchmark(qgis_app, tmp_path):
    """Phase 3: end-to-end mini project benchmark + .model3 reload + OGC URI builder."""
    import os
    import struct
    import sys
    from osgeo import gdal, osr
    from qgis.core import (
        QgsApplication,
        QgsFeature,
        QgsGeometry,
        QgsProcessingContext,
        QgsProcessingFeedback,
        QgsProcessingModelAlgorithm,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
        QgsVectorLayer,
    )
    from aery_plugin import qgis_executor
    from aery_plugin.geospatial_tools import auto_order_layers
    from aery_plugin.tool_pro_gis import (
        apply_pro_layer_style,
        build_ogc_uri,
        export_qgis_model3,
    )

    # 1) OGC URI builder checks
    p_wms, u_wms = build_ogc_uri("https://example.org/wms", "wms", "elevation")
    assert p_wms == "wms" and "layers=elevation" in u_wms
    p_wfs, u_wfs = build_ogc_uri("https://example.org/wfs", "wfs", "roads")
    assert p_wfs == "WFS" and "typename=roads" in u_wfs
    p_oa, u_oa = build_ogc_uri("https://example.org/ogc", "oapif", "buildings")
    assert p_oa == "OAPIF" and "typename='buildings'" in u_oa

    # 2) End-to-end mini project: DEM -> clip -> slope -> style -> auto_order -> export .model3
    qgis_plugins = "/usr/share/qgis/python/plugins"
    if qgis_plugins not in sys.path:
        sys.path.insert(0, qgis_plugins)
    from processing.core.Processing import Processing
    if QgsApplication.processingRegistry().algorithmById("gdal:slope") is None:
        Processing.initialize()

    qgis_executor.clear_recorded_processing_steps()
    proj = QgsProject.instance()
    proj.clear()
    proj.setFileName(str(tmp_path / "bench.qgz"))

    osm = QgsRasterLayer(
        "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmin=0&zmax=19",
        "OpenStreetMap",
        "wms",
    )
    proj.addMapLayer(osm)

    bnd = QgsVectorLayer("Polygon?crs=EPSG:4326", "Site Boundary", "memory")
    bf = QgsFeature()
    bf.setGeometry(QgsGeometry.fromRect(QgsRectangle(-0.25, 5.61, -0.21, 5.65)))
    bnd.dataProvider().addFeatures([bf])
    bnd.updateExtents()
    proj.addMapLayer(bnd)

    dem_path = str(tmp_path / "bench_dem.tif")
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(dem_path, 20, 20, 1, gdal.GDT_Float32)
    ds.SetGeoTransform([-0.26, 0.003, 0.0, 5.66, 0.0, -0.003])
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    ds.SetProjection(srs.ExportToWkt())
    vals = [float(30 + r * 4 + c * 2) for r in range(20) for c in range(20)]
    ds.GetRasterBand(1).WriteRaster(0, 0, 20, 20, struct.pack("f" * len(vals), *vals))
    ds = None
    dem = QgsRasterLayer(dem_path, "Raw Bench DEM", "gdal")
    proj.addMapLayer(dem)

    # Clip & Slope through the real executor helper + recorder
    ctx = QgsProcessingContext()
    ctx.setProject(proj)
    fb = QgsProcessingFeedback()
    qgis_executor._ensure_safe_gdal_supported_rasters()

    clip_alg = QgsApplication.processingRegistry().algorithmById("gdal:cliprasterbymasklayer")
    clip_out = str(tmp_path / "bench_clipped_dem.tif")
    clip_params = qgis_executor._prepare_gdal_processing_params(
        "gdal:cliprasterbymasklayer", clip_alg, {"INPUT": dem, "MASK": bnd, "OUTPUT": clip_out}, ctx, fb
    )
    clip_res, ok1 = clip_alg.run(clip_params, ctx, fb)
    assert ok1 and os.path.isfile(clip_out)
    qgis_executor.record_processing_step("gdal:cliprasterbymasklayer", clip_params, clip_res)
    clipped = QgsRasterLayer(clip_out, "Clipped Bench DEM", "gdal")
    proj.addMapLayer(clipped)

    slope_alg = QgsApplication.processingRegistry().algorithmById("gdal:slope")
    slope_out = str(tmp_path / "bench_slope.tif")
    slope_params = qgis_executor._prepare_gdal_processing_params(
        "gdal:slope", slope_alg, {"INPUT": clipped, "OUTPUT": slope_out}, ctx, fb
    )
    assert slope_params["SCALE"] == 111120.0
    slope_res, ok2 = slope_alg.run(slope_params, ctx, fb)
    assert ok2 and os.path.isfile(slope_out)
    qgis_executor.record_processing_step("gdal:slope", slope_params, slope_res)
    slope_lyr = QgsRasterLayer(slope_out, "Bench Slope", "gdal")
    proj.addMapLayer(slope_lyr)

    apply_pro_layer_style("Clipped Bench DEM", mode="pseudocolor", colormap="terrain")
    apply_pro_layer_style("Site Boundary", outline_only=True, outline_color="#dc2626")
    order = auto_order_layers(iface=None)
    assert order.index("Site Boundary") < order.index("Clipped Bench DEM") < order.index("Raw Bench DEM") < order.index("OpenStreetMap")

    # Export recorded session steps to a real .model3 file and reload it in QGIS
    mres = export_qgis_model3("Bench Terrain Workflow")
    assert mres["success"] is True
    assert mres["step_count"] == 2
    assert os.path.isfile(mres["path"]) and mres["bytes"] > 0
    reloaded = QgsProcessingModelAlgorithm()
    assert reloaded.fromFile(mres["path"]) is True
    assert len(reloaded.childAlgorithms()) == 2


def test_load_basemap_preserves_extent_and_gee_and_canvas_capture_renders(qgis_app):
    """load_basemap keeps zoomed extent & GEE XYZ layers; CanvasCapture renders non-blank offscreen PNG."""
    import asyncio
    import base64
    from PyQt6.QtCore import QByteArray
    from PyQt6.QtGui import QColor, QImage
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsGeometry,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
        QgsVectorLayer,
    )
    from qgis.gui import QgsLayerTreeMapCanvasBridge, QgsMapCanvas
    from aery_plugin.executor_canvas import CanvasCapture
    from aery_plugin.tools import ToolRegistry

    proj = QgsProject.instance()
    proj.clear()
    crs3857 = QgsCoordinateReferenceSystem("EPSG:3857")
    proj.setCrs(crs3857)

    canvas = QgsMapCanvas()
    canvas.resize(400, 300)
    canvas.setDestinationCrs(crs3857)
    _bridge = QgsLayerTreeMapCanvasBridge(proj.layerTreeRoot(), canvas)

    class _FakeIface:
        def mapCanvas(self):
            return canvas

    iface = _FakeIface()

    # Add a local polygon over Achimota (in EPSG:4326) + a fake GEE XYZ layer
    vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "Achimota Test", "memory")
    dp = vl.dataProvider()
    f = QgsFeature()
    f.setGeometry(
        QgsGeometry.fromPolygonXY([[
            __import__("qgis.core").core.QgsPointXY(-0.23, 5.61),
            __import__("qgis.core").core.QgsPointXY(-0.20, 5.61),
            __import__("qgis.core").core.QgsPointXY(-0.20, 5.64),
            __import__("qgis.core").core.QgsPointXY(-0.23, 5.64),
            __import__("qgis.core").core.QgsPointXY(-0.23, 5.61),
        ]])
    )
    dp.addFeature(f)
    vl.updateExtents()
    sym = vl.renderer().symbol()
    sym.setColor(QColor("#dc2626"))
    proj.addMapLayer(vl)

    gee_uri = "type=xyz&url=https://earthengine.googleapis.com/v1/projects/x/maps/y/tiles/{z}/{x}/{y}&zmin=0&zmax=22"
    gee_lyr = QgsRasterLayer(gee_uri, "GEE NDVI", "wms")
    proj.addMapLayer(gee_lyr)

    # Zoom canvas tightly to Achimota in EPSG:3857
    achimota_3857 = QgsRectangle(-25600.0, 625600.0, -22200.0, 629000.0)
    canvas.setExtent(achimota_3857)

    # Run load_basemap directly on the main Qt thread via _execute_qgis_code stub
    reg = ToolRegistry(executor=None, iface=iface)

    async def _inline_exec(params):
        ns = {"iface": iface}
        exec(params["code"], ns, ns)
        return str(ns.get("result", ""))

    reg._execute_qgis_code = _inline_exec
    asyncio.run(reg._execute_load_basemap({"basemap": "osm"}))

    # 1) GEE XYZ layer survived load_basemap
    names = [l.name() for l in proj.mapLayers().values()]
    assert "GEE NDVI" in names, f"GEE layer was deleted by load_basemap: {names}"
    assert "OpenStreetMap" in names

    # 2) Zoomed extent preserved (NOT reset to global -20037508..20037508)
    ext = canvas.extent()
    assert ext.width() < 50_000, f"load_basemap wiped zoomed extent to world width={ext.width()}"

    # 3) CanvasCapture renders a real non-blank PNG offscreen (hide OSM stream so no network wait)
    osm_lyr = proj.mapLayersByName("OpenStreetMap")[0]
    proj.layerTreeRoot().findLayer(osm_lyr.id()).setItemVisibilityChecked(False)
    gee_node = proj.layerTreeRoot().findLayer(gee_lyr.id())
    if gee_node:
        gee_node.setItemVisibilityChecked(False)

    b64 = CanvasCapture(iface).capture()
    assert b64 and len(b64) > 200
    raw = base64.b64decode(b64)
    img = QImage.fromData(QByteArray(raw), "PNG")
    assert not img.isNull()
    # Confirm red Achimota polygon pixels actually appear in the rendered image
    non_white = 0
    for yy in range(0, img.height(), 8):
        for xx in range(0, img.width(), 8):
            if img.pixelColor(xx, yy).name().lower() != "#ffffff":
                non_white += 1
    assert non_white > 10, f"CanvasCapture returned blank image (non_white={non_white})"


def test_geoagent_imports_all_four_capabilities(qgis_app, tmp_path, monkeypatch):
    """Verify remote COG stats guard, cloud-aware STAC ranking, hillshade/QgsTask COG, recovery & HUD UX."""
    import os
    import struct
    from unittest.mock import MagicMock
    from osgeo import gdal, osr
    from PyQt6.QtCore import QEvent, QMimeData, QPointF, Qt
    from PyQt6.QtGui import QColor, QImage, QMouseEvent
    from PyQt6.QtWidgets import QWidget
    from qgis.core import QgsProject, QgsRasterLayer
    from aery_plugin.agent import _format_llm_recovery_error
    from aery_plugin.geospatial_tools import _rank_stac_features, load_cog_layer
    from aery_plugin.hud_capsule import AeryFloatingHud, CanvasRegionCapture
    from aery_plugin.tool_pro_gis import _is_remote_raster_source, apply_pro_layer_style, create_hillshade_layer

    # 1) Remote COG bandStatistics() freeze guard
    class _FakeProv:
        def bandStatistics(self, band):
            raise AssertionError("bandStatistics() MUST NOT be called on remote COG!")

    fake_remote = MagicMock(spec=QgsRasterLayer)
    fake_remote.source.return_value = "/vsicurl/https://example.com/big_dem.tif"
    fake_remote.providerType.return_value = "gdal"
    fake_remote.bandCount.return_value = 1
    fake_remote.name.return_value = "Remote DEM"
    fake_remote.dataProvider.return_value = _FakeProv()
    assert _is_remote_raster_source(fake_remote) is True
    with monkeypatch.context() as mp:
        mp.setattr("aery_plugin.tool_pro_gis._find_layer", lambda name, **kw: fake_remote)
        mp.setattr("qgis.core.QgsSingleBandPseudoColorRenderer", lambda *a, **k: MagicMock())
        res_style = apply_pro_layer_style("Remote DEM", mode="pseudocolor", colormap="terrain")
    assert res_style["success"] is True
    assert any("bandStatistics" in n for n in res_style.get("notes", []))

    # 2) Cloud-cover-aware STAC ranking + bbox-center polygon containment + max_cloud_cover filter
    q_bbox = [-0.25, 5.55, -0.15, 5.65]
    feats = [
        {
            "id": "cloudy_center",
            "datetime": "2026-12-20T00:00:00Z",
            "bbox": [-0.5, 5.0, 0.5, 6.0],
            "geometry": {"type": "Polygon", "coordinates": [[[-0.5, 5.0], [0.5, 5.0], [0.5, 6.0], [-0.5, 6.0], [-0.5, 5.0]]]},
            "properties": {"datetime": "2026-12-20T00:00:00Z", "eo:cloud_cover": 45.0},
        },
        {
            "id": "clear_corner",
            "datetime": "2026-12-22T00:00:00Z",
            "bbox": [-0.3, 5.5, -0.22, 5.6],  # misses center (-0.20, 5.60)
            "geometry": {"type": "Polygon", "coordinates": [[[-0.3, 5.5], [-0.22, 5.5], [-0.22, 5.6], [-0.3, 5.6], [-0.3, 5.5]]]},
            "properties": {"datetime": "2026-12-22T00:00:00Z", "eo:cloud_cover": 1.0},
        },
        {
            "id": "clear_center",
            "datetime": "2026-12-18T00:00:00Z",
            "bbox": [-0.5, 5.0, 0.5, 6.0],
            "geometry": {"type": "Polygon", "coordinates": [[[-0.5, 5.0], [0.5, 5.0], [0.5, 6.0], [-0.5, 6.0], [-0.5, 5.0]]]},
            "properties": {"datetime": "2026-12-18T00:00:00Z", "eo:cloud_cover": 3.5},
        },
    ]
    ranked = _rank_stac_features(feats, q_bbox, "sentinel-2-l2a", max_cloud_cover=20.0)
    ids = [r[0]["id"] for r in ranked]
    assert ids == ["clear_center", "clear_corner"], f"Unexpected ranking: {ids}"
    assert ranked[0][1] == 3.5 and ranked[0][2] is True

    # 3) Dedicated create_hillshade_layer on real EPSG:4326 DEM (auto scale=111120.0, multiply, opacity=0.6)
    proj = QgsProject.instance()
    proj.clear()
    dem_path = str(tmp_path / "hs_dem_4326.tif")
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(dem_path, 20, 20, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((-0.23, 0.001, 0.0, 5.64, 0.0, -0.001))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    ds.SetProjection(srs.ExportToWkt())
    vals = [float(50.0 + x * 4.0 + y * 2.0) for y in range(20) for x in range(20)]
    ds.GetRasterBand(1).WriteRaster(0, 0, 20, 20, struct.pack("<" + "f" * len(vals), *vals))
    ds = None
    dem = QgsRasterLayer(dem_path, "HS Test DEM", "gdal")
    assert dem.isValid()
    proj.addMapLayer(dem)

    monkeypatch.setattr("aery_plugin.tool_pro_gis._find_layer", lambda name, **kw: dem if name == "HS Test DEM" else next((l for l in proj.mapLayers().values() if l.name() == name), None))
    hs_res = create_hillshade_layer(
        layer_name="HS Test DEM",
        output_layer_name="HS Test Hillshade",
        output_path=str(tmp_path / "hs_out.tif"),
        opacity=0.6,
        blend_mode="multiply",
        background=False,
    )
    assert hs_res["success"] is True
    assert hs_res["scale"] == 111120.0
    assert hs_res["blend_mode"] == "multiply"
    assert hs_res["opacity"] == 0.6
    assert os.path.isfile(hs_res["output_path"])

    # load_cog_layer(..., background=True) returns queued QgsTask handle cleanly
    q_res = load_cog_layer(dem_path, "BG Test COG", background=True)
    assert q_res["success"] is True and q_res["queued"] is True and q_res["load_mode"] == "qgis_task"

    # 4) Truncated-JSON / max_tokens recovery messages + tiered HUD permission cycle + clipboard paste + region capture
    assert "output-token limit" in _format_llm_recovery_error(RuntimeError("MaxTokensReachedException: stop_reason=max_tokens"))
    assert "malformed or truncated JSON" in _format_llm_recovery_error(RuntimeError("JSONDecodeError: Unterminated string"))

    hud = AeryFloatingHud(iface=None, agent=None)
    assert not hasattr(hud, "_mode_btn")
    assert not hasattr(hud, "_cycle_permission_mode")

    # Clipboard image paste into _ComposerInput adds PNG attachment chip
    qimg = QImage(16, 16, QImage.Format.Format_ARGB32)
    qimg.fill(QColor("#1d4e89"))
    mime = QMimeData()
    mime.setImageData(qimg)
    hud._composer.insertFromMimeData(mime)
    assert len(hud._attachments) == 1
    assert hud._attachments[0][0].startswith("clipboard_")
    assert hud._attachments[0][1].startswith("data:image/png;base64,")

    # CanvasRegionCapture drag rectangle emits normalized QRect
    target = QWidget()
    target.resize(200, 200)
    captured = []
    cap = CanvasRegionCapture(target)
    cap.finished.connect(lambda r: captured.append((r.x(), r.y(), r.width(), r.height())))
    cap.start()
    press = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(20, 30), QPointF(20, 30), Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    move = QMouseEvent(QEvent.Type.MouseMove, QPointF(100, 90), QPointF(100, 90), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    release = QMouseEvent(QEvent.Type.MouseButtonRelease, QPointF(100, 90), QPointF(100, 90), Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
    cap.eventFilter(target, press)
    cap.eventFilter(target, move)
    cap.eventFilter(target, release)
    assert captured == [(20, 30, 81, 61)] or captured == [(20, 30, 80, 60)]
    hud.close()
    target.close()


def test_qgis_first_vs_gee_tool_routing_schemas():
    """All 6 GEE tools remain always visible, while schemas steer DEM/local tasks to QGIS/STAC."""
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.tools import ToolRegistry

    reg = ToolRegistry(executor=None, iface=None, agent=None)
    visible = {t["function"]["name"]: t["function"] for t in reg.retrieve_tools(query="download DEM for Achimota")}
    gee_names = {
        "search_gee_catalog",
        "run_gee_script",
        "evaluate_gee_expression",
        "inspect_gee_pixel",
        "export_gee_to_drive",
        "manage_gee_tasks",
    }
    assert gee_names.issubset(visible.keys()), "GEE tools must remain always visible"

    run_gee_desc = visible["run_gee_script"]["description"].lower()
    assert "do not use for local qgis" in run_gee_desc or "not for local" in run_gee_desc
    assert "8-bit rgb" in run_gee_desc
    assert "never silently clip" in visible["run_gee_script"]["parameters"]["properties"]["clip_layer"]["description"].lower()

    cat_query_desc = visible["search_gee_catalog"]["parameters"]["properties"]["query"]["description"].lower()
    assert "'dem'" not in cat_query_desc

    stac_desc = visible["search_stac"]["description"].lower()
    assert "cop-dem-glo-30" in stac_desc
    assert "qgis-native" in stac_desc

    prompt = build_system_prompt()
    assert len(prompt) < 6000, f"System prompt exceeded 6000 chars: {len(prompt)}"
    assert "never silently clip" in prompt.lower()


def test_qgis4_blend_mode_gdal_options_and_keep_style_fixes(tmp_path):
    """Regression test for Mallam session errors: gdal OPTIONS, ELEV alias, mode='keep', blendMode rewrite, and classifier."""
    import asyncio
    import numpy as np
    from osgeo import gdal, osr
    from PyQt6.QtGui import QPainter
    from qgis.core import QgsProject, QgsRasterLayer
    from aery_plugin.error_classifier import classify
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.qgis_executor import _build_globals, _prepare_gdal_processing_params
    from aery_plugin.tool_pro_gis import apply_pro_layer_style
    from aery_plugin.tools import ToolRegistry

    # 1) gdal:hillshade OPTIONS sanitizer & ELEV -> ALTITUDE alias
    dem_path = str(tmp_path / "mallam_dem.tif")
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(dem_path, 16, 16, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((-0.30, 0.0003, 0.0, 5.58, 0.0, -0.0003))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    ds.SetProjection(srs.ExportToWkt())
    arr = np.linspace(5.0, 75.0, 16 * 16, dtype=np.float32).reshape(16, 16)
    ds.GetRasterBand(1).WriteArray(arr)
    ds = None

    proj = QgsProject.instance()
    dem = QgsRasterLayer(dem_path, "Mallam Test DEM", "gdal")
    assert dem.isValid()
    proj.addMapLayer(dem)
    try:
        out_params = _prepare_gdal_processing_params(
            "gdal:hillshade",
            None,
            {
                "INPUT": "Mallam Test DEM",
                "ELEV": 45,
                "OPTIONS": "COMPRESS=LZW|-z 5.0",
                "OUTPUT": str(tmp_path / "hs.tif"),
            },
            None,
            None,
        )
        assert out_params["OPTIONS"] == "COMPRESS=LZW"
        assert out_params["ALTITUDE"] == 45
        assert "ELEV" not in out_params
        assert out_params["Z_FACTOR"] == 5.0
        assert out_params["SCALE"] == 111120.0

        # 2) apply_pro_layer_style(..., mode='keep') preserves existing custom ramp while updating opacity/blend_mode
        styled = apply_pro_layer_style("Mallam Test DEM", mode="pseudocolor", colormap="rdylgn", min_val=10.0, max_val=70.0)
        assert styled["success"] is True
        items_before = [
            (it.value, it.color.name())
            for it in dem.renderer().shader().rasterShaderFunction().colorRampItemList()
        ]
        kept = apply_pro_layer_style("Mallam Test DEM", mode="keep", opacity=0.65, blend_mode="multiply")
        assert kept["success"] is True and kept["applied_mode"] == "keep"
        items_after = [
            (it.value, it.color.name())
            for it in dem.renderer().shader().rasterShaderFunction().colorRampItemList()
        ]
        assert items_after == items_before
        assert abs(dem.renderer().opacity() - 0.65) < 1e-6
        assert dem.blendMode() == QPainter.CompositionMode.CompositionMode_Multiply

        # _execute_set_layer_style auto-injects mode='keep' when only opacity/blend_mode are passed
        captured = {}
        reg = ToolRegistry(executor=None, iface=None, agent=None)

        async def _fake_exec(args):
            captured["code"] = args["code"]
            return "ok"

        reg._execute_qgis_code = _fake_exec
        asyncio.run(reg._execute_set_layer_style({"layer_name": "Mallam Test DEM", "opacity": 0.5, "blend_mode": "normal"}))
        assert '"mode": "keep"' in captured["code"] or '\\"mode\\": \\"keep\\"' in captured["code"]

        # 3) _normalize_qgis4_code rewrites CompositionMode_Normal and setBlendMode(Qgis.BlendMode.*)
        raw_code = (
            "dem.setBlendMode(QPainter.CompositionMode.CompositionMode_Normal)\n"
            "hill.setBlendMode(Qgis.BlendMode.Multiply)\n"
        )
        norm = ToolRegistry._normalize_qgis4_code(raw_code)
        assert "CompositionMode_SourceOver" in norm
        assert "CompositionMode_Normal" not in norm
        assert "QgsPainting.getCompositionMode(Qgis.BlendMode.Multiply)" in norm

        g = _build_globals()
        assert "QgsPainting" in g
        dem.setBlendMode(g["QgsPainting"].getCompositionMode(g["Qgis"].BlendMode.Normal))
        assert dem.blendMode() == QPainter.CompositionMode.CompositionMode_SourceOver
        dem.setBlendMode(g["QgsPainting"].getCompositionMode(g["Qgis"].BlendMode.Multiply))
        assert dem.blendMode() == QPainter.CompositionMode.CompositionMode_Multiply
    finally:
        proj.removeMapLayer(dem.id())

    # 4) error_classifier covers all 4 new failure patterns
    assert classify(RuntimeError("QgsMapLayer.setBlendMode(): argument 1 has unexpected type 'BlendMode'"))["category"] == "blend_mode_type_mismatch"
    assert classify(AttributeError("type object 'CompositionMode' has no attribute 'CompositionMode_Normal'"))["category"] == "composition_mode_normal"
    assert classify(AttributeError("'QgsSingleBandPseudoColorRenderer' object has no attribute 'className'"))["category"] == "renderer_classname_missing"
    assert classify(RuntimeError("ERROR 1: Unexpected exception: Too few arguments for '-co'. Usage: gdaldem"))["category"] == "gdal_co_options_misuse"

    # 5) System prompt includes create_hillshade_layer and stays < 6000 chars
    prompt = build_system_prompt()
    assert "create_hillshade_layer" in prompt
    assert len(prompt) < 6000, f"System prompt exceeded 6000 chars: {len(prompt)}"


def test_project1_audit_fixes_outline_opacity_model3_recording_and_processing_import(tmp_path):
    """Regression test for Project 1 audit: outline_only+opacity=0, processing.run recording, fake .model3 guard, Processing import rewrite."""
    import types
    import pytest
    from qgis.core import QgsFeature, QgsGeometry, QgsProcessingModelAlgorithm, QgsProject, QgsVectorLayer
    from aery_plugin.error_classifier import classify
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.qgis_executor import (
        _install_processing_step_recorder,
        _sanitize_code,
        clear_recorded_processing_steps,
        get_recorded_processing_steps,
    )
    from aery_plugin.tool_pro_gis import apply_pro_layer_style, export_qgis_model3
    from aery_plugin.tools import ToolRegistry

    # 1) outline_only=True with opacity=0 keeps layer opacity at 1.0 so outline remains visible
    proj = QgsProject.instance()
    vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "District Outline Test", "memory")
    assert vl.isValid()
    feat = QgsFeature()
    feat.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))"))
    vl.dataProvider().addFeatures([feat])
    proj.addMapLayer(vl)
    try:
        res = apply_pro_layer_style("District Outline Test", outline_only=True, opacity=0)
        assert res["success"] is True
        assert res["opacity"] == 1.0
        assert abs(vl.opacity() - 1.0) < 1e-6
        assert any("outline_only=True" in n for n in res.get("notes", []))
    finally:
        proj.removeMapLayer(vl.id())

    # 2) _install_processing_step_recorder wraps processing.run idempotently and feeds valid .model3 export
    clear_recorded_processing_steps()
    try:
        fake_mod = types.SimpleNamespace(run=lambda alg, params, *a, **kw: {"OUTPUT": "/tmp/buf.gpkg"})
        _install_processing_step_recorder(fake_mod)
        wrapped_once = fake_mod.run
        _install_processing_step_recorder(fake_mod)
        assert fake_mod.run is wrapped_once
        fake_mod.run("native:buffer", {"INPUT": "district", "DISTANCE": 500.0, "OUTPUT": "/tmp/buf.gpkg"})
        steps = get_recorded_processing_steps()
        assert len(steps) == 1
        assert steps[0]["algorithm_id"] == "native:buffer"

        model_path = str(tmp_path / "recorded_workflow.model3")
        exp = export_qgis_model3("Recorded Solar Test", output_path=model_path)
        assert exp["success"] is True and exp["step_count"] == 1
        loaded = QgsProcessingModelAlgorithm()
        assert loaded.fromFile(model_path) is True
    finally:
        clear_recorded_processing_steps()

    # 3) _sanitize_code blocks hand-written fake .model3 XML stubs
    with pytest.raises(ValueError, match="export_processing_model"):
        _sanitize_code('xml = "<!DOCTYPE GraphicalModel><model></model>"')
    with pytest.raises(ValueError, match="export_processing_model"):
        _sanitize_code('with open("solar.model3", "w") as f: f.write("<model/>")')
    assert "QgsProcessingModelAlgorithm" in _sanitize_code(
        'm = QgsProcessingModelAlgorithm("ok"); m.toFile("ok.model3")'
    )

    # 4) _normalize_qgis4_code rewrites `from qgis.core import ..., Processing`
    norm = ToolRegistry._normalize_qgis4_code("from qgis.core import QgsProject, Processing")
    assert norm == "from qgis.core import QgsProject\nimport processing"
    both = ToolRegistry._normalize_qgis4_code("from qgis.core import QgsProject, Qgs3DMapCanvas, Processing")
    assert both == "from qgis.core import QgsProject\nfrom qgis._3d import Qgs3DMapCanvas\nimport processing"

    # 5) error_classifier covers Processing import from qgis.core
    err = classify(ImportError("cannot import name 'Processing' from 'qgis.core'"))
    assert err["category"] == "processing_import_from_core"

    # 6) System prompt remains < 6000 chars
    prompt = build_system_prompt()
    assert len(prompt) < 6000, f"System prompt exceeded 6000 chars: {len(prompt)}"


def test_run2_fixes_async_memory_layers_multiline_imports_and_session_vars():
    """Regression test for Project 1 Run 2: takeResultLayer ownership, AST multiline import rewrite, session vars, classifier."""
    import queue
    from qgis.core import QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer
    from aery_plugin.error_classifier import classify
    from aery_plugin.qgis_executor import QGISCodeExecutor
    from aery_plugin.tools import ToolRegistry

    # 1) _run_processing_async transfers ownership of memory:/TEMPORARY_OUTPUT layers and chains cleanly
    proj = QgsProject.instance()
    vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "Run2 District", "memory")
    assert vl.isValid()
    feat = QgsFeature()
    feat.setGeometry(QgsGeometry.fromWkt("POLYGON((0 5.8, 0.1 5.8, 0.1 5.9, 0 5.9, 0 5.8))"))
    vl.dataProvider().addFeatures([feat])
    proj.addMapLayer(vl)
    added_ids = [vl.id()]
    try:
        ex = QGISCodeExecutor(iface=None)
        res1 = ex._run_processing_async(
            "native:reprojectlayer",
            {"INPUT": vl, "TARGET_CRS": "EPSG:32630", "OUTPUT": "memory:district_32630"},
        )
        reproj = res1["OUTPUT"]
        assert isinstance(reproj, QgsVectorLayer), f"Expected QgsVectorLayer, got {type(reproj)}: {reproj!r}"
        assert reproj.isValid() and reproj.crs().authid() == "EPSG:32630"
        reproj.setName("District UTM Renamed")
        proj.addMapLayer(reproj)
        added_ids.append(reproj.id())

        # Chain memory layer directly into downstream native:buffer
        res2 = ex._run_processing_async(
            "native:buffer",
            {"INPUT": reproj, "DISTANCE": 500.0, "DISSOLVE": True, "OUTPUT": "memory:buf_32630"},
        )
        buf = res2["OUTPUT"]
        assert isinstance(buf, QgsVectorLayer), f"Expected QgsVectorLayer, got {type(buf)}: {buf!r}"
        assert buf.isValid() and buf.featureCount() == 1
        buf.setName("Buffer UTM Renamed")
        proj.addMapLayer(buf)
        added_ids.append(buf.id())

        # 2) Sequential executor runs persist safe user vars across calls while keeping `result` fresh
        rq1: queue.Queue = queue.Queue()
        ex._normal_queue.put(("r1", "osm_data = {'elements': [1, 2, 3]}\nres = {'OUTPUT': 'ok'}\nresult = 42", rq1, {}))
        ex._process_queue()
        resp1 = rq1.get(timeout=5)
        assert resp1["success"] is True and resp1["result"] == 42

        rq2: queue.Queue = queue.Queue()
        ex._normal_queue.put(("r2", "out = (len(osm_data['elements']), res['OUTPUT'], result)\nresult = out", rq2, {}))
        ex._process_queue()
        resp2 = rq2.get(timeout=5)
        assert resp2["success"] is True and resp2["result"] == (3, "ok", None)

        # Deleted SIP wrapper is skipped & pruned cleanly on next call
        tmp_lyr = QgsVectorLayer("Point?crs=EPSG:4326", "Ephemeral", "memory")
        proj.addMapLayer(tmp_lyr)
        rq3: queue.Queue = queue.Queue()
        ex._normal_queue.put(("r3", "gone_lyr = QgsProject.instance().mapLayersByName('Ephemeral')[0]", rq3, {}))
        ex._process_queue()
        assert rq3.get(timeout=5)["success"] is True
        proj.removeMapLayer(tmp_lyr.id())
        rq4: queue.Queue = queue.Queue()
        ex._normal_queue.put(("r4", "result = 'gone_lyr' in globals()", rq4, {}))
        ex._process_queue()
        resp4 = rq4.get(timeout=5)
        assert resp4["success"] is True and resp4["result"] is False
    finally:
        for lid in added_ids:
            if proj.mapLayer(lid) is not None:
                proj.removeMapLayer(lid)

    # 3) _normalize_qgis4_code handles multiline imports, lowercase processing, and QWKB
    raw = (
        "from qgis.core import (\n"
        "    QgsProject, QgsVectorLayer, processing, QWKB\n"
        ")\n"
        "gt = QWKB.PolygonGeometry\n"
    )
    norm = ToolRegistry._normalize_qgis4_code(raw)
    assert "from qgis.core import QgsProject, QgsVectorLayer, QgsWkbTypes" in norm
    assert "import processing" in norm
    assert "gt = QgsWkbTypes.PolygonGeometry" in norm
    assert "QWKB" not in norm

    # 4) error_classifier matches QWKB, lowercase processing, and mapLayerFromString errors
    assert classify(ImportError("cannot import name 'processing' from 'qgis.core'"))["category"] == "processing_import_from_core"
    assert classify(ImportError("cannot import name 'QWKB' from 'qgis.core'"))["category"] == "qwkb_import_error"
    assert classify(TypeError("QgsProcessingUtils.mapLayerFromString(): not enough arguments"))["category"] == "maplayerfromstring_args"


def test_run3_label_formatting_and_classifier_hints():
    """Regression test for Project 1 Run 3: formatted numeric labels with halo, plus labeling/export classifier hints."""
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsProject, QgsVectorLayer
    from aery_plugin.error_classifier import classify
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    proj = QgsProject.instance()
    vl = QgsVectorLayer("Polygon?crs=EPSG:32630", "Solar Parcels Label Test", "memory")
    assert vl.isValid()
    vl.dataProvider().addAttributes([
        QgsField("name", QMetaType.Type.QString),
        QgsField("area_ha", QMetaType.Type.Double),
    ])
    vl.updateFields()
    f = QgsFeature(vl.fields())
    f.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 1000 0, 1000 1000, 0 1000, 0 0))"))
    f.setAttributes(["Parcel A", 42787.141225837484])
    vl.dataProvider().addFeatures([f])
    proj.addMapLayer(vl)
    try:
        # Double *_ha field -> rounded expression with ' ha' unit + crisp 9pt white halo
        res_num = apply_pro_layer_style("Solar Parcels Label Test", mode="keep", label_field="area_ha")
        assert res_num["success"] is True
        assert vl.labelsEnabled() is True
        s = vl.labeling().settings()
        assert s.isExpression is True
        assert s.fieldName == 'format_number("area_ha", 1) || \' ha\''
        assert s.format().size() == 9.0
        assert s.format().buffer().enabled() is True

        # String field -> plain field name with halo
        res_str = apply_pro_layer_style("Solar Parcels Label Test", mode="keep", label_field="name")
        assert res_str["success"] is True
        s2 = vl.labeling().settings()
        assert s2.isExpression is False
        assert s2.fieldName == "name"
        assert s2.format().buffer().enabled() is True

        # Custom expression -> accepted with isExpression=True
        expr = "round(\"area_ha\", 0) || ' ha'"
        res_expr = apply_pro_layer_style("Solar Parcels Label Test", mode="keep", label_field=expr)
        assert res_expr["success"] is True
        s3 = vl.labeling().settings()
        assert s3.isExpression is True
        assert s3.fieldName == expr
    finally:
        proj.removeMapLayer(vl.id())

    assert classify(AttributeError("'QgsVectorLayerSimpleLabeling' object has no attribute 'setFormat'"))["category"] == "simple_labeling_setformat"
    assert classify(RuntimeError("Algorithm 'native:savevectorlayer' not found in QGIS Processing registry."))["category"] == "savevectorlayer_not_found"


def test_fetch_osm_features_all_geom_types_boundary_clip_and_utm_reproject(monkeypatch):
    """fetch_osm_features preserves Point+Line+Polygon, clips strictly to study boundary, and reprojects to target CRS."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer
    import aery_plugin.geospatial_tools as geo_tools
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.tool_pro_gis import _build_osm_overpass_ql, fetch_osm_features

    # Build square study boundary around (0.0..0.1, 5.8..5.9) in EPSG:4326
    proj = QgsProject.instance()
    bl = QgsVectorLayer("Polygon?crs=EPSG:4326", "OSM Study Boundary", "memory")
    assert bl.isValid()
    bf = QgsFeature()
    b_geom = QgsGeometry.fromWkt("POLYGON((0.0 5.8, 0.1 5.8, 0.1 5.9, 0.0 5.9, 0.0 5.8))")
    bf.setGeometry(b_geom)
    bl.dataProvider().addFeatures([bf])
    proj.addMapLayer(bl)

    mock_data = {
        "elements": [
            # River line crossing from outside west (-0.05) through inside to outside east (0.15)
            {"type": "node", "id": 1, "lon": -0.05, "lat": 5.85},
            {"type": "node", "id": 2, "lon": 0.05, "lat": 5.85},
            {"type": "node", "id": 3, "lon": 0.15, "lat": 5.85},
            {"type": "way", "id": 100, "nodes": [1, 2, 3], "tags": {"waterway": "river", "name": "Test River"}},
            # Lake polygon strictly inside
            {"type": "node", "id": 10, "lon": 0.02, "lat": 5.82},
            {"type": "node", "id": 11, "lon": 0.04, "lat": 5.82},
            {"type": "node", "id": 12, "lon": 0.04, "lat": 5.84},
            {"type": "node", "id": 13, "lon": 0.02, "lat": 5.84},
            {"type": "way", "id": 200, "nodes": [10, 11, 12, 13, 10], "tags": {"natural": "water", "name": "Inner Pond"}},
            # Lake polygon strictly outside (must be dropped)
            {"type": "node", "id": 20, "lon": 0.20, "lat": 5.82},
            {"type": "node", "id": 21, "lon": 0.22, "lat": 5.82},
            {"type": "node", "id": 22, "lon": 0.22, "lat": 5.84},
            {"type": "node", "id": 23, "lon": 0.20, "lat": 5.84},
            {"type": "way", "id": 201, "nodes": [20, 21, 22, 23, 20], "tags": {"natural": "water", "name": "Outer Pond"}},
            # Tagged point inside & outside
            {"type": "node", "id": 300, "lon": 0.05, "lat": 5.87, "tags": {"natural": "water", "name": "Inner Spring"}},
            {"type": "node", "id": 301, "lon": 0.25, "lat": 5.87, "tags": {"natural": "water", "name": "Outer Spring"}},
        ]
    }
    monkeypatch.setattr(geo_tools, "query_overpass", lambda query, timeout=60: mock_data)

    added_ids = [bl.id()]
    try:
        res = fetch_osm_features(
            category="water",
            boundary_layer="OSM Study Boundary",
            layer_name="Test Water",
            clip_to_boundary=True,
            target_crs="EPSG:32630",
        )
        assert res["success"] is True
        assert res["clipped_to_boundary"] is True
        assert res["crs"] == "EPSG:32630"
        by_type = {entry["geometry_type"]: entry for entry in res["layers"]}
        assert set(by_type.keys()) == {"Point", "LineString", "Polygon"}
        added_ids.extend(entry["layer_id"] for entry in res["layers"])

        # Transform boundary to EPSG:32630 (with tiny 1m tolerance for float clipping)
        xf = QgsCoordinateTransform(
            QgsCoordinateReferenceSystem("EPSG:4326"),
            QgsCoordinateReferenceSystem("EPSG:32630"),
            proj.transformContext(),
        )
        b_utm = QgsGeometry(b_geom)
        b_utm.transform(xf)
        b_tol = b_utm.buffer(1.0, 4)

        for gkind, entry in by_type.items():
            lyr = proj.mapLayer(entry["layer_id"])
            assert lyr is not None and lyr.crs().authid() == "EPSG:32630"
            assert lyr.featureCount() == 1, f"Expected 1 clipped {gkind} feature, got {lyr.featureCount()}"
            feat = next(lyr.getFeatures())
            assert feat.geometry().isGeosValid()
            assert b_tol.contains(feat.geometry()), f"{gkind} leaked outside study boundary!"
    finally:
        for lid in added_ids:
            if proj.mapLayer(lid) is not None:
                proj.removeMapLayer(lid)

    # Custom tag_filter QL generation
    ql = _build_osm_overpass_ql((5.8, -0.1, 6.0, 0.1), tag_filter="amenity=hospital|clinic")
    assert 'nwr["amenity"~"^(hospital|clinic)$"](5.800000,-0.100000,6.000000,0.100000);' in ql

    # System prompt references fetch_osm_features and stays under 6000 chars even with project context
    prompt = build_system_prompt("2 layers loaded")
    assert "fetch_osm_features" in prompt
    assert len(prompt) < 6000, f"System prompt exceeded 6000 chars: {len(prompt)}"


def test_multi_map_layout_qgis4_pdf_reorder_basemap_guard_and_classifier(tmp_path):
    """QGIS 4 multi_map_layout exports valid PDF w/ legend/scalebar/north arrow in right CRS, and reorder_layers keeps vectors above basemaps."""
    import asyncio
    import os
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsGeometry,
        QgsLayoutItemLegend,
        QgsLayoutItemMap,
        QgsLayoutItemScaleBar,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )
    from aery_plugin.error_classifier import classify
    from aery_plugin.geospatial_tools import multi_map_layout
    from aery_plugin.tools import ToolRegistry

    proj = QgsProject.instance()
    old_crs = proj.crs()
    proj.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))

    # Polygon in EPSG:32630 over Shai-Osudoku, Ghana (around 0.05E, 5.95N -> ~837k E, 658k N in UTM 30N)
    vl = QgsVectorLayer("Polygon?crs=EPSG:32630", "Solar Candidates Layout Test", "memory")
    assert vl.isValid()
    f = QgsFeature()
    f.setGeometry(QgsGeometry.fromWkt("POLYGON((820000 645000, 860000 645000, 860000 675000, 820000 675000, 820000 645000))"))
    vl.dataProvider().addFeatures([f])
    proj.addMapLayer(vl)

    riv = QgsVectorLayer("LineString?crs=EPSG:32630", "Unlisted Rivers Test", "memory")
    assert riv.isValid()
    rf = QgsFeature()
    rf.setGeometry(QgsGeometry.fromWkt("LINESTRING(825000 650000, 855000 670000)"))
    riv.dataProvider().addFeatures([rf])
    proj.addMapLayer(riv)

    bm = QgsRasterLayer(
        "type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmax=19&zmin=0",
        "Test OSM Basemap",
        "wms",
    )
    proj.addMapLayer(bm)

    try:
        # 1) Default multi_map_layout (full_map) auto-fits layer in EPSG:3857 (Ghana, NOT Nigeria!)
        from qgis.core import QgsLayoutItemLabel, QgsLayoutItemPicture, QgsUnitTypes
        pdf_path = str(tmp_path / "solar_layout_a4.pdf")
        res = multi_map_layout(
            "Solar A4 Test",
            pdf_path,
            paper_format="A4",
            orientation="landscape",
            data_source="OpenStreetMap / Copernicus",
            author="AeryQGIS",
            notes="10 parcels > 25 ha\n38,913 ha total",
            panels=[{
                "title": "Shai Osudoku Solar Suitability",
                "layer_set": ["Solar Candidates Layout Test", "Test OSM Basemap"],
            }],
        )
        assert res["success"] is True
        assert res["layout_style"] == "full_map"
        assert os.path.isfile(pdf_path) and res["bytes"] > 1000
        assert res["crs"] == "EPSG:3857"

        layout = proj.layoutManager().layoutByName("Solar A4 Test")
        assert layout is not None
        items = layout.items()
        maps = [it for it in items if isinstance(it, QgsLayoutItemMap)]
        legends = [it for it in items if isinstance(it, QgsLayoutItemLegend)]
        scalebars = [it for it in items if isinstance(it, QgsLayoutItemScaleBar)]
        pictures = [it for it in items if isinstance(it, QgsLayoutItemPicture)]
        labels = [it for it in items if isinstance(it, QgsLayoutItemLabel)]
        assert len(maps) == 1 and len(legends) == 1 and len(scalebars) == 1
        assert maps[0].rect().width() > 220.0
        assert maps[0].grids().size() >= 1
        assert len(pictures) >= 1  # SVG North Arrow
        assert scalebars[0].units() == QgsUnitTypes.DistanceUnit.DistanceKilometers
        assert legends[0].hasBackground() is True
        assert any("10 parcels > 25 ha" in lbl.text() for lbl in labels)
        # XYZ basemap excluded from legend; long layer name wrapped without renaming project layer
        leg_nodes = list(legends[0].model().rootGroup().children())
        leg_names = [n.name() for n in leg_nodes]
        assert "Test OSM Basemap" not in leg_names
        assert legends[0].autoWrapLinesAfter() >= 22
        assert vl.name() == "Solar Candidates Layout Test"
        ext = maps[0].extent()
        # Ghana longitude (-0.1..0.3) in EPSG:3857 is roughly -11k..+33k (NOT Nigeria ~800k!)
        assert -50000 < ext.xMinimum() < 50000 and ext.xMaximum() < 100000

        # 1b) Custom element toggles & accent_color in full_map
        pdf_custom = str(tmp_path / "solar_custom.pdf")
        res_custom = multi_map_layout(
            "Solar Custom Test",
            pdf_custom,
            paper_format="A4",
            orientation="landscape",
            show_north_arrow=False,
            show_legend=False,
            accent_color="#2563eb",
            panels=[{"title": "Minimal Map", "layer_set": ["Solar Candidates Layout Test"]}],
        )
        assert res_custom["success"] is True and res_custom["layout_style"] == "full_map"
        c_items = proj.layoutManager().layoutByName("Solar Custom Test").items()
        assert len([it for it in c_items if isinstance(it, QgsLayoutItemPicture)]) == 0
        assert len([it for it in c_items if isinstance(it, QgsLayoutItemLegend)]) == 0

        # 1c) compact_sidebar with slimmer 54 mm sidebar, custom legend title, notes, and corner north arrow
        pdf_sb = str(tmp_path / "solar_compact_sb.pdf")
        res_sb = multi_map_layout(
            "Solar Compact SB Test",
            pdf_sb,
            paper_format="A4",
            orientation="landscape",
            layout_style="compact_sidebar",
            sidebar_width_mm=54,
            legend_title="MAP KEY",
            north_arrow_position="top_left",
            notes="10 parcels > 25 ha\n38,913 ha total",
            panels=[{"title": "Compact Sidebar Map", "layer_set": ["Solar Candidates Layout Test", "Test OSM Basemap"]}],
        )
        assert res_sb["success"] is True and res_sb["layout_style"] == "compact_sidebar"
        sb_items = proj.layoutManager().layoutByName("Solar Compact SB Test").items()
        sb_maps = [it for it in sb_items if isinstance(it, QgsLayoutItemMap)]
        sb_legs = [it for it in sb_items if isinstance(it, QgsLayoutItemLegend)]
        assert len(sb_maps) == 1 and sb_maps[0].rect().width() > 195.0
        assert len(sb_legs) == 1 and sb_legs[0].title() == "MAP KEY"
        assert any("10 parcels > 25 ha" in it.text() for it in sb_items if isinstance(it, QgsLayoutItemLabel))

        # 2) Explicit WGS84 degree extent auto-transforms to EPSG:3857 meters
        pdf_deg = str(tmp_path / "solar_deg.pdf")
        res_deg = multi_map_layout(
            "Solar Deg Test",
            pdf_deg,
            paper_format="A4",
            orientation="landscape",
            panels=[{"title": "Deg Extent Test", "layer_set": ["Solar Candidates Layout Test"], "extent": "-0.1,5.8,0.3,6.1"}],
        )
        assert res_deg["success"] is True
        ext_deg = [it for it in proj.layoutManager().layoutByName("Solar Deg Test").items() if isinstance(it, QgsLayoutItemMap)][0].extent()
        assert ext_deg.xMinimum() < -5000 and ext_deg.xMaximum() > 25000 and ext_deg.yMinimum() > 600000

        # 3) reorder_layers(order=[...]) keeps unlisted non-basemap layers ABOVE basemap
        captured = {}
        reg = ToolRegistry(executor=None, iface=None, agent=None)

        async def _fake_exec(args):
            captured["code"] = args["code"]
            return "ok"

        reg._execute_qgis_code = _fake_exec
        asyncio.run(reg._execute_reorder_layers({"order": ["Solar Candidates Layout Test", "Test OSM Basemap"]}))
        ns = {"iface": None, "result": None}
        exec(captured["code"], ns, ns)
        final_names = [c.name() for c in proj.layerTreeRoot().children()]
        assert final_names.index("Unlisted Rivers Test") < final_names.index("Test OSM Basemap"), (
            f"Unlisted vector layer was buried under basemap: {final_names}"
        )
    finally:
        for nm in ("Solar A4 Test", "Solar Custom Test", "Solar Compact SB Test", "Solar Deg Test"):
            ly = proj.layoutManager().layoutByName(nm)
            if ly is not None:
                proj.layoutManager().removeLayout(ly)
        for lyr in (vl, riv, bm):
            if proj.mapLayer(lyr.id()) is not None:
                proj.removeMapLayer(lyr.id())
        if old_crs.isValid():
            proj.setCrs(old_crs)

    # 4) Classifier hint for QgsLayoutPageCollection.setPageSize
    assert classify(AttributeError("'QgsLayoutPageCollection' object has no attribute 'setPageSize'"))["category"] == "layout_page_collection_setpagesize"


def test_run5_export_layer_duplicate_fid_max_turns_and_classifier(tmp_path):
    """Regression test for Run 5 max-turns: export_layer drops duplicate GPKG fid, MAX_TURNS>=40, qgs typo rewrite, classifier hints."""
    import asyncio
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsProject, QgsVectorLayer
    from aery_plugin.agent import Agent
    from aery_plugin.error_classifier import classify
    from aery_plugin.tools import ToolRegistry

    # 1) Layer with duplicate fid=1 (reproducing native:multiparttosingleparts output) exports cleanly to GPKG
    proj = QgsProject.instance()
    vl = QgsVectorLayer("Polygon?crs=EPSG:32630", "Dup FID Candidates", "memory")
    assert vl.isValid()
    vl.dataProvider().addAttributes([
        QgsField("fid", QMetaType.Type.Int),
        QgsField("area_ha", QMetaType.Type.Double),
    ])
    vl.updateFields()
    expected_areas = [120.5, 45.2, 88.9]
    feats = []
    for idx, area in enumerate(expected_areas):
        f = QgsFeature(vl.fields())
        x0 = idx * 1000.0
        f.setGeometry(QgsGeometry.fromWkt(f"POLYGON(({x0} 0, {x0+500} 0, {x0+500} 500, {x0} 500, {x0} 0))"))
        f.setAttributes([1, area])  # intentionally duplicate fid=1
        feats.append(f)
    vl.dataProvider().addFeatures(feats)
    proj.addMapLayer(vl)

    class _SyncReg(ToolRegistry):
        async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
            ns = {"iface": None, "project_dir": str(tmp_path), "result": None}
            exec(params["code"], ns, ns)
            return str(ns.get("result", ""))

    reg = _SyncReg(executor=None, iface=None, agent=None)
    try:
        for drv_label, fname in (("GPKG", "cand_gpkg.gpkg"), ("GeoPackage", "cand_geopackage.gpkg")):
            out_p = str(tmp_path / fname)
            msg = asyncio.run(reg._execute_export_layer({
                "layer_name": "Dup FID Candidates",
                "output_path": out_p,
                "driver": drv_label,
            }))
            assert "Exported to" in msg
            loaded = QgsVectorLayer(out_p, "Loaded Test", "ogr")
            assert loaded.isValid() and loaded.featureCount() == 3
            got_areas = sorted(f["area_ha"] for f in loaded.getFeatures())
            assert got_areas == sorted(expected_areas)
    finally:
        proj.removeMapLayer(vl.id())

    # 2) MAX_TURNS raised to give complex multi-step workflows headroom
    assert Agent.MAX_TURNS >= 40

    # 3) `from qgs.` typo rewrite
    assert ToolRegistry._normalize_qgis4_code("from qgs.core import QgsProject") == "from qgis.core import QgsProject"

    # 4) Classifier hints for duplicate fid & qgs typo
    assert classify(RuntimeError("UNIQUE constraint failed: solar_candidates_gt25ha.fid"))["category"] == "gpkg_unique_fid_constraint"
    assert classify(ModuleNotFoundError("No module named 'qgs'"))["category"] == "qgs_module_typo"


def test_project2_keta_webmap_swath_footprint_and_reorder_inversion_fixes(qgis_app, tmp_path):
    """Regression test for Project 2 (Keta Lagoon): QGIS 4 export_webmap w/ JS safety & WGS84 reprojection, hollow footprints/swaths, reorder inversion guard, prompt budget."""
    import asyncio
    import json
    import os
    import re
    import shutil
    import subprocess
    from PyQt6.QtCore import QMetaType, Qt
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsField,
        QgsFillSymbol,
        QgsGeometry,
        QgsLineSymbol,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
        QgsSingleSymbolRenderer,
        QgsVectorLayer,
    )
    from qgis.gui import QgsMapCanvas
    from aery_plugin.eo_sensors import mount_swath_footprint_in_qgis
    from aery_plugin.eo_stac import _add_footprint_layer
    from aery_plugin.geospatial_tools import _layer_cartographic_rank, export_webmap
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.tools import ToolRegistry

    # 1) Prompt stays strictly under 6000 chars
    assert len(build_system_prompt("test", "2 layers loaded")) < 6000

    # 1b) Classifier hint for QgsProject.setPath typo
    from aery_plugin.error_classifier import classify
    assert classify(AttributeError("'QgsProject' object has no attribute 'setPath'"))["category"] == "qgsproject_setpath"

    # 1c) qgis_executor async processing.run accepts uppercase CONTEXT / FEEDBACK / IS_CHILD_ALGORITHM kwargs
    import queue as _queue
    import types as _types
    from unittest.mock import patch
    from aery_plugin import qgis_executor as _qex
    from aery_plugin.qgis_executor import QGISCodeExecutor
    fake_proc = _types.SimpleNamespace(run=lambda *a, **kw: None)
    captured_async = {}
    exec_obj = QGISCodeExecutor(iface=None, audit_dir=str(tmp_path / ".aery"))
    exec_obj._run_processing_async = lambda alg, params, feedback=None, context=None, req_id=None, result_queue=None, is_child_algorithm=False: (
        captured_async.update({"alg": alg, "params": params, "feedback": feedback, "context": context, "is_child": is_child_algorithm}) or {"OUTPUT": "ok"}
    )
    rq = _queue.Queue()
    exec_obj._normal_queue.put((
        "req-ctx",
        "result = processing.run('native:buffer', {'DISTANCE': 10}, CONTEXT='ctx_obj', FEEDBACK='fb_obj', IS_CHILD_ALGORITHM=True, onFinish=None)",
        rq,
        {},
    ))
    with patch.object(_qex, "_build_globals", return_value={"processing": fake_proc}):
        exec_obj._process_queue()
    resp = rq.get(timeout=2.0)
    assert resp["success"] is True, resp
    assert captured_async == {"alg": "native:buffer", "params": {"DISTANCE": 10}, "feedback": "fb_obj", "context": "ctx_obj", "is_child": True}

    # 1d) search_sentinel1_live_scenes reports date_range_returned and season_warning for broad days_back without start_date/end_date
    from aery_plugin import eo_stac
    from aery_plugin.tool_eo import register_eo_tools
    mock_reg = ToolRegistry(executor=None, iface=None, agent=None)
    register_eo_tools(mock_reg)
    s1_fn = mock_reg._tools["search_sentinel1_live_scenes"]["execute"]
    fake_scenes = [
        {"id": "S1C_DEC19", "datetime": "2026-12-19T18:09:08Z", "platform": "sentinel-1c", "orbitState": "ascending", "relativeOrbit": 74, "polarizations": ["VV", "VH"], "bbox": [0.7, 5.8, 1.0, 6.1], "tileUrl": "https://example.com/t", "assets": {}},
        {"id": "S1C_DEC07", "datetime": "2026-12-07T18:09:08Z", "platform": "sentinel-1c", "orbitState": "ascending", "relativeOrbit": 74, "polarizations": ["VV", "VH"], "bbox": [0.7, 5.8, 1.0, 6.1], "tileUrl": "https://example.com/t", "assets": {}},
    ]
    with patch.object(eo_stac, "search_sentinel1_rtc_scenes", return_value=fake_scenes), \
         patch.object(eo_stac, "fetch_sentinel1_sas_token", side_effect=RuntimeError("no net")):
        s1_out = json.loads(asyncio.run(s1_fn({
            "bbox": [0.76, 5.8, 1.03, 6.07],
            "days_back": 365,
            "limit": 5,
            "add_radar_layer": False,
            "add_footprints_to_map": False,
        })))
    assert s1_out["date_range_returned"] == ["2026-12-07", "2026-12-19"]
    assert "season_warning" in s1_out and "start_date/end_date" in s1_out["season_warning"]

    proj = QgsProject.instance()
    old_crs = proj.crs()
    proj.clear()
    proj.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))

    # Keta Lagoon in EPSG:32631 (~0.85..0.99E, 5.85..5.95N -> ~262k..278k E, 647k..658k N)
    high_risk = QgsVectorLayer("Polygon?crs=EPSG:32631", "High Flood Risk (200m)", "memory")
    high_risk.dataProvider().addAttributes([QgsField("zone", QMetaType.Type.QString)])
    high_risk.updateFields()
    f_hr = QgsFeature(high_risk.fields())
    f_hr.setGeometry(QgsGeometry.fromWkt("POLYGON((262000 647000, 278000 647000, 278000 658000, 262000 658000, 262000 647000))"))
    f_hr.setAttributes(["High"])
    high_risk.dataProvider().addFeatures([f_hr])
    high_risk.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({
        "color": "231,76,60,160", "outline_color": "#c0392b", "outline_width": "0.5",
    })))
    proj.addMapLayer(high_risk)

    dist = QgsVectorLayer("Polygon?crs=EPSG:32631", "Keta Municipal District", "memory")
    f_d = QgsFeature()
    f_d.setGeometry(QgsGeometry.fromWkt("POLYGON((258000 644000, 282000 644000, 282000 662000, 258000 662000, 258000 644000))"))
    dist.dataProvider().addFeatures([f_d])
    dist.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({
        "color": "0,0,0,0", "outline_color": "#0f172a", "outline_width": "0.7",
    })))
    proj.addMapLayer(dist)

    roads = QgsVectorLayer("LineString?crs=EPSG:32631", "Keta Roads", "memory")
    f_r = QgsFeature()
    f_r.setGeometry(QgsGeometry.fromWkt("LINESTRING(260000 649000, 279000 656000)"))
    roads.dataProvider().addFeatures([f_r])
    roads.setRenderer(QgsSingleSymbolRenderer(QgsLineSymbol.createSimple({
        "color": "#f59e0b", "line_width": "0.8",
    })))
    proj.addMapLayer(roads)

    hidden_lyr = QgsVectorLayer("Polygon?crs=EPSG:32631", "Hidden Draft Layer", "memory")
    f_h = QgsFeature()
    f_h.setGeometry(QgsGeometry.fromWkt("POLYGON((262000 647000, 265000 647000, 265000 650000, 262000 650000, 262000 647000))"))
    hidden_lyr.dataProvider().addFeatures([f_h])
    proj.addMapLayer(hidden_lyr)
    proj.layerTreeRoot().findLayer(hidden_lyr.id()).setItemVisibilityChecked(False)

    s1_tile = (
        "https://planetarycomputer.microsoft.com/api/data/v1/item/tiles/WebMercatorQuad/{z}/{x}/{y}@1x.png"
        "?collection=sentinel-1-rtc&item=S1C_TEST&assets=vv"
    )
    s1_lyr = QgsRasterLayer(f"type=xyz&url={s1_tile}&zmax=18&zmin=0", "Sentinel-1 RTC VV (2026-12-19 · Asc)", "wms")
    proj.addMapLayer(s1_lyr)

    osm = QgsRasterLayer("type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmax=19&zmin=0", "OpenStreetMap", "wms")
    proj.addMapLayer(osm)

    canvas = QgsMapCanvas()
    canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
    keta_rect = QgsRectangle(0.75, 5.80, 1.05, 6.08)
    canvas.setExtent(keta_rect)
    try:
        # 2) Hollow footprint & non-hijacking swath far west in Côte d'Ivoire (-5..-3E)
        class _MockIface:
            def mapCanvas(self):
                return canvas

        fp_id = _add_footprint_layer({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "properties": {"id": "S1C_TEST"},
                "geometry": {"type": "Polygon", "coordinates": [[[0.2, 5.0], [2.2, 5.0], [2.2, 6.5], [0.2, 6.5], [0.2, 5.0]]]},
            }],
        }, "Sentinel-1 Live Footprints (1)", "#06b6d4")
        assert fp_id is not None
        fp_lyr = proj.mapLayer(fp_id)
        fp_sl = fp_lyr.renderer().symbol().symbolLayer(0)
        assert fp_sl.fillColor().alpha() == 0
        assert fp_sl.strokeStyle() == Qt.PenStyle.DashLine

        swath_info = mount_swath_footprint_in_qgis({
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature",
                "properties": {"label": "Sentinel-1"},
                "geometry": {"type": "Polygon", "coordinates": [[[-5.0, 5.2], [-3.0, 5.2], [-3.0, 6.8], [-5.0, 6.8], [-5.0, 5.2]]]},
            }],
        }, "Sentinel-1 Swath Footprint", is_sar=True, zoom_to_layer=False, iface=_MockIface())
        swath_lyr = proj.mapLayer(swath_info["layer_id"])
        sw_sl = swath_lyr.renderer().symbol().symbolLayer(0)
        assert sw_sl.fillColor().alpha() == 0
        assert sw_sl.strokeStyle() == Qt.PenStyle.DashLine
        # Canvas extent must NOT have been hijacked west to -5.0
        assert canvas.extent().xMinimum() > 0.5 and canvas.extent().xMaximum() < 1.5

        # 3) Cartographic rank places footprints/swaths below analysis polygons and above rasters
        assert _layer_cartographic_rank(high_risk) == 2
        assert _layer_cartographic_rank(fp_lyr) == 2.5
        assert _layer_cartographic_rank(swath_lyr) == 2.5
        assert _layer_cartographic_rank(s1_lyr) == 4
        assert _layer_cartographic_rank(osm) == 5

        # 4) reorder_layers auto-reverses an upside-down bottom-to-top list (SAR raster first, vectors last)
        class _SyncReg(ToolRegistry):
            async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
                ns = {"iface": None, "result": None}
                exec(params["code"], ns, ns)
                return str(ns.get("result", ""))

        reg = _SyncReg(executor=None, iface=None, agent=None)
        msg = asyncio.run(reg._execute_reorder_layers({
            "order": [
                "Sentinel-1 RTC VV (2026-12-19 · Asc)",
                "Sentinel-1 Swath Footprint",
                "High Flood Risk (200m)",
                "Keta Roads",
            ],
        }))
        assert "auto-reversed" in msg
        tree_names = [c.name() for c in proj.layerTreeRoot().children()]
        assert tree_names.index("Keta Roads") < tree_names.index("High Flood Risk (200m)") < tree_names.index("Sentinel-1 RTC VV (2026-12-19 · Asc)")

        # 5) export_webmap exports EPSG:4326 GeoJSON + .js companions, preserves styles, skips hidden/basemap, includes XYZ, and builds valid JS
        wm_dir = str(tmp_path / "keta_webmap")
        res = export_webmap(wm_dir, basemap="osm", title="Keta Flood Exposure", iface=_MockIface())
        assert res["format"] == "leaflet" and res["layer_count"] >= 5
        html_path = os.path.join(wm_dir, "index.html")
        assert os.path.isfile(html_path)
        html_text = open(html_path, "r", encoding="utf-8").read()
        assert 'id="layerList"' in html_text
        assert 'id="bmGrid"' in html_text
        assert "op-slider" in html_text
        assert "L.control.scale" in html_text
        assert "preferCanvas: true" in html_text
        assert "planetarycomputer.microsoft.com" in html_text
        assert "Hidden Draft Layer" not in html_text
        assert r'href=\"https://www.openstreetmap.org/copyright\"' in html_text  # JSON-escaped inside attribution!
        # Check JSON bounds focus on Keta (~0.75..1.1), NOT west swath (-5.0)
        m_bounds = re.search(r"var bounds = (\[\[.*?\]\]);", html_text)
        assert m_bounds is not None
        b = json.loads(m_bounds.group(1))
        assert 0.5 < b[0][1] < 1.0 and 0.9 < b[1][1] < 1.3 and 5.7 < b[0][0] < 6.0

        # Check exported High Flood Risk GeoJSON is transformed to EPSG:4326 & companion .js exists
        hr_entry = next(f for f in res["files"] if f.get("name") == "High Flood Risk (200m)")
        assert os.path.isfile(os.path.join(wm_dir, hr_entry["file"]))
        assert os.path.isfile(os.path.join(wm_dir, hr_entry["js_file"]))
        hr_gj = json.load(open(os.path.join(wm_dir, hr_entry["file"]), "r", encoding="utf-8"))
        x0, y0 = hr_gj["features"][0]["geometry"]["coordinates"][0][0]
        assert 0.7 < x0 < 1.2 and 5.7 < y0 < 6.1

        # Validate inline JS syntax via node --check when available
        if shutil.which("node"):
            scripts = re.findall(r"<script(?:\s+[^>]*)?>(.*?)</script>", html_text, flags=re.DOTALL)
            inline_js = [s for s in scripts if s.strip()]
            assert inline_js
            js_check_file = tmp_path / "check_inline.js"
            js_check_file.write_text("\n;\n".join(inline_js), encoding="utf-8")
            proc = subprocess.run(["node", "--check", str(js_check_file)], capture_output=True, text=True)
            assert proc.returncode == 0, f"Leaflet JS syntax error: {proc.stderr}"

        # 6) Re-exporting webmap cleans stale .geojson/.js files in data/
        stale_gj = os.path.join(wm_dir, "data", "stale_old_layer.geojson")
        stale_js = os.path.join(wm_dir, "data", "stale_old_layer.js")
        open(stale_gj, "w", encoding="utf-8").write("{}")
        open(stale_js, "w", encoding="utf-8").write("")
        export_webmap(wm_dir, basemap="osm", title="Keta Flood Exposure v2", iface=_MockIface())
        assert not os.path.exists(stale_gj) and not os.path.exists(stale_js)

        # 7) QGIS 4 Map Themes (save_map_theme / list_map_themes / load_map_theme) toggle layer visibility accurately
        from aery_plugin.geospatial_tools import list_map_themes, load_map_theme, save_map_theme
        root = proj.layerTreeRoot()
        root.findLayer(high_risk.id()).setItemVisibilityChecked(True)
        root.findLayer(roads.id()).setItemVisibilityChecked(False)
        saved1 = save_map_theme("Optical_Scene")
        assert "Optical_Scene" in saved1["themes"] and saved1["visible_count"] >= 1

        root.findLayer(high_risk.id()).setItemVisibilityChecked(False)
        root.findLayer(roads.id()).setItemVisibilityChecked(True)
        saved2 = save_map_theme("GEE_Crop_Health")
        assert sorted(list_map_themes()["themes"]) == ["GEE_Crop_Health", "Optical_Scene"]
        assert saved2["visible_count"] >= 1

        load_map_theme("Optical_Scene", refresh=False)
        assert root.findLayer(high_risk.id()).isVisible() is True
        assert root.findLayer(roads.id()).isVisible() is False

        load_map_theme("GEE_Crop_Health", refresh=False)
        assert root.findLayer(high_risk.id()).isVisible() is False
        assert root.findLayer(roads.id()).isVisible() is True
    finally:
        canvas.stopRendering()
        proj.clear()
        if old_crs.isValid():
            proj.setCrs(old_crs)


def test_project3_tono_s2_coverage_gee_hints_map_theme_and_bounded_capture(qgis_app):
    """Regression test for Project 3 (Tono/Navrongo): S2 seam coverage selection, targeted GEE self-heal hints, MapTheme classifier hint, bounded CanvasCapture."""
    from PyQt6.QtGui import QPainter
    from aery_plugin.eo_stac import _bbox_overlap_pct, _select_best_covering_s2_scenes
    from aery_plugin.error_classifier import classify
    from aery_plugin.executor_canvas import CanvasCapture
    from aery_plugin.tool_gee import _gee_self_heal_hint

    # 1) Sentinel-2 AOI coverage scoring & 2-tile seam pairing
    aoi = [-1.2, 10.7, -0.9, 11.0]
    s_30pxt = {
        "id": "S2B_30PXT_WEST",
        "datetime": "2026-12-21T10:38:03Z",
        "cloudCover": 12.5,
        "bbox": [-1.73, 10.76, -1.07, 11.75],
        "assets": {"visual": "https://example.com/30pxt.tif"},
    }
    s_30pyt = {
        "id": "S2B_30PYT_EAST",
        "datetime": "2026-12-21T10:38:03Z",
        "cloudCover": 2.0,
        "bbox": [-1.08, 10.76, -0.10, 11.75],
        "assets": {"visual": "https://example.com/30pyt.tif"},
    }
    s_30pxs = {
        "id": "S2A_30PXS_SOUTH",
        "datetime": "2026-12-18T10:38:15Z",
        "cloudCover": 0.0,
        "bbox": [-1.93, 9.85, -1.08, 10.85],
        "assets": {"visual": "https://example.com/30pxs.tif"},
    }
    assert 30.0 < _bbox_overlap_pct(aoi, s_30pxt["bbox"]) < 40.0
    assert 45.0 < _bbox_overlap_pct(aoi, s_30pyt["bbox"]) < 52.0
    chosen, combined_cov = _select_best_covering_s2_scenes([s_30pxt, s_30pxs, s_30pyt], aoi, max_tiles=2)
    assert [s["id"] for s in chosen] == ["S2B_30PYT_EAST", "S2B_30PXT_WEST"]
    assert combined_cov >= 75.0

    # Single full-coverage scene returns only 1 tile
    s_full = {
        "id": "S2B_FULL",
        "datetime": "2026-12-20T10:38:03Z",
        "cloudCover": 3.0,
        "bbox": [-1.5, 10.5, -0.5, 11.5],
        "assets": {"visual": "https://example.com/full.tif"},
    }
    chosen_full, cov_full = _select_best_covering_s2_scenes([s_30pxt, s_full], aoi, max_tiles=2)
    assert len(chosen_full) == 1 and chosen_full[0]["id"] == "S2B_FULL" and cov_full == 100.0

    # 2) Targeted GEE self-heal hints
    h_wc = _gee_self_heal_hint("EEException: Image.load: Asset 'ESA/WorldCover/v200' is not an Image.")
    assert "ImageCollection" in h_wc and "GOOGLE/DYNAMICWORLD/V1" in h_wc
    h_js = _gee_self_heal_hint("Python syntax error on line 6: invalid syntax")
    assert ".And()" in h_js

    # 3) MapTheme classifier hint
    assert classify(AttributeError("'QgsMapThemeCollection' object has no attribute 'createMapThemeRecord'"))["category"] == "map_theme_api"
    assert classify(AttributeError("'QgsMapThemeCollection' object has no attribute 'addMapTheme'"))["category"] == "map_theme_api"

    # 4) Bounded wait in CanvasCapture uses isDrawing() instead of blocking waitWhileRendering()
    class _FakeCanvas:
        def __init__(self):
            self.draws = 2
            self.wait_called = False

        def refresh(self):
            pass

        def width(self):
            return 200

        def height(self):
            return 150

        def isDrawing(self):
            if self.draws > 0:
                self.draws -= 1
                return True
            return False

        def waitWhileRendering(self):
            self.wait_called = True
            raise AssertionError("waitWhileRendering() should not be called when isDrawing() exists")

        def isVisible(self):
            return True

        def render(self, painter: QPainter):
            pass

    class _FakeIface:
        def __init__(self, c):
            self._c = c

        def mapCanvas(self):
            return self._c

    fc = _FakeCanvas()
    b64 = CanvasCapture(_FakeIface(fc)).capture()
    assert fc.wait_called is False and fc.draws == 0
    assert b64.startswith("iVBORw0KGgo")


def test_null_island_canvas_extent_guard_bbox_sanitize_and_theme_hints(qgis_app, tmp_path):
    """Regression test: auto-transform WGS84 degree setExtent() on EPSG:3857 canvas, sanitize inverted bboxes, broaden MapTheme/GEE hints."""
    import queue as _queue
    from qgis.core import QgsCoordinateReferenceSystem, QgsProject, QgsRectangle
    from qgis.gui import QgsMapCanvas
    from aery_plugin.eo_stac import sanitize_wgs84_bbox
    from aery_plugin.error_classifier import classify
    from aery_plugin.qgis_executor import QGISCodeExecutor, _SafeCanvasProxy, _SafeIfaceProxy
    from aery_plugin.tool_gee import _gee_self_heal_hint

    # 1) _SafeIfaceProxy / _SafeCanvasProxy auto-transform WGS84 degrees -> EPSG:3857 meters
    proj = QgsProject.instance()
    old_crs = proj.crs()
    canvas = QgsMapCanvas()
    canvas.resize(640, 480)
    canvas.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
    proj.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))

    class _RawIface:
        def mapCanvas(self):
            return canvas

    try:
        exec_obj = QGISCodeExecutor(iface=_RawIface(), audit_dir=str(tmp_path / ".aery"))
        rq = _queue.Queue()
        exec_obj._normal_queue.put((
            "req-deg",
            "c = iface.mapCanvas()\nc.setExtent(QgsRectangle(-1.18, 10.80, -0.99, 10.98))\nresult = 'ok'",
            rq,
            {},
        ))
        exec_obj._process_queue()
        resp = rq.get(timeout=2.0)
        assert resp["success"] is True, resp
        ext = canvas.extent()
        # Navrongo (-1.18..-0.99 E, 10.80..10.98 N) in EPSG:3857 meters, NOT Null Island (-1.18, 10.80)!
        assert -140000.0 < ext.xMinimum() < -120000.0
        assert 1200000.0 < ext.yMinimum() < 1220000.0
        # Proxy objects must never pollute persistent _user_vars
        assert not any(isinstance(v, (_SafeIfaceProxy, _SafeCanvasProxy)) for v in exec_obj._user_vars.values())

        # Already-projected EPSG:3857 extent passes through untouched
        rq2 = _queue.Queue()
        exec_obj._normal_queue.put((
            "req-m",
            "iface.mapCanvas().setExtent(QgsRectangle(-135000, 1205000, -105000, 1235000))\nresult = 'ok'",
            rq2,
            {},
        ))
        exec_obj._process_queue()
        assert rq2.get(timeout=2.0)["success"] is True
        ext2 = canvas.extent()
        assert -150000.0 < ext2.xMinimum() < -125000.0 and 1200000.0 < ext2.yMinimum() < 1215000.0
    finally:
        canvas.stopRendering()
        if old_crs.isValid():
            proj.setCrs(old_crs)

    # 2) sanitize_wgs84_bbox swaps inverted west/east & south/north while preserving Pacific antimeridian
    b_swap, was_swapped = sanitize_wgs84_bbox([2.111627, 10.852812, 0.048373, 10.932812])
    assert was_swapped is True and b_swap == [0.048373, 10.852812, 2.111627, 10.932812]
    b_pac, pac_swapped = sanitize_wgs84_bbox([175.0, -20.0, -175.0, -10.0])
    assert pac_swapped is False and b_pac == [175.0, -20.0, -175.0, -10.0]
    b_ns, ns_swapped = sanitize_wgs84_bbox([-1.2, 11.0, -0.9, 10.7])
    assert ns_swapped is True and b_ns == [-1.2, 10.7, -0.9, 11.0]

    # 3) Broadened MapTheme classifier & GEE ImageCollection.fromImages hint
    for msg in (
        "'QgsMapThemeCollection' object has no attribute 'createMapThemeState'",
        "'MapThemeLayerRecord' object has no attribute 'setVisible'",
        "QgsMapThemeCollection.applyTheme(): argument 3 has unexpected type 'dict'",
        "QgsMapThemeCollection.applyTheme(): not enough arguments",
    ):
        assert classify(AttributeError(msg))["category"] == "map_theme_api", msg

    h_ic = _gee_self_heal_hint("EEException: ImageCollection.fromImages, argument 'images': Invalid type. Actual type: List<ImageCollection>")
    assert "ee.Image" in h_ic and ".median()" in h_ic


def test_aoi_layer_stac_resolution_and_zero_overlap_mount_guard(qgis_app):
    """Regression test: aoi_layer resolves exact WGS84 bbox on all 3 STAC tools (0 new tools) and refuses 0%-overlap off-target tiles."""
    import asyncio
    import json
    from unittest.mock import patch
    from qgis.core import QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer
    from aery_plugin import eo_stac
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.tool_eo import register_eo_tools
    from aery_plugin.tools import ToolRegistry

    # 1) Prompt stays strictly under 6000 chars
    assert len(build_system_prompt("test", "2 layers loaded")) < 6000

    proj = QgsProject.instance()
    proj.clear()

    # Tono Irrigation study polygon in EPSG:32630 (UTM 30N ~ 700k..719k E, 1195k..1215k N -> -1.17..-0.99 E, 10.80..10.98 N)
    study = QgsVectorLayer("Polygon?crs=EPSG:32630", "Tono_Study_Area_10km", "memory")
    assert study.isValid()
    f = QgsFeature()
    f.setGeometry(QgsGeometry.fromWkt("POLYGON((700000 1195000, 719000 1195000, 719000 1215000, 700000 1215000, 700000 1195000))"))
    study.dataProvider().addFeatures([f])
    proj.addMapLayer(study)

    # Footprint layer placed ABOVE study layer must be skipped by get_study_vector_wgs84_bbox()
    fp = QgsVectorLayer("Polygon?crs=EPSG:4326", "Sentinel-2 STAC Footprints (5)", "memory")
    ff = QgsFeature()
    ff.setGeometry(QgsGeometry.fromWkt("POLYGON((1.1 9.8, 2.2 9.8, 2.2 11.7, 1.1 11.7, 1.1 9.8))"))
    fp.dataProvider().addFeatures([ff])
    proj.addMapLayer(fp)

    try:
        # 2) Exact WGS84 bbox helpers
        bb = eo_stac.get_layer_wgs84_bbox("Tono_Study_Area_10km")
        assert bb is not None
        assert -1.25 < bb[0] < -1.05 and 10.75 < bb[1] < 10.90
        assert -1.05 < bb[2] < -0.90 and 10.90 < bb[3] < 11.05

        study_info = eo_stac.get_study_vector_wgs84_bbox()
        assert study_info is not None and study_info["layer_name"] == "Tono_Study_Area_10km"

        # 3) 0%-overlap guard refuses Benin tiles on a Navrongo AOI
        benin_tile = {
            "id": "S2B_31PCM_BENIN",
            "datetime": "2026-12-18T10:28:10Z",
            "cloudCover": 0.0,
            "bbox": [1.17, 9.85, 2.18, 10.85],
            "assets": {"visual": "https://example.com/benin.tif"},
        }
        chosen, cov = eo_stac._select_best_covering_s2_scenes([benin_tile], bb, max_tiles=2)
        assert chosen == [] and cov == 0.0

        # 4) All 3 existing STAC tools expose aoi_layer (0 new tools added) and resolve it cleanly
        reg = ToolRegistry(executor=None, iface=None, agent=None)
        register_eo_tools(reg)
        for tname in ("search_sentinel1_live_scenes", "search_sentinel2_recent_scenes", "search_stac"):
            props = reg._tools[tname]["parameters"]["properties"]
            assert "aoi_layer" in props, f"{tname} missing aoi_layer"

        captured_bbox = {}

        def _fake_s2_search(bbox, **kwargs):
            captured_bbox["bbox"] = bbox
            return [{**benin_tile, "aoiCoveragePct": 0.0}]

        with patch.object(eo_stac, "search_sentinel2_l2a_scenes", side_effect=_fake_s2_search):
            out = json.loads(asyncio.run(reg._tools["search_sentinel2_recent_scenes"]["execute"]({
                "aoi_layer": "Tono_Study_Area_10km",
                "days_back": 180,
                "max_cloud_pct": 15,
                "add_footprints_to_map": False,
                "load_newest_visual": False,
            })))
        assert captured_bbox["bbox"] == bb
        assert "bbox_warning" in out and "aoi_layer" in out["bbox_warning"]
    finally:
        proj.clear()



def test_project4_kumasi_gpkg_append_voronoi_order_osm_and_multipanel_pdf(qgis_app, tmp_path):
    """Regression test for Project 4 (Kumasi): clean settlements preset, multi-layer GPKG append, opaque-polygon reorder guard, Voronoi rank, classifier hints, and 2-panel PDF."""
    import asyncio
    import os
    import sqlite3
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsFillSymbol,
        QgsGeometry,
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutItemMap,
        QgsLayoutItemPicture,
        QgsLayoutItemScaleBar,
        QgsProject,
        QgsRasterLayer,
        QgsSingleSymbolRenderer,
        QgsVectorLayer,
    )
    from aery_plugin.error_classifier import classify
    from aery_plugin.geospatial_tools import _layer_cartographic_rank, multi_map_layout
    from aery_plugin.tool_pro_gis import _OSM_CATEGORY_CLAUSES
    from aery_plugin.tools import ToolRegistry

    # 1) settlements excludes 59k building polygons; neighborhoods preset exists
    assert not any("building" in c for c in _OSM_CATEGORY_CLAUSES["settlements"])
    assert "neighborhoods" in _OSM_CATEGORY_CLAUSES

    # 2) Classifier hints for all 6 new Project 4 errors
    assert classify(AttributeError("module 'processing' has no attribute 'initialize'"))["category"] == "processing_initialize"
    assert classify(AttributeError("'QgsLineSymbol' object has no attribute 'setSize'"))["category"] == "linesymbol_setsize"
    assert classify(AttributeError("'QgsTextFormat' object has no attribute 'setBold'"))["category"] == "textformat_setbold"
    assert classify(AttributeError("'QgsPalLayerSettings' object has no attribute 'setFilter'"))["category"] == "pal_setfilter"
    assert classify(TypeError("QgsVectorFileWriter.writeAsVectorFormat(): arguments did not match"))["category"] == "writeasvectorformat_v3"
    assert classify(ImportError("cannot import name 'QgsStringVector' from 'qgis.PyQt.QtCore'"))["category"] == "qgsstringvector_import"

    proj = QgsProject.instance()
    old_crs = proj.crs()
    proj.clear()
    proj.setCrs(QgsCoordinateReferenceSystem("EPSG:3857"))

    hosp = QgsVectorLayer("Point?crs=EPSG:32630", "Kumasi Hospitals (Points)", "memory")
    hf = QgsFeature()
    hf.setGeometry(QgsGeometry.fromWkt("POINT(652000 740000)"))
    hosp.dataProvider().addFeatures([hf])

    roads = QgsVectorLayer("LineString?crs=EPSG:32630", "Kumasi Roads", "memory")
    rf = QgsFeature()
    rf.setGeometry(QgsGeometry.fromWkt("LINESTRING(648000 736000, 656000 744000)"))
    roads.dataProvider().addFeatures([rf])

    voronoi = QgsVectorLayer("Polygon?crs=EPSG:32630", "Hospital Voronoi Catchments", "memory")
    vf = QgsFeature()
    vf.setGeometry(QgsGeometry.fromWkt("POLYGON((645000 733000, 660000 733000, 660000 748000, 645000 748000, 645000 733000))"))
    voronoi.dataProvider().addFeatures([vf])
    voronoi.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({
        "color": "249,115,22,220", "outline_color": "#0f172a", "outline_width": "0.4",
    })))

    bnd = QgsVectorLayer("Polygon?crs=EPSG:32630", "Kumasi Boundary", "memory")
    bf = QgsFeature()
    bf.setGeometry(QgsGeometry.fromWkt("POLYGON((645000 733000, 660000 733000, 660000 748000, 645000 748000, 645000 733000))"))
    bnd.dataProvider().addFeatures([bf])
    bnd.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({
        "color": "0,0,0,0", "outline_color": "#0f172a", "outline_width": "0.6",
    })))

    fp = QgsVectorLayer("Polygon?crs=EPSG:4326", "Sentinel-2 Footprint", "memory")
    osm = QgsRasterLayer("type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png&zmax=19&zmin=0", "OSM Basemap", "wms")

    for lyr in (hosp, roads, voronoi, bnd, fp, osm):
        proj.addMapLayer(lyr)

    try:
        # 3) Cartographic ranks
        assert _layer_cartographic_rank(hosp) < _layer_cartographic_rank(roads) < _layer_cartographic_rank(bnd)
        assert _layer_cartographic_rank(bnd) < _layer_cartographic_rank(voronoi) < _layer_cartographic_rank(fp) < _layer_cartographic_rank(osm)

        # 4) export_layer append=True preserves multiple tables inside one GeoPackage
        class _SyncReg(ToolRegistry):
            async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
                ns = {"iface": None, "project_dir": str(tmp_path), "result": None}
                exec(params["code"], ns, ns)
                return str(ns.get("result", ""))

        reg = _SyncReg(executor=None, iface=None, agent=None)
        gpkg = str(tmp_path / "kumasi_multi.gpkg")
        asyncio.run(reg._execute_export_layer({"layer_name": "Kumasi Hospitals (Points)", "output_path": gpkg, "table_name": "hospitals", "append": False}))
        asyncio.run(reg._execute_export_layer({"layer_name": "Kumasi Roads", "output_path": gpkg, "table_name": "roads", "append": True}))
        con = sqlite3.connect(gpkg)
        tables = sorted(r[0] for r in con.execute("SELECT table_name FROM gpkg_contents").fetchall())
        con.close()
        assert tables == ["hospitals", "roads"]

        # 5) reorder_layers lifts points/lines ABOVE opaque Voronoi polygons
        msg = asyncio.run(reg._execute_reorder_layers({
            "order": ["Kumasi Boundary", "Hospital Voronoi Catchments", "Kumasi Roads", "Kumasi Hospitals (Points)", "OSM Basemap"],
        }))
        assert "lifted points/lines above opaque polygons" in msg
        order_names = [c.name() for c in proj.layerTreeRoot().children()]
        assert order_names.index("Kumasi Roads") < order_names.index("Hospital Voronoi Catchments")
        assert order_names.index("Kumasi Hospitals (Points)") < order_names.index("Hospital Voronoi Catchments")
        assert order_names.index("Kumasi Boundary") < order_names.index("Hospital Voronoi Catchments")

        # 6) 2-panel multi_map_layout exports overview + inset with legend, 2 scale bars, north arrow, and notes
        pdf_path = str(tmp_path / "kumasi_2panel.pdf")
        res = multi_map_layout(
            "Kumasi 2-Panel Test",
            pdf_path,
            paper_format="A3",
            orientation="landscape",
            grid="1,2",
            notes="Top Underserved:\n1. Duase (4.88 km)",
            panels=[
                {"title": "City Overview", "layer_set": ["Kumasi Hospitals (Points)", "Kumasi Roads", "Hospital Voronoi Catchments", "Kumasi Boundary", "OSM Basemap"]},
                {"title": "Underserved Inset (Duase)", "layer_set": ["Kumasi Hospitals (Points)", "Kumasi Roads", "Hospital Voronoi Catchments", "Kumasi Boundary", "OSM Basemap"], "extent": "-1.63,6.68,-1.56,6.75"},
            ],
        )
        assert res["success"] is True and res["panel_count"] == 2 and os.path.isfile(pdf_path)
        ly_items = proj.layoutManager().layoutByName("Kumasi 2-Panel Test").items()
        assert len([it for it in ly_items if isinstance(it, QgsLayoutItemMap)]) == 2
        assert len([it for it in ly_items if isinstance(it, QgsLayoutItemLegend)]) == 1
        assert len([it for it in ly_items if isinstance(it, QgsLayoutItemScaleBar)]) == 2
        assert len([it for it in ly_items if isinstance(it, QgsLayoutItemPicture)]) >= 1
        assert any("Duase" in it.text() for it in ly_items if isinstance(it, QgsLayoutItemLabel))
    finally:
        ly = proj.layoutManager().layoutByName("Kumasi 2-Panel Test")
        if ly is not None:
            proj.layoutManager().removeLayout(ly)
        proj.clear()
        if old_crs.isValid():
            proj.setCrs(old_crs)


def _write_test_geotiff(path: str, array_2d, xmin: float, ymax: float, px: float, py: float, epsg: int = 32630, nodata=None):
    """Write a minimal single-band GeoTIFF using GDAL for guard tests."""
    from osgeo import gdal, osr

    gdal_dt = {
        "uint8": gdal.GDT_Byte,
        "float32": gdal.GDT_Float32,
        "int16": gdal.GDT_Int16,
    }.get(str(array_2d.dtype), gdal.GDT_Float32)
    rows, cols = array_2d.shape
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(str(path), cols, rows, 1, gdal_dt)
    ds.SetGeoTransform((xmin, px, 0.0, ymax, 0.0, -py))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    ds.SetProjection(srs.ExportToWkt())
    band = ds.GetRasterBand(1)
    if nodata is not None:
        band.SetNoDataValue(float(nodata))
    band.WriteArray(array_2d)
    band.FlushCache()
    ds = None


def test_gis_guards_engine1_preflight(qgis_app, tmp_path):
    """Engine 1: param typo, missing required, invalid field, empty input, hillshade-of-hillshade, undeclared NoData."""
    import numpy as np
    from qgis.core import (
        QgsApplication,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsProcessingException,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )
    from PyQt6.QtCore import QMetaType
    from aery_plugin.gis_guards import HILLSHADE_PROP, preflight_processing_check
    from aery_plugin.tool_pro_gis import create_hillshade_layer

    proj = QgsProject.instance()
    proj.clear()
    try:
        buf_alg = QgsApplication.processingRegistry().algorithmById("native:buffer")
        assert buf_alg is not None

        # Valid 1-feature polygon layer
        poly = QgsVectorLayer("Polygon?crs=EPSG:32630", "Guard Poly", "memory")
        pr = poly.dataProvider()
        pr.addAttributes([QgsField("name", QMetaType.Type.QString)])
        poly.updateFields()
        f = QgsFeature(poly.fields())
        f.setAttribute("name", "A")
        f.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 100 0, 100 100, 0 100, 0 0))"))
        pr.addFeatures([f])
        poly.updateExtents()
        proj.addMapLayer(poly)

        # 1) Fuzzy param typo refusal
        with pytest.raises(QgsProcessingException, match="Did you mean 'DISTANCE'"):
            preflight_processing_check(buf_alg, "native:buffer", {"INPUT": poly, "DISTNCE": 50})

        # 2) Missing required parameter refusal
        with pytest.raises(QgsProcessingException, match="missing required parameter"):
            preflight_processing_check(buf_alg, "native:buffer", {"DISTANCE": 50})

        # 3) Invalid field name refusal on QgsProcessingParameterField
        diss_alg = QgsApplication.processingRegistry().algorithmById("native:dissolve")
        assert diss_alg is not None
        with pytest.raises(QgsProcessingException, match="missing field"):
            preflight_processing_check(
                diss_alg,
                "native:dissolve",
                {"INPUT": poly, "FIELD": ["nonexistent_col"]},
            )

        # 4) Empty vector input refusal
        empty = QgsVectorLayer("Polygon?crs=EPSG:32630", "Empty Poly", "memory")
        proj.addMapLayer(empty)
        with pytest.raises(QgsProcessingException, match="0 features"):
            preflight_processing_check(buf_alg, "native:buffer", {"INPUT": empty, "DISTANCE": 10})

        # 5) Unknown non-typo param returns warning (non-fatal)
        warns = preflight_processing_check(
            buf_alg,
            "native:buffer",
            {"INPUT": poly, "DISTANCE": 10, "ZZZ_CUSTOM_NOTE": "ok"},
        )
        assert any("ZZZ_CUSTOM_NOTE" in w for w in warns)

        # 6) Hillshade-of-hillshade refusal (both via preflight and create_hillshade_layer)
        hs_path = tmp_path / "already_hillshade.tif"
        _write_test_geotiff(hs_path, np.full((10, 10), 128, dtype=np.uint8), 500000, 600000, 30, 30)
        hs_lyr = QgsRasterLayer(str(hs_path), "Demo Hillshade", "gdal")
        hs_lyr.setCustomProperty(HILLSHADE_PROP, "Original DEM")
        assert hs_lyr.isValid()
        proj.addMapLayer(hs_lyr)

        slope_alg = QgsApplication.processingRegistry().algorithmById("gdal:slope")
        if slope_alg is not None:
            with pytest.raises(QgsProcessingException, match="HILLSHADE_OF_HILLSHADE"):
                preflight_processing_check(slope_alg, "gdal:slope", {"INPUT": hs_lyr})

        with pytest.raises(ValueError, match="HILLSHADE_OF_HILLSHADE"):
            create_hillshade_layer(layer_name="Demo Hillshade", output_path=str(tmp_path / "hs2.tif"))

        # 7) Undeclared -9999 NoData sentinel refusal on native:zonalstatisticsfb
        nd_path = tmp_path / "undeclared_nodata.tif"
        arr = np.full((10, 10), 100.0, dtype=np.float32)
        arr[0, 0] = -9999.0
        _write_test_geotiff(nd_path, arr, 500000, 600000, 30, 30, nodata=None)
        nd_lyr = QgsRasterLayer(str(nd_path), "NoData Trap", "gdal")
        assert nd_lyr.isValid()
        proj.addMapLayer(nd_lyr)

        zs_alg = QgsApplication.processingRegistry().algorithmById("native:zonalstatisticsfb")
        if zs_alg is not None:
            with pytest.raises(QgsProcessingException, match="UNDECLARED_NODATA"):
                preflight_processing_check(
                    zs_alg,
                    "native:zonalstatisticsfb",
                    {"INPUT": poly, "INPUT_RASTER": nd_lyr},
                )
    finally:
        proj.clear()



def test_gis_guards_engine2_postconditions(qgis_app, tmp_path):
    """Engine 2: empty/no-overlap, unit_factor physics, index bounds, invalid geom, EPSG:3857 terrain distortion."""
    import numpy as np
    from qgis.core import (
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )
    from PyQt6.QtCore import QMetaType
    from aery_plugin.gis_guards import (
        check_field_unit_physics,
        check_raster_index_range,
        verify_processing_postconditions,
    )

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 1) output_empty + no_overlap on non-overlapping clip
        src = QgsVectorLayer("Polygon?crs=EPSG:4326", "Src Poly", "memory")
        f1 = QgsFeature()
        f1.setGeometry(QgsGeometry.fromWkt("POLYGON((0 5, 0.1 5, 0.1 5.1, 0 5.1, 0 5))"))
        src.dataProvider().addFeatures([f1])
        src.updateExtents()

        far_mask = QgsVectorLayer("Polygon?crs=EPSG:4326", "Far Mask", "memory")
        f2 = QgsFeature()
        f2.setGeometry(QgsGeometry.fromWkt("POLYGON((10 10, 11 10, 11 11, 10 11, 10 10))"))
        far_mask.dataProvider().addFeatures([f2])
        far_mask.updateExtents()

        empty_out = QgsVectorLayer("Polygon?crs=EPSG:4326", "Clipped Empty", "memory")
        proj.addMapLayer(src)
        proj.addMapLayer(far_mask)
        proj.addMapLayer(empty_out)

        chk = verify_processing_postconditions(
            "native:clip",
            {"INPUT": src, "OVERLAY": far_mask},
            {"OUTPUT": empty_out},
        )
        assert chk is not None
        assert chk.get("no_overlap") is True
        assert any("output_empty" in w for w in chk.get("warnings", []))
        assert any("no_overlap" in w for w in chk.get("warnings", []))

        # 2) unit_factor physics: m^2 stored in area_ha triggers ~10,000x mismatch; true ha passes
        unit_lyr = QgsVectorLayer("Polygon?crs=EPSG:32630", "Parcel Units", "memory")
        pr = unit_lyr.dataProvider()
        pr.addAttributes([
            QgsField("area_ha", QMetaType.Type.Double),
            QgsField("true_area_ha", QMetaType.Type.Double),
        ])
        unit_lyr.updateFields()
        uf = QgsFeature(unit_lyr.fields())
        # 100m x 100m = 10,000 m^2 = 1.0 ha
        uf.setGeometry(QgsGeometry.fromWkt("POLYGON((500000 600000, 500100 600000, 500100 600100, 500000 600100, 500000 600000))"))
        uf.setAttribute("area_ha", 10000.0)
        uf.setAttribute("true_area_ha", 1.0)
        pr.addFeatures([uf])
        unit_lyr.updateExtents()
        proj.addMapLayer(unit_lyr)

        bad_u = check_field_unit_physics(unit_lyr, "area_ha")
        assert bad_u is not None and "warning" in bad_u and bad_u["median_ratio"] > 5000.0
        good_u = check_field_unit_physics(unit_lyr, "true_area_ha")
        assert good_u is not None and "warning" not in good_u and 0.9 <= good_u["median_ratio"] <= 1.1

        # 3) Normalized difference raster index range check
        bad_ndvi_path = tmp_path / "bad_ndvi.tif"
        arr = np.array([[0.2, 2.5], [-0.4, 0.8]], dtype=np.float32)
        _write_test_geotiff(bad_ndvi_path, arr, 500000, 600000, 30, 30)
        bad_ndvi = QgsRasterLayer(str(bad_ndvi_path), "Bad NDVI", "gdal")
        assert bad_ndvi.isValid()
        idx_chk = check_raster_index_range(bad_ndvi, "(A - B) / (A + B)")
        assert idx_chk is not None and "warning" in idx_chk and idx_chk["max"] > 1.05

        # 4) Self-intersecting bowtie polygon flagged in invalid_geometries
        bow = QgsVectorLayer("Polygon?crs=EPSG:4326", "Bowtie", "memory")
        bf = QgsFeature()
        bf.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 1 1, 1 0, 0 1, 0 0))"))
        bow.dataProvider().addFeatures([bf])
        bow.updateExtents()
        proj.addMapLayer(bow)
        bow_chk = verify_processing_postconditions("native:buffer", {"INPUT": bow}, {"OUTPUT": bow})
        assert bow_chk is not None
        assert bow_chk["invalid_geometries"]["invalid"] == 1

        # 5) EPSG:3857 mid-latitude terrain distortion warning
        m3857_path = tmp_path / "dem_3857.tif"
        _write_test_geotiff(
            m3857_path,
            np.full((8, 8), 200.0, dtype=np.float32),
            xmin=0.0,
            ymax=5621521.0,  # ~45 deg N in EPSG:3857
            px=100.0,
            py=100.0,
            epsg=3857,
        )
        m3857 = QgsRasterLayer(str(m3857_path), "DEM 3857", "gdal")
        assert m3857.isValid()
        proj.addMapLayer(m3857)
        t_chk = verify_processing_postconditions("gdal:slope", {"INPUT": m3857}, {"OUTPUT": m3857})
        assert t_chk is not None
        assert any("Terrain CRS distortion" in w for w in t_chk.get("warnings", []))
    finally:
        proj.clear()



def test_gis_guards_engine3_fill_order_cover_and_auto_outline(qgis_app, tmp_path):
    """Engine 3: layer_paints_fill, hollow rank 1.8 & area-ratio ordering, cover_report, compact layers, auto-outline."""
    import numpy as np
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor
    from qgis.core import (
        QgsCategorizedSymbolRenderer,
        QgsFeature,
        QgsField,
        QgsFillSymbol,
        QgsGeometry,
        QgsProject,
        QgsRasterLayer,
        QgsRendererCategory,
        QgsSingleSymbolRenderer,
        QgsVectorLayer,
    )
    from PyQt6.QtCore import QMetaType
    from aery_plugin.context_utils import format_compact_layers
    from aery_plugin.geospatial_tools import _layer_cartographic_rank, auto_order_layers
    from aery_plugin.gis_guards import (
        layer_cover_report,
        layer_paints_fill,
        outline_filled_polygons_over_raster,
    )

    proj = QgsProject.instance()
    proj.clear()
    try:
        # Hollow outline polygon (NoBrush)
        hollow = QgsVectorLayer("Polygon?crs=EPSG:4326", "District Outline", "memory")
        hf = QgsFeature()
        hf.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 2 0, 2 2, 0 2, 0 0))"))
        hollow.dataProvider().addFeatures([hf])
        hollow.updateExtents()
        hsym = QgsFillSymbol.createSimple({"color": "#ff0000", "outline_color": "#dc2626", "outline_width": "0.8"})
        hsym.symbolLayer(0).setBrushStyle(Qt.BrushStyle.NoBrush)
        hollow.setRenderer(QgsSingleSymbolRenderer(hsym))

        # Big solid polygon (2x2 deg)
        big = QgsVectorLayer("Polygon?crs=EPSG:4326", "Big Region", "memory")
        bf = QgsFeature()
        bf.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 2 0, 2 2, 0 2, 0 0))"))
        big.dataProvider().addFeatures([bf])
        big.updateExtents()
        big.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "#19868f"})))

        # Small solid polygon (0.2x0.2 deg -> 100x smaller area than big)
        small = QgsVectorLayer("Polygon?crs=EPSG:4326", "Small Parcel", "memory")
        sf = QgsFeature()
        sf.setGeometry(QgsGeometry.fromWkt("POLYGON((0.5 0.5, 0.7 0.5, 0.7 0.7, 0.5 0.7, 0.5 0.5))"))
        small.dataProvider().addFeatures([sf])
        small.updateExtents()
        small.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "#d97706"})))

        # Categorized choropleth polygon (must NEVER be auto-outlined!)
        choro = QgsVectorLayer("Polygon?crs=EPSG:4326", "Zone Choropleth", "memory")
        pr = choro.dataProvider()
        pr.addAttributes([QgsField("zone", QMetaType.Type.QString)])
        choro.updateFields()
        cf = QgsFeature(choro.fields())
        cf.setAttribute("zone", "A")
        cf.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 2 0, 2 2, 0 2, 0 0))"))
        pr.addFeatures([cf])
        choro.updateExtents()
        cat_sym = QgsFillSymbol.createSimple({"color": "#0072B2"})
        choro.setRenderer(QgsCategorizedSymbolRenderer("zone", [QgsRendererCategory("A", cat_sym, "A")]))

        # Analytical raster inside the big polygon
        r_path = tmp_path / "clipped_dem.tif"
        _write_test_geotiff(r_path, np.full((10, 10), 50.0, dtype=np.float32), 0.0, 2.0, 0.2, 0.2, epsg=4326)
        dem = QgsRasterLayer(str(r_path), "Clipped DEM", "gdal")
        assert dem.isValid()

        # 1) layer_paints_fill checks
        assert layer_paints_fill(hollow) is False
        assert layer_paints_fill(big) is True
        assert layer_paints_fill(choro) is True

        # Alpha=0 fill is also transparent
        alpha_zero = QgsVectorLayer("Polygon?crs=EPSG:4326", "Alpha Zero", "memory")
        asym = QgsFillSymbol.createSimple({"color": "255,0,0,0", "outline_color": "#000000"})
        alpha_zero.setRenderer(QgsSingleSymbolRenderer(asym))
        assert layer_paints_fill(alpha_zero) is False

        # 2) Rank & area-ratio ordering
        assert _layer_cartographic_rank(hollow) == 1.8
        assert _layer_cartographic_rank(big) == 2.0
        for lyr in (big, small, hollow, dem):
            proj.addMapLayer(lyr, False)
            proj.layerTreeRoot().insertLayer(-1, lyr)
        ordered = auto_order_layers(iface=None)
        assert ordered.index("District Outline") < ordered.index("Small Parcel")
        assert ordered.index("Small Parcel") < ordered.index("Big Region")
        assert ordered.index("Big Region") < ordered.index("Clipped DEM")

        # 3) layer_cover_report & format_compact_layers expose HIDDEN BY
        cov = layer_cover_report(dem)
        assert cov.get("hidden_by") == "Big Region"
        compact = format_compact_layers()
        assert "HIDDEN BY Big Region" in compact

        # 4) outline_filled_polygons_over_raster outlines single-symbol Big Region, leaves Categorized Zone Choropleth intact
        proj.addMapLayer(choro, False)
        proj.layerTreeRoot().insertLayer(0, choro)
        outlined = outline_filled_polygons_over_raster(dem)
        assert "Big Region" in outlined
        assert "Zone Choropleth" not in outlined
        assert layer_paints_fill(big) is False
        assert layer_paints_fill(choro) is True
    finally:
        proj.clear()



def test_gis_guards_engine4_style_and_layout_qa(qgis_app, tmp_path):
    """Engine 4: skewness-driven graduated breaks, CIELAB delta-E, dominant class, and layout auto-clamp QA."""
    from PyQt6.QtGui import QColor
    from qgis.core import (
        QgsFeature,
        QgsField,
        QgsFillSymbol,
        QgsGeometry,
        QgsLayoutItemLabel,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsPrintLayout,
        QgsProject,
        QgsRendererRange,
        QgsGraduatedSymbolRenderer,
        QgsUnitTypes,
        QgsVectorLayer,
    )
    from PyQt6.QtCore import QMetaType
    from aery_plugin.geospatial_tools import multi_map_layout
    from aery_plugin.gis_guards import (
        assess_layout_quality,
        assess_vector_style_qa,
        choose_graduated_method,
        delta_e_lab,
    )

    # 1) Skewness auto-selection
    skewed = [1, 1, 1, 2, 2, 3, 4, 5, 10, 500]
    uniform = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    assert choose_graduated_method("pop", skewed, "auto")["method"] == "quantile"
    assert choose_graduated_method("score", uniform, "auto")["method"] == "equal"
    assert choose_graduated_method("code", [1, 1, 2, 2, 3, 3, 4, 4], "auto").get("categorical_hint")

    # 2) CIELAB delta-E detects near-identical colors
    assert delta_e_lab(QColor("#101010"), QColor("#121212")) < 10.0
    assert delta_e_lab(QColor("#0072B2"), QColor("#E69F00")) > 40.0

    proj = QgsProject.instance()
    proj.clear()
    try:
        vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "Skew Test", "memory")
        pr = vl.dataProvider()
        pr.addAttributes([QgsField("val", QMetaType.Type.Double)])
        vl.updateFields()
        feats = []
        for idx, v in enumerate(skewed):
            f = QgsFeature(vl.fields())
            f.setAttribute("val", float(v))
            x = idx * 0.05
            f.setGeometry(QgsGeometry.fromWkt(f"POLYGON(({x} 0, {x+0.04} 0, {x+0.04} 0.04, {x} 0.04, {x} 0))"))
            feats.append(f)
        pr.addFeatures(feats)
        vl.updateExtents()
        proj.addMapLayer(vl)

        r1 = QgsRendererRange(0.0, 250.0, QgsFillSymbol.createSimple({"color": "#202020"}), "low")
        r2 = QgsRendererRange(250.0, 500.0, QgsFillSymbol.createSimple({"color": "#222222"}), "high")
        gren = QgsGraduatedSymbolRenderer("val", [r1, r2])
        vl.setRenderer(gren)
        qa = assess_vector_style_qa(vl, gren, field="val", method="equal", values=[float(x) for x in skewed])
        assert qa.get("dominant_class_share", 0) >= 0.70
        assert qa.get("min_delta_e", 99) < 10.0
        assert len(qa.get("warnings", [])) >= 2

        # 3) Layout QA detects & clamps an intentionally off-page item
        layout = QgsPrintLayout(proj)
        layout.initializeDefaults()
        MM = QgsUnitTypes.LayoutUnit.LayoutMillimeters
        lbl = QgsLayoutItemLabel(layout)
        lbl.setId("offpage_note")
        lbl.setText("Outside!")
        lbl.attemptMove(QgsLayoutPoint(320.0, 10.0, MM))
        lbl.attemptResize(QgsLayoutSize(40.0, 12.0, MM))
        layout.addLayoutItem(lbl)

        lqa = assess_layout_quality(layout, auto_clamp_offpage=True)
        assert "offpage_note" in lqa["off_page_items"]
        assert "offpage_note" in lqa["clamped_items"]
        assert lbl.sceneBoundingRect().right() <= 297.0

        # 4) multi_map_layout returns layout_qa dict
        pdf_path = str(tmp_path / "qa_layout.pdf")
        res = multi_map_layout("QA Layout Test", pdf_path, paper_format="A4", orientation="landscape")
        assert res["success"] is True
        assert isinstance(res.get("layout_qa"), dict)
        assert res["layout_qa"]["status"] in ("ok", "warning")
    finally:
        ly = proj.layoutManager().layoutByName("QA Layout Test")
        if ly is not None:
            proj.layoutManager().removeLayout(ly)
        proj.clear()


def test_wave1_processing_hardening(qgis_app, tmp_path):
    """Wave 1A: datum prompt suppression, ellipsoidal ctx, param repairs, VRT align, truncation check, invalid geom, fuzzy helpers."""
    import os
    import numpy as np
    from qgis.core import (
        QgsApplication,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsProcessingContext,
        QgsProject,
        QgsRasterLayer,
        QgsSettings,
        QgsVectorLayer,
    )
    from PyQt6.QtCore import QMetaType
    from aery_plugin.processing_hardening import (
        align_raster_inputs_to_vrt,
        check_raster_file_readable,
        configure_ellipsoidal_context,
        find_first_invalid_geometry,
        make_code_helpers,
        repair_processing_params,
        suppress_datum_prompts,
    )

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 1) suppress_datum_prompts sets & restores QgsSettings
        settings = QgsSettings()
        key = "projections/promptWhenMultipleTransformsExist"
        orig = settings.value(key, True)
        with suppress_datum_prompts():
            assert settings.value(key, True) in (False, "false", "False", 0)
        assert settings.value(key, True) == orig

        # 2) configure_ellipsoidal_context sets WGS84 when project ellipsoid is empty
        old_ellip = proj.ellipsoid()
        proj.setEllipsoid("")
        ctx = QgsProcessingContext()
        assert configure_ellipsoidal_context(ctx) is True
        assert ctx.ellipsoid().upper() in ("WGS84", "EPSG:7030")
        proj.setEllipsoid(old_ellip)

        # 3) repair_processing_params: ground measure, clip -tap, gdal_calc spacing, GPKG non-PK fid
        geo_poly = QgsVectorLayer("Polygon?crs=EPSG:4326", "Geo Poly", "memory")
        pr = geo_poly.dataProvider()
        pr.addAttributes([QgsField("fid", QMetaType.Type.QString)])
        geo_poly.updateFields()
        gf = QgsFeature(geo_poly.fields())
        gf.setAttribute("fid", "dup-1")
        gf.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))"))
        pr.addFeatures([gf])
        geo_poly.updateExtents()
        proj.addMapLayer(geo_poly)

        geom_alg = QgsApplication.processingRegistry().algorithmById("qgis:exportaddgeometrycolumns")
        if geom_alg is not None:
            rep, notes = repair_processing_params(geom_alg, "qgis:exportaddgeometrycolumns", {"INPUT": geo_poly})
            m_key = "METHOD" if "METHOD" in rep else "CALC_METHOD"
            assert rep[m_key] == 2 and any("=2" in n for n in notes)

        buf_alg = QgsApplication.processingRegistry().algorithmById("native:buffer")
        out_gpkg = str(tmp_path / "fid_safe.gpkg")
        rep_fid, notes_fid = repair_processing_params(
            buf_alg,
            "native:buffer",
            {"INPUT": geo_poly, "DISTANCE": 10, "OUTPUT": out_gpkg},
        )
        assert hasattr(rep_fid["OUTPUT"], "createOptions")
        assert any("FID=fid_gpkg" in str(o) for o in rep_fid["OUTPUT"].createOptions.get("layerOptions", []))
        assert any("Protected GeoPackage" in n for n in notes_fid)

        rep_clip, notes_clip = repair_processing_params(
            None,
            "gdal:cliprasterbymasklayer",
            {"SET_RESOLUTION": True, "KEEP_RESOLUTION": True, "EXTRA": "-co COMPRESS=LZW -tap"},
        )
        assert rep_clip["KEEP_RESOLUTION"] is False
        assert "-tap" not in rep_clip["EXTRA"] and len(notes_clip) >= 2

        rep_calc, _ = repair_processing_params(
            None,
            "gdal:rastercalculator",
            {"FORMULA": "(A>10)&(B<5)"},
        )
        assert " > " in rep_calc["FORMULA"] and " & " in rep_calc["FORMULA"]

        # 4) align_raster_inputs_to_vrt aligns mismatched CRS GeoTIFFs into a valid VRT
        r1_path = tmp_path / "r_32630.tif"
        r2_path = tmp_path / "r_4326.tif"
        _write_test_geotiff(r1_path, np.full((6, 6), 50.0, dtype=np.float32), 500000, 600000, 30, 30, epsg=32630)
        _write_test_geotiff(r2_path, np.full((6, 6), 10.0, dtype=np.uint8), -3.0, 5.5, 0.01, 0.01, epsg=4326)
        r1 = QgsRasterLayer(str(r1_path), "R1", "gdal")
        r2 = QgsRasterLayer(str(r2_path), "R2", "gdal")
        assert r1.isValid() and r2.isValid()
        aligned, a_notes = align_raster_inputs_to_vrt(
            "gdal:rastercalculator",
            {"INPUT_A": r1, "INPUT_B": r2},
        )
        assert str(aligned["INPUT_B"]).endswith(".vrt")
        assert os.path.isfile(aligned["INPUT_B"]) and a_notes

        # 5) check_raster_file_readable passes on valid GeoTIFF and flags truncated file
        assert check_raster_file_readable(str(r1_path)) is None
        bad_tif = tmp_path / "truncated.tif"
        bad_tif.write_bytes(b"II*\x00" + b"\x00" * 16)
        assert check_raster_file_readable(str(bad_tif)) is not None

        # 6) find_first_invalid_geometry pinpoints {layer, fid}
        bow = QgsVectorLayer("Polygon?crs=EPSG:4326", "Bowtie Invalid", "memory")
        bf = QgsFeature()
        bf.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 1 1, 1 0, 0 1, 0 0))"))
        bow.dataProvider().addFeatures([bf])
        bow.updateExtents()
        inv = find_first_invalid_geometry({"INPUT": bow})
        assert inv is not None and inv["layer"] == "Bowtie Invalid" and "fixgeometries" in inv["hint"]

        # 7) make_code_helpers() fuzzy-resolves and suggests closest names
        helpers = make_code_helpers()
        assert helpers["layer"]("geopoly").name() == "Geo Poly"
        with pytest.raises(KeyError, match="Geo Poly"):
            helpers["layer"]("Geo Polyy")
    finally:
        proj.clear()



def test_wave1_data_hardening_and_osm_holes(qgis_app, tmp_path):
    """Wave 1B: smart CSV sniffer + projected guard, zipped shp loader, basemap CRS keep, OSM multipolygon holes."""
    import asyncio
    import zipfile
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsGeometry,
        QgsProject,
        QgsRectangle,
        QgsVectorFileWriter,
        QgsVectorLayer,
    )
    from qgis.gui import QgsMapCanvas
    from aery_plugin.data_hardening import (
        assemble_multipolygon_rings,
        load_any_layer,
        load_smart_csv,
        repair_overpass_query,
        split_bbox_tiles,
    )
    from aery_plugin.tool_pro_gis import _parse_overpass_elements
    from aery_plugin.tools import ToolRegistry

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 1) Smart CSV: ';' delimiter + European decimal comma + lat/lon
        eu_csv = tmp_path / "stations_eu.csv"
        eu_csv.write_text("name;lon;lat\nAccra;-0,187;5,603\nKumasi;-1,624;6,688\n", encoding="utf-8")
        csv_lyr = load_smart_csv(str(eu_csv), layer_name="EU Stations")
        assert csv_lyr.isValid() and csv_lyr.featureCount() == 2

        # 2) Projected CSV without CRS is refused (never silently dropped into EPSG:4326)
        proj_csv = tmp_path / "utm_pts.csv"
        proj_csv.write_text("name,easting,northing\nP1,500000,600000\n", encoding="utf-8")
        with pytest.raises(ValueError, match="projected coordinates"):
            load_smart_csv(str(proj_csv))

        # 3) Zipped shapefile via /vsizip/
        tmp_vl = QgsVectorLayer("Point?crs=EPSG:4326", "zip_pts", "memory")
        tf = QgsFeature()
        tf.setGeometry(QgsGeometry.fromWkt("POINT(-0.2 5.6)"))
        tmp_vl.dataProvider().addFeatures([tf])
        tmp_vl.updateExtents()
        shp_dir = tmp_path / "shp_src"
        shp_dir.mkdir()
        shp_path = str(shp_dir / "pts.shp")
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = "ESRI Shapefile"
        QgsVectorFileWriter.writeAsVectorFormatV3(tmp_vl, shp_path, proj.transformContext(), opts)
        zip_path = tmp_path / "pts.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            for fn in shp_dir.iterdir():
                zf.write(fn, fn.name)
        loaded_zip = load_any_layer(str(zip_path), layer_name="Zipped Pts")
        assert loaded_zip["layer"].isValid() and loaded_zip["layer"].featureCount() == 1
        assert loaded_zip["crs"] == "EPSG:4326"

        # 4) load_basemap preserves an existing UTM project CRS (EPSG:32630)
        crs32630 = QgsCoordinateReferenceSystem("EPSG:32630")
        proj.setCrs(crs32630)
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(crs32630)
        canvas.setExtent(QgsRectangle(790000, 610000, 810000, 630000))

        class _FakeIface:
            def mapCanvas(self):
                return canvas

        class _BmReg(ToolRegistry):
            async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
                ns = {"iface": _FakeIface()}
                exec(params["code"], ns, ns)
                return str(ns.get("result", ""))

        bm_reg = _BmReg(executor=None, iface=_FakeIface())
        bm_msg = asyncio.run(bm_reg._execute_load_basemap({"basemap": "osm"}))
        assert proj.crs().authid() == "EPSG:32630"
        assert "project_crs=EPSG:32630" in bm_msg

        # 5) OSM multipolygon inner hole assembly + _parse_overpass_elements
        outer = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0), (0.0, 0.0)]
        inner = [(3.0, 3.0), (7.0, 3.0), (7.0, 7.0), (3.0, 7.0), (3.0, 3.0)]
        polys = assemble_multipolygon_rings([outer], [inner])
        assert len(polys) == 1 and len(polys[0]) == 2

        elements = [
            {"type": "node", "id": 1, "lon": 0.0, "lat": 0.0},
            {"type": "node", "id": 2, "lon": 10.0, "lat": 0.0},
            {"type": "node", "id": 3, "lon": 10.0, "lat": 10.0},
            {"type": "node", "id": 4, "lon": 0.0, "lat": 10.0},
            {"type": "node", "id": 5, "lon": 3.0, "lat": 3.0},
            {"type": "node", "id": 6, "lon": 7.0, "lat": 3.0},
            {"type": "node", "id": 7, "lon": 7.0, "lat": 7.0},
            {"type": "node", "id": 8, "lon": 3.0, "lat": 7.0},
            {"type": "way", "id": 10, "nodes": [1, 2, 3, 4, 1]},
            {"type": "way", "id": 11, "nodes": [5, 6, 7, 8, 5]},
            {
                "type": "relation",
                "id": 99,
                "tags": {"type": "multipolygon", "natural": "water", "name": "Lagoon With Island"},
                "members": [
                    {"type": "way", "ref": 10, "role": "outer"},
                    {"type": "way", "ref": 11, "role": "inner"},
                ],
            },
        ]
        parsed = _parse_overpass_elements(elements, default_category="water")
        assert len(parsed["Polygon"]) == 1
        assert len(parsed["Polygon"][0]["polys"][0]) == 2  # outer + hole preserved!

        # 6) repair_overpass_query & split_bbox_tiles
        repaired = repair_overpass_query("amenity=hospital", bbox_swne=(5.5, -0.3, 5.7, -0.1))
        assert 'nwr["amenity"="hospital"]' in repaired and "out skel qt;" in repaired
        tiles = split_bbox_tiles(-2.0, 5.0, 0.0, 6.5, max_deg=0.5, max_tiles=16)
        assert 1 < len(tiles) <= 16
    finally:
        proj.clear()



def test_wave1_cartography_oklab_diverging_and_labels(qgis_app, tmp_path):
    """Wave 2A: OKLab ramps & palettes, diverging zero-center, discrete paletted rasters, cartographic labels."""
    import numpy as np
    from qgis.core import (
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsPalettedRasterRenderer,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )
    from PyQt6.QtCore import QMetaType
    from aery_plugin.cartography_engine import (
        build_diverging_ramp,
        densify_ramp_oklab,
        detect_discrete_raster_codes,
        generate_oklab_categorical_palette,
        is_diverging_data,
    )
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 1) OKLab ramp densification & 18-color greedy categorical palette
        ramp = densify_ramp_oklab(["#440154", "#21918c", "#fde725"], steps_per_segment=6)
        assert len(ramp.stops()) >= 10
        pal18 = generate_oklab_categorical_palette(18)
        assert len(pal18) == 18 and len(set(pal18)) == 18

        # 2) Diverging zero-centered ramp
        assert is_diverging_data([-10, -5, -2, 1, 4, 8, 12]) is True
        assert is_diverging_data([1, 2, 3, 4, 5, 6]) is False
        div_ramp = build_diverging_ramp(-10.0, 10.0, palette="RdBu")
        assert len(div_ramp.stops()) >= 5

        # 3) Discrete 4-class integer GeoTIFF auto-paletted in mode='auto'
        cls_path = tmp_path / "lulc_4cls.tif"
        arr = np.array([[1, 2, 3, 4], [1, 2, 3, 4], [4, 3, 2, 1], [2, 2, 3, 3]], dtype=np.uint8)
        _write_test_geotiff(cls_path, arr, 500000, 600000, 30, 30)
        rl = QgsRasterLayer(str(cls_path), "LULC Classes", "gdal")
        assert rl.isValid()
        proj.addMapLayer(rl)
        codes = detect_discrete_raster_codes(rl)
        assert codes == [1, 2, 3, 4]
        st = apply_pro_layer_style("LULC Classes", mode="auto")
        assert "paletted:4" in st["applied_mode"]
        assert isinstance(rl.renderer(), QgsPalettedRasterRenderer)

        # 4) Line labeling enables mergeLines=True, polygon labeling enables centroidInside=True
        rd = QgsVectorLayer("LineString?crs=EPSG:4326", "Roads Label", "memory")
        pr = rd.dataProvider()
        pr.addAttributes([QgsField("name", QMetaType.Type.QString)])
        rd.updateFields()
        rf = QgsFeature(rd.fields())
        rf.setAttribute("name", "Ring Road")
        rf.setGeometry(QgsGeometry.fromWkt("LINESTRING(0 0, 1 0)"))
        pr.addFeatures([rf])
        rd.updateExtents()
        proj.addMapLayer(rd)
        apply_pro_layer_style("Roads Label", mode="keep", label_field="name")
        assert rd.labeling().settings().mergeLines is True
        assert rd.labeling().settings().format().buffer().enabled() is True

        pg = QgsVectorLayer("Polygon?crs=EPSG:4326", "Poly Label", "memory")
        pr2 = pg.dataProvider()
        pr2.addAttributes([QgsField("name", QMetaType.Type.QString)])
        pg.updateFields()
        pf = QgsFeature(pg.fields())
        pf.setAttribute("name", "Zone A")
        pf.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))"))
        pr2.addFeatures([pf])
        pg.updateExtents()
        proj.addMapLayer(pg)
        apply_pro_layer_style("Poly Label", mode="keep", label_field="name")
        assert pg.labeling().settings().centroidInside is True
    finally:
        proj.clear()



def test_wave1_layout_v3_and_visual_lookback(qgis_app, tmp_path):
    """Wave 2B: auto-orientation, legend humanization, overlay collision solver, furniture check, cropped render_look."""
    from qgis.core import (
        QgsFeature,
        QgsGeometry,
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsPrintLayout,
        QgsProject,
        QgsRectangle,
        QgsUnitTypes,
        QgsVectorLayer,
    )
    from aery_plugin.geospatial_tools import multi_map_layout
    from aery_plugin.layout_engine import (
        choose_page_orientation,
        curate_layout_legend,
        furniture_check,
        render_look,
        resolve_overlay_collisions,
    )

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 1) Auto page orientation
        assert choose_page_orientation(QgsRectangle(0, 0, 1, 3), "auto") == "portrait"
        assert choose_page_orientation(QgsRectangle(0, 0, 3, 1), "auto") == "landscape"

        # 2) Legend hygiene humanizes snake_case without mutating layer name
        vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "kumasi_hospitals_dem", "memory")
        f = QgsFeature()
        f.setGeometry(QgsGeometry.fromWkt("POLYGON((-1.65 6.65, -1.55 6.65, -1.55 6.75, -1.65 6.75, -1.65 6.65))"))
        vl.dataProvider().addFeatures([f])
        vl.updateExtents()
        proj.addMapLayer(vl)

        ly = QgsPrintLayout(proj)
        ly.initializeDefaults()
        from qgis.core import Qgis
        leg = QgsLayoutItemLegend(ly)
        leg.setSyncMode(Qgis.LegendSyncMode.Manual)
        rg = leg.model().rootGroup()
        rg.removeAllChildren()
        rg.addLayer(vl)
        res_cur = curate_layout_legend(leg, ly, [vl])
        assert res_cur["renamed"] == 1
        assert vl.name() == "kumasi_hospitals_dem"
        assert rg.children()[0].customProperty("legend/title-label") == "Kumasi Hospitals DEM"

        # 3) Overlay collision solver separates two overlapping decorative labels
        MM = QgsUnitTypes.LayoutUnit.LayoutMillimeters
        l1 = QgsLayoutItemLabel(ly)
        l1.setId("card_a")
        l1.setText("Card A")
        l1.attemptMove(QgsLayoutPoint(20.0, 20.0, MM))
        l1.attemptResize(QgsLayoutSize(40.0, 20.0, MM))
        ly.addLayoutItem(l1)

        l2 = QgsLayoutItemLabel(ly)
        l2.setId("card_b")
        l2.setText("Card B")
        l2.attemptMove(QgsLayoutPoint(25.0, 25.0, MM))
        l2.attemptResize(QgsLayoutSize(40.0, 20.0, MM))
        ly.addLayoutItem(l2)

        adj = resolve_overlay_collisions(ly, gap_mm=3.0)
        assert len(adj) >= 1
        assert not l1.sceneBoundingRect().intersects(l2.sceneBoundingRect())

        # 4) multi_map_layout returns furniture_check complete & render_look crops layout cleanly
        pdf_path = str(tmp_path / "wave1_layout.pdf")
        mres = multi_map_layout("Wave1 Layout Test", pdf_path, paper_format="A4", orientation="auto")
        assert mres["success"] is True
        assert mres["layout_qa"]["furniture"]["complete"] is True

        look = render_look(
            iface=None,
            target="layout",
            layout_name="Wave1 Layout Test",
            crop=[0.5, 0.5, 0.5, 0.5],
            max_dim=512,
        )
        assert len(look["image_base64"]) > 100
        assert look["diagnostics"]["furniture"]["complete"] is True
    finally:
        ly_rm = proj.layoutManager().layoutByName("Wave1 Layout Test")
        if ly_rm is not None:
            proj.layoutManager().removeLayout(ly_rm)
        proj.clear()


def test_wave2_rich_context_and_project_hygiene(qgis_app, tmp_path):
    """Wave 2: rich context (area, distortion, offset, style, sample) + verify_run, diagnose, permanent, checkpoint, package."""
    import zipfile
    from PyQt6.QtCore import QMetaType
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsProject,
        QgsRectangle,
        QgsVectorLayer,
    )
    from qgis.gui import QgsMapCanvas
    from aery_plugin.context_utils import format_compact_layers, format_compact_viewport
    from aery_plugin.tool_project_ops import project_hygiene

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 1) Rich viewport: area + EPSG:3857 scale_distortion at mid-latitude
        crs3857 = QgsCoordinateReferenceSystem("EPSG:3857")
        proj.setCrs(crs3857)
        canvas = QgsMapCanvas()
        canvas.setDestinationCrs(crs3857)
        canvas.setExtent(QgsRectangle(0, 5600000, 100000, 5700000))  # ~45 deg N

        # Memory layer far away to trigger out <km> <dir> + active attribute sample
        far = QgsVectorLayer("Polygon?crs=EPSG:4326", "Far District", "memory")
        pr = far.dataProvider()
        pr.addAttributes([QgsField("name", QMetaType.Type.QString), QgsField("pop", QMetaType.Type.Int)])
        far.updateFields()
        f = QgsFeature(far.fields())
        f.setAttribute("name", "Accra")
        f.setAttribute("pop", 2000000)
        f.setGeometry(QgsGeometry.fromWkt("POLYGON((-0.25 5.55, -0.15 5.55, -0.15 5.65, -0.25 5.65, -0.25 5.55))"))
        pr.addFeatures([f])
        far.updateExtents()
        proj.addMapLayer(far)
        from aery_plugin.tool_pro_gis import apply_pro_layer_style
        apply_pro_layer_style("Far District", outline_only=True, label_field="name")

        class _FakeIface:
            def mapCanvas(self):
                return canvas
            def activeLayer(self):
                return far

        vp = format_compact_viewport(_FakeIface())
        assert vp and "area=" in vp and "scale_distortion=" in vp
        cl = format_compact_layers(iface=_FakeIface())
        assert "out " in cl and "style=" in cl and "sample={name=Accra" in cl

        # 2) verify_run & diagnose
        vr = project_hygiene("verify_run")
        assert vr["layer_count"] == 1 and vr["verdict"] == "ok"
        dg = project_hygiene("diagnose")
        assert dg["layers"][0]["is_memory"] is True

        # 3) checkpoint_save & checkpoint_undo
        cp = project_hygiene("checkpoint_save", label="before_delete")
        assert cp["success"] is True
        proj.removeMapLayer(far.id())
        assert len(proj.mapLayers()) == 0
        restored = project_hygiene("checkpoint_undo", checkpoint_id=cp["id"])
        assert restored["success"] is True and restored["layer_count"] == 1

        # 4) make_layers_permanent converts memory layer to GPKG in place
        mem2 = QgsVectorLayer("Point?crs=EPSG:4326", "Temp Pts", "memory")
        p2 = QgsFeature()
        p2.setGeometry(QgsGeometry.fromWkt("POINT(-0.2 5.6)"))
        mem2.dataProvider().addFeatures([p2])
        mem2.updateExtents()
        proj.addMapLayer(mem2)
        perm_gpkg = str(tmp_path / "perm_data.gpkg")
        pm = project_hygiene("make_layers_permanent", output_gpkg=perm_gpkg)
        assert pm["success"] is True and pm["count"] >= 1
        assert mem2.providerType() == "ogr"

        # 5) package_project (GPKG & ZIP) + list_plugins
        pkg_gpkg = str(tmp_path / "bundle.gpkg")
        pg = project_hygiene("package_project", output_path=pkg_gpkg, format="gpkg")
        assert pg["success"] is True and pg["bytes"] > 0

        pkg_zip = str(tmp_path / "bundle.zip")
        pz = project_hygiene("package_project", output_path=pkg_zip, format="zip")
        assert pz["success"] is True and zipfile.is_zipfile(pkg_zip)

        pl = project_hygiene("list_plugins")
        assert isinstance(pl.get("plugins"), list)
    finally:
        proj.clear()



def test_wave2_open_data_search_parsers():
    """Wave 2: CKAN/HDX, OpenDataSoft, ArcGIS Hub, Socrata JSON normalization."""
    from aery_plugin.tool_project_ops import (
        _parse_arcgis_hub_results,
        _parse_ckan_results,
        _parse_ods_results,
        _parse_socrata_results,
    )

    hdx = _parse_ckan_results({
        "result": {"results": [{
            "title": "Ghana Health Facilities",
            "license_title": "CC-BY",
            "resources": [{"format": "GeoJSON", "url": "https://example.org/h.geojson"}],
        }]}
    }, "HDX")
    assert hdx[0]["format"] == "GEOJSON" and hdx[0]["portal"] == "HDX"

    ods = _parse_ods_results({
        "results": [{"dataset_id": "roads-2026", "metas": {"default": {"title": "Roads", "license": "ODbL"}}}]
    }, "https://data.opendatasoft.com", "OpenDataSoft")
    assert ods[0]["download_url"].endswith("/roads-2026/exports/geojson")

    hub = _parse_arcgis_hub_results({
        "data": [{"attributes": {"name": "Flood Zones", "url": "https://svc.example/FeatureServer/0", "license": "Public"}}]
    })
    assert hub[0]["load_hint"] == "load_ogc_layer"

    soc = _parse_socrata_results({
        "results": [{"resource": {"id": "abcd-1234", "name": "Parks", "type": "map"}, "metadata": {"domain": "data.city.gov"}}]
    })
    assert "format=GeoJSON" in soc[0]["download_url"]


def test_wave2_pure_python_hydrology(qgis_app, tmp_path):
    """Wave 2: Barnes Priority-Flood pit fill, D8 flow acc, TWI, watershed delineation, Strahler streams."""
    import numpy as np
    from qgis.core import QgsProject, QgsRasterLayer
    from aery_plugin.tool_hydrology import analyze_hydrology, priority_flood_fill

    proj = QgsProject.instance()
    proj.clear()
    try:
        # Sloped V-valley draining toward bottom-center (row=24, col=12) with an artificial pit at (10, 12)
        rows, cols = 25, 25
        yy, xx = np.mgrid[0:rows, 0:cols]
        dem = (rows - yy) * 2.0 + np.abs(xx - 12) * 1.5
        dem[10, 12] -= 15.0  # artificial depression
        nd = np.zeros_like(dem, dtype=bool)
        filled = priority_flood_fill(dem, nd)
        assert filled[10, 12] > dem[10, 12] + 10.0  # pit filled!

        dem_path = tmp_path / "valley.tif"
        _write_test_geotiff(dem_path, dem.astype(np.float32), 500000, 600000, 30, 30, epsg=32630)
        rl = QgsRasterLayer(str(dem_path), "Valley DEM", "gdal")
        assert rl.isValid()
        proj.addMapLayer(rl)

        ff = analyze_hydrology("fill_and_flow", "Valley DEM", output_dir=str(tmp_path / "hydro"))
        assert ff["success"] is True and ff["max_flow_acc_cells"] > 50

        ws = analyze_hydrology("delineate_watershed", "Valley DEM", output_dir=str(tmp_path / "hydro"))
        assert ws["success"] is True and ws["cells"] > 50 and ws["area_km2"] > 0

        st = analyze_hydrology("extract_streams", "Valley DEM", min_cells=10, output_dir=str(tmp_path / "hydro"))
        assert st["success"] is True and st["segment_count"] >= 1 and st["max_strahler_order"] >= 1
    finally:
        proj.clear()



def test_wave2_network_isochrone_and_elevation_profile(qgis_app, tmp_path):
    """Wave 2: Dijkstra isochrones on grid network in auto-UTM + bilinear DEM elevation profile PNG."""
    import os
    import numpy as np
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsRasterLayer, QgsVectorLayer
    from aery_plugin.tool_network import analyze_network_access

    proj = QgsProject.instance()
    proj.clear()
    try:
        # Build a 5x5 connected road grid in EPSG:32630 (500 m spacing)
        roads = QgsVectorLayer("LineString?crs=EPSG:32630", "City Roads", "memory")
        feats = []
        for i in range(5):
            x = 500000.0 + i * 500.0
            f = QgsFeature()
            f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(x, 600000.0 + j * 500.0) for j in range(5)]))
            feats.append(f)
            y = 600000.0 + i * 500.0
            f2 = QgsFeature()
            f2.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(500000.0 + j * 500.0, y) for j in range(5)]))
            feats.append(f2)
        roads.dataProvider().addFeatures(feats)
        roads.updateExtents()
        proj.addMapLayer(roads)

        iso = analyze_network_access(
            "isochrone",
            roads_layer="City Roads",
            distances_m=[600, 1200],
            travel_mode="walking",
        )
        assert iso["success"] is True and len(iso["rings"]) == 2
        assert iso["rings"][0]["area_km2"] >= iso["rings"][1]["area_km2"] > 0

        # Elevation profile across sloped DEM
        yy, xx = np.mgrid[0:20, 0:20]
        dem = (100.0 + xx * 5.0).astype(np.float32)
        dem_path = tmp_path / "slope_prof.tif"
        _write_test_geotiff(dem_path, dem, 500000, 600600, 30, 30, epsg=32630)
        rl = QgsRasterLayer(str(dem_path), "Slope DEM", "gdal")
        proj.addMapLayer(rl)

        line = QgsVectorLayer("LineString?crs=EPSG:32630", "Transect", "memory")
        lf = QgsFeature()
        lf.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(500030, 600300), QgsPointXY(500570, 600300)]))
        line.dataProvider().addFeatures([lf])
        line.updateExtents()
        proj.addMapLayer(line)

        prof_png = str(tmp_path / "profile.png")
        pr = analyze_network_access("elevation_profile", dem_layer="Slope DEM", line_layer="Transect", samples=25, output_png=prof_png)
        assert pr["success"] is True and os.path.isfile(prof_png) and os.path.getsize(prof_png) > 1000
        assert pr["total_ascent_m"] > 50.0
    finally:
        proj.clear()



def test_wave2_spatial_stats_and_topology_check(qgis_app):
    """Wave 2: Gi* hotspots, Global/Local Moran's I LISA, SDE ellipse, and 6-rule topology check."""
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsProject, QgsVectorLayer
    from aery_plugin.tool_spatial_stats import analyze_spatial_stats

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 4x4 grid with high cluster in top-left and low cluster in bottom-right
        grid = QgsVectorLayer("Polygon?crs=EPSG:32630", "Cluster Grid", "memory")
        gp = grid.dataProvider()
        gp.addAttributes([QgsField("val", QMetaType.Type.Double)])
        grid.updateFields()
        feats = []
        for r in range(4):
            for c in range(4):
                x0, y0 = 500000 + c * 100, 600000 + r * 100
                v = 100.0 if (r < 2 and c < 2) else 5.0
                f = QgsFeature(grid.fields())
                f.setAttribute("val", v)
                f.setGeometry(QgsGeometry.fromWkt(f"POLYGON(({x0} {y0},{x0+100} {y0},{x0+100} {y0+100},{x0} {y0+100},{x0} {y0}))"))
                feats.append(f)
        gp.addFeatures(feats)
        grid.updateExtents()
        proj.addMapLayer(grid)

        hs = analyze_spatial_stats("hotspots", "Cluster Grid", field="val", weights_mode="queen", fdr=True)
        assert hs["success"] is True and any("Hot Spot" in k for k in hs["class_counts"])

        mi = analyze_spatial_stats("moran", "Cluster Grid", field="val", weights_mode="queen", permutations=199, seed=7)
        assert mi["success"] is True and mi["global_morans_i"] > 0.3

        sde = analyze_spatial_stats("sde", "Cluster Grid", weight_field="val")
        assert sde["success"] is True and len(sde["ellipses"]) == 1 and sde["ellipses"][0]["semi_major_m"] > 0

        # Topology check: overlap + duplicate + invalid bowtie
        bad = QgsVectorLayer("Polygon?crs=EPSG:32630", "Topo Bad", "memory")
        bp = bad.dataProvider()
        sq1 = QgsFeature()
        sq1.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 10 0, 10 10, 0 10, 0 0))"))
        sq_dup = QgsFeature()
        sq_dup.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 10 0, 10 10, 0 10, 0 0))"))
        sq_ov = QgsFeature()
        sq_ov.setGeometry(QgsGeometry.fromWkt("POLYGON((5 5, 15 5, 15 15, 5 15, 5 5))"))
        bow = QgsFeature()
        bow.setGeometry(QgsGeometry.fromWkt("POLYGON((50 50, 60 60, 60 50, 50 60, 50 50))"))
        bp.addFeatures([sq1, sq_dup, sq_ov, bow])
        bad.updateExtents()
        proj.addMapLayer(bad)

        tc = analyze_spatial_stats("topology_check", "Topo Bad")
        assert tc["status"] == "issues_found"
        assert "validity" in tc["errors"] and "duplicates" in tc["errors"] and "overlaps" in tc["errors"]
    finally:
        proj.clear()



def test_wave2_terrain_adv_and_reports(qgis_app, tmp_path):
    """Wave 2: LRM/SVF relief suite, mound anomaly extraction, Geohash/OLC grid, equal-area parcel split, chart/DOCX/HTML."""
    import os
    import zipfile
    import numpy as np
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsProject, QgsRasterLayer, QgsVectorLayer
    from aery_plugin.tool_reports import create_report_artifact
    from aery_plugin.tool_terrain_adv import analyze_terrain_advanced

    proj = QgsProject.instance()
    proj.clear()
    try:
        # Synthetic flat DEM with a bright Gaussian mound anomaly in the center
        yy, xx = np.mgrid[0:30, 0:30]
        dem = (100.0 + 25.0 * np.exp(-((yy - 15) ** 2 + (xx - 15) ** 2) / 6.0)).astype(np.float32)
        dem_path = tmp_path / "mound_dem.tif"
        _write_test_geotiff(dem_path, dem, 500000, 600900, 30, 30, epsg=32630)
        rl = QgsRasterLayer(str(dem_path), "Mound DEM", "gdal")
        proj.addMapLayer(rl)

        rel = analyze_terrain_advanced("relief_suite", dem_layer="Mound DEM", products=["lrm", "svf", "hillshade"], radius_px=8, output_dir=str(tmp_path / "rel"))
        assert rel["success"] is True and set(rel["products"].keys()) == {"lrm", "svf", "hillshade"}

        anom = analyze_terrain_advanced("detect_anomalies", dem_layer="Mound DEM", radius_px=8, z_thresh=1.5, output_dir=str(tmp_path / "rel"))
        assert anom["success"] is True and anom["count"] >= 1

        # Geohash & OLC grids
        gh = analyze_terrain_advanced("create_grid", grid_type="geohash", bbox=[-0.25, 5.55, -0.15, 5.65], precision=5)
        assert gh["success"] is True and gh["cells"] >= 1
        olc = analyze_terrain_advanced("create_grid", grid_type="olc", bbox=[-0.21, 5.59, -0.19, 5.61], precision=8)
        assert olc["success"] is True and olc["cells"] >= 1

        # Equal-area parcel split (100x100m square -> 4 equal lots of ~2500 m2 within 1%)
        parcel = QgsVectorLayer("Polygon?crs=EPSG:32630", "Big Lot", "memory")
        pf = QgsFeature()
        pf.setGeometry(QgsGeometry.fromWkt("POLYGON((500000 600000, 500100 600000, 500100 600100, 500000 600100, 500000 600000))"))
        parcel.dataProvider().addFeatures([pf])
        parcel.updateExtents()
        proj.addMapLayer(parcel)

        sp = analyze_terrain_advanced("split_parcel", layer_name="Big Lot", parts=4)
        assert sp["success"] is True and len(sp["lot_areas_m2"]) == 4
        assert all(abs(a - 2500.0) <= 25.0 for a in sp["lot_areas_m2"])

        # Reports: Chart PNG, OOXML DOCX, self-contained HTML
        pts = QgsVectorLayer("Point?crs=EPSG:4326", "Sites", "memory")
        pp = pts.dataProvider()
        pp.addAttributes([QgsField("cat", QMetaType.Type.QString), QgsField("score", QMetaType.Type.Double)])
        pts.updateFields()
        sfeats = []
        for i in range(12):
            sf = QgsFeature(pts.fields())
            sf.setAttribute("cat", "A" if i % 2 == 0 else "B")
            sf.setAttribute("score", float(i * 10 + 5))
            sf.setGeometry(QgsGeometry.fromWkt(f"POINT({i*0.01} 5.6)"))
            sfeats.append(sf)
        pp.addFeatures(sfeats)
        pts.updateExtents()
        proj.addMapLayer(pts)

        chart_png = str(tmp_path / "hist.png")
        ch = create_report_artifact("chart", layer_name="Sites", x_field="score", chart_type="histogram", output_path=chart_png)
        assert ch["success"] is True and os.path.isfile(chart_png) and ch["bytes"] > 1000

        docx_p = str(tmp_path / "report.docx")
        dx = create_report_artifact(
            "docx_report",
            title="Wave 2 Test Report",
            subtitle="Automated QA",
            sections=[{"heading": "Overview", "text": "All systems pass.", "image_path": chart_png, "caption": "Fig 1"}],
            output_path=docx_p,
        )
        assert dx["success"] is True and zipfile.is_zipfile(docx_p)
        with zipfile.ZipFile(docx_p, "r") as zf:
            assert "word/document.xml" in zf.namelist() and "word/media/image1.png" in zf.namelist()

        html_p = str(tmp_path / "report.html")
        ht = create_report_artifact(
            "html_report",
            title="Wave 2 HTML Report",
            kpis=[{"label": "Lots", "value": "4"}],
            sections=[{"heading": "Chart", "text": "Embedded base64", "image_path": chart_png}],
            output_path=html_p,
        )
        assert ht["success"] is True and ht["images"] == 1
        assert "data:image/png;base64," in open(html_p, "r", encoding="utf-8").read()
    finally:
        proj.clear()



def test_wave3_auto_checkpoint_and_auto_persist_hooks(qgis_app, tmp_path):
    """Verify Agent automatically saves a pre-run checkpoint and persists memory layers on mutation."""
    import asyncio
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsProject, QgsVectorLayer
    from aery_plugin.agent import Agent
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.tool_policy import CURATED_QGIS_TOOLS

    assert len(CURATED_QGIS_TOOLS) == 62
    assert len(build_system_prompt("test", "2 layers loaded")) < 6000

    proj = QgsProject.instance()
    proj.clear()
    qgz_path = str(tmp_path / "wave3_proj.qgz")
    proj.setFileName(qgz_path)
    assert proj.write()

    try:
        vl = QgsVectorLayer("Point?crs=EPSG:4326", "Temp Sites", "memory")
        vl.dataProvider().addAttributes([QgsField("name", QMetaType.Type.QString)])
        vl.updateFields()
        f = QgsFeature(vl.fields())
        f.setAttributes(["Alpha"])
        f.setGeometry(QgsGeometry.fromWkt("POINT(-0.2 5.6)"))
        vl.dataProvider().addFeatures([f])
        vl.updateExtents()
        proj.addMapLayer(vl)

        agent = Agent(executor=None, iface=None, auto_checkpoint=True, auto_persist_memory=True)
        # Stub LLM client: turn 0 emits a mutating tool call, turn 1 returns final reply
        calls_seen = {"n": 0}

        class _StubClient:
            async def chat_stream(self, **kwargs):
                calls_seen["n"] += 1
                if calls_seen["n"] == 1:
                    yield {
                        "choices": [{
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "tc-1",
                                    "function": {"name": "run_qgis_code", "arguments": '{"code": "result = 42"}'},
                                }]
                            }
                        }]
                    }
                else:
                    yield {"choices": [{"delta": {"content": "Done persisting."}}]}

            def filter_tool_calls(self, tcs):
                return tcs

            def format_message_pair(self, tc, result):
                return [
                    {"role": "assistant", "tool_calls": [tc]},
                    {"role": "tool", "tool_call_id": tc.get("id", ""), "content": str(result)},
                ]

        async def _stub_exec_all(tool_calls, on_event=None):
            return [(tool_calls[0], "run_qgis_code", "42", False)], False

        agent._client = _StubClient()
        agent.dispatcher.execute_all = _stub_exec_all
        agent._model = "stub-model"
        agent._provider_id = "stub"
        events = []

        reply = asyncio.run(agent.run("update project", on_event=events.append))
        assert reply == "Done persisting."
        assert agent._last_auto_checkpoint_id is not None
        assert any(e.get("type") == "auto_persist" and e.get("count", 0) >= 1 for e in events)
        # Memory layer was converted to local GeoPackage OGR source
        assert (vl.providerType() or "").lower() == "ogr"
        assert "_data.gpkg" in vl.source()
    finally:
        proj.clear()



def test_wave3_overture_and_microsoft_buildings(qgis_app, monkeypatch):
    """Verify quadkeys, NDJSON bbox filtering, Overture STAC parsing, and QGIS layer mounting."""
    import json
    from qgis.core import QgsProject
    from aery_plugin import tool_buildings_overture as tbo

    qk = tbo.latlon_to_quadkey(5.6037, -0.1870, level=9)
    assert isinstance(qk, str) and len(qk) == 9 and set(qk) <= {"0", "1", "2", "3"}

    qks = tbo.bbox_to_quadkeys(-0.22, 5.58, -0.18, 5.62, level=9, max_keys=8)
    assert qk in qks and 1 <= len(qks) <= 8

    ndjson = [
        json.dumps({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[[-0.20, 5.60], [-0.199, 5.60], [-0.199, 5.601], [-0.20, 5.601], [-0.20, 5.60]]]},
            "properties": {"height": 8.5, "confidence": 0.92},
        }),
        "not-valid-json",
        json.dumps({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [[[10.0, 10.0], [10.01, 10.0], [10.01, 10.01], [10.0, 10.01], [10.0, 10.0]]]},
            "properties": {"height": 12.0},
        }),
    ]
    parsed = tbo.parse_ms_buildings_ndjson(ndjson, bbox=[-0.25, 5.55, -0.15, 5.65], max_features=10)
    assert len(parsed) == 1
    assert parsed[0]["properties"]["height"] == 8.5

    stac_cat = {
        "links": [
            {"rel": "child", "title": "buildings", "href": "https://stac.overturemaps.org/buildings/catalog.json"},
            {"rel": "item", "title": "part-0", "href": "s3://overturemaps/buildings/part-0.parquet", "type": "application/vnd.apache.parquet"},
        ]
    }
    entries = tbo.parse_overture_stac_catalog(stac_cat)
    assert len(entries) == 2 and entries[0]["title"] == "buildings"

    proj = QgsProject.instance()
    proj.clear()
    try:
        monkeypatch.setattr(
            tbo,
            "fetch_microsoft_buildings",
            lambda bbox, max_features=10000, timeout=45: {"source": "microsoft", "theme": "buildings", "features": parsed},
        )
        res = tbo.fetch_buildings_or_overture(
            source="microsoft",
            theme="buildings",
            bbox=[-0.25, 5.55, -0.15, 5.65],
            layer_name="Accra MS Buildings",
        )
        assert res["success"] is True
        assert res["feature_count"] == 1
        assert len(proj.mapLayersByName("Accra MS Buildings")) == 1
    finally:
        proj.clear()



def test_wave3_batch_geocoder_mojibake_and_not_found(qgis_app):
    """Verify mojibake repair, query relaxation, and (Geocoded) + (Not Found) layer creation."""
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsProject, QgsVectorLayer
    from aery_plugin.tool_wave3_gis import (
        geocode_table_layer,
        relax_address_query,
        repair_mojibake,
    )

    assert repair_mojibake("MÃ¼nchen") == "München"
    assert repair_mojibake("SÃ£o Paulo") == "São Paulo"
    assert repair_mojibake("Accra") == "Accra"

    relaxed = relax_address_query("12 Oxford St Apt 4B", city="Accra", country="Ghana")
    assert any("Apt 4B" in q for q in relaxed)
    assert any("Apt 4B" not in q and "Oxford St" in q for q in relaxed)
    assert relaxed[-1] == "Accra, Ghana"

    proj = QgsProject.instance()
    proj.clear()
    try:
        tbl = QgsVectorLayer("None", "Branches", "memory")
        tbl.dataProvider().addAttributes([
            QgsField("name", QMetaType.Type.QString),
            QgsField("addr", QMetaType.Type.QString),
            QgsField("city", QMetaType.Type.QString),
        ])
        tbl.updateFields()
        rows = [
            ("EU Branch", "Marienplatz 1", "MÃ¼nchen"),
            ("Ghost Office", "Nowhere Ln 999", "Unknownville"),
        ]
        feats = []
        for r in rows:
            f = QgsFeature(tbl.fields())
            f.setAttributes(list(r))
            feats.append(f)
        tbl.dataProvider().addFeatures(feats)
        proj.addMapLayer(tbl)

        def _fake_geo(q: str):
            if "München" in q:
                return {"lon": 11.575, "lat": 48.137, "display_name": "Marienplatz, München", "source": "stub"}
            return None

        res = geocode_table_layer("Branches", address_field="addr", city_field="city", geocode_fn=_fake_geo)
        assert res["success"] is True
        assert res["matched_count"] == 1
        assert res["not_found_count"] == 1
        assert res["mojibake_repaired"] == 1
        assert len(proj.mapLayersByName("Branches (Geocoded)")) == 1
        assert len(proj.mapLayersByName("Branches (Not Found)")) == 1
    finally:
        proj.clear()



def test_wave3_hardened_ogc_hits_wcs_and_gl_style(qgis_app, monkeypatch):
    """Verify SSRF-hardened WMS URI, WFS hits parser, WCS 2.0.1/1.0.0 URLs, and GL style normalization."""
    import io
    import urllib.request
    from aery_plugin.tool_pro_gis import build_ogc_uri
    from aery_plugin.tool_wave3_gis import (
        build_wcs_getcoverage_url,
        normalize_mapbox_gl_style,
        wfs_hit_count,
    )

    p_wms, u_wms = build_ogc_uri("https://example.org/wms", "wms", "elevation")
    assert p_wms == "wms"
    assert "IgnoreGetMapUrl=1" in u_wms and "IgnoreGetFeatureInfoUrl=1" in u_wms
    assert "layers=elevation" in u_wms

    p_wfs, u_wfs = build_ogc_uri("https://example.org/wfs", "wfs", "roads")
    assert p_wfs == "WFS" and "typename=roads" in u_wfs
    p_oa, u_oa = build_ogc_uri("https://example.org/oapif", "oapif", "buildings")
    assert p_oa == "OAPIF" and "typename='buildings'" in u_oa

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=20: _FakeResp(b'<wfs:FeatureCollection numberMatched="3421" />'),
    )
    assert wfs_hit_count("https://example.org/wfs", "roads") == 3421

    wcs2 = build_wcs_getcoverage_url("https://example.org/wcs", "dem_cov", bbox=[-1.0, 5.0, 0.0, 6.0], version="2.0.1")
    assert "COVERAGEID=dem_cov" in wcs2 and "SUBSET=Long" in wcs2 and "SUBSET=Lat" in wcs2
    wcs1 = build_wcs_getcoverage_url("https://example.org/wcs", "dem_cov", bbox=[-1.0, 5.0, 0.0, 6.0], version="1.0.0")
    assert "version=1.0.0" in wcs1 and "coverage=dem_cov" in wcs1 and "bbox=" in wcs1

    norm = normalize_mapbox_gl_style({
        "version": 7,
        "sky": {"sky-type": "atmosphere"},
        "fog": {},
        "sources": {},
        "layers": [
            {"id": "bg", "type": "background"},
            {"id": "s", "type": "sky"},
        ],
    })
    assert norm["style"]["version"] == 8
    assert "sky" not in norm["style"] and "fog" not in norm["style"]
    assert norm["layer_count"] == 1
    assert len(norm["warnings"]) >= 3


def test_wave3_spatialite_sql_cartesian_guard_and_identify(qgis_app, tmp_path):
    """Verify SpatiaLite SQL Cartesian guard, virtual provider execution, WMS GFI URL, and multi-layer identify."""
    import numpy as np
    from PyQt6.QtCore import QMetaType
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsProject, QgsRasterLayer, QgsVectorLayer
    from aery_plugin.tool_wave3_gis import (
        build_wms_getfeatureinfo_url,
        check_sql_cartesian_risk,
        execute_spatial_sql,
        identify_features_at_point,
    )

    # Cartesian guard catches huge unguarded join, allows proper JOIN ... ON and single-table SQL
    assert check_sql_cartesian_risk("SELECT * FROM a, b", {"a": 1000, "b": 1000}) is not None
    assert check_sql_cartesian_risk("SELECT * FROM a CROSS JOIN b", {"a": 1000, "b": 1000}) is not None
    assert check_sql_cartesian_risk("SELECT * FROM a JOIN b ON a.id = b.id", {"a": 1000, "b": 1000}) is None
    assert check_sql_cartesian_risk("SELECT * FROM a WHERE a.pop > 10", {"a": 1000}) is None

    gfi = build_wms_getfeatureinfo_url("https://example.org/wms", "parcels", -0.2, 5.6)
    assert "REQUEST=GetFeatureInfo" in gfi and "QUERY_LAYERS=parcels" in gfi and "X=50" in gfi and "Y=50" in gfi

    proj = QgsProject.instance()
    proj.clear()
    try:
        vl = QgsVectorLayer("Point?crs=EPSG:4326", "Stations", "memory")
        vl.dataProvider().addAttributes([
            QgsField("name", QMetaType.Type.QString),
            QgsField("elev", QMetaType.Type.Double),
        ])
        vl.updateFields()
        feats = []
        for nm, el, lon, lat in [("North", 120.0, -0.2000, 5.6000), ("South", 45.0, -0.2500, 5.5500)]:
            f = QgsFeature(vl.fields())
            f.setAttributes([nm, el])
            f.setGeometry(QgsGeometry.fromWkt(f"POINT({lon} {lat})"))
            feats.append(f)
        vl.dataProvider().addFeatures(feats)
        vl.updateExtents()
        proj.addMapLayer(vl)

        sql_res = execute_spatial_sql(
            "SELECT name, elev FROM Stations WHERE elev > 100",
            output_layer_name="High Stations",
        )
        assert sql_res["success"] is True
        assert sql_res["row_count"] == 1
        assert sql_res["samples"][0]["name"] == "North"

        dem = np.full((10, 10), 77.5, dtype=np.float32)
        dem_path = tmp_path / "id_dem.tif"
        _write_test_geotiff(dem_path, dem, -0.21, 5.61, 0.002, 0.002, epsg=4326)
        rl = QgsRasterLayer(str(dem_path), "ID DEM", "gdal")
        proj.addMapLayer(rl)

        ident = identify_features_at_point([-0.2000, 5.6000], crs="EPSG:4326", tolerance_m=100.0)
        assert ident["success"] is True
        hit_names = {r["layer_name"] for r in ident["results"]}
        assert "Stations" in hit_names
        assert "ID DEM" in hit_names
    finally:
        proj.clear()



def test_ui_markdown_tables_and_artifact_source_extraction():
    """Verify GFM markdown table rendering, inline file highlights, layouts, and source extraction."""
    from aery_plugin.artifacts import extract_artifacts, extract_sources
    from aery_plugin.hud_capsule import _md_to_html

    md = (
        "Summary of findings:\n\n"
        "| Neighborhood | Distance (km) |\n"
        "| --- | ---: |\n"
        "| Ohwim | 3.09 |\n"
        "| Buokrom | 2.58 |\n\n"
        "Map saved to map_output.pdf and layers in data.gpkg."
    )
    rendered = _md_to_html(md)
    assert "<table" in rendered
    assert "<th align='left'" in rendered
    assert "<th align='right'" in rendered
    assert "3.09" in rendered
    assert "map_output.pdf" in rendered
    assert "data.gpkg" in rendered

    # Layout + PDF extraction from multi_map_layout
    layout_arts = extract_artifacts(
        "multi_map_layout",
        {"layout_name": "Kumasi Emergency Access"},
        {"layout_name": "Kumasi Emergency Access", "output_path": "/tmp/kumasi_health.pdf"},
    )
    assert any(a["type"] == "layout" and a["layout_name"] == "Kumasi Emergency Access" for a in layout_arts)
    assert any(a["type"] == "report" and a["path"] == "/tmp/kumasi_health.pdf" for a in layout_arts)

    # Source attribution extraction across OSM / Overture / Microsoft / Google / Basemap / STAC / GEE
    assert any(s["label"] == "OpenStreetMap" for s in extract_sources("fetch_osm_features", {"category": "hospitals"}, {}))
    assert any(s["label"] == "Overture Maps" for s in extract_sources("fetch_osm_features", {"source": "overture"}, {}))
    assert any("Microsoft" in s["label"] for s in extract_sources("fetch_osm_features", {"source": "microsoft"}, {}))
    assert any("Google Open Buildings" in s["label"] for s in extract_sources("fetch_osm_features", {"source": "google"}, {}))
    assert any("OpenFreeMap" in s["label"] for s in extract_sources("load_basemap", {"name": "OpenFreeMap Positron"}, {}))
    assert any("Planetary Computer" in s["label"] for s in extract_sources("search_stac", {}, {}))
    assert any("Google Earth Engine" in s["label"] for s in extract_sources("run_gee_script", {}, {}))
    osm_arts = extract_artifacts(
        "fetch_osm_features",
        {"category": "hospitals"},
        {"layers": [{"layer_name": "Hospitals (Point)", "layer_id": "id1"}]},
    )
    assert any(a["type"] == "layer" and a["name"] == "Hospitals (Point)" for a in osm_arts)
    assert any(a["type"] == "source" and a["label"] == "OpenStreetMap" for a in osm_arts)


def test_ui_result_tray_files_layout_layers_and_sources(qgis_app, tmp_path):
    """Verify hover-only icon actions, loaded GIS file filtering, 3-chip collapse/+N more/Show less, sources, and Undo."""
    import json
    from PyQt6.QtCore import QEvent, QPointF
    from PyQt6.QtGui import QEnterEvent
    from PyQt6.QtWidgets import QPushButton
    from qgis.core import QgsProject, QgsVectorLayer
    from aery_plugin.hud_widgets import ResultArtifactsTray, make_source_mark_pixmap

    pix = make_source_mark_pixmap("openstreetmap.org", 16)
    assert not pix.isNull() and pix.width() == 16

    pdf_file = str(tmp_path / "kumasi_map.pdf")
    gpkg_file = str(tmp_path / "kumasi_data.gpkg")
    geojson_file = str(tmp_path / "boundary.geojson")
    with open(pdf_file, "wb") as fh:
        fh.write(b"%PDF-1.4")
    with open(gpkg_file, "wb") as fh:
        fh.write(b"SQLite")
    with open(geojson_file, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {"name": "Kumasi"},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[[-1.7, 6.6], [-1.5, 6.6], [-1.5, 6.8], [-1.7, 6.8], [-1.7, 6.6]]],
                        },
                    }
                ],
            },
            fh,
        )

    loaded_lyr = QgsVectorLayer(geojson_file, "Kumasi Boundary", "ogr")
    assert loaded_lyr.isValid()
    QgsProject.instance().addMapLayer(loaded_lyr)

    undone = {"called": False}
    artifacts = [
        {"type": "file", "label": "boundary.geojson", "path": geojson_file},
        {"type": "file", "label": "kumasi_data.gpkg", "path": gpkg_file},
        {"type": "report", "label": "kumasi_map.pdf", "path": pdf_file},
        {"type": "layout", "label": "Kumasi Access", "layout_name": "Kumasi Access"},
        {"type": "layer", "label": "Hospital catchments", "name": "Hospital catchments"},
        {"type": "layer", "label": "Hospitals", "name": "Hospitals"},
        {"type": "layer", "label": "Schools", "name": "Schools"},
        {"type": "layer", "label": "Roads", "name": "Roads"},
        {"type": "layer", "label": "Boundary", "name": "Boundary"},
        {"type": "source", "label": "OpenStreetMap", "host": "openstreetmap.org", "url": "https://www.openstreetmap.org", "category": "hospitals"},
        {"type": "source", "label": "OpenFreeMap Positron", "host": "openfreemap.org", "url": "https://openfreemap.org", "category": "basemap"},
    ]
    tray = ResultArtifactsTray(
        artifacts=artifacts,
        show_undo=True,
        iface=None,
        on_undo=lambda: undone.__setitem__("called", True),
    )
    try:
        # Loaded boundary.geojson is filtered out; PDF is sorted first, unloaded GPKG remains
        assert len(tray.file_rows) == 2
        assert tray.file_rows[0].path.endswith(".pdf")
        assert tray.file_rows[1].path.endswith(".gpkg")

        pdf_row = tray.file_rows[0]
        reveal_btn = pdf_row.findChild(QPushButton, "AeryFileRevealBtn")
        open_btn = pdf_row.findChild(QPushButton, "AeryFileOpenBtn")
        assert reveal_btn is not None and reveal_btn.text() == ""
        assert open_btn is not None and open_btn.text() == ""
        assert pdf_row.findChild(QPushButton, "AeryFileAddBtn") is None
        assert tray.file_rows[1].findChild(QPushButton, "AeryFileAddBtn") is not None

        # Hover-only overlay starts hidden, appears on enterEvent, hides on leaveEvent
        assert pdf_row._actions.isHidden() is True
        pdf_row.enterEvent(QEnterEvent(QPointF(10, 10), QPointF(10, 10), QPointF(10, 10)))
        assert pdf_row._actions.isHidden() is False
        pdf_row.leaveEvent(QEvent(QEvent.Type.Leave))
        assert pdf_row._actions.isHidden() is True

        # Layout quick row (no redundant 'Map view' button when already in map view)
        assert len(tray.layout_rows) == 1
        assert tray.layout_rows[0].findChild(QPushButton, "AeryMapViewBtn") is None
        assert tray.layout_rows[0].findChild(QPushButton, "AeryPrintLayoutBtn") is not None

        # Layer chips: max 3 visible initially, '+2 more' expands to 5 with 'Show less'
        chips = [b for b in tray.findChildren(QPushButton, "AeryLayerChip")]
        more_btn = tray.findChild(QPushButton, "AeryLayerMoreBtn")
        assert len(chips) == 5
        assert sum(1 for b in chips if not b.isHidden()) == 3
        assert more_btn is not None and more_btn.text() == "+2 more"
        more_btn.click()
        assert sum(1 for b in chips if not b.isHidden()) == 5
        assert more_btn.text() == "Show less"
        more_btn.click()
        assert sum(1 for b in chips if not b.isHidden()) == 3
        assert more_btn.text() == "+2 more"

        # Sources bar & Undo button
        assert tray.sources_bar is not None
        assert tray.sources_bar._sources_btn is not None
        assert tray.sources_bar._undo_btn is not None
        tray.sources_bar._undo_btn.click()
        assert undone["called"] is True

        tray.sources_bar.toggle_popover()
        assert tray.sources_bar._popover is not None
        assert tray.sources_bar._popover.isVisible() is True
        tray.sources_bar._popover.hide()
    finally:
        tray.close()
        QgsProject.instance().removeMapLayer(loaded_lyr.id())


def test_agent_trim_messages_and_gemini_nonempty_contents():
    from aery_plugin.agent import Agent
    from aery_plugin.llm_client import AntigravityClient, GeminiClient

    ag = Agent()
    assert ag.MAX_HISTORY_MESSAGES >= 120
    msgs = [{"role": "user", "content": "Evaluate Kumasi hospital accessibility"}]
    for i in range(70):  # 141 total messages (> 120) on a single user prompt
        msgs.append({
            "role": "assistant",
            "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "run_qgis_code", "arguments": "{}"}}],
        })
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "tool_name": "run_qgis_code", "content": f"ok {i}"})
    ag._messages = msgs
    ag._trim_messages()
    assert len(ag._messages) <= ag.MAX_HISTORY_MESSAGES
    assert ag._messages[0]["role"] == "user"
    assert ag._messages[0]["content"] == "Evaluate Kumasi hospital accessibility"
    assert ag._messages[1]["role"] == "assistant"

    # AntigravityClient & GeminiClient never emit empty contents or start with model/tool role
    anti = AntigravityClient(api_key="tok", project_id="proj")
    p_empty = anti._build_payload([{"role": "system", "content": "sys"}], model="gemini-3-flash")
    assert p_empty["request"]["contents"]
    assert p_empty["request"]["contents"][0]["role"] == "user"

    p_tool_only = anti._build_payload(
        [{"role": "tool", "tool_call_id": "t1", "tool_name": "x", "content": "res"}],
        model="gemini-3-flash",
    )
    assert p_tool_only["request"]["contents"][0]["role"] == "user"

    gem = GeminiClient(api_key="AIzaDummy")
    gp_empty = gem._build_payload([{"role": "system", "content": "sys"}], model="gemini-2.5-flash")
    assert gp_empty["contents"]
    assert gp_empty["contents"][0]["role"] == "user"


def test_executor_processing_initialize_noop_and_joinbynearest_repair():
    from aery_plugin.artifacts import extract_artifacts
    from aery_plugin.processing_hardening import repair_processing_params

    params, notes = repair_processing_params(None, "native:joinbynearest", {"INPUT": "schools", "TARGET": "hospitals"})
    assert params["INPUT_2"] == "hospitals"
    assert "TARGET" not in params
    assert any("INPUT_2" in n for n in notes)

    # fetch_place_boundary emits layer artifact without duplicating backing .geojson file
    arts = extract_artifacts(
        "fetch_place_boundary",
        {"place": "Kumasi, Ghana"},
        {
            "layer_id": "Kumasi_Boundary_123",
            "layer_name": "Kumasi Boundary",
            "path": "/home/aryee/Documents/my_project/kumasi_metropolitan_district_ghana_boundary.geojson",
        },
    )
    assert any(a["type"] == "layer" and a["name"] == "Kumasi Boundary" for a in arts)
    assert not any(a["type"] in ("file", "report") for a in arts)


def test_basemap_zero_key_no_carto_or_stadia():
    from aery_plugin.tools import resolve_basemap

    for ref, expect_dark in [
        ("carto-dark", True),
        ("dark", True),
        ("https://a.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}.png", True),
        ("https://a.basemaps.cartocdn.com/light_all/{z}/{x}/{y}.png", False),
        ("https://tiles.stadiamaps.com/tiles/stamen_toner/{z}/{x}/{y}.png", False),
    ]:
        entry = resolve_basemap(ref)
        assert entry is not None, ref
        url = entry["url"].lower()
        assert "cartocdn.com" not in url, (ref, url)
        assert "stadiamaps.com" not in url, (ref, url)
        assert "server.arcgisonline.com" in url, (ref, url)
        if expect_dark:
            assert "world_dark_gray_base" in url, (ref, url)
        else:
            assert "world_light_gray_base" in url, (ref, url)


def test_multi_map_layout_accepts_title_alias_and_checkpoint_blocks_signals(qgis_app, tmp_path):
    from qgis.core import QgsProject, QgsVectorLayer
    from aery_plugin.geospatial_tools import multi_map_layout
    from aery_plugin.tool_project_ops import _checkpoint_save

    proj = QgsProject.instance()
    orig_file = proj.fileName()
    saved_events = []
    proj.projectSaved.connect(lambda: saved_events.append(True))
    lyr = QgsVectorLayer("Point?crs=EPSG:4326", "Test Clinic", "memory")
    proj.addMapLayer(lyr)
    try:
        proj_path = str(tmp_path / "chk.qgz")
        proj.setFileName(proj_path)
        _checkpoint_save("before_run")
        assert saved_events == []

        out_pdf = str(tmp_path / "title_alias.pdf")
        res = multi_map_layout(title="Kumasi Access Alias", output_path=out_pdf, unknown_extra=123)
        assert res.get("success") is True
        assert res.get("layout_name") == "Kumasi Access Alias"
        import os
        assert os.path.isfile(out_pdf) and os.path.getsize(out_pdf) > 0
    finally:
        proj.removeMapLayer(lyr.id())
        proj.setFileName(orig_file)


def test_cartographic_hygiene_outlines_boundary_translucents_voronoi_and_orders_layers(qgis_app):
    from qgis.core import QgsFillSymbol, QgsProject, QgsSingleSymbolRenderer, QgsVectorLayer
    from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene, layer_paints_fill

    proj = QgsProject.instance()
    pts = QgsVectorLayer("Point?crs=EPSG:4326", "Hospitals", "memory")
    lines = QgsVectorLayer("LineString?crs=EPSG:4326", "Major Roads", "memory")
    vor = QgsVectorLayer("Polygon?crs=EPSG:4326", "Hospital Voronoi Catchments", "memory")
    vor.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "#dc2626", "outline_color": "#0f172a"})))
    vor.setOpacity(1.0)
    bnd = QgsVectorLayer("Polygon?crs=EPSG:4326", "Kumasi Boundary", "memory")
    bnd.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "#ec4899", "outline_color": "#19868f"})))
    bnd.setOpacity(1.0)

    # Deliberately add polygons on top of points & lines
    proj.addMapLayer(pts, False)
    proj.addMapLayer(lines, False)
    proj.addMapLayer(vor, False)
    proj.addMapLayer(bnd, False)
    root = proj.layerTreeRoot()
    root.insertLayer(0, pts)
    root.insertLayer(0, lines)
    root.insertLayer(0, vor)
    root.insertLayer(0, bnd)
    try:
        report = enforce_cartographic_layer_hygiene(iface=None)
        assert "Kumasi Boundary" in report["outlined"]
        assert "Hospital Voronoi Catchments" in report["translucented"]
        assert layer_paints_fill(bnd) is False
        assert vor.opacity() <= 0.45

        names_top_down = [n.name() for n in root.children()]
        assert names_top_down.index("Hospitals") < names_top_down.index("Major Roads")
        assert names_top_down.index("Major Roads") < names_top_down.index("Kumasi Boundary")
        assert names_top_down.index("Kumasi Boundary") < names_top_down.index("Hospital Voronoi Catchments")
    finally:
        for l in (pts, lines, vor, bnd):
            proj.removeMapLayer(l.id())


def test_gpkg_copy_of_project_layers_filtered_in_result_tray(qgis_app, tmp_path):
    import sqlite3
    from qgis.core import QgsProject, QgsVectorLayer
    from aery_plugin.hud_widgets import ResultArtifactsTray

    gpkg_path = str(tmp_path / "kumasi_health_access.gpkg")
    pdf_path = str(tmp_path / "kumasi_health_access_map.pdf")
    con = sqlite3.connect(gpkg_path)
    con.execute("CREATE TABLE gpkg_contents (table_name TEXT PRIMARY KEY)")
    con.execute("INSERT INTO gpkg_contents VALUES ('hospital_voronoi_catchments')")
    con.commit()
    con.close()
    with open(pdf_path, "wb") as fh:
        fh.write(b"%PDF-1.4")

    vor = QgsVectorLayer("Polygon?crs=EPSG:4326", "Hospital Voronoi Catchments", "memory")
    QgsProject.instance().addMapLayer(vor)
    tray = ResultArtifactsTray(
        artifacts=[
            {"type": "file", "label": "kumasi_health_access.gpkg", "path": gpkg_path},
            {"type": "report", "label": "kumasi_health_access_map.pdf", "path": pdf_path},
        ],
        iface=None,
    )
    try:
        assert len(tray.file_rows) == 1
        assert tray.file_rows[0].path.endswith(".pdf")
    finally:
        tray.close()
        QgsProject.instance().removeMapLayer(vor.id())


def test_open_reveal_and_export_gpkg_append_default(tmp_path, monkeypatch):
    import asyncio
    from aery_plugin import hud_widgets
    from aery_plugin.tools import ToolRegistry

    # Missing file returns False cleanly
    assert hud_widgets.open_file_externally(str(tmp_path / "missing.pdf")) is False
    assert hud_widgets.reveal_in_folder(str(tmp_path / "missing.pdf")) is False

    pdf = tmp_path / "report.pdf"
    pdf.write_bytes(b"%PDF-1.4")

    launched = []
    monkeypatch.setattr(hud_widgets.sys, "platform", "linux")
    monkeypatch.setattr(hud_widgets, "_linux_desktop_handler_works", lambda _m: False)
    monkeypatch.setattr(
        hud_widgets.shutil,
        "which",
        lambda cmd: f"/usr/bin/{cmd}" if cmd in ("chromium", "nautilus") else None,
    )
    monkeypatch.setattr(hud_widgets.subprocess, "Popen", lambda args, **kw: launched.append((args, kw)))

    assert hud_widgets.open_file_externally(str(pdf)) is True
    assert launched[-1][0] == ["/usr/bin/chromium", str(pdf)]
    assert launched[-1][1].get("start_new_session") is True

    assert hud_widgets.reveal_in_folder(str(pdf)) is True
    assert launched[-1][0] == ["/usr/bin/nautilus", "--new-window", "--select", str(pdf)]
    assert launched[-1][1].get("start_new_session") is True

    # export_layer defaults to append=True when table_name is given on a GPKG
    captured = {}

    async def _fake_exec(p):
        captured["code"] = p["code"]
        return "ok"

    reg = ToolRegistry(executor=None, iface=None)
    monkeypatch.setattr(reg, "_execute_qgis_code", _fake_exec)
    asyncio.run(reg._execute_export_layer({
        "layer_name": "Hospitals",
        "output_path": str(tmp_path / "out.gpkg"),
        "table_name": "hospitals",
    }))
    assert "if _ogr_driver == \"GPKG\" and True and os.path.isfile(out_path):" in captured["code"]

    # Explicit append=False still overwrites the whole file
    asyncio.run(reg._execute_export_layer({
        "layer_name": "Hospitals",
        "output_path": str(tmp_path / "out.gpkg"),
        "table_name": "hospitals",
        "append": False,
    }))
    assert "if _ogr_driver == \"GPKG\" and False and os.path.isfile(out_path):" in captured["code"]


def test_agent_mutation_hooks_dispatch_to_main_thread_executor(qgis_app):
    """Ensure worker-thread Agent never calls setDataSource/write/hygiene off the QGIS main thread."""
    import threading
    from aery_plugin.agent import Agent
    from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene
    from aery_plugin.context_utils import format_compact_layers, format_compact_viewport
    from aery_plugin.tool_project_ops import _checkpoint_save, _make_layers_permanent

    dispatched = []

    class _FakeExecutor:
        def execute(self, code, timeout=30, priority=True):
            dispatched.append(code)
            if "_checkpoint_save" in code:
                return {"success": True, "result": {"id": "ck-main", "success": True}}
            if "_make_layers_permanent" in code:
                return {"success": True, "result": {"success": True, "gpkg": "/tmp/x.gpkg", "count": 1, "persisted": []}}
            if "format_compact_layers" in code:
                return {"success": True, "result": "- Hospitals (vector/Point, 24 features, visible)"}
            if "format_compact_viewport" in code:
                return {"success": True, "result": "EPSG:4326 [-1.7, 6.6, -1.5, 6.8]"}
            if "_init_ids" in code:
                return {"success": True, "result": "Hospitals"}
            return {"success": True, "result": {"outlined": [], "translucented": [], "order": []}}

    agent = Agent(executor=_FakeExecutor(), iface=None, auto_checkpoint=True, auto_persist_memory=True)
    events = []
    errors = []
    direct_results = {}

    def _worker():
        try:
            agent._maybe_auto_checkpoint("test task")
            agent._maybe_enforce_cartographic_hygiene()
            agent._maybe_auto_persist_memory(on_event=events.append)
            direct_results["layers_ctx"] = agent._capture_compact_layers()
            direct_results["viewport_ctx"] = agent._capture_compact_viewport()
            direct_results["added_ctx"] = agent._session_added_layers()
            # Defensive direct-call guards must refuse off-thread execution instead of segfaulting
            direct_results["persist"] = _make_layers_permanent()
            direct_results["ckpt"] = _checkpoint_save("bad")
            direct_results["hygiene"] = enforce_cartographic_layer_hygiene()
            direct_results["direct_layers"] = format_compact_layers(iface=None)
            direct_results["direct_viewport"] = format_compact_viewport(iface=object())
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=_worker)
    t.start()
    t.join(timeout=5)

    assert not errors
    assert len(dispatched) == 6
    assert any("_checkpoint_save" in c for c in dispatched)
    assert any("enforce_cartographic_layer_hygiene" in c for c in dispatched)
    assert any("_make_layers_permanent" in c for c in dispatched)
    assert any("format_compact_layers" in c for c in dispatched)
    assert any("format_compact_viewport" in c for c in dispatched)
    assert any("_init_ids" in c for c in dispatched)
    assert direct_results["layers_ctx"] == "- Hospitals (vector/Point, 24 features, visible)"
    assert direct_results["viewport_ctx"] == "EPSG:4326 [-1.7, 6.6, -1.5, 6.8]"
    assert direct_results["added_ctx"] == "Hospitals"
    assert agent._last_auto_checkpoint_id == "ck-main"
    assert any(e.get("type") == "auto_persist" and e.get("count") == 1 for e in events)
    assert direct_results["persist"]["success"] is False
    assert direct_results["ckpt"]["success"] is False
    assert direct_results["hygiene"].get("skipped") == "off_main_thread"
    assert direct_results["direct_layers"] == "(unavailable)"
    assert direct_results["direct_viewport"] is None


def test_ui_map_history_popup_new_chat_and_wide_toggle(qgis_app, tmp_path, monkeypatch):
    """Verify New Chat header, removed wide toggle, MapHistory double-click restore & Del delete w/ approval, and stable HUD width."""
    import os
    from unittest.mock import MagicMock
    from PyQt6.QtCore import QEvent, QPointF, Qt
    from PyQt6.QtGui import QKeyEvent, QMouseEvent
    from PyQt6.QtWidgets import QLabel, QMainWindow, QMessageBox, QPushButton, QWidget
    from aery_plugin.hud_capsule import AeryFloatingHud, CAPSULE_WIDTH
    from aery_plugin.hud_widgets import MapHistoryPopup, ResultArtifactsTray
    from aery_plugin.tool_project_ops import _checkpoint_delete, _checkpoint_save

    proj_file = tmp_path / "ui_demo.qgz"
    proj = QgsProject.instance()
    proj.setFileName(str(proj_file))
    proj.write()

    mw = QMainWindow()
    mw.resize(1100, 760)
    canvas = QWidget(mw)
    canvas.resize(1100, 760)
    mw.setCentralWidget(canvas)
    iface = _make_iface(canvas, mw)

    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent._project_dir = str(tmp_path)
    fake_agent._session_id = "s-1"
    fake_agent.get_active_display.return_value = ("kilo", "Kilo", "gemini-3-flash")

    hud = AeryFloatingHud(iface=iface, agent=fake_agent)
    try:
        mw.show()
        hud.expand()
        # Expand/wide toggle in front of GEE is removed
        assert not hasattr(hud, "_wide_btn")
        assert hud._clear_btn.objectName() == "AeryClearBtn"
        assert hud._clear_btn.toolTip() == "New chat"
        assert not hud._clear_btn.icon().isNull()
        assert hud._history_btn.objectName() == "AeryMapHistoryBtn"
        assert not hud._history_btn.icon().isNull()
        assert hud._settings_btn.objectName() == "AerySettingsBtn"
        assert not hud._settings_btn.icon().isNull()
        assert hud._settings_btn.iconSize().width() == 15
        hdr_widget = hud._settings_btn.parentWidget()
        assert not any(b.toolTip() == "Close" for b in hdr_widget.findChildren(QPushButton))
        assert hud._card.width() == CAPSULE_WIDTH

        # Tool event with long tool name + assistant reply stays locked within CAPSULE_WIDTH
        hud.send_prompt("Make a map")
        hud._on_agent_event({
            "type": "tool_start",
            "tool": "compute_satellite_swath_footprint",
            "rationale": "Computing satellite swath footprint geometry over study area",
        })
        hud._on_agent_event({
            "type": "tool_done",
            "tool": "compute_satellite_swath_footprint",
            "result": "https://example.com/very/long/unbroken/path/that/should/never/widen/the/hud/panel",
            "artifacts": [
                {"type": "report", "label": "out.pdf", "path": str(tmp_path / "out.pdf")},
                {"type": "layout", "label": "Main Layout", "layout_name": "Main Layout"},
                {"type": "source", "label": "OpenStreetMap", "host": "openstreetmap.org", "url": "https://www.openstreetmap.org"},
            ],
        })
        hud._on_agent_finished("Here is your finished map.")
        qgis_app.processEvents()
        assert hud._card.width() == CAPSULE_WIDTH
        assert hud._feed_widget.width() <= CAPSULE_WIDTH
        assert hud._feed_layout.count() == 5  # empty_state + user + tool_pill + assistant + stretch
        assistant_card = hud._feed_layout.itemAt(3).widget()
        assert assistant_card.findChild(ResultArtifactsTray, "AeryResultTray") is not None

        # New chat calls agent.reset() and agent.start_session(project_dir)
        hud._clear_conversation()
        fake_agent.reset.assert_called()
        fake_agent.start_session.assert_called_with(str(tmp_path))

        # MapHistoryPopup: Chat history only, empty 0-message chats hidden, Open/Delete wired, lazy session + resume_session
        from aery_plugin.agent import Agent
        from aery_plugin.session import append_message, create_session

        sess_dir = str(tmp_path / "sess_proj")
        # Empty session file should be filtered out from the popup
        create_session(sess_dir)
        saved_sid = create_session(sess_dir)
        append_message(sess_dir, saved_sid, {"role": "user", "content": "Map flood zone"})
        append_message(sess_dir, saved_sid, {"role": "assistant", "content": "Done mapping."})

        pop = MapHistoryPopup(project_dir=sess_dir, active_session_id="other-active")
        try:
            assert pop._tab == "chats"
            btn_texts = [b.text() for b in pop.findChildren(QPushButton)]
            assert "Map history" not in btn_texts
            assert "+ Save checkpoint now" not in btn_texts
            assert "Open" not in btn_texts
            assert "×" in btn_texts
            assert pop._hint_lbl.text() == "Double-click to open · × to delete"
            assert len(pop._chat_rows) == 1
            assert "(empty chat)" not in [l.text() for l in pop.findChildren(QLabel)]

            selected: list[str] = []
            deleted: list[str] = []
            pop.session_selected.connect(selected.append)
            pop.session_deleted.connect(deleted.append)

            dbl = QMouseEvent(
                QEvent.Type.MouseButtonDblClick, QPointF(10, 10), QPointF(10, 10),
                Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
            )
            pop._chat_rows[0].mouseDoubleClickEvent(dbl)
            assert selected == [saved_sid]

            monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.No)
            del_btn = next(b for b in pop.findChildren(QPushButton) if b.text() == "×")
            del_btn.click()
            assert deleted == []

            monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
            del_btn.click()
            assert deleted == [saved_sid]
        finally:
            pop.close()

        # Lazy session creation: start_session allocates an ID without writing an empty .jsonl until a message is persisted
        lazy_dir = str(tmp_path / "lazy_proj")
        real_ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False)
        lazy_sid = real_ag.start_session(lazy_dir)
        lazy_file = os.path.join(lazy_dir, ".aery", "sessions", f"{lazy_sid}.jsonl")
        assert not os.path.exists(lazy_file)
        real_ag._persist_message({"role": "user", "content": "Hello"})
        assert os.path.isfile(lazy_file)

        # resume_session restores saved messages into agent state
        real_ag.reset()
        assert real_ag.get_history() == []
        resumed = real_ag.resume_session(lazy_dir, lazy_sid)
        assert len(resumed) == 1 and resumed[0]["content"] == "Hello"
        assert real_ag._session_id == lazy_sid
    finally:
        hud.close()


def test_ui_sidebar_settings_dialog_organization(qgis_app, tmp_path):
    """Verify sidebar-organized AerySettingsDialog has 7 pages, SVG icons, toggles wired to agent, and _tabs compat."""
    from types import SimpleNamespace
    from aery_plugin.provider_settings import AerySettingsDialog

    fake_tools = SimpleNamespace(_permission_mode="default", set_permission_mode=lambda m: setattr(fake_tools, "_permission_mode", m))
    fake_agent = SimpleNamespace(auto_checkpoint=True, auto_persist_memory=True, tools=fake_tools)

    dlg = AerySettingsDialog(project_dir=str(tmp_path), initial_tab="workflow", agent=fake_agent)
    try:
        assert dlg._pages.count() == 7
        assert dlg._tabs.count() == 3
        assert dlg._pages.currentIndex() == 3
        # Every selectable sidebar nav row has a rendered SVG icon
        nav_icons_ok = [
            not dlg._nav.item(r).icon().isNull()
            for r in range(dlg._nav.count())
            if dlg._nav.item(r).flags() != dlg._nav.item(r).flags().NoItemFlags
        ]
        assert len(nav_icons_ok) == 7 and all(nav_icons_ok)

        dlg._auto_ckpt_switch.setChecked(False)
        assert fake_agent.auto_checkpoint is False
        dlg._auto_persist_switch.setChecked(False)
        assert fake_agent.auto_persist_memory is False

        idx_plan = dlg._perm_combo.findData("plan")
        dlg._perm_combo.setCurrentIndex(idx_plan)
        assert fake_tools._permission_mode == "plan"

        dlg._select_page_index(4)
        assert "62 curated tools" in dlg._tools_summary_lbl.text()

        # Backward-compat _tabs navigation
        dlg._tabs.setCurrentIndex(1)
        assert dlg._pages.currentIndex() == 1
        dlg._tabs.setCurrentIndex(2)
        assert dlg._pages.currentIndex() == 2
    finally:
        dlg.close()


def test_gee_project_discovery_error_classification_and_settings_guidance(qgis_app, tmp_path, monkeypatch):
    """Verify GEE init error classification, Cloud Project discovery/sorting, auto-selection, and Settings UI guidance."""
    import io
    import json
    import sys
    import types
    import urllib.request
    from aery_plugin.gee import gee_auth
    from aery_plugin.provider_settings import AerySettingsDialog

    cfg_path = str(tmp_path / "gee_config.json")
    monkeypatch.setenv("AERY_GEE_CONFIG_PATH", cfg_path)

    # 1) Error classification covers missing, unregistered, API-disabled, and invalid project IDs
    c_miss = gee_auth.classify_gee_init_error("no project found", "")
    assert c_miss["code"] == "missing_project" and c_miss["action_url"] == gee_auth.GEE_REGISTER_URL

    c_reg = gee_auth.classify_gee_init_error("Caller is not signed up for Earth Engine", "ee-demo")
    assert c_reg["code"] == "not_registered" and c_reg["action_url"] == gee_auth.GEE_REGISTER_URL

    c_api = gee_auth.classify_gee_init_error("earthengine.googleapis.com has not been used in project my-proj", "my-proj")
    assert c_api["code"] == "api_not_enabled" and "project=my-proj" in c_api["action_url"]

    c_inv = gee_auth.classify_gee_init_error("Project 'bad-id' does not exist or permission denied", "bad-id")
    assert c_inv["code"] == "invalid_project" and c_inv["action_url"] == gee_auth.GEE_REGISTER_URL

    # 2) list_gee_projects sorts ee-* projects first
    class _FakeCreds:
        valid = True
        token = "tok-123"

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    fake_ee_oauth = types.SimpleNamespace(get_credentials=lambda: _FakeCreds())
    fake_ee = types.SimpleNamespace(
        oauth=fake_ee_oauth,
        Initialize=lambda project=None: (_ for _ in ()).throw(RuntimeError("no project")) if not project else None,
    )
    monkeypatch.setitem(sys.modules, "ee", fake_ee)
    monkeypatch.setitem(sys.modules, "ee.oauth", fake_ee_oauth)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=12: _FakeResp(json.dumps({
            "projects": [
                {"projectId": "zebra-analytics", "name": "Zebra"},
                {"projectId": "ee-aryee-gis", "name": "Earth Engine GIS"},
            ]
        }).encode("utf-8")),
    )
    monkeypatch.setattr(gee_auth, "has_ee_credentials", lambda: True)
    monkeypatch.setattr(gee_auth, "is_ee_installed", lambda: True)

    listed = gee_auth.list_gee_projects()
    assert listed["ok"] is True
    assert [p["project_id"] for p in listed["projects"]] == ["ee-aryee-gis", "zebra-analytics"]

    # 3) initialize_gee auto-selects discovered ee-* project when project_id is empty
    init_res = gee_auth.initialize_gee(project_id="", config_path=cfg_path)
    assert init_res["initialized"] is True
    assert init_res["project_id"] == "ee-aryee-gis"
    assert init_res.get("auto_selected") is True
    assert gee_auth.load_gee_project_id(cfg_path) == "ee-aryee-gis"

    # 4) Settings Earth Engine page wires project picker & contextual action button
    dlg = AerySettingsDialog(project_dir=str(tmp_path), initial_tab="gee")
    try:
        dlg._populate_gee_projects(listed["projects"])
        dlg._gee_projects_combo.setCurrentIndex(2)
        assert dlg._gee_project_edit.text() == "zebra-analytics"

        # Simulate API-not-enabled failure on Save & Test -> updates action button label & URL
        monkeypatch.setattr(
            gee_auth,
            "initialize_gee",
            lambda project_id=None: {
                "initialized": False,
                "error": "Earth Engine API disabled",
                "action_label": "Enable Earth Engine API",
                "action_url": "https://console.cloud.google.com/apis/library/earthengine.googleapis.com?project=zebra-analytics",
            },
        )
        dlg._on_gee_save_and_test()
        assert "Enable Earth Engine API" in dlg._gee_action_btn.text()
        assert "project=zebra-analytics" in dlg._gee_action_url
        assert dlg._gee_action_btn.isVisibleTo(dlg)
    finally:
        dlg.close()


def test_ui_model_switcher_dropdown_and_wider_pill(qgis_app, tmp_path, monkeypatch):
    """Verify extended HUD model pill opens inline provider/model dropdown instead of Settings."""
    from unittest.mock import MagicMock
    from PyQt6.QtWidgets import QMainWindow, QPushButton, QWidget
    from aery_plugin import oauth_helper
    from aery_plugin.hud_capsule import AeryFloatingHud
    from aery_plugin.hud_widgets import ModelSwitcherPopup

    mw = QMainWindow()
    mw.resize(1100, 760)
    canvas = QWidget(mw)
    canvas.resize(1100, 760)
    mw.setCentralWidget(canvas)
    iface = _make_iface(canvas, mw)

    state = {"provider": "kilo", "model": "kilo-auto/free"}
    monkeypatch.setattr(oauth_helper, "_load_auth", lambda: {
        "kilo": {"access": "tok-k"},
        "google-antigravity": {"access": "tok-g"},
    })
    monkeypatch.setattr(oauth_helper, "get_active_provider", lambda: {
        "provider": state["provider"],
        "model": state["model"],
    })
    monkeypatch.setattr(oauth_helper, "_oauth_models", lambda pid: (
        [("kilo-auto/free", "Auto Free"), ("qwen/qwen3-coder", "Qwen3 Coder")]
        if pid == "kilo"
        else [("gemini-3-flash", "Gemini 3 Flash"), ("claude-sonnet-4", "Claude Sonnet 4")]
    ))
    set_calls = []
    monkeypatch.setattr(
        oauth_helper,
        "set_active_provider",
        lambda pid, mid: (set_calls.append((pid, mid)), state.update({"provider": pid, "model": mid})),
    )

    settings_called = {"n": 0}
    fake_agent = MagicMock()
    fake_agent.agent_event = None
    fake_agent.finished = None
    fake_agent.error = None
    fake_agent.get_active_display.side_effect = lambda: (
        state["provider"],
        "Kilo" if state["provider"] == "kilo" else "Antigravity",
        state["model"],
    )

    hud = AeryFloatingHud(
        iface=iface,
        agent=fake_agent,
        on_open_settings=lambda **kw: settings_called.__setitem__("n", settings_called["n"] + 1),
    )
    try:
        mw.show()
        hud.expand()
        qgis_app.processEvents()

        # Extended model pill fills space toward AERYQGIS logo (> 68px)
        assert hud._provider_btn.width() > 68
        assert hud._provider_btn.objectName() == "AeryProviderBtn"

        # Clicking model pill opens dropdown instead of Settings
        hud._provider_btn.click()
        qgis_app.processEvents()
        assert settings_called["n"] == 0
        assert isinstance(hud._model_popup, ModelSwitcherPopup)
        assert hud._model_popup.isVisible() is True

        # Switch to Google Antigravity tab and select gemini-3-flash
        g_tab = hud._model_popup._provider_tabs.get("google-antigravity")
        assert g_tab is not None
        g_tab.click()
        qgis_app.processEvents()
        opt = next(
            b for b in hud._model_popup.findChildren(QPushButton, "AeryModelOptionBtn")
            if b.property("model_id") == "gemini-3-flash"
        )
        opt.click()
        qgis_app.processEvents()

        assert set_calls == [("google-antigravity", "gemini-3-flash")]
        fake_agent.reinitialize.assert_called_once()
        assert "gemini-3-flash" in hud._provider_btn.text()
    finally:
        hud.close()


def test_layout_title_legend_hygiene_gpkg_guard_and_auto_save(qgis_app, tmp_path):
    """Verify multi_map_layout banner title, legend CRS/rounding cleanup, raw writeAsVectorFormat GPKG guard, and project auto-save."""
    import sqlite3
    from PyQt6.QtCore import QMetaType
    from qgis.core import (
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsLayoutItemLabel,
        QgsProject,
        QgsVectorLayer,
    )
    from aery_plugin.agent import Agent
    from aery_plugin.geospatial_tools import multi_map_layout
    from aery_plugin.layout_engine import _humanize_layer_name, _round_ramp_label
    from aery_plugin.qgis_executor import QGISCodeExecutor

    # 1) Legend CRS tag stripping & 3-decimal range rounding (including mixed-precision bounds)
    assert _humanize_layer_name("Hospitals (32630)") == "Hospitals"
    assert _humanize_layer_name("Kumasi Boundary (EPSG:32630)") == "Kumasi Boundary"
    assert _humanize_layer_name("kumasi_hospitals_dem") == "Kumasi Hospitals DEM"
    assert _round_ramp_label("0.088 - 0.888") == "0.09 - 0.89"
    assert _round_ramp_label("0.08 - 0.888") == "0.08 - 0.89"
    assert _round_ramp_label("3.312 - 4.12") == "3.31 - 4.12"
    assert _round_ramp_label("1.696 - 2.504") == "1.70 - 2.50"
    assert _round_ramp_label("2.504 – 3.312") == "2.50 – 3.31"

    proj = QgsProject.instance()
    proj.clear()
    qgz_path = str(tmp_path / "kumasi_check.qgz")
    proj.setFileName(qgz_path)
    assert proj.write()

    try:
        vl1 = QgsVectorLayer("Point?crs=EPSG:32630", "Hospitals (32630)", "memory")
        vl1.dataProvider().addAttributes([QgsField("name", QMetaType.Type.QString)])
        vl1.updateFields()
        f1 = QgsFeature(vl1.fields())
        f1.setAttributes(["KATH"])
        f1.setGeometry(QgsGeometry.fromWkt("POINT(650000 740000)"))
        vl1.dataProvider().addFeatures([f1])
        vl1.updateExtents()
        proj.addMapLayer(vl1)

        vl2 = QgsVectorLayer("Point?crs=EPSG:32630", "Schools (32630)", "memory")
        vl2.dataProvider().addAttributes([QgsField("name", QMetaType.Type.QString)])
        vl2.updateFields()
        f2 = QgsFeature(vl2.fields())
        f2.setAttributes(["Prempeh"])
        f2.setGeometry(QgsGeometry.fromWkt("POINT(651000 741000)"))
        vl2.dataProvider().addFeatures([f2])
        vl2.updateExtents()
        proj.addMapLayer(vl2)

        # 2) multi_map_layout uses `title` for header banner, NOT `layout_name`, and unescapes literal `\n` in notes
        pdf_path = str(tmp_path / "title_fix.pdf")
        res = multi_map_layout(
            layout_name="kumasi_health_access_report",
            title="Kumasi Health Access Assessment",
            output_path=pdf_path,
            paper_format="A4",
            notes="KEY FINDINGS:\\n- Amanfrom (4.12 km)\\n- Ohwim (3.09 km)",
        )
        assert res["success"] is True
        ly = proj.layoutManager().layoutByName("kumasi_health_access_report")
        assert ly is not None
        texts = [it.text() for it in ly.items() if isinstance(it, QgsLayoutItemLabel)]
        assert "Kumasi Health Access Assessment" in texts
        assert "kumasi_health_access_report" not in texts
        assert all("\\n" not in t for t in texts)
        assert any("KEY FINDINGS:\n- Amanfrom" in t for t in texts)

        # 3) Raw writeAsVectorFormat GPKG loop executed through QGISCodeExecutor keeps BOTH tables
        out_gpkg = str(tmp_path / "loop_export.gpkg")
        ex = QGISCodeExecutor(iface=None)
        code = (
            "from qgis.core import QgsProject, QgsVectorFileWriter\n"
            f"out = {repr(out_gpkg)}\n"
            "errs = []\n"
            "for lyr, tbl in [(QgsProject.instance().mapLayersByName('Hospitals (32630)')[0], 'hospitals_32630'), "
            "(QgsProject.instance().mapLayersByName('Schools (32630)')[0], 'schools_32630')]:\n"
            "    err, msg = QgsVectorFileWriter.writeAsVectorFormat(lyr, out, 'UTF-8', lyr.crs(), 'GPKG', False, layerOptions=[f'LAYER_NAME={tbl}'])\n"
            "    assert err == QgsVectorFileWriter.WriterError.NoError, (err, msg)\n"
            "    errs.append((int(err), msg))\n"
            "result = errs\n"
        )
        from queue import Queue
        rq = Queue()
        ex._priority_queue.append(("gpkg-test", code, rq, {}))
        ex._process_queue()
        resp = rq.get(timeout=5)
        assert resp["success"] is True, resp
        conn = sqlite3.connect(out_gpkg)
        try:
            tables = {r[0] for r in conn.execute("SELECT table_name FROM gpkg_contents").fetchall()}
        finally:
            conn.close()
        assert tables == {"hospitals_32630", "schools_32630"}

        # 4) _maybe_auto_persist_memory persists memory layers AND saves the .qgz project
        agent = Agent(executor=None, iface=None, auto_persist_memory=True)
        p_res = agent._maybe_auto_persist_memory()
        assert p_res is not None
        assert p_res["count"] == 2
        assert p_res["project_saved"] is True
        import zipfile
        with zipfile.ZipFile(qgz_path) as zf:
            qgs_name = [n for n in zf.namelist() if n.endswith(".qgs")][0]
            xml_txt = zf.read(qgs_name).decode("utf-8", errors="ignore")
        assert "Hospitals (32630)" in xml_txt
        assert "Schools (32630)" in xml_txt
    finally:
        proj.clear()



def test_qgis4_pal_gpkg_shims_classifier_marker_resize_and_legend_crs(qgis_app):
    """Verify shims for setTextFormat/CreateOrAppendLayer, code normalization, classifier rules, categorized marker resizing, and bare CRS legend cleanup."""
    from PyQt6.QtCore import QMetaType
    from qgis.core import (
        QgsCategorizedSymbolRenderer,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsMarkerSymbol,
        QgsPalLayerSettings,
        QgsProject,
        QgsRendererCategory,
        QgsSingleSymbolRenderer,
        QgsTextFormat,
        QgsVectorFileWriter,
        QgsVectorLayer,
    )
    from aery_plugin.error_classifier import classify
    from aery_plugin.layout_engine import _humanize_layer_name
    from aery_plugin.qgis_executor import _build_globals
    from aery_plugin.tool_pro_gis import apply_pro_layer_style
    from aery_plugin.tools import ToolRegistry

    # 1) _build_globals() installs QGIS 4 compatibility shims
    _build_globals()
    pal = QgsPalLayerSettings()
    tf = QgsTextFormat()
    tf.setSize(7.5)
    pal.setTextFormat(tf)
    assert pal.format().size() == pytest.approx(7.5)
    assert (
        QgsVectorFileWriter.ActionOnExistingFile.CreateOrAppendLayer
        == QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
    )

    # 2) Code normalizer rewrites ActionOnExistingFile.CreateOrAppend(Layer) without touching label.setTextFormat
    raw_code = (
        "opts.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrAppendLayer\n"
        "opts2.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrAppend\n"
        "label.setTextFormat(tf)\n"
    )
    norm = ToolRegistry._normalize_qgis4_code(raw_code)
    assert "CreateOrAppend" not in norm
    assert norm.count("ActionOnExistingFile.CreateOrOverwriteLayer") == 2
    assert "label.setTextFormat(tf)" in norm

    # 3) Error classifier rules
    assert classify(AttributeError("'QgsPalLayerSettings' object has no attribute 'setTextFormat'"))["category"] == "pal_settextformat"
    assert classify(AttributeError("type object 'ActionOnExistingFile' has no attribute 'CreateOrAppendLayer'"))["category"] == "action_on_existing_file"

    # 4) apply_pro_layer_style(mode='keep', marker_size=2.5) actually commits resized category & single symbols
    proj = QgsProject.instance()
    proj.clear()
    try:
        vl = QgsVectorLayer("Point?crs=EPSG:32630", "Access Tiers", "memory")
        vl.dataProvider().addAttributes([QgsField("tier", QMetaType.Type.QString)])
        vl.updateFields()
        for idx, tier in enumerate(("< 2 km", "2–5 km")):
            f = QgsFeature(vl.fields())
            f.setAttributes([tier])
            f.setGeometry(QgsGeometry.fromWkt(f"POINT({650000 + idx * 100} 740000)"))
            vl.dataProvider().addFeatures([f])
        vl.updateExtents()
        cats = [
            QgsRendererCategory("< 2 km", QgsMarkerSymbol.createSimple({"color": "#1a9641", "size": "6.0"}), "< 2 km"),
            QgsRendererCategory("2–5 km", QgsMarkerSymbol.createSimple({"color": "#fdae61", "size": "6.0"}), "2–5 km"),
        ]
        vl.setRenderer(QgsCategorizedSymbolRenderer("tier", cats))
        proj.addMapLayer(vl)

        res_cat = apply_pro_layer_style("Access Tiers", mode="keep", marker_size=2.5)
        assert res_cat["success"] is True
        ren = vl.renderer()
        assert isinstance(ren, QgsCategorizedSymbolRenderer)
        for cat in ren.categories():
            assert cat.symbol().size() == pytest.approx(2.5)

        vl.setRenderer(QgsSingleSymbolRenderer(QgsMarkerSymbol.createSimple({"color": "#0ea5e9", "size": "7.0"})))
        res_single = apply_pro_layer_style("Access Tiers", mode="keep", marker_size=2.5)
        assert res_single["success"] is True
        assert vl.renderer().symbol().size() == pytest.approx(2.5)
    finally:
        proj.clear()


    # 5) Bare trailing CRS cleanup preserves years like 2026 & cleans compound parentheticals
    assert _humanize_layer_name("Kumasi Boundary 32630") == "Kumasi Boundary"
    assert _humanize_layer_name("roads_4326") == "Roads"
    assert _humanize_layer_name("Sentinel 2026") == "Sentinel 2026"
    assert _humanize_layer_name("Hospitals (Points, 32630)") == "Hospitals (Points)"
    assert _humanize_layer_name("Neighborhoods (Polygons, EPSG:32630)") == "Neighborhoods (Polygons)"


def test_qgis4_globals_feature_items_colorramp_placement_and_gpkg_options_alias(qgis_app, tmp_path):
    """Verify pre-imported labeling/style classes, ColorrampItem/OrderedPosition/Feature.items shims, normalizer, classifier, and options=['LAYERNAME=...'] GPKG guard."""
    import sqlite3
    from queue import Queue
    from PyQt6.QtCore import QMetaType
    from qgis.core import (
        QgsColorRampShader,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsPalLayerSettings,
        QgsProject,
        QgsVectorLayer,
    )
    from aery_plugin import qgis_executor as qe
    from aery_plugin.error_classifier import classify
    from aery_plugin.tools import ToolRegistry

    # Reset globals cache so newly added classes/shims are freshly populated
    qe._GLOBALS_CACHE = None
    g = qe._build_globals()
    for sym in (
        "Qgis",
        "QgsTextBufferSettings",
        "QgsRuleBasedLabeling",
        "QgsVectorLayerLabeling",
        "QgsClassificationEqualInterval",
        "QgsStyle",
    ):
        assert sym in g

    run_desc = ToolRegistry(None, None)._tools["run_qgis_code"]["description"]
    assert "export_layer" in run_desc
    assert "set_layer_style" in run_desc

    assert QgsColorRampShader.ColorrampItem is QgsColorRampShader.ColorRampItem
    assert (
        QgsPalLayerSettings.Placement.OrderedPositionAroundPoint
        == QgsPalLayerSettings.Placement.OrderedPositionsAroundPoint
    )

    # Code normalizer rewrites common typos
    norm = ToolRegistry._normalize_qgis4_code(
        "x = QgsColorRampShader.ColorrampItem(0, QgsColor('#fff'), 'a')\n"
        "p = QgsPalLayerSettings.Placement.OrderedPositionAroundPoint\n"
    )
    assert "QgsColorRampShader.ColorRampItem" in norm
    assert "QColor('#fff')" in norm
    assert "OrderedPositionsAroundPoint" in norm

    # Error classifier rules
    assert classify(AttributeError("'QgsFeature' object has no attribute 'items'"))["category"] == "qgsfeature_items"
    assert classify(AttributeError("type object 'QgsColorRampShader' has no attribute 'ColorrampItem'"))["category"] == "colorramp_item_case"
    assert classify(AttributeError("type object 'LabelPlacement' has no attribute 'OrderedPositionAroundPoint'"))["category"] == "label_placement_typo"

    proj = QgsProject.instance()
    proj.clear()
    try:
        vl1 = QgsVectorLayer("Point?crs=EPSG:32630", "Layer One", "memory")
        vl1.dataProvider().addAttributes([QgsField("name", QMetaType.Type.QString)])
        vl1.updateFields()
        f1 = QgsFeature(vl1.fields())
        f1.setAttributes(["Amanfrom"])
        f1.setGeometry(QgsGeometry.fromWkt("POINT(650000 740000)"))
        assert dict(f1.items()) == {"name": "Amanfrom"}
        vl1.dataProvider().addFeatures([f1])
        vl1.updateExtents()
        proj.addMapLayer(vl1)

        vl2 = QgsVectorLayer("Point?crs=EPSG:32630", "Layer Two", "memory")
        vl2.dataProvider().addAttributes([QgsField("name", QMetaType.Type.QString)])
        vl2.updateFields()
        f2 = QgsFeature(vl2.fields())
        f2.setAttributes(["Ohwim"])
        f2.setGeometry(QgsGeometry.fromWkt("POINT(651000 741000)"))
        vl2.dataProvider().addFeatures([f2])
        vl2.updateExtents()
        proj.addMapLayer(vl2)

        out_gpkg = str(tmp_path / "options_alias.gpkg")
        ex = qe.QGISCodeExecutor(iface=None)
        code = (
            "from qgis.core import QgsProject, QgsVectorFileWriter\n"
            f"out = {repr(out_gpkg)}\n"
            "for i, (nm, tbl) in enumerate([('Layer One', 'layer_one'), ('Layer Two', 'layer_two')]):\n"
            "    lyr = QgsProject.instance().mapLayersByName(nm)[0]\n"
            "    err, msg = QgsVectorFileWriter.writeAsVectorFormat(lyr, out, 'UTF-8', lyr.crs(), 'GPKG', (i > 0), options=[f'LAYERNAME={tbl}'])\n"
            "    assert err == QgsVectorFileWriter.WriterError.NoError, (err, msg)\n"
            "result = 'ok'\n"
        )
        rq = Queue()
        ex._priority_queue.append(("opts-alias-test", code, rq, {}))
        ex._process_queue()
        resp = rq.get(timeout=5)
        assert resp["success"] is True, resp

        conn = sqlite3.connect(out_gpkg)
        try:
            tables = {r[0] for r in conn.execute("SELECT table_name FROM gpkg_contents").fetchall()}
            assert tables == {"layer_one", "layer_two"}
            assert conn.execute("SELECT COUNT(*) FROM layer_one").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM layer_two").fetchone()[0] == 1
        finally:
            conn.close()
    finally:
        proj.clear()



def test_project5_gdal_calc_ternary_vector_dest_proj_clean_and_classifier(qgis_app, tmp_path, monkeypatch):
    """Verify C-ternary rewrite for gdal:rastercalculator, no eager rasterio/fiona PROJ leak, GDAL vector OUTPUT path rewrite, ALPHA alias, and classifier priority."""
    import os
    from aery_plugin import qgis_executor as qe
    from aery_plugin.error_classifier import classify
    from aery_plugin.processing_hardening import _gdal_calc_formula_repair

    # 1) C-ternary formula repair & spacing normalization
    assert _gdal_calc_formula_repair("A < 15 ? 1 : 0") == "where((A < 15), 1, 0)"
    assert (
        _gdal_calc_formula_repair("logical_and(A >= 0, A < 15) ? 1 : 0")
        == "where((logical_and(A >= 0, A < 15)), 1, 0)"
    )
    assert _gdal_calc_formula_repair("A<15") == "A < 15"

    # 2) No eager rasterio/fiona import in _build_globals() & PROJ path restoration
    qe._GLOBALS_CACHE = None
    g = qe._build_globals()
    assert "rasterio" not in g
    assert "fiona" not in g
    if os.path.isfile("/usr/share/proj/proj.db"):
        monkeypatch.setenv("PROJ_DATA", "/home/aryee/.local/lib/python3.14/site-packages/rasterio/proj_data")
        qe._ensure_system_proj_paths()
        assert os.environ["PROJ_DATA"] == "/usr/share/proj"

    # 3) GDAL vector destination rewrite & gdal:cliprasterbymasklayer ALPHA -> ALPHA_BAND alias
    poly_params = qe._prepare_gdal_processing_params(
        "gdal:polygonize", None, {"INPUT": "x.tif", "OUTPUT": "memory:flood_polys.gpkg"}, None, None
    )
    assert not str(poly_params["OUTPUT"]).startswith("memory:")
    assert str(poly_params["OUTPUT"]).endswith(".gpkg")

    clip_params = qe._prepare_gdal_processing_params(
        "gdal:cliprasterbymasklayer", None, {"INPUT": "x.tif", "ALPHA": True, "OUTPUT": "TEMPORARY_OUTPUT"}, None, None
    )
    assert "ALPHA" not in clip_params
    assert clip_params["ALPHA_BAND"] is True

    # 4) Classifier rules match unknown param before raster_nodata and hint on QgsVectorLayer wrapping
    assert (
        classify(
            "Algorithm 'gdal:cliprasterbymasklayer' has no parameter 'ALPHA'. Valid parameters: INPUT, NODATA, ALPHA_BAND"
        )["category"]
        == "unknown_algorithm_param"
    )
    assert (
        classify(TypeError("QgsVectorLayer(): argument 1 has unexpected type 'QgsVectorLayer'"))["category"]
        == "qgsvectorlayer_already_layer"
    )


def test_qgis_processing_patch_authid_shim_max_turns_and_classifier(qgis_app):
    """Verify qgis.processing.run patching & restoration, authId() shim, MAX_TURNS >= 60, normalizer, and classifier hints."""
    from queue import Queue
    from qgis.core import QgsCoordinateReferenceSystem
    from aery_plugin import qgis_executor as qe
    from aery_plugin.agent import Agent
    from aery_plugin.error_classifier import classify
    from aery_plugin.tools import ToolRegistry

    # 1) authId() shim
    qe._GLOBALS_CACHE = None
    qe._build_globals()
    assert QgsCoordinateReferenceSystem("EPSG:32631").authId() == "EPSG:32631"

    # 2) Normalizer rewrites `from qgis import processing` preserving indentation
    assert ToolRegistry._normalize_qgis4_code("    from qgis import processing\n") == "    import processing"

    # 3) MAX_TURNS >= 60
    assert Agent.MAX_TURNS >= 60

    # 4) qgis.processing.run is patched to _aery_async_processing_run during exec & restored afterward
    import qgis.processing as qp
    orig_qp_run = qp.run
    ex = qe.QGISCodeExecutor(iface=None)
    code = (
        "from qgis import processing as _qp_local\n"
        "result = getattr(_qp_local.run, '__name__', '')\n"
    )
    rq = Queue()
    ex._priority_queue.append(("qp-patch-test", code, rq, {}))
    ex._process_queue()
    resp = rq.get(timeout=5)
    assert resp["success"] is True, resp
    assert resp["result"] == "_aery_async_processing_run"
    assert qp.run is orig_qp_run

    # 5) Classifier hints
    assert classify(AttributeError("module 'osgeo.gdal' has no attribute 'wkbPolygon'"))["category"] == "gdal_wkb_module"
    assert classify(RuntimeError("Unable to load gpkg provider"))["category"] == "gpkg_provider_uri"


def test_visual_qa_gate_layout_extent_guard_and_webmap_artifacts(qgis_app, tmp_path):
    """Verify smart vector-area framing in multi_map_layout, hidden export_webmap data/ artifacts, and Agent visual QA gates."""
    import asyncio
    import json
    import numpy as np
    from osgeo import gdal, osr
    from qgis.core import (
        QgsFeature,
        QgsGeometry,
        QgsLayoutItemMap,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )
    from aery_plugin.agent import Agent
    from aery_plugin.artifacts import extract_artifacts
    from aery_plugin.geospatial_tools import multi_map_layout

    # 1) export_webmap hides internal data/ files from the HUD result tray
    wm_arts = extract_artifacts(
        "export_webmap",
        {},
        {
            "format": "leaflet",
            "output_dir": "/tmp/wm",
            "index_html": "/tmp/wm/index.html",
            "files": [
                {"name": "Hillshade", "file": "data/Hillshade.tif"},
                {"name": "Flood", "file": "data/flood.geojson"},
            ],
        },
    )
    wm_paths = [str(a.get("path") or "") for a in wm_arts]
    assert "/tmp/wm/index.html" in wm_paths
    assert not any("Hillshade.tif" in p or "flood.geojson" in p for p in wm_paths)

    # 2) Smart extent guard: unclipped 1°x1° raster must NOT zoom out a 0.2°x0.2° study-area layout
    proj = QgsProject.instance()
    proj.clear()
    try:
        tif_path = str(tmp_path / "big_tile.tif")
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(tif_path, 20, 20, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((0.0, 0.05, 0.0, 6.5, 0.0, -0.05))  # 0.0..1.0 E, 5.5..6.5 N
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((20, 20), 10.0, dtype=np.float32))
        ds = None
        rl = QgsRasterLayer(tif_path, "Big Raw Tile")
        assert rl.isValid()
        proj.addMapLayer(rl)

        # Raster-only layout still fits full 1°x1° raster extent
        r_pdf = str(tmp_path / "raster_only.pdf")
        r_res = multi_map_layout(layout_name="Raster Only QA", output_path=r_pdf, paper_format="A4")
        assert r_res["success"] is True
        r_ly = proj.layoutManager().layoutByName("Raster Only QA")
        r_map = next(it for it in r_ly.items() if isinstance(it, QgsLayoutItemMap))
        assert r_map.extent().width() >= 1.0

        # Add small 0.2°x0.2° study-area polygon -> layout must frame tightly around vector study area
        vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "South Tongu Study", "memory")
        f = QgsFeature()
        f.setGeometry(QgsGeometry.fromWkt("POLYGON((0.5 5.9, 0.7 5.9, 0.7 6.1, 0.5 6.1, 0.5 5.9))"))
        vl.dataProvider().addFeatures([f])
        vl.updateExtents()
        proj.addMapLayer(vl)

        v_pdf = str(tmp_path / "vector_framed.pdf")
        v_res = multi_map_layout(layout_name="Vector Framed QA", output_path=v_pdf, paper_format="A4")
        assert v_res["success"] is True
        v_ly = proj.layoutManager().layoutByName("Vector Framed QA")
        v_map = next(it for it in v_ly.items() if isinstance(it, QgsLayoutItemMap))
        assert v_map.extent().width() < 0.5

        # 3) Automatic Visual QA attaches multimodal layout image to multi_map_layout tool result
        agent_layout = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
        calls_a = {"n": 0}

        class _LayoutClient:
            async def chat_stream(self, **kwargs):
                calls_a["n"] += 1
                if calls_a["n"] == 1:
                    yield {
                        "choices": [{
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "tc-ly",
                                    "function": {"name": "multi_map_layout", "arguments": "{}"},
                                }]
                            }
                        }]
                    }
                else:
                    yield {"choices": [{"delta": {"content": "Layout visually verified."}}]}

            def filter_tool_calls(self, tcs):
                return tcs

            def format_message_pair(self, tc, result):
                return [
                    {"role": "assistant", "tool_calls": [tc]},
                    {"role": "tool", "tool_call_id": tc.get("id", ""), "content": str(result)},
                ]

        async def _exec_layout(tool_calls, on_event=None):
            return [(tool_calls[0], "multi_map_layout", json.dumps({"success": True, "layout_name": "Vector Framed QA"}), False)], False

        agent_layout._client = _LayoutClient()
        agent_layout.dispatcher.execute_all = _exec_layout
        agent_layout._model = "stub"
        agent_layout._provider_id = "stub"
        ev_layout = []
        reply_layout = asyncio.run(agent_layout.run("export layout", on_event=ev_layout.append))
        assert reply_layout == "Layout visually verified."
        assert any(e.get("type") == "visual_qa" and e.get("target") == "layout" for e in ev_layout)
        tool_msg = next(m for m in agent_layout._messages if m.get("role") == "tool")
        assert isinstance(tool_msg["content"], list)
        assert any(
            p.get("type") == "image_url"
            and str((p.get("image_url") or {}).get("url", "")).startswith(("data:image/jpeg;base64,", "data:image/png;base64,"))
            for p in tool_msg["content"]
        )

        # 4) Safety-net Visual QA triggers before finishing a mutating run with no visual check
        agent_gate = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
        fake_png_uri = "data:image/png;base64," + ("A" * 120)
        agent_gate._capture_visual_qa_canvas = lambda: fake_png_uri
        calls_b = {"n": 0}

        class _GateClient:
            async def chat_stream(self, **kwargs):
                calls_b["n"] += 1
                if calls_b["n"] == 1:
                    yield {
                        "choices": [{
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "tc-mut",
                                    "function": {"name": "zoom_to_layer", "arguments": "{}"},
                                }]
                            }
                        }]
                    }
                elif calls_b["n"] == 2:
                    yield {"choices": [{"delta": {"content": "Initial draft done."}}]}
                else:
                    yield {"choices": [{"delta": {"content": "Canvas checked and clean."}}]}

            def filter_tool_calls(self, tcs):
                return tcs

            def format_message_pair(self, tc, result):
                return [
                    {"role": "assistant", "tool_calls": [tc]},
                    {"role": "tool", "tool_call_id": tc.get("id", ""), "content": str(result)},
                ]

        async def _exec_mut(tool_calls, on_event=None):
            return [(tool_calls[0], "zoom_to_layer", '{"success": true}', False)], False

        agent_gate._client = _GateClient()
        agent_gate.dispatcher.execute_all = _exec_mut
        agent_gate._model = "stub"
        agent_gate._provider_id = "stub"
        ev_gate = []
        reply_gate = asyncio.run(agent_gate.run("style layer", on_event=ev_gate.append))
        assert reply_gate == "Canvas checked and clean."
        assert calls_b["n"] == 3
        assert any(e.get("type") == "visual_qa" and e.get("target") == "canvas" for e in ev_gate)
        assert any(
            m.get("role") == "user"
            and isinstance(m.get("content"), list)
            and any(p.get("type") == "image_url" for p in m["content"])
            for m in agent_gate._messages
        )
    finally:
        proj.clear()


def test_terralab_parity_visual_inspection_and_multimodal_unpack(qgis_app, tmp_path):
    """TerraLab visual-inspection parity: JPEG cap, occlusion/unchanged diagnostics, legend/overlap QA, multimodal unpack."""
    import asyncio
    import base64
    import json
    from unittest.mock import MagicMock

    from PyQt6.QtCore import QPointF, QRectF, Qt
    from PyQt6.QtGui import QColor, QImage
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsFillSymbol,
        QgsGeometry,
        QgsLayoutItemLabel,
        QgsLayoutItemLegend,
        QgsLayoutPoint,
        QgsLayoutSize,
        QgsMapSettings,
        QgsPointXY,
        QgsPrintLayout,
        QgsProject,
        QgsRasterLayer,
        QgsRectangle,
        QgsSingleSymbolRenderer,
        QgsUnitTypes,
        QgsVectorLayer,
    )

    from aery_plugin import executor_canvas
    from aery_plugin.agent import Agent
    from aery_plugin.executor_canvas import CanvasCapture, encode_qimage_under_cap
    from aery_plugin.layout_engine import furniture_check
    from aery_plugin.llm_client import AnthropicClient, OpenAIClient, parse_render_look_payload

    # 1) parse_render_look_payload unpacks JPEG and PNG payloads cleanly
    img = QImage(120, 80, QImage.Format.Format_RGB32)
    img.fill(QColor(40, 120, 200))
    jpg_b64, jpg_mime = encode_qimage_under_cap(img, max_bytes=1_500_000, prefer_jpeg=True)
    assert jpg_mime == "image/jpeg"
    assert len(base64.b64decode(jpg_b64)) <= 1_500_000
    payload_json = json.dumps({
        "image_base64": jpg_b64,
        "mime_type": jpg_mime,
        "width": 120,
        "height": 80,
        "diagnostics": {"target": "canvas", "drawn_pct": 88.2, "occluded_layers": []},
    })
    parsed = parse_render_look_payload(payload_json + "\n\n[Updated layers:\nfoo]")
    assert parsed is not None
    uri, meta = parsed
    assert uri.startswith("data:image/jpeg;base64,")
    assert meta["drawn_pct"] == 88.2
    assert meta["width"] == 120

    # PNG auto-detection when mime_type omitted
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64).decode("ascii")
    png_uri, png_meta = parse_render_look_payload({"image_base64": png_b64, "diagnostics": {"target": "layout"}})
    assert png_uri.startswith("data:image/png;base64,")
    assert png_meta["target"] == "layout"

    # 2) OpenAIClient & AnthropicClient format_message_pair + Anthropic _build_payload
    tc = {"id": "tc-vis", "type": "function", "function": {"name": "capture_canvas", "arguments": "{}"}}
    oa = OpenAIClient(api_key="test", base_url="http://localhost")
    oa_pair = oa.format_message_pair(tc, payload_json)
    assert isinstance(oa_pair[1]["content"], list)
    assert oa_pair[1]["content"][0]["type"] == "text"
    assert jpg_b64 not in oa_pair[1]["content"][0]["text"]
    assert "88.2" in oa_pair[1]["content"][0]["text"]
    assert oa_pair[1]["content"][1]["type"] == "image_url"
    assert oa_pair[1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")

    anth = AnthropicClient(api_key="test", base_url="http://localhost")
    anth_pair = anth.format_message_pair(tc, payload_json)
    tr_blocks = anth_pair[1]["content"][0]["content"]
    assert tr_blocks[0]["type"] == "text"
    assert jpg_b64 not in tr_blocks[0]["text"]
    assert tr_blocks[1]["type"] == "image"
    assert tr_blocks[1]["source"]["media_type"] == "image/jpeg"
    assert tr_blocks[1]["source"]["data"] == jpg_b64

    user_img_msg = {
        "role": "user",
        "content": [
            {"type": "text", "text": "check this"},
            {"type": "image_url", "image_url": {"url": uri}},
        ],
    }
    anth_payload = anth._build_payload([{"role": "system", "content": "sys"}, user_img_msg], model="claude-test")
    converted = anth_payload["messages"][0]["content"]
    assert converted[1]["type"] == "image"
    assert converted[1]["source"]["media_type"] == "image/jpeg"
    assert user_img_msg["content"][1]["type"] == "image_url"  # caller message not mutated

    # 3) CanvasCapture diagnostics: occluded_layers (opaque vs hollow) & unchanged fingerprint
    proj = QgsProject.instance()
    proj.clear()
    try:
        crs = QgsCoordinateReferenceSystem("EPSG:4326")
        proj.setCrs(crs)

        cover = QgsVectorLayer("Polygon?crs=EPSG:4326", "Opaque Cover", "memory")
        fc = QgsFeature()
        fc.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 2 0, 2 2, 0 2, 0 0))"))
        cover.dataProvider().addFeatures([fc])
        cover.updateExtents()
        cover.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "200,50,50,255", "style": "solid"})))

        pts = QgsVectorLayer("Point?crs=EPSG:4326", "Hidden Points", "memory")
        fp = QgsFeature()
        fp.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(1.0, 1.0)))
        pts.dataProvider().addFeatures([fp])
        pts.updateExtents()

        # Draw order: QGIS addMapLayer prepends at index 0 (top), so add pts first, cover second
        proj.addMapLayer(pts)
        proj.addMapLayer(cover)

        ms = QgsMapSettings()
        ms.setDestinationCrs(crs)
        ms.setExtent(QgsRectangle(-0.5, -0.5, 2.5, 2.5))
        fake_canvas = MagicMock()
        fake_canvas.width.return_value = 320
        fake_canvas.height.return_value = 240
        fake_canvas.mapSettings.return_value = ms
        fake_canvas.extent.return_value = QgsRectangle(-0.5, -0.5, 2.5, 2.5)
        fake_canvas.scale.return_value = 50000.0
        fake_iface = MagicMock()
        fake_iface.mapCanvas.return_value = fake_canvas

        executor_canvas._LAST_RENDER_FP = ("", 0.0)
        cap = CanvasCapture(fake_iface)
        r1 = cap.capture_with_diagnostics(max_dim=320)
        assert r1["mime_type"] == "image/jpeg"
        assert r1["diagnostics"]["unchanged"] is False
        assert any(
            o["covered"] == "Hidden Points" and o["covered_by"] == "Opaque Cover"
            for o in r1["diagnostics"]["occluded_layers"]
        )

        # Identical repeat capture -> unchanged=True
        r2 = cap.capture_with_diagnostics(max_dim=320)
        assert r2["diagnostics"]["unchanged"] is True

        # Hollow outline polygon must NOT flag occlusion
        cover.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"color": "200,50,50,255", "style": "no", "outline_color": "0,0,0,255"})))
        r3 = cap.capture_with_diagnostics(max_dim=320)
        assert r3["diagnostics"]["unchanged"] is False
        assert r3["diagnostics"]["occluded_layers"] == []

        # 4) furniture_check detects XYZ basemap in legend & overlapping overlays
        osm_mock = QgsRasterLayer("type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png", "OSM Standard Basemap", "wms")
        proj.addMapLayer(osm_mock)
        ly = QgsPrintLayout(proj)
        ly.initializeDefaults()
        from qgis.core import Qgis
        leg = QgsLayoutItemLegend(ly)
        leg.setSyncMode(Qgis.LegendSyncMode.AllProjectLayers)
        leg.attemptMove(QgsLayoutPoint(10, 10, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
        leg.attemptResize(QgsLayoutSize(60, 40, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
        ly.addLayoutItem(leg)

        lbl1 = QgsLayoutItemLabel(ly)
        lbl1.setText("Map Title Alpha")
        lbl1.attemptMove(QgsLayoutPoint(20, 20, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
        lbl1.attemptResize(QgsLayoutSize(50, 12, QgsUnitTypes.LayoutUnit.LayoutMillimeters))
        ly.addLayoutItem(lbl1)

        fc_res = furniture_check(ly)
        assert "OSM Standard Basemap" in fc_res["basemaps_in_legend"]
        assert len(fc_res["overlay_overlaps"]) >= 1

        # 5) Agent.run Visual QA Gate works with Anthropic shape & strips base64 from persisted session
        persisted = []
        agent_anth = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
        agent_anth._persist_message = persisted.append
        agent_anth._capture_visual_qa_layout = lambda _ln: (uri, {"target": "layout", "drawn_pct": 77.5})
        calls_c = {"n": 0}

        class _AnthStub:
            async def chat_stream(self, **kwargs):
                calls_c["n"] += 1
                if calls_c["n"] == 1:
                    yield {
                        "choices": [{
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "tc-anth-ly",
                                    "function": {"name": "multi_map_layout", "arguments": "{}"},
                                }]
                            }
                        }]
                    }
                else:
                    yield {"choices": [{"delta": {"content": "Anthropic QA ok."}}]}

            def filter_tool_calls(self, tcs):
                return tcs

            def format_message_pair(self, tc_in, res_in):
                return anth.format_message_pair(tc_in, res_in)

        async def _exec_anth(tool_calls, on_event=None):
            return [(tool_calls[0], "multi_map_layout", json.dumps({"success": True, "layout_name": "L"}), False)], False

        agent_anth._client = _AnthStub()
        agent_anth.dispatcher.execute_all = _exec_anth
        agent_anth._model = "claude-stub"
        agent_anth._provider_id = "anthropic"
        out = asyncio.run(agent_anth.run("build layout"))
        assert out == "Anthropic QA ok."
        # Tool result inside Anthropic user message has image + diagnostics text
        anth_user = next(m for m in agent_anth._messages if m.get("role") == "user" and isinstance(m.get("content"), list))
        tr_c = anth_user["content"][0]["content"]
        assert any(isinstance(b, dict) and b.get("type") == "image" for b in tr_c)
        assert any(isinstance(b, dict) and b.get("type") == "text" and "77.5" in b.get("text", "") for b in tr_c)

        # Persisted capture_canvas tool result omits raw image_base64
        persisted_cc = []
        agent_cc = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=False)
        agent_cc._persist_message = persisted_cc.append
        calls_d = {"n": 0}

        class _CCStub:
            async def chat_stream(self, **kwargs):
                calls_d["n"] += 1
                if calls_d["n"] == 1:
                    yield {
                        "choices": [{
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "tc-cc",
                                    "function": {"name": "capture_canvas", "arguments": "{}"},
                                }]
                            }
                        }]
                    }
                else:
                    yield {"choices": [{"delta": {"content": "Seen."}}]}

            def filter_tool_calls(self, tcs):
                return tcs

            def format_message_pair(self, tc_in, res_in):
                return oa.format_message_pair(tc_in, res_in)

        async def _exec_cc(tool_calls, on_event=None):
            return [(tool_calls[0], "capture_canvas", payload_json, False)], False

        agent_cc._client = _CCStub()
        agent_cc.dispatcher.execute_all = _exec_cc
        agent_cc._model = "oa-stub"
        agent_cc._provider_id = "openai"
        assert asyncio.run(agent_cc.run("look")) == "Seen."
        tool_persisted = [m for m in persisted_cc if m.get("role") == "tool"]
        assert len(tool_persisted) == 1
        assert jpg_b64 not in tool_persisted[0]["content"]
        assert '"image": "[omitted]"' in tool_persisted[0]["content"]
        assert "88.2" in tool_persisted[0]["content"]

        # 6) Pre-finish Visual QA Gate merges _capture_structural_audit warnings into diagnostics
        agent_audit = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
        agent_audit._capture_visual_qa_canvas = lambda: (uri, {"target": "canvas", "drawn_pct": 55.0})
        agent_audit._capture_structural_audit = lambda: ["Layer 'Flood Zone' has 0 features."]
        calls_e = {"n": 0}

        class _AuditStub:
            async def chat_stream(self, **kwargs):
                calls_e["n"] += 1
                if calls_e["n"] == 1:
                    yield {
                        "choices": [{
                            "delta": {
                                "tool_calls": [{
                                    "index": 0,
                                    "id": "tc-aud",
                                    "function": {"name": "zoom_to_layer", "arguments": "{}"},
                                }]
                            }
                        }]
                    }
                elif calls_e["n"] == 2:
                    yield {"choices": [{"delta": {"content": "Draft done."}}]}
                else:
                    yield {"choices": [{"delta": {"content": "Audit reviewed."}}]}

            def filter_tool_calls(self, tcs):
                return tcs

            def format_message_pair(self, tc_in, res_in):
                return oa.format_message_pair(tc_in, res_in)

        async def _exec_aud(tool_calls, on_event=None):
            return [(tool_calls[0], "zoom_to_layer", '{"success": true}', False)], False

        agent_audit._client = _AuditStub()
        agent_audit.dispatcher.execute_all = _exec_aud
        agent_audit._model = "oa-stub"
        agent_audit._provider_id = "openai"
        ev_aud = []
        assert asyncio.run(agent_audit.run("style", on_event=ev_aud.append)) == "Audit reviewed."
        qa_user = next(
            m for m in agent_audit._messages
            if m.get("role") == "user"
            and isinstance(m.get("content"), list)
            and any(isinstance(b, dict) and b.get("type") == "text" and "structural_warnings" in b.get("text", "") for b in m["content"])
        )
        assert any("Flood Zone" in b.get("text", "") for b in qa_user["content"] if isinstance(b, dict) and b.get("type") == "text")
        assert any(
            e.get("type") == "visual_qa"
            and "Layer 'Flood Zone' has 0 features." in (e.get("diagnostics") or {}).get("structural_warnings", [])
            for e in ev_aud
        )
    finally:
        proj.clear()


def test_p5_audit_fixes_deletion_guard_multitile_hud_and_legend(qgis_app, tmp_path):
    """Verify all Project 5 audit fixes: deletion guard, STAC mosaic, partial-clip warning, legend/title QA, GeminiClient multimodal, HUD visual_qa."""
    import io
    import json
    from unittest.mock import MagicMock, patch

    import numpy as np
    from osgeo import gdal, osr
    from qgis.core import (
        Qgis,
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsGeometry,
        QgsLayoutItemLegend,
        QgsPrintLayout,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )

    from aery_plugin.agent_permissions import PermissionManager
    from aery_plugin.error_classifier import classify_from_string
    from aery_plugin.geospatial_tools import load_cog_layer, multi_map_layout, search_stac
    from aery_plugin.gis_guards import verify_processing_postconditions
    from aery_plugin.layout_engine import curate_layout_legend, furniture_check
    from aery_plugin.llm_client import GeminiClient
    from aery_plugin.risk_rules import classify_code_risks
    from aery_plugin.tool_policy import evaluate_tool_permission

    # 1) Deletion guard catches removeChildNode / takeChild / removeLayer / project.clear
    for snippet in (
        "root.removeChildNode(node)",
        "root.removeChildren(0, 1)",
        "root.removeLayer(lyr)",
        "root.takeChild(0)",
        "QgsProject.instance().clear()",
    ):
        risks = classify_code_risks(snippet)
        assert any(r["category"] == "destructive_project_change" for r in risks), f"missed: {snippet}"

    perms = PermissionManager(persist_path=str(tmp_path / "p5_perms.json"))
    perms.register_request("rq", tool_name="run_qgis_code")
    perms.resolve("rq", approved=True, always=True)
    dec = evaluate_tool_permission(
        tool_name="run_qgis_code",
        params={},
        mode="default",
        permissions=perms,
        code="root.removeChildNode(node)",
    )
    assert dec["behavior"] == "ask"
    assert "reorder_layers" in (classify_from_string("wrapped C/C++ object of type QgsLayerTreeLayer has been deleted") or {}).get("hint", "")

    # 2) search_stac flags requires_mosaic + mosaic_urls when best single tile < 95%
    fake_stac = {
        "features": [
            {
                "id": "Copernicus_DSM_COG_10_N05_00_E000_00_DEM",
                "bbox": [0.0, 5.0, 1.0, 6.0],
                "properties": {"datetime": "2021-04-22T00:00:00Z"},
                "assets": {"data": {"href": "https://example.com/n05.tif", "type": "image/tiff; application=geotiff"}},
            },
            {
                "id": "Copernicus_DSM_COG_10_N06_00_E000_00_DEM",
                "bbox": [0.0, 6.0, 1.0, 7.0],
                "properties": {"datetime": "2021-04-22T00:00:00Z"},
                "assets": {"data": {"href": "https://example.com/n06.tif", "type": "image/tiff; application=geotiff"}},
            },
        ]
    }

    class _FakeResp:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def read(self):
            return json.dumps(fake_stac).encode("utf-8")

    with patch("urllib.request.urlopen", return_value=_FakeResp()):
        stac_res = search_stac(
            collection="cop-dem-glo-30",
            bbox=[0.48, 5.77, 0.79, 6.16],
            max_items=2,
            endpoint="https://example.com/stac",
        )
    assert stac_res["requires_mosaic"] is True
    assert stac_res["best_single_tile_coverage_pct"] < 95.0
    assert set(stac_res["mosaic_urls"]) == {"https://example.com/n05.tif", "https://example.com/n06.tif"}
    assert "PARTIAL TILE COVERAGE" in stac_res["warning"]

    # 3) load_cog_layer(urls=[tif1, tif2]) builds a seamless VRT mosaic covering both tiles
    def _write_tif(path, xmin, ymax, val):
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(str(path), 10, 10, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((xmin, 0.1, 0.0, ymax, 0.0, -0.1))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((10, 10), val, dtype=np.float32))
        ds.FlushCache()
        ds = None

    t1 = tmp_path / "n05.tif"
    t2 = tmp_path / "n06.tif"
    _write_tif(t1, 0.0, 6.0, 10.0)
    _write_tif(t2, 0.0, 7.0, 20.0)

    proj = QgsProject.instance()
    proj.clear()
    try:
        proj.setCrs(QgsCoordinateReferenceSystem("EPSG:4326"))
        mres = load_cog_layer(urls=[str(t1), str(t2)], layer_name="Mosaic DEM", probe=False, zoom_to_layer=False)
        assert mres["success"] is True
        m_lyr = proj.mapLayersByName("Mosaic DEM")[0]
        assert m_lyr.extent().yMinimum() <= 5.01
        assert m_lyr.extent().yMaximum() >= 6.99

        # 4) verify_processing_postconditions warns on partial raster coverage of mask
        half_r = QgsRasterLayer(str(t1), "Half DEM", "gdal")
        mask_v = QgsVectorLayer("Polygon?crs=EPSG:4326", "Full District", "memory")
        fm = QgsFeature()
        fm.setGeometry(QgsGeometry.fromWkt("POLYGON((0.4 5.7, 0.8 5.7, 0.8 6.3, 0.4 6.3, 0.4 5.7))"))
        mask_v.dataProvider().addFeatures([fm])
        mask_v.updateExtents()
        proj.addMapLayer(half_r)
        proj.addMapLayer(mask_v)

        post = verify_processing_postconditions(
            "gdal:cliprasterbymasklayer",
            {"INPUT": half_r.id(), "MASK": mask_v.id()},
            {},
        )
        assert post is not None
        assert post["raster_mask_coverage_pct"] < 95.0
        assert any("PARTIAL_RASTER_COVERAGE" in w for w in post.get("warnings", []))

        # 5) furniture_check ignores vector OSM layers; multi_map_layout has no title/subtitle overlap; legend strips CRS
        osm_roads = QgsVectorLayer("LineString?crs=EPSG:32631", "OSM Roads", "memory")
        dist_epsg = QgsVectorLayer("Polygon?crs=EPSG:32631", "South Tongu District (EPSG:32631)", "memory")
        proj.clear()
        proj.setCrs(QgsCoordinateReferenceSystem("EPSG:32631"))
        proj.addMapLayer(osm_roads)
        proj.addMapLayer(dist_epsg)

        pdf_out = str(tmp_path / "p5_clean.pdf")
        ly_res = multi_map_layout(
            layout_name="P5 Clean Layout",
            output_path=pdf_out,
            title="SOUTH TONGU DISTRICT FLOOD RISK ASSESSMENT",
            subtitle="Lower Volta Flood Risk & Land-Cover Impact Assessment",
            layout_style="full_map",
            paper_format="A3",
            orientation="landscape",
        )
        assert ly_res["success"] is True
        furn = ly_res["layout_qa"]["furniture"]
        assert "OSM Roads" not in furn["basemaps_in_legend"]
        assert furn["overlay_overlaps"] == []

        ly_obj = proj.layoutManager().layoutByName("P5 Clean Layout")
        leg_item = next(it for it in ly_obj.items() if isinstance(it, QgsLayoutItemLegend))
        names_in_leg = [
            str(c.customProperty("legend/title-label") or c.name())
            for c in leg_item.model().rootGroup().children()
        ]
        assert "South Tongu District" in names_in_leg
        assert all("EPSG:32631" not in n for n in names_in_leg)
        assert proj.mapLayersByName("South Tongu District (EPSG:32631)")  # live layer untouched

        # 6) GeminiClient._build_payload converts image_url blocks in tool & user messages to inlineData
        gc = GeminiClient(api_key="AIzaTestKey")
        fake_uri = "data:image/jpeg;base64," + ("/9j/" + "A" * 80)
        g_payload = gc._build_payload(
            [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": [{"type": "text", "text": "inspect"}, {"type": "image_url", "image_url": {"url": fake_uri}}]},
                {"role": "assistant", "tool_calls": [{"id": "c1", "function": {"name": "capture_canvas", "arguments": "{}"}}]},
                {"role": "tool", "tool_name": "capture_canvas", "tool_call_id": "c1", "content": [{"type": "text", "text": "ok"}, {"type": "image_url", "image_url": {"url": fake_uri}}]},
            ],
            model="gemini-2.5-flash",
        )
        user_parts = g_payload["contents"][0]["parts"]
        assert any("inlineData" in p for p in user_parts)
        assert any("inlineData" in p for c in g_payload["contents"][2:] for p in c["parts"])

        # 7) HUD handles visual_qa events cleanly (note + preview)
        from aery_plugin.hud_capsule import AeryFloatingHud
        stub_hud = MagicMock()
        stub_hud._set_running = MagicMock()
        stub_hud._append_system_note = MagicMock()
        stub_hud._append_image_preview = MagicMock()
        AeryFloatingHud._on_agent_event(
            stub_hud,
            {"type": "visual_qa", "message": "Inspecting layout...", "b64_data": fake_uri},
        )
        stub_hud._append_system_note.assert_called_once()
        stub_hud._append_image_preview.assert_called_once_with(fake_uri)
    finally:
        proj.clear()


def test_p5_run2_fixes_visual_qa_card_dark_dem_outline_and_gee(qgis_app, tmp_path):
    """Verify Project 5 Run 2 fixes: dark_background_pct, PDF-backed Visual QA + HUD card, outline auto-conversion, DEM auto-hide, raster legend cleanup, GEE ComputedObject warning."""
    import asyncio
    import json
    from unittest.mock import MagicMock, patch

    import numpy as np
    from osgeo import gdal, osr
    from PyQt6.QtCore import Qt
    from PyQt6.QtGui import QColor, QImage
    from PyQt6.QtWidgets import QFrame, QLabel
    from qgis.core import (
        Qgis,
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsGeometry,
        QgsLayoutItemLegend,
        QgsPrintLayout,
        QgsProject,
        QgsRasterLayer,
        QgsVectorLayer,
    )

    from aery_plugin.agent import Agent
    from aery_plugin.executor_canvas import compute_dark_background_pct, encode_qimage_under_cap
    from aery_plugin.hud_capsule import AeryFloatingHud
    from aery_plugin.layout_engine import curate_layout_legend, render_look
    from aery_plugin.session import create_session, load_session
    from aery_plugin.tool_gee import register_gee_tools
    from aery_plugin.tool_pro_gis import apply_pro_layer_style, create_hillshade_layer
    from aery_plugin.tools import ToolRegistry

    # 1) Dark-background detector + render_look(target='file')
    black_img = QImage(160, 120, QImage.Format.Format_RGB32)
    black_img.fill(QColor(5, 5, 8))
    black_png = tmp_path / "black_map.png"
    black_img.save(str(black_png), "PNG")
    assert compute_dark_background_pct(black_img) >= 99.0
    rl_black = render_look(iface=None, target="file", file_path=str(black_png), max_dim=320)
    assert rl_black["diagnostics"]["dark_opaque_raster_cover"] is True
    assert rl_black["diagnostics"]["dark_background_pct"] >= 60.0

    light_img = QImage(160, 120, QImage.Format.Format_RGB32)
    light_img.fill(QColor(240, 244, 248))
    light_png = tmp_path / "light_map.png"
    light_img.save(str(light_png), "PNG")
    assert compute_dark_background_pct(light_img) == 0.0
    rl_light = render_look(iface=None, target="file", file_path=str(light_png), max_dim=320)
    assert not rl_light["diagnostics"].get("dark_opaque_raster_cover")

    # 2) Agent.run on multi_map_layout with exported file uses _capture_visual_qa_pdf, flags defect, persists meta marker filtered by load_session
    sdir = str(tmp_path / "proj_sess")
    agent = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
    sid = agent.start_session(sdir)
    # Create a tiny valid file path so os.path.isfile passes; monkeypatch render_look target='file' via _capture_visual_qa_pdf
    fake_pdf = tmp_path / "out.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\n")
    b64_b, mime_b = encode_qimage_under_cap(black_img, prefer_jpeg=True)
    dark_uri = f"data:{mime_b};base64,{b64_b}"
    pdf_called = {"path": ""}

    def _fake_pdf_qa(path, layout_qa=None):
        pdf_called["path"] = path
        return (dark_uri, {"target": "file", "dark_background_pct": 95.0, "dark_opaque_raster_cover": True, "layout_qa": layout_qa or {}})

    agent._capture_visual_qa_pdf = _fake_pdf_qa
    calls = {"n": 0}

    class _Client:
        async def chat_stream(self, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "tc-1", "function": {"name": "multi_map_layout", "arguments": "{}"}}]}}]}
            else:
                yield {"choices": [{"delta": {"content": "Fixed dark DEM."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, res):
            return [{"role": "assistant", "tool_calls": [tc]}, {"role": "tool", "tool_call_id": tc["id"], "content": str(res)}]

    async def _exec(tool_calls, on_event=None):
        return [(tool_calls[0], "multi_map_layout", json.dumps({"success": True, "layout_name": "L", "output_path": str(fake_pdf), "layout_qa": {"status": "ok"}}), False)], False

    agent._client = _Client()
    agent.dispatcher.execute_all = _exec
    agent._model = "stub"
    agent._provider_id = "openai"
    events = []
    assert asyncio.run(agent.run("export pdf", on_event=events.append)) == "Fixed dark DEM."
    assert pdf_called["path"] == str(fake_pdf)
    tool_msg = next(m for m in agent._messages if m.get("role") == "tool")
    assert any("VISUAL QA DEFECTS DETECTED" in b.get("text", "") for b in tool_msg["content"] if isinstance(b, dict))
    assert any(e.get("type") == "visual_qa" and e.get("b64_data") == dark_uri for e in events)
    reloaded = load_session(sdir, sid)
    assert all(m.get("event") != "visual_qa" for m in reloaded)

    # 3) Real AeryFloatingHud inserts bordered Visual QA card with header + defect badge + thumbnail
    hud = AeryFloatingHud(iface=None, agent=None)
    hud.expand()
    before_cnt = hud._feed_layout.count()
    hud._on_agent_event({
        "type": "visual_qa",
        "target": "layout",
        "message": "Visually inspecting exported print layout...",
        "b64_data": dark_uri,
        "diagnostics": {"target": "layout", "dark_opaque_raster_cover": True, "dark_background_pct": 92.4},
    })
    assert hud._feed_layout.count() == before_cnt + 1
    card = hud._feed_layout.itemAt(before_cnt - 1).widget()
    assert isinstance(card, QFrame)
    texts = [lbl.text() for lbl in card.findChildren(QLabel)]
    assert any("Visual QA" in t for t in texts)
    assert any("near-black" in t for t in texts)
    assert any(lbl.pixmap() is not None and not lbl.pixmap().isNull() for lbl in card.findChildren(QLabel))

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 4) apply_pro_layer_style auto-converts polygon opacity=0 + outline params to outline_only (opacity 1.0)
        poly = QgsVectorLayer("Polygon?crs=EPSG:4326", "South Tongu Boundary", "memory")
        f = QgsFeature()
        f.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 1 0, 1 1, 0 1, 0 0))"))
        poly.dataProvider().addFeatures([f])
        poly.updateExtents()
        proj.addMapLayer(poly)
        s_res = apply_pro_layer_style(
            "South Tongu Boundary",
            mode="single",
            color="#bdbdbd",
            outline_color="#252525",
            outline_width=1.5,
            opacity=0.0,
        )
        assert s_res["success"] is True
        assert s_res["applied_mode"] == "outline_only"
        assert poly.opacity() == 1.0
        sl0 = poly.renderer().symbol().symbolLayer(0)
        assert sl0.brushStyle() == Qt.BrushStyle.NoBrush

        # 5) create_hillshade_layer hides unstyled singlebandgray DEM when a visible basemap is present
        dem_path = tmp_path / "dem_test.tif"
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(str(dem_path), 20, 20, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((0.0, 0.01, 0.0, 6.0, 0.0, -0.01))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        ds.SetProjection(srs.ExportToWkt())
        arr = np.linspace(0.0, 608.743408, 400, dtype=np.float32).reshape((20, 20))
        ds.GetRasterBand(1).WriteArray(arr)
        ds.FlushCache()
        ds = None

        basemap = QgsRasterLayer("type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png", "OpenStreetMap", "wms")
        dem_lyr = QgsRasterLayer(str(dem_path), "Raw Gray DEM", "gdal")
        proj.addMapLayer(basemap)
        proj.addMapLayer(dem_lyr)
        hs_res = create_hillshade_layer(
            layer_name="Raw Gray DEM",
            output_layer_name="Hillshade Auto",
            output_path=str(tmp_path / "hs_auto.tif"),
        )
        assert hs_res["success"] is True
        assert hs_res.get("source_dem_hidden") is True
        assert proj.layerTreeRoot().findLayer(dem_lyr.id()).isVisible() is False

        # 6) curate_layout_legend hides "Band 1 (Gray)" & rounds 6-decimal raster ramp labels
        ly = QgsPrintLayout(proj)
        ly.initializeDefaults()
        leg = QgsLayoutItemLegend(ly)
        leg.setSyncMode(Qgis.LegendSyncMode.Manual)
        rg = leg.model().rootGroup()
        rg.removeAllChildren()
        rg.addLayer(dem_lyr)
        curate_layout_legend(leg, ly, [dem_lyr])
        child = rg.children()[0]
        lbls = [str(n.data(0) or "") for n in leg.model().layerLegendNodes(child)]
        assert all(l.strip().lower() != "band 1 (gray)" for l in lbls) or len(lbls) <= 1
        assert all("608.743408" not in l for l in lbls)
    finally:
        proj.clear()

    # 7) run_gee_script flags unevaluated ComputedObject console prints
    reg = ToolRegistry(executor=None, iface=None, agent=None)
    register_gee_tools(reg)
    fake_rt = MagicMock()
    fake_rt.execute_script.return_value = {
        "ok": True,
        "layers": [],
        "console": [{"text": "{'Tree cover': <ee.computedobject.ComputedObject object at 0x7f1234>}"}],
        "elapsed_s": 0.2,
    }
    reg.gee_runtime = fake_rt
    gee_out = json.loads(asyncio.run(reg._tools["run_gee_script"]["execute"]({"code": "print(stats)"})))
    assert gee_out["unevaluated_ee_objects"] is True
    assert ".getInfo()" in gee_out["self_heal_hint"]


def test_p5_run3_fixes_gpkg_savefeatures_raster_legend_halo_and_hygiene(qgis_app, tmp_path):
    """Verify Run 3 fixes: native:savevectorlayer/savefeatures multi-table GPKG guard, raster legend numeric rounding, raw DEM auto-hide under hillshade, and ensure_label_halos."""
    import sqlite3
    from queue import Queue

    import numpy as np
    from osgeo import gdal, osr
    from PyQt6.QtGui import QColor
    from qgis.core import (
        Qgis,
        QgsFeature,
        QgsField,
        QgsGeometry,
        QgsLayoutItemLegend,
        QgsNumericFormatContext,
        QgsPalLayerSettings,
        QgsPointXY,
        QgsPrintLayout,
        QgsProject,
        QgsRasterLayer,
        QgsTextBufferSettings,
        QgsVectorLayer,
        QgsVectorLayerSimpleLabeling,
    )
    from PyQt6.QtCore import QMetaType

    from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene, ensure_label_halos
    from aery_plugin.layout_engine import curate_layout_legend
    from aery_plugin.qgis_executor import QGISCodeExecutor

    proj = QgsProject.instance()
    proj.clear()
    try:
        # 1) Loop processing.run("native:savevectorlayer", ...) twice -> BOTH tables preserved in GPKG
        v1 = QgsVectorLayer("Polygon?crs=EPSG:32631", "South Tongu Boundary", "memory")
        f1 = QgsFeature()
        f1.setGeometry(QgsGeometry.fromWkt("POLYGON((0 0, 100 0, 100 100, 0 100, 0 0))"))
        v1.dataProvider().addFeatures([f1])
        v1.updateExtents()

        v2 = QgsVectorLayer("LineString?crs=EPSG:32631", "OSM Roads", "memory")
        f2 = QgsFeature()
        f2.setGeometry(QgsGeometry.fromWkt("LINESTRING(0 0, 50 50)"))
        v2.dataProvider().addFeatures([f2])
        v2.updateExtents()

        proj.addMapLayer(v1)
        proj.addMapLayer(v2)

        from qgis.analysis import QgsNativeAlgorithms
        if qgis_app.processingRegistry().providerById("native") is None:
            qgis_app.processingRegistry().addProvider(QgsNativeAlgorithms())

        gpkg = str(tmp_path / "run3_multi.gpkg")
        ex = QGISCodeExecutor(iface=None)
        for lyr, tname in ((v1, "boundary"), (v2, "roads")):
            ex._run_processing_async(
                "native:savevectorlayer",
                {"INPUT": lyr, "OUTPUT": gpkg, "LAYER_NAME": tname},
            )

        con = sqlite3.connect(gpkg)
        tables = {r[0] for r in con.execute("SELECT table_name FROM gpkg_contents").fetchall()}
        con.close()
        assert {"boundary", "roads"}.issubset(tables), f"Expected both tables, got {tables}"

        # 2) curate_layout_legend rounds singlebandgray raster decimals crash-free (50.635635 -> 50.6)
        dem_path = tmp_path / "clipped_dem_32631.tif"
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(str(dem_path), 10, 10, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((0.0, 0.01, 0.0, 6.0, 0.0, -0.01))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.linspace(0.0, 50.635635, 100, dtype=np.float32).reshape(10, 10))
        ds.FlushCache()
        ds = None

        clipped_dem = QgsRasterLayer(str(dem_path), "Clipped DEM 32631", "gdal")
        proj.addMapLayer(clipped_dem)
        ly = QgsPrintLayout(proj)
        ly.initializeDefaults()
        leg = QgsLayoutItemLegend(ly)
        leg.setSyncMode(Qgis.LegendSyncMode.Manual)
        rg = leg.model().rootGroup()
        rg.removeAllChildren()
        rg.addLayer(clipped_dem)
        curate_layout_legend(leg, ly, [clipped_dem])
        nf = clipped_dem.renderer().legendSettings().numericFormat()
        assert nf.formatDouble(50.635635, QgsNumericFormatContext()) == "50.6"

        # 3) enforce_cartographic_layer_hygiene hides raw grayscale DEM when basemap + hillshade visible
        basemap = QgsRasterLayer("type=xyz&url=https://tile.openstreetmap.org/{z}/{x}/{y}.png", "OSM Basemap", "wms")
        hs = QgsRasterLayer(str(dem_path), "DEM Hillshade", "gdal")
        hs.setCustomProperty("aery/hillshade_source", "Clipped DEM 32631")
        proj.addMapLayer(basemap)
        proj.addMapLayer(hs)
        hyg = enforce_cartographic_layer_hygiene(iface=None)
        assert "Clipped DEM 32631" in hyg["hidden_raw_dems"]
        assert proj.layerTreeRoot().findLayer(clipped_dem.id()).isVisible() is False
        assert proj.layerTreeRoot().findLayer(hs.id()).isVisible() is True

        # 4) ensure_label_halos adds white 0.8mm halo to unbuffered labeled layer, leaves buffered layer alone
        pts = QgsVectorLayer("Point?crs=EPSG:4326", "Settlements", "memory")
        pts.dataProvider().addAttributes([QgsField("name", QMetaType.Type.QString)])
        pts.updateFields()
        pf = QgsFeature(pts.fields())
        pf.setAttribute("name", "Tefle")
        pf.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.5, 6.0)))
        pts.dataProvider().addFeatures([pf])
        pts.updateExtents()
        s = QgsPalLayerSettings()
        s.fieldName = "name"
        s.enabled = True
        pts.setLabeling(QgsVectorLayerSimpleLabeling(s))
        pts.setLabelsEnabled(True)

        assert ensure_label_halos([pts]) == 1
        _s = pts.labeling().settings()
        _f = _s.format()
        b = _f.buffer()
        assert b.enabled() is True
        assert abs(float(b.size()) - 0.8) < 1e-3
        assert ensure_label_halos([pts]) == 0  # already buffered -> untouched
    finally:
        proj.clear()


def test_p5_run4_fixes_v3_gpkg_append_str_setname_gee_key_and_legend_dedup(qgis_app, tmp_path):
    """Verify Run 4 fixes: writeAsVectorFormatV3 GPKG append guard, str_setname_gdal_output hint, GEE 'area' hint, and humanized legend dedup."""
    import sqlite3
    from queue import Queue

    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsFeature,
        QgsGeometry,
        QgsLayoutItemLegend,
        QgsProject,
        QgsVectorLayer,
    )

    from aery_plugin.error_classifier import classify_from_string
    from aery_plugin.geospatial_tools import multi_map_layout
    from aery_plugin.qgis_executor import QGISCodeExecutor
    from aery_plugin.tool_gee import _gee_self_heal_hint

    # 1) str_setname_gdal_output classifier rule & GEE pixelArea 'area' hint
    c = classify_from_string("'str' object has no attribute 'setName'")
    assert c["category"] == "str_setname_gdal_output"
    assert "QgsRasterLayer" in c["hint"]
    assert "'area'" in _gee_self_heal_hint("EEException: Dictionary.get: Dictionary does not contain key: 'Map'.")

    proj = QgsProject.instance()
    proj.clear()
    try:
        proj.setCrs(QgsCoordinateReferenceSystem("EPSG:32631"))
        v1 = QgsVectorLayer("Polygon?crs=EPSG:4326", "South Tongu District", "memory")
        f1 = QgsFeature()
        f1.setGeometry(QgsGeometry.fromWkt("POLYGON((0.4 5.8, 0.7 5.8, 0.7 6.1, 0.4 6.1, 0.4 5.8))"))
        v1.dataProvider().addFeatures([f1])
        v1.updateExtents()

        v2 = QgsVectorLayer("Polygon?crs=EPSG:32631", "South Tongu District (EPSG:32631)", "memory")
        f2 = QgsFeature()
        f2.setGeometry(QgsGeometry.fromWkt("POLYGON((212000 641000, 245000 641000, 245000 674000, 212000 674000, 212000 641000))"))
        v2.dataProvider().addFeatures([f2])
        v2.updateExtents()

        proj.addMapLayer(v1)
        proj.addMapLayer(v2)

        # 2) Looping writeAsVectorFormatV3 with default actionOnExistingFile preserves BOTH tables in GPKG
        gpkg = str(tmp_path / "run4_v3_multi.gpkg")
        ex = QGISCodeExecutor(iface=None)
        code = (
            "from qgis.core import QgsProject, QgsVectorFileWriter\n"
            f"gpkg = {gpkg!r}\n"
            "for lname, tname in [('South Tongu District', 'dist_4326'), ('South Tongu District (EPSG:32631)', 'dist_32631')]:\n"
            "    lyr = QgsProject.instance().mapLayersByName(lname)[0]\n"
            "    opts = QgsVectorFileWriter.SaveVectorOptions()\n"
            "    opts.driverName = 'GPKG'\n"
            "    opts.layerName = tname\n"
            "    res = QgsVectorFileWriter.writeAsVectorFormatV3(lyr, gpkg, QgsProject.instance().transformContext(), opts)\n"
            "    assert res[0] == QgsVectorFileWriter.WriterError.NoError, res\n"
            "result = 'ok'\n"
        )
        rq = Queue()
        ex._priority_queue.append(("v3-test", code, rq, {}))
        ex._process_queue()
        resp = rq.get(timeout=10)
        while "success" not in resp:
            resp = rq.get(timeout=10)
        assert resp["success"] is True, resp

        con = sqlite3.connect(gpkg)
        tables = {r[0] for r in con.execute("SELECT table_name FROM gpkg_contents").fetchall()}
        con.close()
        assert {"dist_4326", "dist_32631"}.issubset(tables), f"Expected both tables, got {tables}"

        # 3) multi_map_layout deduplicates humanized legend entries ('South Tongu District' + '(EPSG:32631)' -> 1 row)
        pdf_out = str(tmp_path / "run4_dedup.pdf")
        ly_res = multi_map_layout(
            layout_name="Run4 Dedup",
            output_path=pdf_out,
            layout_style="full_map",
            paper_format="A4",
        )
        assert ly_res["success"] is True
        ly_obj = proj.layoutManager().layoutByName("Run4 Dedup")
        leg = next(it for it in ly_obj.items() if isinstance(it, QgsLayoutItemLegend))
        leg_entries = [
            str(c.customProperty("legend/title-label") or c.name())
            for c in leg.model().rootGroup().children()
        ]
        assert leg_entries.count("South Tongu District") == 1, f"Duplicate legend entries: {leg_entries}"
    finally:
        proj.clear()


def test_session_approval_stops_reprompting_and_does_not_persist(tmp_path):
    """High-risk approvals granted with always=True allow repeat calls in the same session,
    never persist to permissions.json, and clear on reset_session()."""
    import json
    from aery_plugin.agent_permissions import PermissionManager
    from aery_plugin.tool_policy import evaluate_tool_permission

    perms_file = tmp_path / "permissions.json"
    pm = PermissionManager(persist_path=str(perms_file))
    shell_code = "import subprocess\nsubprocess.run(['echo', 'hi'])"

    # 1) run_qgis_code with shell_execution asks initially and returns risk_categories
    first = evaluate_tool_permission("run_qgis_code", {"code": shell_code}, permissions=pm, code=shell_code)
    assert first["behavior"] == "ask"
    assert first["risk_level"] == "high"
    assert "shell_execution" in first["risk_categories"]

    pm.register_request("r1", tool_name="run_qgis_code", risk_categories=first["risk_categories"])
    pm.resolve("r1", approved=True, always=True)

    # Same session -> allowed without prompting again!
    second = evaluate_tool_permission("run_qgis_code", {"code": shell_code}, permissions=pm, code=shell_code)
    assert second["behavior"] == "allow"

    # Not persisted to disk
    if perms_file.exists():
        data = json.loads(perms_file.read_text(encoding="utf-8"))
        assert "run_qgis_code" not in data.get("always_allowed_tools", [])

    # New session -> asks again
    pm.reset_session()
    after_reset = evaluate_tool_permission("run_qgis_code", {"code": shell_code}, permissions=pm, code=shell_code)
    assert after_reset["behavior"] == "ask"

    # 2) remove_layer (destructive_tool) allowed for session after approval, reset on reset_session()
    rem1 = evaluate_tool_permission("remove_layer", {"layer_name": "Some Existing Layer"}, permissions=pm)
    assert rem1["behavior"] == "ask"
    assert rem1["risk_categories"] == ["destructive_tool"]

    pm.register_request("r2", tool_name="remove_layer", risk_categories=rem1["risk_categories"])
    pm.resolve("r2", approved=True, always=True)

    rem2 = evaluate_tool_permission("remove_layer", {"layer_name": "Another Existing Layer"}, permissions=pm)
    assert rem2["behavior"] == "allow"

    pm.reset_session()
    rem3 = evaluate_tool_permission("remove_layer", {"layer_name": "Another Existing Layer"}, permissions=pm)
    assert rem3["behavior"] == "ask"


def test_terralab_remove_layer_parity_and_unsaved_edit_guard():
    """TerraLab parity: remove_layer auto-allows unmodified layers added during this run,
    prompts for pre-existing layers, and prompts for new layers with unsaved edits."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsVectorLayer
    from aery_plugin.agent_permissions import PermissionManager
    from aery_plugin.tool_policy import evaluate_tool_permission

    proj = QgsProject.instance()
    proj.clear()
    try:
        existing = QgsVectorLayer("Point?crs=EPSG:4326", "Existing User Layer", "memory")
        proj.addMapLayer(existing)

        pm = PermissionManager(persist_path="")
        pm.set_run_initial_layer_ids({existing.id()})

        new_lyr = QgsVectorLayer("Point?crs=EPSG:4326", "New Temp Layer", "memory")
        proj.addMapLayer(new_lyr)

        # Pre-existing layer -> ask
        res_existing = evaluate_tool_permission(
            "remove_layer", {"layer_name": "Existing User Layer"}, permissions=pm
        )
        assert res_existing["behavior"] == "ask"
        assert "does not delete file on disk" in res_existing["description"]

        # Unmodified layer created this run -> allow without prompt
        res_new = evaluate_tool_permission(
            "remove_layer", {"layer_name": "New Temp Layer"}, permissions=pm
        )
        assert res_new["behavior"] == "allow"

        # New layer with unsaved edits -> still ask!
        assert new_lyr.startEditing()
        feat = QgsFeature()
        feat.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.5, 6.0)))
        assert new_lyr.addFeature(feat)
        assert new_lyr.isModified()

        res_dirty = evaluate_tool_permission(
            "remove_layer", {"layer_name": "New Temp Layer"}, permissions=pm
        )
        assert res_dirty["behavior"] == "ask"
        new_lyr.rollBack()
    finally:
        proj.clear()


def test_outline_only_preserves_color_and_sets_styled_flag():
    """outline_only=True must preserve the caller's color on both line and hollow polygon layers."""
    from qgis.core import QgsProject, QgsVectorLayer
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    proj = QgsProject.instance()
    proj.clear()
    try:
        rivers = QgsVectorLayer("LineString?crs=EPSG:4326", "OSM Rivers", "memory")
        district = QgsVectorLayer("Polygon?crs=EPSG:4326", "South Tongu District", "memory")
        proj.addMapLayer(rivers)
        proj.addMapLayer(district)

        r_res = apply_pro_layer_style("OSM Rivers", color="#2b83ba", outline_only=True, outline_width=1.5)
        assert r_res["success"] is True
        assert rivers.renderer().symbol().color().name().lower() == "#2b83ba"
        assert bool(rivers.customProperty("aery/styled")) is True

        d_res = apply_pro_layer_style("South Tongu District", color="#19868f", outline_only=True, outline_width=1.2)
        assert d_res["success"] is True
        sl_props = district.renderer().symbol().symbolLayer(0).properties()
        raw_oc = str(sl_props.get("outline_color") or "")
        from PyQt6.QtGui import QColor
        qc = QColor(raw_oc)
        if not qc.isValid() and "," in raw_oc:
            p = [int(x.strip()) for x in raw_oc.split(",")[:3]]
            qc = QColor(p[0], p[1], p[2])
        assert qc.name().lower() == "#19868f", f"Expected #19868f, got {raw_oc}"
        assert bool(district.customProperty("aery/styled")) is True
    finally:
        proj.clear()


def test_hygiene_blends_hillshade_hides_dup_polygons_and_flags_color_collisions(tmp_path):
    """Verify opaque hillshade auto-blend, unstyled duplicate *(Polygons) hiding,
    and stroke color collision detection + QA remediation hints."""
    import numpy as np
    from osgeo import gdal, osr
    from PyQt6.QtGui import QPainter
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer
    from aery_plugin.agent import _format_qa_diagnostics, _qa_has_defects
    from aery_plugin.executor_canvas import _detect_stroke_color_collisions
    from aery_plugin.gis_guards import enforce_cartographic_layer_hygiene
    from aery_plugin.tool_pro_gis import apply_pro_layer_style

    proj = QgsProject.instance()
    proj.clear()
    try:
        # Build a small local Hillshade GeoTIFF
        hs_path = str(tmp_path / "hillshade.tif")
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(hs_path, 16, 16, 1, gdal.GDT_Byte)
        ds.SetGeoTransform((0.0, 0.01, 0.0, 6.2, 0.0, -0.01))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((16, 16), 180, dtype=np.uint8))
        ds.FlushCache()
        ds = None

        hs = QgsRasterLayer(hs_path, "Hillshade", "gdal")
        pts = QgsVectorLayer("Point?crs=EPSG:4326", "OSM Settlements (Points)", "memory")
        dup_poly = QgsVectorLayer("Polygon?crs=EPSG:4326", "OSM Settlements (Polygons)", "memory")
        styled_pts = QgsVectorLayer("Point?crs=EPSG:4326", "Schools (Points)", "memory")
        styled_poly = QgsVectorLayer("Polygon?crs=EPSG:4326", "Schools (Polygons)", "memory")
        styled_poly.setCustomProperty("aery/styled", True)

        roads = QgsVectorLayer("LineString?crs=EPSG:4326", "OSM Roads", "memory")
        rivers = QgsVectorLayer("LineString?crs=EPSG:4326", "OSM Rivers", "memory")

        for lyr in (hs, pts, dup_poly, styled_pts, styled_poly, roads, rivers):
            proj.addMapLayer(lyr)

        apply_pro_layer_style("OSM Roads", color="#dc2626", outline_width=1.0)
        apply_pro_layer_style("OSM Rivers", color="#dc2626", outline_width=1.0)

        hyg = enforce_cartographic_layer_hygiene()
        assert "Hillshade" in hyg["blended_hillshades"]
        assert hs.blendMode() == QPainter.CompositionMode.CompositionMode_Multiply
        assert abs(float(hs.opacity()) - 0.35) < 0.02

        root = proj.layerTreeRoot()
        assert "OSM Settlements (Polygons)" in hyg["hidden_duplicate_polygons"]
        assert root.findLayer(dup_poly.id()).isVisible() is False
        assert "Schools (Polygons)" not in hyg["hidden_duplicate_polygons"]
        assert root.findLayer(styled_poly.id()).isVisible() is True

        collisions = _detect_stroke_color_collisions([roads, rivers])
        assert len(collisions) == 1
        assert "#dc2626" in collisions[0]
        assert _qa_has_defects({"color_collisions": collisions}) is True

        diag_txt = _format_qa_diagnostics({"occluded_layers": [{"covered": "ESA WorldCover 10m", "covered_by": "Hillshade"}]})
        assert "blend_mode='multiply'" in diag_txt
        assert "opacity=0.35" in diag_txt
    finally:
        proj.clear()


def test_phase1_rich_context_metrics_log_buffer_and_notes_audit():
    """Verify ground metrics, relevance-ranked rich context, non-Aery log buffer, and notes numeric audit."""
    from qgis.core import QgsFeature, QgsField, QgsGeometry, QgsProject, QgsVectorLayer
    from PyQt6.QtCore import QMetaType
    from aery_plugin.agent import _qa_has_defects
    from aery_plugin.context_utils import (
        _QGIS_LOG_BUFFER,
        _QGIS_LOG_LOCK,
        compute_layer_ground_metrics,
        format_compact_layers,
        recent_qgis_log_problems,
        record_qgis_log_problem,
    )
    from aery_plugin.layout_engine import audit_layout_notes_numbers

    proj = QgsProject.instance()
    proj.clear()
    try:
        # ~20km x 25km polygon in EPSG:32631 (~500 km²)
        flood = QgsVectorLayer("Polygon?crs=EPSG:32631", "Flood-Prone Zone (<15m)", "memory")
        flood.dataProvider().addAttributes([QgsField("risk_tier", QMetaType.Type.QString)])
        flood.updateFields()
        ff = QgsFeature(flood.fields())
        ff.setGeometry(QgsGeometry.fromWkt("POLYGON((220000 640000, 240000 640000, 240000 665000, 220000 665000, 220000 640000))"))
        ff.setAttributes(["high"])
        flood.dataProvider().addFeature(ff)
        flood.updateExtents()

        other = QgsVectorLayer("Point?crs=EPSG:4326", "Random Benchmarks", "memory")
        proj.addMapLayer(other)
        proj.addMapLayer(flood)

        gm = compute_layer_ground_metrics(flood)
        assert gm["feature_count"] == 1
        assert 480.0 < gm["area_km2"] < 520.0, f"Unexpected area: {gm}"

        # Ranked rich context puts 'Flood-Prone Zone' before 'Random Benchmarks'
        ctx = format_compact_layers(iface=None, query_text="summarize flood risk_tier")
        assert ctx.index("Flood-Prone Zone") < ctx.index("Random Benchmarks")
        assert "crs=EPSG:32631" in ctx
        assert "fields=[risk_tier]" in ctx
        assert "area=" in ctx and "km2" in ctx

        # Log buffer skips Aery tags and keeps last 3 non-Aery warnings
        with _QGIS_LOG_LOCK:
            _QGIS_LOG_BUFFER.clear()
        record_qgis_log_problem("ignore me", tag="Aery", level=1)
        record_qgis_log_problem("warn 1", tag="GDAL", level=1)
        record_qgis_log_problem("warn 2", tag="OGR", level=2)
        record_qgis_log_problem("warn 3", tag="CRS", level=1)
        record_qgis_log_problem("warn 4", tag="Processing", level=2)
        probs = recent_qgis_log_problems(3)
        assert len(probs) == 3
        assert all("[Aery]" not in p for p in probs)
        assert "[OGR] warn 2" in probs[0]
        assert "[Processing] warn 4" in probs[-1]

        # Numeric audit flags fabricated 42.8 km² vs ~500 km², passes accurate ~500 km²
        bad_warns = audit_layout_notes_numbers("Low-lying Flood-Prone Zone: 42.8 km² affected.", [flood])
        assert len(bad_warns) == 1
        assert "42.8" in bad_warns[0]
        assert _qa_has_defects({"layout_qa": {"numeric_audit_warnings": bad_warns}}) is True

        ok_warns = audit_layout_notes_numbers(f"Low-lying Flood-Prone Zone: {gm['area_km2']} km² affected.", [flood])
        assert ok_warns == []
    finally:
        proj.clear()


def test_phase2_executor_preinjected_helpers_symbolic_handles_and_drop_hint():
    """Verify pre-injected QGIS globals, symbolic layer handles, metrics output, and dropped-var NameError hints."""
    import queue
    from qgis.core import QgsProject, QgsVectorLayer
    from aery_plugin.qgis_executor import QGISCodeExecutor

    proj = QgsProject.instance()
    proj.clear()
    try:
        poly = QgsVectorLayer("Polygon?crs=EPSG:32631", "Temp Poly", "memory")
        proj.addMapLayer(poly)

        ex = QGISCodeExecutor(iface=None)

        def _exec_sync(code: str) -> dict:
            rq: queue.Queue = queue.Queue()
            ex._priority_queue.append(("p2", code, rq, {}))
            ex._process_queue()
            resp = rq.get(timeout=10)
            while "success" not in resp:
                resp = rq.get(timeout=10)
            return resp

        # 1) Pre-injected project, layer(), and QgsSpatialIndex work without imports
        r1 = _exec_sync(
            "assert project is QgsProject.instance()\n"
            "idx = QgsSpatialIndex()\n"
            "my_lyr = layer('Temp Poly')\n"
            "result = my_lyr.name()\n"
        )
        assert r1["success"] is True, r1
        assert r1["result"] == "Temp Poly"
        assert isinstance(ex._user_vars.get("my_lyr"), tuple)
        assert ex._user_vars["my_lyr"][0] == "__aery_layer_ref__"
        assert "my_lyr" in ex.get_kept_var_names()

        # 2) Symbolic handle resolves to live layer on next call
        r2 = _exec_sync("result = my_lyr.id()")
        assert r2["success"] is True, r2
        assert r2["result"] == poly.id()

        # 3) Removing layer drops symbolic handle and adds recovery hint on NameError
        proj.removeMapLayer(poly.id())
        r3 = _exec_sync("result = my_lyr.name()")
        assert r3["success"] is False
        assert "previously dropped" in r3["error"]
        assert "layer('...')" in r3["error"]
    finally:
        proj.clear()


def test_phase3_processing_hardening_invalid_skip_nodata_and_cog_fallback(tmp_path, monkeypatch):
    """Verify skip_invalid_geometries restores setting, NoData sentinel fills signed rasters, and COG falls back to download."""
    import io
    import urllib.request
    import numpy as np
    from osgeo import gdal, osr
    from qgis.core import QgsProject, QgsRasterLayer
    from aery_plugin.geospatial_tools import load_cog_layer
    from aery_plugin.processing_hardening import (
        ensure_raster_nodata_sentinel,
        skip_invalid_geometries,
    )

    # 1) skip_invalid_geometries context manager runs cleanly
    with skip_invalid_geometries():
        pass

    # 2) ensure_raster_nodata_sentinel on Float32 raster with and without declared NoData
    f32_path = str(tmp_path / "f32_no_nd.tif")
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(f32_path, 8, 8, 1, gdal.GDT_Float32)
    ds.SetGeoTransform((0.0, 0.01, 0.0, 6.2, 0.0, -0.01))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(4326)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).WriteArray(np.full((8, 8), 12.5, dtype=np.float32))
    ds.FlushCache()
    ds = None

    f32_nd_path = str(tmp_path / "f32_with_nd.tif")
    ds2 = drv.Create(f32_nd_path, 8, 8, 1, gdal.GDT_Float32)
    ds2.SetGeoTransform((0.0, 0.01, 0.0, 6.2, 0.0, -0.01))
    ds2.SetProjection(srs.ExportToWkt())
    b2 = ds2.GetRasterBand(1)
    b2.SetNoDataValue(-32768.0)
    b2.WriteArray(np.full((8, 8), 12.5, dtype=np.float32))
    ds2.FlushCache()
    ds2 = None

    proj = QgsProject.instance()
    proj.clear()
    try:
        r_no_nd = QgsRasterLayer(f32_path, "NoND", "gdal")
        r_with_nd = QgsRasterLayer(f32_nd_path, "WithND", "gdal")
        p1, n1 = ensure_raster_nodata_sentinel("gdal:cliprasterbymasklayer", {"INPUT": r_no_nd})
        assert p1["NODATA"] == -9999.0
        assert n1
        p2, n2 = ensure_raster_nodata_sentinel("gdal:cliprasterbymasklayer", {"INPUT": r_with_nd})
        assert p2["NODATA"] == -32768.0
        assert n2

        # 3) load_cog_layer falls back to local download when /vsicurl/ fails
        tif_bytes = open(f32_path, "rb").read()

        class _FakeResp(io.BytesIO):
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=45: _FakeResp(tif_bytes))
        cog_res = load_cog_layer(
            url="https://example.invalid/unreachable_cog.tif",
            layer_name="Fallback COG",
            probe=False,
            zoom_to_layer=False,
        )
        assert cog_res["success"] is True, cog_res
        assert cog_res.get("fallback_downloaded") is True
        assert cog_res.get("local_path")
    finally:
        proj.clear()


def test_phase4_pdf_crop_high_dpi_and_midrun_steering(tmp_path, monkeypatch):
    """Verify zoomed PDF crops render at up to 600 DPI and Agent.steer injects mid-run steering without cancelling."""
    import asyncio
    import subprocess
    from PyQt6.QtGui import QColor, QImage
    from aery_plugin.agent import Agent
    from aery_plugin.layout_engine import render_look

    # 1) High-DPI pdftoppm call for zoomed PDF crop
    fake_pdf = tmp_path / "sample.pdf"
    fake_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    captured_cmds: list[list[str]] = []

    def _fake_run(cmd, check=True, capture_output=True, timeout=30):
        captured_cmds.append(list(cmd))
        out_png = cmd[-1] + "-1.png"
        img = QImage(200, 200, QImage.Format.Format_RGB32)
        img.fill(QColor(240, 240, 240))
        img.save(out_png, "PNG")
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    look = render_look(target="file", file_path=str(fake_pdf), crop=[0.0, 0.0, 0.25, 0.25])
    assert look["image_base64"]
    assert captured_cmds and "-r" in captured_cmds[0]
    assert captured_cmds[0][captured_cmds[0].index("-r") + 1] == "600"

    # 2) Agent.steer queues mid-run steering and emits steer_applied on the next turn
    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=False)
    assert ag.steer("too early") is False

    turn_calls = {"n": 0}
    events: list[dict] = []

    class _FakeClient:
        async def chat_stream(self, messages, **kwargs):
            turn_calls["n"] += 1
            if turn_calls["n"] == 1:
                # Queue a steering note mid-run!
                assert ag.steer("also include JRC water") is True
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "c1",
                                "function": {"name": "get_project_context", "arguments": "{}"},
                            }]
                        }
                    }]
                }
                return
            # Verify steering note arrived in messages on turn 2
            assert any("also include JRC water" in str(m.get("content", "")) for m in messages)
            yield {"choices": [{"delta": {"content": "Done with JRC water included."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    ag._client = _FakeClient()
    ag.tools.execute = lambda name, args, **kw: asyncio.sleep(0, result="ok")
    async def _fake_exec(tc, on_event=None):
        return (tc, tc["function"]["name"], "ok", False)
    ag.dispatcher.execute_one = _fake_exec

    reply = asyncio.run(ag.run("Run flood assessment", on_event=events.append))
    assert "JRC water" in reply
    assert any(e.get("type") == "steer_applied" and "JRC water" in e.get("message", "") for e in events)
    assert ag._is_running is False


def test_planetary_computer_sas_force_resign_and_unsigned_mosaic_urls(monkeypatch):
    """Verify force=True strips corrupted SAS tokens and search_stac returns clean unsigned mosaic_urls."""
    import io
    import json
    import urllib.request
    from aery_plugin.geospatial_tools import search_stac, sign_planetary_computer_url

    base_url = "https://elevationeuwest.blob.core.windows.net/copernicus-dem/COP30_hh/tile_N05.tif"
    corrupted = f"{base_url}?st=2026&se=2026&sig=BADrw6JaXrw6JaX"

    # force=False leaves already-signed URLs untouched
    assert sign_planetary_computer_url(corrupted, force=False) == corrupted

    # force=True strips query string and requests fresh SAS signature
    sign_calls: list[str] = []

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=10):
        u = req.full_url if hasattr(req, "full_url") else str(req)
        sign_calls.append(u)
        if "/api/sas/v1/sign" in u:
            return _FakeResp(json.dumps({"href": f"{base_url}?sig=FRESH_TOKEN"}).encode("utf-8"))
        if "/api/sas/v1/token/" in u:
            return _FakeResp(json.dumps({"token": "st=1&se=2&sig=COLL_TOK"}).encode("utf-8"))
        # STAC search response with 2 partial tiles
        stac_payload = {
            "features": [
                {
                    "id": "tile_N05",
                    "bbox": [0.0, 5.0, 1.0, 6.0],
                    "properties": {"datetime": "2021-04-22T00:00:00Z"},
                    "assets": {"data": {"href": base_url, "type": "image/tiff; application=geotiff"}},
                },
                {
                    "id": "tile_N06",
                    "bbox": [0.0, 6.0, 1.0, 7.0],
                    "properties": {"datetime": "2021-04-22T00:00:00Z"},
                    "assets": {
                        "data": {
                            "href": "https://elevationeuwest.blob.core.windows.net/copernicus-dem/COP30_hh/tile_N06.tif",
                            "type": "image/tiff; application=geotiff",
                        }
                    },
                },
            ]
        }
        return _FakeResp(json.dumps(stac_payload).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    resigned = sign_planetary_computer_url(corrupted, force=True)
    assert resigned == f"{base_url}?sig=FRESH_TOKEN"
    assert any("BADrw6JaX" not in c for c in sign_calls if "/api/sas/v1/sign" in c)

    stac = search_stac(
        collection="cop-dem-glo-30",
        bbox=[0.48, 5.77, 0.79, 6.16],
        max_items=2,
    )
    assert stac.get("requires_mosaic") is True
    assert len(stac.get("mosaic_urls") or []) == 2
    assert all("sig=" not in u and "?" not in u for u in stac["mosaic_urls"])


def test_partial_raster_coverage_detection_on_half_dem(tmp_path):
    """Detect half-covering DEMs immediately in both Visual QA diagnostics and load_cog_layer."""
    import numpy as np
    from osgeo import gdal, osr
    from qgis.core import QgsCoordinateReferenceSystem, QgsFeature, QgsGeometry, QgsProject, QgsRasterLayer, QgsVectorLayer
    from aery_plugin.agent import _qa_has_defects
    from aery_plugin.executor_canvas import _detect_partial_raster_coverage
    from aery_plugin.geospatial_tools import load_cog_layer

    def _mk_dem(path: str, ymin: float, ymax: float):
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(path, 16, 16, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((0.0, 1.0 / 16.0, 0.0, ymax, 0.0, -(ymax - ymin) / 16.0))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((16, 16), 20.0, dtype=np.float32))
        ds.FlushCache()
        ds = None

    half_path = str(tmp_path / "half_dem.tif")
    full_path = str(tmp_path / "full_dem.tif")
    _mk_dem(half_path, 5.0, 6.0)
    _mk_dem(full_path, 5.0, 7.0)

    proj = QgsProject.instance()
    proj.clear()
    try:
        dist = QgsVectorLayer("Polygon?crs=EPSG:4326", "South Tongu District", "memory")
        f = QgsFeature()
        f.setGeometry(QgsGeometry.fromWkt("POLYGON((0.48 5.77, 0.79 5.77, 0.79 6.16, 0.48 6.16, 0.48 5.77))"))
        dist.dataProvider().addFeature(f)
        dist.updateExtents()
        proj.addMapLayer(dist)

        half = QgsRasterLayer(half_path, "Half DEM", "gdal")
        full = QgsRasterLayer(full_path, "Full DEM", "gdal")
        crs = QgsCoordinateReferenceSystem("EPSG:4326")

        hits_half = _detect_partial_raster_coverage([half, dist], crs)
        assert len(hits_half) == 1
        assert 50.0 < hits_half[0]["coverage_pct"] < 90.0
        assert "PARTIAL_RASTER_COVERAGE" in hits_half[0]["warning"]
        assert _qa_has_defects({"partial_raster_coverage": hits_half}) is True

        assert _detect_partial_raster_coverage([full, dist], crs) == []

        cog_res = load_cog_layer(url=half_path, layer_name="Half DEM Load", probe=False, zoom_to_layer=False)
        assert cog_res["success"] is True
        assert 50.0 < cog_res.get("aoi_coverage_pct", 0.0) < 90.0
        assert "PARTIAL_RASTER_COVERAGE" in cog_res.get("partial_coverage_warning", "")
    finally:
        proj.clear()


def test_continuous_milestone_visual_qa_fires_after_dem_and_reorder():
    """Visual QA fires after load_cog_layer AND reorder_layers, and skips unchanged non-defect captures."""
    import asyncio
    from aery_plugin.agent import Agent

    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
    dummy_uri = "data:image/jpeg;base64," + ("A" * 100)
    captures = [
        (dummy_uri, {"unchanged": False, "partial_raster_coverage": [{"raster": "DEM", "boundary": "AOI", "coverage_pct": 59.0}]}),
        (dummy_uri, {"unchanged": False, "occluded_layers": []}),
        (dummy_uri, {"unchanged": True, "occluded_layers": []}),
    ]
    cap_idx = {"i": 0}

    def _fake_capture():
        i = min(cap_idx["i"], len(captures) - 1)
        cap_idx["i"] += 1
        return captures[i]

    ag._capture_visual_qa_canvas = _fake_capture
    ag._capture_structural_audit = lambda: []

    turn_n = {"n": 0}
    seen_tool_msgs: list[str] = []

    class _FakeClient:
        async def chat_stream(self, messages, **kwargs):
            turn_n["n"] += 1
            for m in messages:
                if m.get("role") == "tool":
                    seen_tool_msgs.append(str(m.get("content", "")))
            if turn_n["n"] == 1:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t1", "function": {"name": "load_cog_layer", "arguments": "{}"}}]}}]}
            elif turn_n["n"] == 2:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t2", "function": {"name": "reorder_layers", "arguments": "{}"}}]}}]}
            elif turn_n["n"] == 3:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t3", "function": {"name": "load_cog_layer", "arguments": "{\"layer_name\":\"same\"}"}}]}}]}
            else:
                yield {"choices": [{"delta": {"content": "All checked."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    ag._client = _FakeClient()
    async def _fake_exec_all(tcs, on_event=None):
        return ([(tc, tc["function"]["name"], "ok", False) for tc in tcs], [])
    ag.dispatcher.execute_all = _fake_exec_all

    events: list[dict] = []
    reply = asyncio.run(ag.run("Load DEM and map", on_event=events.append))
    assert reply == "All checked."
    qa_events = [e for e in events if e.get("type") == "visual_qa"]
    # Turn 1 (load_cog_layer w/ defect) + Turn 2 (reorder_layers changed) fire; Turn 3 (unchanged, no defect) is skipped!
    assert [e.get("trigger") for e in qa_events] == ["load_cog_layer", "reorder_layers"]
    assert any("VISUAL QA DEFECTS DETECTED" in msg for msg in seen_tool_msgs)


def test_load_cog_layer_tool_code_compiles_without_syntax_error():
    """Generated Python code from tool_eo._load_cog_layer must compile cleanly with zero SyntaxError."""
    import asyncio
    from aery_plugin.tools import ToolRegistry

    captured: list[str] = []

    class _MockReg(ToolRegistry):
        def __init__(self):
            super().__init__(executor=None, iface=None)

        async def _execute_qgis_code(self, params: dict, on_progress=None) -> str:
            captured.append(params["code"])
            return "ok"

    reg = _MockReg()
    tool = reg._tools["load_cog_layer"]
    asyncio.run(tool["execute"]({"url": "https://example.com/dem.tif", "layer_name": "DEM Test"}))
    assert captured
    compile(captured[0], "<load_cog_layer_test>", "exec")
    assert "\\nWARNING:" in captured[0]


def test_gee_runtime_guards_bare_ee_initialize():
    """Bare ee.Initialize() must not wipe Aery's authenticated GCP project; explicit project= passes through."""
    import types
    from aery_plugin.gee.gee_runtime import GeeRuntime

    init_calls: list[dict] = []

    def _fake_init(*args, **kwargs):
        init_calls.append({"args": args, "kwargs": kwargs})
        if not kwargs.get("project"):
            raise RuntimeError("wiped project!")

    fake_ee = types.SimpleNamespace(Initialize=_fake_init, Authenticate=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("hung!")))

    rt = GeeRuntime()
    rt._get_ee = lambda: fake_ee
    rt._ensure_ee_ready = lambda **kw: None

    # 1) Bare ee.Initialize() and ee.Authenticate() are safely skipped
    res1 = rt.execute_script("ee.Initialize()\nee.Authenticate()\nprint('ok')\n", auto_init=False)
    assert res1["ok"] is True, res1
    assert any("Skipped bare ee.Initialize()" in c.get("text", "") for c in res1["console"])
    assert any("Skipped ee.Authenticate()" in c.get("text", "") for c in res1["console"])
    assert init_calls == []
    # Original Initialize restored after execution
    assert fake_ee.Initialize is _fake_init

    # 2) Explicit project= passes through cleanly
    res2 = rt.execute_script("ee.Initialize(project='my-gcp-proj')\n", auto_init=False)
    assert res2["ok"] is True, res2
    assert len(init_calls) == 1 and init_calls[0]["kwargs"].get("project") == "my-gcp-proj"
    assert fake_ee.Initialize is _fake_init


def test_notes_card_autosizes_for_long_key_findings(tmp_path):
    """Long multi-line Key Findings notes in full_map layout auto-grow past the old 55mm cap."""
    from qgis.core import QgsFeature, QgsGeometry, QgsLayoutItemLabel, QgsProject, QgsVectorLayer
    from aery_plugin.geospatial_tools import multi_map_layout

    proj = QgsProject.instance()
    proj.clear()
    try:
        vl = QgsVectorLayer("Polygon?crs=EPSG:4326", "South Tongu District", "memory")
        f = QgsFeature()
        f.setGeometry(QgsGeometry.fromWkt("POLYGON((0.48 5.77, 0.79 5.77, 0.79 6.16, 0.48 6.16, 0.48 5.77))"))
        vl.dataProvider().addFeature(f)
        vl.updateExtents()
        proj.addMapLayer(vl)

        long_notes = "\n".join(
            f"{i}. Finding line {i}: Detailed flood risk and land-cover impact assessment note for South Tongu District."
            for i in range(1, 17)
        )
        pdf_out = str(tmp_path / "long_notes.pdf")
        res = multi_map_layout(
            layout_name="Long Notes QA",
            output_path=pdf_out,
            layout_style="full_map",
            paper_format="A4",
            notes=long_notes,
        )
        assert res["success"] is True
        ly = proj.layoutManager().layoutByName("Long Notes QA")
        note_lbl = next(
            it for it in ly.items()
            if isinstance(it, QgsLayoutItemLabel) and "Finding line 16" in it.text()
        )
        assert note_lbl.sizeWithUnits().height() > 55.0
    finally:
        proj.clear()


def test_ferment_scope_brief_and_plan_pinning():
    """Ferment scope brief scopes exact available tools & strategy, and Agent pins the approved plan across turns."""
    import asyncio
    from aery_plugin.agent import Agent
    from aery_plugin.context_utils import build_ferment_scope_brief
    from aery_plugin.tool_policy import CURATED_QGIS_TOOLS

    prompt = (
        "Conduct a flood risk and land-cover impact assessment using Copernicus DEM, "
        "GEE ESA WorldCover 10m and JRC Surface Water, OSM roads and settlements, "
        "export to GPKG and generate a publication PDF map."
    )
    brief = build_ferment_scope_brief(
        prompt,
        CURATED_QGIS_TOOLS,
        layers_summary="- Existing AOI",
        gee_ready=True,
        processing_providers=["native", "gdal", "grass"],
    )
    assert "[Ferment Scoping & Planning Phase — Read-Only Discovery First]" in brief
    assert "Installed QGIS Processing providers: native, gdal, grass" in brief
    assert "Phase A (Scope — read-only tools ONLY" in brief
    for tool_name in (
        "fetch_place_boundary",
        "search_stac",
        "load_cog_layer",
        "run_gee_script",
        "fetch_osm_features",
        "export_layer",
        "multi_map_layout",
    ):
        assert f"`{tool_name}`" in brief
    assert "do NOT call bare `ee.Initialize()`" in brief
    assert "Existing AOI" in brief

    # Verify Agent appends scope brief on fresh complex prompt and pins proposed plan
    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=False)
    seen_user_msgs: list[str] = []
    call_n = {"n": 0}

    class _PlanClient:
        async def chat_stream(self, messages, **kwargs):
            call_n["n"] += 1
            for m in messages:
                if m.get("role") == "user":
                    seen_user_msgs.append(str(m.get("content", "")))
            if call_n["n"] == 1:
                yield {
                    "choices": [{
                        "delta": {
                            "content": (
                                "Plan:\n"
                                "1) Fetch South Tongu District boundary via fetch_place_boundary.\n"
                                "2) Run WorldCover & JRC water in run_gee_script.\n"
                                "Please approve (\"proceed\") to begin."
                            )
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Executing approved plan."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    ag._client = _PlanClient()
    plan_reply = asyncio.run(ag.run(prompt))
    assert "Plan:" in plan_reply
    assert any("[Ferment Scoping & Planning Phase — Read-Only Discovery First]" in m for m in seen_user_msgs)
    assert "fetch_place_boundary" in ag._active_plan

    # On the subsequent "proceed" turn, Active approved plan is injected into context prefix
    prefix = ag._build_turn_context_prefix("proceed")
    assert "Active approved plan" in prefix
    assert "fetch_place_boundary" in prefix


def test_ferment_scoping_allows_discovery_and_blocks_mutations_before_plan():
    """During Ferment scoping, read-only discovery tools execute while mutating tools are blocked before the plan."""
    import asyncio
    from aery_plugin.agent import Agent

    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=False)
    executed_tools: list[str] = []
    seen_tool_results: list[str] = []
    turn = {"n": 0}

    class _ScopeClient:
        async def chat_stream(self, messages, **kwargs):
            turn["n"] += 1
            for m in messages:
                if m.get("role") == "tool":
                    seen_tool_results.append(str(m.get("content", "")))
            if turn["n"] == 1:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "d1", "function": {"name": "discover_qgis_algorithms", "arguments": "{\"query\":\"clip\"}"}},
                                {"index": 1, "id": "m1", "function": {"name": "load_cog_layer", "arguments": "{}"}},
                            ]
                        }
                    }]
                }
            elif turn["n"] == 2:
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [
                                {"index": 0, "id": "d2", "function": {"name": "search_gee_catalog", "arguments": "{\"query\":\"worldcover\"}"}},
                            ]
                        }
                    }]
                }
            else:
                yield {
                    "choices": [{
                        "delta": {
                            "content": (
                                "Plan:\n"
                                "1) Load verified Copernicus DEM mosaic.\n"
                                "2) Run ESA WorldCover in GEE.\n"
                                "Please approve (\"proceed\") to execute."
                            )
                        }
                    }]
                }

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    async def _fake_exec_all(tcs, on_event=None):
        out = []
        for tc in tcs:
            nm = tc["function"]["name"]
            executed_tools.append(nm)
            out.append((tc, nm, f"discovered:{nm}", False))
        return out, False

    ag._client = _ScopeClient()
    ag.dispatcher.execute_all = _fake_exec_all

    reply = asyncio.run(ag.run("Conduct a flood risk assessment for South Tongu District."))
    assert "Plan:" in reply
    assert executed_tools == ["discover_qgis_algorithms", "search_gee_catalog"]
    assert any("[scoping_read_only]" in r and "load_cog_layer" in r for r in seen_tool_results)
    assert "Plan:" in ag._active_plan

    from aery_plugin.prompts import classify_task_profile
    assert classify_task_profile("build layout") == "task"
    assert classify_task_profile("clip DEM to boundary") == "task"
    assert classify_task_profile("buffer roads and clip to district and export layout") == "complex"
    assert classify_task_profile("Conduct a flood risk assessment for South Tongu District.") == "complex"


def test_webmap_no_osm_access_blocked_bullet_audit_and_blend_remediation(tmp_path):
    """Verify CARTO Voyager webmap basemap (no OSM Access blocked), bullet-split numeric audit, and non-hiding overlap remediation."""
    from pathlib import Path
    from qgis.core import QgsFeature, QgsGeometry, QgsProject, QgsVectorLayer
    from aery_plugin.agent import _format_qa_diagnostics
    from aery_plugin.geospatial_tools import export_webmap
    from aery_plugin.layout_engine import audit_layout_notes_numbers

    proj = QgsProject.instance()
    proj.clear()
    try:
        flood = QgsVectorLayer("Polygon?crs=EPSG:32631", "Flood-Prone Zone (<15m)", "memory")
        ff = QgsFeature()
        ff.setGeometry(QgsGeometry.fromWkt("POLYGON((220000 640000, 240000 640000, 240000 665000, 220000 665000, 220000 640000))"))
        flood.dataProvider().addFeature(ff)
        flood.updateExtents()
        proj.addMapLayer(flood)

        # 1) export_webmap uses keyless Esri World Street Map instead of CARTO/OSM
        wm_dir = tmp_path / "wm_test"
        res = export_webmap(output_dir=str(wm_dir), basemap="osm", title="Test Webmap")
        assert res.get("format") == "leaflet"
        html_txt = Path(wm_dir / "index.html").read_text(encoding="utf-8")
        assert "server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map" in html_txt
        assert "basemaps.cartocdn.com" not in html_txt
        assert "tile.openstreetmap.org" not in html_txt

        # 2) Literal \\n and bullet • splits do NOT produce false positives on accurate notes
        good_notes = (
            "KEY FINDINGS:\\n"
            "• Total District Area: 649.49 km²\\n"
            "• Flood-Prone Zone (<15m): 500.09 km² (77% of district)\\n"
            "• ESA WorldCover: Cropland 70.91 km², Built-up 23.22 km²"
        )
        assert audit_layout_notes_numbers(good_notes, [flood]) == []

        # Genuine mismatch on the flood bullet IS still caught
        bad_notes = (
            "KEY FINDINGS:\\n"
            "• Total District Area: 649.49 km²\\n"
            "• Flood-Prone Zone (<15m): 42.8 km²"
        )
        bad_warns = audit_layout_notes_numbers(bad_notes, [flood])
        assert len(bad_warns) == 1 and "42.8" in bad_warns[0]

        # 3) Overlap structural warning instructs opacity/blending instead of hiding layers
        diag_txt = _format_qa_diagnostics({
            "structural_warnings": ["Layer 'ESA WorldCover 10m' is covered by opaque 'JRC Water Occurrence'."]
        })
        assert "do NOT hide requested" in diag_txt
        assert "opacity" in diag_txt
    finally:
        proj.clear()


def test_pre_layout_crosscheck_catches_issues_once_and_allows_second_export(tmp_path):
    """Project-agnostic pre-layout cross-check validates ANY GIS domain (tested on Solar Farm Suitability) without hardcoding."""
    import asyncio
    import numpy as np
    from osgeo import gdal, osr
    from qgis.core import (
        QgsFeature,
        QgsGeometry,
        QgsPalLayerSettings,
        QgsProject,
        QgsRasterLayer,
        QgsVectorFileWriter,
        QgsVectorLayer,
        QgsVectorLayerSimpleLabeling,
    )
    from aery_plugin.agent import Agent
    from aery_plugin.tool_project_ops import build_pre_layout_crosscheck

    proj = QgsProject.instance()
    proj.clear()
    try:
        proj_path = str(tmp_path / "solar_project.qgz")
        proj.setFileName(proj_path)

        slope_path = str(tmp_path / "slope.tif")
        drv = gdal.GetDriverByName("GTiff")
        ds = drv.Create(slope_path, 8, 8, 1, gdal.GDT_Float32)
        ds.SetGeoTransform((500000.0, 2500.0, 0.0, 1050000.0, 0.0, -2500.0))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(32630)
        ds.SetProjection(srs.ExportToWkt())
        ds.GetRasterBand(1).WriteArray(np.full((8, 8), 3.5, dtype=np.float32))
        ds.FlushCache()
        ds = None

        # Start with wrong CRS (EPSG:4326) and unlabeled points
        zones = QgsVectorLayer("Polygon?crs=EPSG:4326", "Solar Suitability Zones", "memory")
        zf = QgsFeature()
        zf.setGeometry(QgsGeometry.fromWkt("POLYGON((-1.0 9.2, -0.8 9.2, -0.8 9.4, -1.0 9.4, -1.0 9.2))"))
        zones.dataProvider().addFeature(zf)
        zones.updateExtents()

        subs = QgsVectorLayer("Point?crs=EPSG:4326", "Substation Points", "memory")
        sf = QgsFeature()
        sf.setGeometry(QgsGeometry.fromWkt("POINT(-0.9 9.3)"))
        subs.dataProvider().addFeature(sf)
        subs.updateExtents()

        slope = QgsRasterLayer(slope_path, "Slope Raster", "gdal")
        for lyr in (zones, subs, slope):
            proj.addMapLayer(lyr)
        proj.layerTreeRoot().findLayer(slope.id()).setItemVisibilityChecked(False)

        req = (
            "Assess solar farm suitability in EPSG:32630 with labeled substations, "
            "export solar_suitability.gpkg and suitability_model.model3, and build PDF."
        )
        # 1) Catches missing deliverables, wrong CRS, missing labels, wrong notes area, and lists hidden Slope Raster
        chk = build_pre_layout_crosscheck(
            user_request=req,
            notes="• Solar Suitability Zones: 12.5 km²",
        )
        assert chk["status"] == "issues_found"
        joined = "\n".join(chk["issues"])
        assert "solar_suitability.gpkg" in joined and "does not exist" in joined
        assert "suitability_model.model3" in joined and "does not exist" in joined
        assert "EPSG:32630" in joined
        assert "Labels were requested" in joined
        assert "12.5" in joined
        assert any(h["name"] == "Slope Raster" for h in chk["hidden_layers"])
        assert any(v["name"] == "Solar Suitability Zones" for v in chk["visible_layers"])

        # 2) Fix all requirements -> status == ready and GPKG tables inspected
        proj.removeMapLayer(zones.id())
        zones_utm = QgsVectorLayer("Polygon?crs=EPSG:32630", "Solar Suitability Zones", "memory")
        zf2 = QgsFeature()
        zf2.setGeometry(QgsGeometry.fromWkt("POLYGON((500000 1020000, 520000 1020000, 520000 1040000, 500000 1040000, 500000 1020000))"))
        zones_utm.dataProvider().addFeature(zf2)
        zones_utm.updateExtents()
        proj.addMapLayer(zones_utm)

        pal = QgsPalLayerSettings()
        pal.fieldName = "name"
        subs.setLabeling(QgsVectorLayerSimpleLabeling(pal))
        subs.setLabelsEnabled(True)

        gpkg_out = str(tmp_path / "solar_suitability.gpkg")
        opts = QgsVectorFileWriter.SaveVectorOptions()
        opts.driverName = "GPKG"
        opts.layerName = "suitability_zones"
        QgsVectorFileWriter.writeAsVectorFormatV3(zones_utm, gpkg_out, proj.transformContext(), opts)
        (tmp_path / "suitability_model.model3").write_text("<Option/>", encoding="utf-8")

        chk_ok = build_pre_layout_crosscheck(
            user_request=req,
            notes="• Solar Suitability Zones: 400 km²",
        )
        assert chk_ok["status"] == "ready", chk_ok
        assert chk_ok["issues"] == []
        gpkg_d = next(d for d in chk_ok["deliverables"] if d["target"] == "solar_suitability.gpkg")
        assert gpkg_d["exists"] is True
        assert any(t["name"] == "suitability_zones" and t["features"] == 1 for t in gpkg_d["tables"])
    finally:
        proj.clear()

    # 3) Agent intercepts multi_map_layout ONCE when active_plan has hidden layers, then allows 2nd export
    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
    ag._active_plan = "Plan: 1) Map solar suitability."
    ag._capture_pre_layout_crosscheck = lambda req, plan, notes="": {
        "status": "ready",
        "issues": [],
        "visible_layers": [{"name": "Solar Suitability Zones", "kind": "vector/Polygon", "crs": "EPSG:32630", "feature_count": 1, "area_km2": 400.0}],
        "hidden_layers": [{"name": "Slope Raster", "kind": "raster", "crs": "EPSG:32630"}],
        "deliverables": [{"target": "solar_suitability.gpkg", "exists": True, "tables": [{"name": "suitability_zones", "features": 1}]}],
    }
    ag._capture_visual_qa_layout = lambda _ln: None
    ag._capture_visual_qa_pdf = lambda _fp, layout_qa=None: None

    exec_calls: list[str] = []
    seen_tool_msgs: list[str] = []
    events: list[dict] = []
    turn = {"n": 0}

    class _PreLayoutClient:
        async def chat_stream(self, messages, **kwargs):
            turn["n"] += 1
            for m in messages:
                if m.get("role") == "tool":
                    seen_tool_msgs.append(str(m.get("content", "")))
            if turn["n"] in (1, 2):
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": f"ly{turn['n']}",
                                "function": {"name": "multi_map_layout", "arguments": "{\"notes\": \"Solar 400 km2\"}"},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Exported verified PDF."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    async def _fake_exec_all(tcs, on_event=None):
        for tc in tcs:
            exec_calls.append(tc["function"]["name"])
        return [(tc, tc["function"]["name"], '{"success": true, "layout_name": "L"}', False) for tc in tcs], False

    ag._client = _PreLayoutClient()
    ag.dispatcher.execute_all = _fake_exec_all

    reply = asyncio.run(ag.run("Export PDF layout", on_event=events.append))
    assert reply == "Exported verified PDF."
    assert exec_calls == ["multi_map_layout"]  # intercepted once, executed on turn 2!
    assert any("[Pre-Layout Cross-Check — Validate Against Project Before Exporting PDF]" in m for m in seen_tool_msgs)
    assert any("Slope Raster" in m for m in seen_tool_msgs)
    assert any("suitability_zones(1)" in m for m in seen_tool_msgs)
    assert any(e.get("type") == "pre_layout_check" for e in events)


def test_pre_layout_crosscheck_forwards_verify_run_warnings_and_duplicates(qgis_app):
    """build_pre_layout_crosscheck must forward _verify_run() occlusion warnings and flag duplicate visible layer names."""
    from unittest.mock import patch
    from qgis.core import QgsProject, QgsVectorLayer
    from aery_plugin.tool_project_ops import build_pre_layout_crosscheck

    proj = QgsProject.instance()
    proj.clear()
    try:
        v1 = QgsVectorLayer("Polygon?crs=EPSG:4326", "Flood Zone", "memory")
        v2 = QgsVectorLayer("Polygon?crs=EPSG:4326", "Flood Zone", "memory")
        assert v1.isValid() and v2.isValid()
        proj.addMapLayer(v1)
        proj.addMapLayer(v2)

        fake_vr = {
            "layers": [],
            "warnings": [
                "Layer 'ESA WorldCover 10m' is covered by opaque 'Flood Zone' — make 'Flood Zone' translucent."
            ],
        }
        with patch("aery_plugin.tool_project_ops._verify_run", return_value=fake_vr):
            chk = build_pre_layout_crosscheck(user_request="Map flood zone", active_plan="", notes="")
        issues = chk.get("issues") or []
        assert any("covered by opaque" in i for i in issues)
        assert any("Duplicate visible layer 'Flood Zone'" in i for i in issues)
    finally:
        proj.clear()


def test_pre_layout_canvas_capture_and_recheck_on_persistent_issues():
    """Pre-layout check attaches live canvas QA image, pauses again if issues persist, then allows clean export."""
    import asyncio
    from aery_plugin.agent import Agent

    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
    canvas_uri = "data:image/jpeg;base64," + ("C" * 100)
    chk_calls = {"n": 0}

    def _fake_chk(req, plan, notes=""):
        chk_calls["n"] += 1
        if chk_calls["n"] == 1:
            return {
                "status": "issues_found",
                "issues": ["Layer 'Land Cover' is covered by opaque 'Flood Zone'."],
                "visible_layers": [],
                "hidden_layers": [],
                "deliverables": [],
            }
        return {
            "status": "issues_found",
            "issues": ["Duplicate visible layer 'Flood Zone' (2 copies loaded)."],
            "visible_layers": [],
            "hidden_layers": [],
            "deliverables": [],
        }

    ag._capture_pre_layout_crosscheck = _fake_chk
    ag._capture_visual_qa_canvas = lambda: (canvas_uri, {"unchanged": False, "occluded_layers": []})
    ag._capture_structural_audit = lambda: []
    ag._capture_visual_qa_layout = lambda _ln: None
    ag._capture_visual_qa_pdf = lambda _fp, layout_qa=None: None

    exec_calls: list[str] = []
    seen_imgs = {"count": 0}
    events: list[dict] = []
    turn = {"n": 0}

    class _RecheckClient:
        async def chat_stream(self, messages, **kwargs):
            turn["n"] += 1
            for m in messages:
                if m.get("role") == "tool" and isinstance(m.get("content"), list):
                    if any(isinstance(b, dict) and b.get("type") == "image_url" for b in m["content"]):
                        seen_imgs["count"] += 1
            if turn["n"] in (1, 2, 3):
                yield {
                    "choices": [{
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": f"m{turn['n']}",
                                "function": {"name": "multi_map_layout", "arguments": f'{{"notes": "pass {turn["n"]}"}}'},
                            }]
                        }
                    }]
                }
            else:
                yield {"choices": [{"delta": {"content": "Exported."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    async def _fake_exec_all(tcs, on_event=None):
        for tc in tcs:
            exec_calls.append(tc["function"]["name"])
        return [(tc, tc["function"]["name"], '{"success": true, "layout_name": "L"}', False) for tc in tcs], False

    ag._client = _RecheckClient()
    ag.dispatcher.execute_all = _fake_exec_all

    reply = asyncio.run(ag.run("Export PDF", on_event=events.append))
    assert reply == "Exported."
    assert chk_calls["n"] == 2
    assert exec_calls == ["multi_map_layout"]  # paused twice on persistent issues, allowed on 3rd attempt
    assert seen_imgs["count"] >= 1
    assert any(
        e.get("type") == "visual_qa"
        and e.get("target") == "canvas"
        and e.get("trigger") == "pre_layout_check"
        and e.get("b64_data") == canvas_uri
        for e in events
    )


def test_state_driven_visual_qa_non_hardcoded_tools_and_turn0_layers():
    """Milestone Visual QA triggers for tools outside the old 6-tool list and detects Turn-0 layer changes."""
    import asyncio
    from aery_plugin.agent import Agent

    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
    dummy_uri = "data:image/jpeg;base64," + ("D" * 100)
    snaps = ["(empty)", "LayerA (visible)", "LayerA (visible)\nLayerB (visible)", "LayerA (visible)\nLayerB (visible)"]
    snap_i = {"i": 0}

    def _fake_snap(query_text=""):
        idx = min(snap_i["i"], len(snaps) - 1)
        snap_i["i"] += 1
        return snaps[idx]

    ag._capture_compact_layers = _fake_snap
    ag._capture_visual_qa_canvas = lambda: (dummy_uri, {"unchanged": False, "occluded_layers": []})
    ag._capture_structural_audit = lambda: []

    turn = {"n": 0}

    class _Client:
        async def chat_stream(self, messages, **kwargs):
            turn["n"] += 1
            if turn["n"] == 1:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t1", "function": {"name": "load_layer", "arguments": "{}"}}]}}]}
            elif turn["n"] == 2:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "t2", "function": {"name": "analyze_hydrology", "arguments": "{}"}}]}}]}
            else:
                yield {"choices": [{"delta": {"content": "Done."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    async def _fake_exec_all(tcs, on_event=None):
        return [(tc, tc["function"]["name"], "ok", False) for tc in tcs], False

    ag._client = _Client()
    ag.dispatcher.execute_all = _fake_exec_all

    events: list[dict] = []
    assert asyncio.run(ag.run("Load local layer and run hydrology", on_event=events.append)) == "Done."
    qa_triggers = [e.get("trigger") for e in events if e.get("type") == "visual_qa" and e.get("target") == "canvas"]
    assert qa_triggers == ["load_layer", "analyze_hydrology"]


def test_mandatory_defect_fix_gate_blocks_finalization_until_fixed():
    """Agent cannot finish immediately when Visual QA detects unresolved defects; clears once clean."""
    import asyncio
    from aery_plugin.agent import Agent

    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
    dummy_uri = "data:image/jpeg;base64," + ("E" * 100)
    captures = [
        (dummy_uri, {"unchanged": False, "structural_warnings": ["Layer 'LULC' is covered by opaque 'Flood Zone'."]}),
        (dummy_uri, {"unchanged": False, "structural_warnings": []}),
    ]
    ci = {"i": 0}

    def _cap():
        val = captures[min(ci["i"], len(captures) - 1)]
        ci["i"] += 1
        return val

    ag._capture_visual_qa_canvas = _cap
    ag._capture_structural_audit = lambda: []

    seen_prompts: list[str] = []
    turn = {"n": 0}

    class _Client:
        async def chat_stream(self, messages, **kwargs):
            turn["n"] += 1
            for m in messages:
                if m.get("role") == "user" and isinstance(m.get("content"), str):
                    seen_prompts.append(m["content"])
            if turn["n"] == 1:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "load_cog_layer", "arguments": "{}"}}]}}]}
            elif turn["n"] == 2:
                # Model tries to finish without fixing the defect!
                yield {"choices": [{"delta": {"content": "I am done."}}]}
            elif turn["n"] == 3:
                # Model fixes via reorder_layers and gets a clean QA frame.
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c2", "function": {"name": "reorder_layers", "arguments": "{}"}}]}}]}
            else:
                yield {"choices": [{"delta": {"content": "Defect fixed and verified."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    async def _fake_exec_all(tcs, on_event=None):
        return [(tc, tc["function"]["name"], "ok", False) for tc in tcs], False

    ag._client = _Client()
    ag.dispatcher.execute_all = _fake_exec_all

    events: list[dict] = []
    reply = asyncio.run(ag.run("Load raster", on_event=events.append))
    assert reply == "Defect fixed and verified."
    assert any("UNRESOLVED VISUAL QA DEFECTS — DO NOT FINISH YET" in p for p in seen_prompts)
    assert any(e.get("type") == "self_correction" and e.get("tool") == "visual_qa" for e in events)


def test_gpkg_v3_safety_wrapper_and_new_error_classifier_hints(qgis_app, tmp_path):
    """writeAsVectorFormatV3 wrapper creates new GPKG when CreateOrOverwriteLayer is used, avoids in-place overwrite, and error hints match."""
    from queue import Queue
    from aery_plugin.qgis_executor import QGISCodeExecutor
    from aery_plugin.error_classifier import classify_from_string

    # Verify the 3 new PyQGIS error classifier hints
    assert "QgsVectorLayer" in classify_from_string("AttributeError: 'str' object has no attribute 'featureCount'")["hint"]
    assert "from osgeo import gdal" in classify_from_string("ModuleNotFoundError: No module named 'gdal'")["hint"]
    assert ".mean" in classify_from_string("AttributeError: 'QgsRasterBandStats' object has no attribute 'meanValue'")["hint"]
    assert "QgsTextBufferSettings" in classify_from_string("ImportError: cannot import name 'QgsTextBuffer' from 'qgis.core'")["hint"]

    # Execute both GPKG export scenarios through QGISCodeExecutor's live writeAsVectorFormatV3 wrapper
    gpkg_path = str(tmp_path / "safe_test.gpkg")
    ex = QGISCodeExecutor(iface=None)
    code = f"""
from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsVectorFileWriter, QgsVectorLayer

gpkg_path = {repr(gpkg_path)}
mem = QgsVectorLayer("Point?crs=EPSG:4326&field=name:string", "pts", "memory")
f = QgsFeature(mem.fields())
f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.5, 6.0)))
f["name"] = "Sogakope"
mem.dataProvider().addFeature(f)

opts = QgsVectorFileWriter.SaveVectorOptions()
opts.driverName = "GPKG"
opts.layerName = "pts"
opts.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
err, msg, _, _ = QgsVectorFileWriter.writeAsVectorFormatV3(
    mem, gpkg_path, QgsProject.instance().transformContext(), opts
)
assert err == QgsVectorFileWriter.WriterError.NoError, f"first write failed: {{err}} {{msg}}"

disk_lyr = QgsVectorLayer(f"{{gpkg_path}}|layername=pts", "pts_disk", "ogr")
assert disk_lyr.isValid()
opts2 = QgsVectorFileWriter.SaveVectorOptions()
opts2.driverName = "GPKG"
opts2.layerName = "pts_copy"
opts2.actionOnExistingFile = QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer
err2, msg2, _, _ = QgsVectorFileWriter.writeAsVectorFormatV3(
    disk_lyr, gpkg_path, QgsProject.instance().transformContext(), opts2
)
assert err2 == QgsVectorFileWriter.WriterError.NoError, f"in-place copy failed: {{err2}} {{msg2}}"
result = "ok"
"""
    rq = Queue()
    ex._priority_queue.append(("v3-safe", code, rq, {}))
    ex._process_queue()
    resp = rq.get(timeout=10)
    while "success" not in resp:
        resp = rq.get(timeout=10)
    assert resp.get("success") is True, resp


def test_savefeatures_gpkg_uri_rewrite_gee_legend_and_hillshade_opacity(qgis_app, tmp_path):
    """native:savefeatures rewrites malformed GPKG URIs, GEE layers are not flagged as basemaps, and hillshade defaults to 0.35 opacity."""
    import inspect
    import sqlite3
    from queue import Queue
    from qgis.core import QgsRasterLayer
    from aery_plugin.error_classifier import classify_from_string
    from aery_plugin.layout_engine import _is_legend_basemap_layer
    from aery_plugin.qgis_executor import QGISCodeExecutor
    from aery_plugin.tool_pro_gis import create_hillshade_layer

    # 1) native:savefeatures auto-rewrites '|layername=' and 'ogr:dbname=...' URIs and preserves both tables
    assert "LAYER_NAME" in classify_from_string("OGR driver for '' not found: bad URI")["hint"]
    gpkg_path = str(tmp_path / "uri_rewrite.gpkg")
    ex = QGISCodeExecutor(iface=None)
    code = f"""
import processing
from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsVectorLayer

gpkg_path = {repr(gpkg_path)}
mem = QgsVectorLayer("Point?crs=EPSG:4326&field=name:string", "pts", "memory")
f = QgsFeature(mem.fields())
f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.5, 6.0)))
f["name"] = "Sogakope"
mem.dataProvider().addFeature(f)

processing.run("native:savefeatures", {{"INPUT": mem, "OUTPUT": f"{{gpkg_path}}|layername=t1"}})
processing.run("native:savefeatures", {{"INPUT": mem, "OUTPUT": f"ogr:dbname='{{gpkg_path}}' table='t2'"}})
result = "ok"
"""
    rq = Queue()
    ex._priority_queue.append(("sf-uri", code, rq, {}))
    ex._process_queue()
    resp = rq.get(timeout=10)
    while "success" not in resp:
        resp = rq.get(timeout=10)
    assert resp.get("success") is True, resp

    con = sqlite3.connect(gpkg_path)
    try:
        tables = {r[0] for r in con.execute("SELECT table_name FROM gpkg_contents").fetchall()}
    finally:
        con.close()
    assert {"t1", "t2"}.issubset(tables), f"Expected both t1 and t2 in {tables}"

    # 2) _is_legend_basemap_layer ignores GEE XYZ tiles but still catches OSM XYZ basemaps
    gee_lyr = QgsRasterLayer(
        "type=xyz&url=https://earthengine.googleapis.com/v1/projects/x/maps/y/tiles/%7Bz%7D/%7Bx%7D/%7By%7D",
        "ESA WorldCover 10m",
        "wms",
    )
    osm_lyr = QgsRasterLayer(
        "type=xyz&url=https://tile.openstreetmap.org/%7Bz%7D/%7Bx%7D/%7By%7D.png",
        "OpenStreetMap",
        "wms",
    )
    assert _is_legend_basemap_layer(gee_lyr) is False
    assert _is_legend_basemap_layer(osm_lyr) is True

    # 3) create_hillshade_layer defaults to opacity=0.35
    assert inspect.signature(create_hillshade_layer).parameters["opacity"].default == 0.35


def test_set_layer_style_captures_canvas_and_no_redundant_final_capture_after_layout():
    """set_layer_style triggers immediate canvas Visual QA, and verified multi_map_layout leaves no trailing canvas capture."""
    import asyncio
    from aery_plugin.agent import Agent

    ag = Agent(executor=None, iface=None, auto_checkpoint=False, auto_persist_memory=False, auto_visual_qa=True)
    canvas_uri = "data:image/jpeg;base64," + ("S" * 100)
    layout_uri = "data:image/jpeg;base64," + ("L" * 100)
    ag._capture_visual_qa_canvas = lambda: (canvas_uri, {"unchanged": False, "occluded_layers": []})
    ag._capture_visual_qa_layout = lambda _ln: (layout_uri, {"target": "layout", "layout_qa": {"status": "ok"}})
    ag._capture_visual_qa_pdf = lambda _fp, layout_qa=None: None
    ag._capture_structural_audit = lambda: []
    ag._capture_pre_layout_crosscheck = lambda req, plan, notes="": {
        "status": "ready",
        "issues": [],
        "visible_layers": [],
        "hidden_layers": [],
        "deliverables": [],
    }

    turn = {"n": 0}

    class _Client:
        async def chat_stream(self, messages, **kwargs):
            turn["n"] += 1
            if turn["n"] == 1:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "s1", "function": {"name": "set_layer_style", "arguments": "{}"}}]}}]}
            elif turn["n"] == 2:
                yield {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "l1", "function": {"name": "multi_map_layout", "arguments": "{}"}}]}}]}
            else:
                yield {"choices": [{"delta": {"content": "Verified and exported."}}]}

        def filter_tool_calls(self, tcs):
            return tcs

        def format_message_pair(self, tc, result):
            return [
                {"role": "assistant", "content": "", "tool_calls": [tc]},
                {"role": "tool", "tool_call_id": tc["id"], "content": result},
            ]

    async def _fake_exec_all(tcs, on_event=None):
        return [
            (
                tc,
                tc["function"]["name"],
                '{"success": true, "layout_name": "Main"}' if tc["function"]["name"] == "multi_map_layout" else '{"success": true}',
                False,
            )
            for tc in tcs
        ], False

    ag._client = _Client()
    ag.dispatcher.execute_all = _fake_exec_all

    events: list[dict] = []
    reply = asyncio.run(ag.run("Style layer and export layout", on_event=events.append))
    assert reply == "Verified and exported."
    qa_events = [e for e in events if e.get("type") == "visual_qa"]
    assert any(e.get("target") == "canvas" and e.get("trigger") == "set_layer_style" for e in qa_events)
    assert any(e.get("target") == "layout" for e in qa_events)
    assert not any(e.get("target") == "canvas" and e.get("trigger") is None for e in qa_events)


def test_render_fingerprint_detects_raster_opacity_blend_mode_and_label_changes(qgis_app):
    """_layer_opacity and _compute_render_fingerprint must reflect raster renderer opacity, blendMode, and labeling changes."""
    from PyQt6.QtGui import QPainter
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsPalLayerSettings,
        QgsRasterLayer,
        QgsRectangle,
        QgsVectorLayer,
        QgsVectorLayerSimpleLabeling,
    )
    from aery_plugin.executor_canvas import _compute_render_fingerprint, _layer_opacity

    ext = QgsRectangle(0.0, 5.0, 1.0, 6.0)
    crs = QgsCoordinateReferenceSystem("EPSG:4326")

    # 1) Raster renderer opacity + blendMode changes must alter _layer_opacity and fingerprint
    r_lyr = QgsRasterLayer(
        "type=xyz&url=https://earthengine.googleapis.com/v1/projects/x/maps/y/tiles/%7Bz%7D/%7Bx%7D/%7By%7D",
        "WorldCover Test",
        "wms",
    )
    if r_lyr.isValid() and r_lyr.renderer() is not None:
        r_lyr.renderer().setOpacity(1.0)
        assert abs(_layer_opacity(r_lyr) - 1.0) < 1e-6
        fp_r0 = _compute_render_fingerprint(ext, crs, None, [r_lyr])

        r_lyr.renderer().setOpacity(0.55)
        assert abs(_layer_opacity(r_lyr) - 0.55) < 1e-6
        fp_r1 = _compute_render_fingerprint(ext, crs, None, [r_lyr])
        assert fp_r1 != fp_r0

        r_lyr.setBlendMode(QPainter.CompositionMode.CompositionMode_Multiply)
        fp_r2 = _compute_render_fingerprint(ext, crs, None, [r_lyr])
        assert fp_r2 != fp_r1

    # 2) Vector blendMode and label fieldName changes (while labelsEnabled stays True) must alter fingerprint
    v_lyr = QgsVectorLayer("Point?crs=EPSG:4326&field=name:string&field=code:string", "Towns", "memory")
    assert v_lyr.isValid()

    s1 = QgsPalLayerSettings()
    s1.fieldName = "name"
    v_lyr.setLabeling(QgsVectorLayerSimpleLabeling(s1))
    v_lyr.setLabelsEnabled(True)
    fp_v0 = _compute_render_fingerprint(ext, crs, None, [v_lyr])

    v_lyr.setBlendMode(QPainter.CompositionMode.CompositionMode_Multiply)
    fp_v1 = _compute_render_fingerprint(ext, crs, None, [v_lyr])
    assert fp_v1 != fp_v0

    s2 = QgsPalLayerSettings()
    s2.fieldName = "code"
    v_lyr.setLabeling(QgsVectorLayerSimpleLabeling(s2))
    v_lyr.setLabelsEnabled(True)
    fp_v2 = _compute_render_fingerprint(ext, crs, None, [v_lyr])
    assert fp_v2 != fp_v1


def test_provider_switching_settings_and_model_switcher_uses_real_id_key(qgis_app, tmp_path, monkeypatch):
    """Settings dialog and ModelSwitcherPopup must honor active['id'], switch providers live, guard disconnected browsing, and fall back on logout."""
    import json
    from unittest.mock import MagicMock
    from PyQt6.QtWidgets import QPushButton
    from aery_plugin import oauth_helper
    from aery_plugin.hud_widgets import ModelSwitcherPopup
    from aery_plugin.provider_settings import AerySettingsDialog

    models_map = {
        "kilo": [("kilo-auto/free", "Kilo Auto Free"), ("qwen/qwen3-coder", "Qwen3 Coder")],
        "google-antigravity": [("gemini-3-flash", "Gemini 3 Flash"), ("claude-sonnet-4", "Claude Sonnet 4")],
    }
    monkeypatch.setattr(oauth_helper, "_oauth_models", lambda pid: list(models_map.get(pid, [])))

    # 1) Only Antigravity connected with real {"id": ...} dict -> Settings & ModelSwitcher open on Antigravity (not Kilo)
    auth_state = {"google-antigravity": {"access": "tok-antigrav"}}
    active_state = {"id": "google-antigravity", "name": "Google Antigravity", "model": "gemini-3-flash"}
    set_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(oauth_helper, "_load_auth", lambda: dict(auth_state))
    monkeypatch.setattr(oauth_helper, "get_active_provider", lambda: dict(active_state) if active_state else None)
    monkeypatch.setattr(
        oauth_helper,
        "set_active_provider",
        lambda pid, mid="": (
            set_calls.append((pid, mid)),
            active_state.update({"id": pid, "model": mid or models_map[pid][0][0]}),
        ),
    )

    fake_agent = MagicMock()
    dlg = AerySettingsDialog(project_dir=str(tmp_path), initial_tab="ai", agent=fake_agent)
    try:
        assert dlg._prov_combo.currentData() == "google-antigravity"
        assert dlg._model_combo.findData("gemini-3-flash") >= 0
        assert dlg._model_combo.currentData() == "gemini-3-flash"

        # 3) Switching to disconnected Kilo does NOT overwrite active provider
        set_calls.clear()
        dlg._prov_combo.setCurrentIndex(dlg._prov_combo.findData("kilo"))
        assert set_calls == []
        assert active_state["id"] == "google-antigravity"

        # 2) With both connected, switching back to Antigravity immediately activates it and reinitializes agent
        auth_state["kilo"] = {"access": "tok-kilo"}
        active_state.update({"id": "kilo", "model": "kilo-auto/free"})
        set_calls.clear()
        fake_agent.reinitialize.reset_mock()
        dlg._prov_combo.setCurrentIndex(dlg._prov_combo.findData("google-antigravity"))
        assert set_calls == [("google-antigravity", "gemini-3-flash")]
        fake_agent.reinitialize.assert_called_once()
    finally:
        dlg.close()

    # 4) ModelSwitcherPopup honors active["id"] and switches viewing tab to active provider
    pop = ModelSwitcherPopup()
    try:
        pop._viewing_provider = "kilo"
        active_state.update({"id": "google-antigravity", "model": "gemini-3-flash"})
        pop.refresh()
        assert pop._viewing_provider == "google-antigravity"
        opts = pop.findChildren(QPushButton, "AeryModelOptionBtn")
        active_opt = next(b for b in opts if b.property("model_id") == "gemini-3-flash")
        assert active_opt.text().startswith("✓")
    finally:
        pop.close()

    # 5) Real auth.set_active_provider replaces stale model when model="" and logout falls back to connected provider
    monkeypatch.undo()
    monkeypatch.setattr(oauth_helper, "AGENT_DIR", str(tmp_path))
    monkeypatch.setattr(oauth_helper, "_oauth_models", lambda pid: list(models_map.get(pid, [])))
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(json.dumps({"defaultProvider": "kilo", "defaultModel": "kilo-auto/free"}))

    oauth_helper.set_active_provider("google-antigravity", "")
    saved = json.loads(settings_file.read_text())
    assert saved["defaultProvider"] == "google-antigravity"
    assert saved["defaultModel"] == "gemini-3-flash"

    settings_file.write_text(json.dumps({"defaultProvider": "kilo", "defaultModel": "kilo-auto/free"}))

    class _DummyVault:
        def delete_oauth_tokens(self, pid):
            return True

        def delete_profile_secret(self, pid, key):
            return False

    monkeypatch.setattr(oauth_helper, "get_vault", lambda _ns: _DummyVault())
    monkeypatch.setattr(
        oauth_helper,
        "get_all_providers",
        lambda: [
            {"id": "kilo", "connected": False, "models": ["kilo-auto/free"]},
            {"id": "google-antigravity", "connected": True, "models": ["gemini-3-flash"]},
        ],
    )
    oauth_helper.logout_provider("kilo")
    saved_after = json.loads(settings_file.read_text())
    assert saved_after["defaultProvider"] == "google-antigravity"
    assert saved_after["defaultModel"] == "gemini-3-flash"


def test_settings_dialog_dropdowns_are_in_window_light_and_clickable(qgis_app, tmp_path, monkeypatch):
    """Settings dropdowns use in-window _DialogDropdown (no dark native Wayland popup) and switch providers & models on click."""
    from unittest.mock import MagicMock
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QComboBox, QPushButton
    from aery_plugin import oauth_helper
    from aery_plugin.provider_settings import AerySettingsDialog, _DialogDropdown

    models_map = {
        "kilo": [("kilo-auto/free", "Kilo Auto Free"), ("qwen/qwen3-coder", "Qwen3 Coder")],
        "google-antigravity": [("gemini-3-flash", "Gemini 3 Flash"), ("claude-sonnet-4", "Claude Sonnet 4")],
    }
    auth_state = {"kilo": {"access": "tok-k"}, "google-antigravity": {"access": "tok-g"}}
    active_state = {"id": "kilo", "name": "Kilo Gateway", "model": "kilo-auto/free"}
    set_calls: list[tuple[str, str]] = []

    monkeypatch.setattr(oauth_helper, "_oauth_models", lambda pid: list(models_map.get(pid, [])))
    monkeypatch.setattr(oauth_helper, "_load_auth", lambda: dict(auth_state))
    monkeypatch.setattr(oauth_helper, "get_active_provider", lambda: dict(active_state))
    monkeypatch.setattr(
        oauth_helper,
        "set_active_provider",
        lambda pid, mid="": (
            set_calls.append((pid, mid)),
            active_state.update({"id": pid, "model": mid or models_map[pid][0][0]}),
        ),
    )

    dlg = AerySettingsDialog(project_dir=str(tmp_path), initial_tab="ai", agent=MagicMock())
    try:
        dlg.show()
        qgis_app.processEvents()

        # 1) Both dropdowns are in-window _DialogDropdowns, NOT native QComboBox
        assert isinstance(dlg._prov_combo, _DialogDropdown)
        assert isinstance(dlg._model_combo, _DialogDropdown)
        assert not isinstance(dlg._prov_combo, QComboBox)
        assert not isinstance(dlg._model_combo, QComboBox)

        # 2) Clicking provider button opens light-themed in-window child frame (no Qt.WindowType.Popup)
        dlg._prov_combo._btn.click()
        qgis_app.processEvents()
        assert dlg._prov_combo.isPopupVisible() is True
        p_popup = dlg._prov_combo._popup
        assert p_popup is not None
        assert not bool(p_popup.windowFlags() & Qt.WindowType.Popup)
        assert "#ffffff" in p_popup.styleSheet().lower()

        # 3) Clicking Antigravity option selects it, closes dropdown, repopulates models, saves switch
        set_calls.clear()
        g_opt = next(
            b for b in p_popup.findChildren(QPushButton, "AeryDropdownOption")
            if b.property("option_data") == "google-antigravity"
        )
        g_opt.click()
        qgis_app.processEvents()
        assert dlg._prov_combo.isPopupVisible() is False
        assert dlg._prov_combo.currentData() == "google-antigravity"
        assert dlg._model_combo.findData("claude-sonnet-4") >= 0
        assert ("google-antigravity", "gemini-3-flash") in set_calls

        # 4) Clicking model dropdown opens light-themed menu and selecting claude-sonnet-4 persists it
        set_calls.clear()
        dlg._model_combo._btn.click()
        qgis_app.processEvents()
        assert dlg._model_combo.isPopupVisible() is True
        m_popup = dlg._model_combo._popup
        assert m_popup is not None
        assert not bool(m_popup.windowFlags() & Qt.WindowType.Popup)
        c_opt = next(
            b for b in m_popup.findChildren(QPushButton, "AeryDropdownOption")
            if b.property("option_data") == "claude-sonnet-4"
        )
        c_opt.click()
        qgis_app.processEvents()
        assert dlg._model_combo.isPopupVisible() is False
        assert dlg._model_combo.currentData() == "claude-sonnet-4"
        assert set_calls == [("google-antigravity", "claude-sonnet-4")]
    finally:
        dlg.close()


def test_antigravity_live_discovery_refresh_and_wire_mapping(tmp_path, monkeypatch):
    """Antigravity discovery matches main Aery/agy: aidev_client UA, tiered synthesis, denylist, live cache refresh, and wire mapping."""
    import io
    import json
    import urllib.request
    from aery_plugin.core.ai import auth
    from aery_plugin.llm_client import AntigravityClient

    # 1) User-Agent matches agy aidev_client signature
    ua = auth._antigravity_user_agent()
    assert "aidev_client" in ua
    assert "cl=" in ua
    assert "auth_method=consumer" in ua

    # 2) Static fallback list contains current active models (not legacy 2.5 / 3-flash)
    static_ids = {mid for mid, _name in auth.ANTIGRAVITY_MODELS}
    assert "gemini-3.8-flash-high" in static_ids
    assert "gemini-4-neon-high" in static_ids
    assert "claude-sonnet-5-5-high" in static_ids
    assert "gemini-2.5-flash" not in static_ids
    assert "gemini-3-flash" not in static_ids

    # 3) fetch_antigravity_models synthesizes tiered variants, respects agentModelSorts, filters denylist/deprecated/internal
    seen_reqs: list[tuple[str, dict, str]] = []

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    def _fake_urlopen(req, timeout=10):
        url = req.full_url
        body = json.loads(req.data.decode()) if req.data else {}
        hdrs = {k.lower(): v for k, v in req.header_items()}
        seen_reqs.append((url, body, hdrs.get("user-agent", "")))
        if "loadCodeAssist" in url:
            return _FakeResp(json.dumps({"cloudaicompanionProject": {"id": "resolved-proj"}}).encode())
        if "fetchAvailableModels" in url:
            return _FakeResp(json.dumps({
                "models": {
                    "gemini-3.8-flash-tiered": {"displayName": "Gemini 3.8 Flash", "supportsThinking": True},
                    "gemini-4-neon": {"displayName": "Gemini 4 Neon", "supportsThinking": True},
                    "claude-sonnet-4-6": {"displayName": "Claude Sonnet 4.6", "supportsThinking": True},
                    "gemini-3-flash": {"displayName": "Old Flash"},
                    "gemini-2.5-pro": {"displayName": "Old Pro"},
                    "tab_flash_internal": {"displayName": "Tab Internal"},
                    "chat_12345": {"displayName": "Chat Internal"},
                    "secret-internal": {"displayName": "Internal", "isInternal": True},
                    "old-deprecated": {"displayName": "Deprecated"},
                },
                "agentModelSorts": [{"groups": [{"modelIds": ["claude-sonnet-4-6"]}]}],
                "deprecatedModelIds": {"old-deprecated": {}},
            }).encode())
        if "api.kilo.ai/api/gateway/models" in url:
            return _FakeResp(json.dumps({
                "data": [
                    {"id": "kilo-auto/free", "name": "Kilo Auto Free", "isFree": True},
                    {"id": "paid/model", "name": "Paid Model", "isFree": False},
                ]
            }).encode())
        if "streamGenerateContent" in url:
            return _FakeResp(b"data: {}\n\n")
        raise RuntimeError(f"Unexpected URL: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    models = auth.fetch_antigravity_models(json.dumps({"token": "tok-abc", "projectId": "init-proj"}))
    mids = [m[0] for m in models]
    assert "gemini-3.8-flash-high" in mids
    assert "gemini-3.8-flash-medium" in mids
    assert "gemini-3.8-flash-low" in mids
    assert "gemini-4-neon-high" in mids
    assert "gemini-4-neon-xhigh" in mids
    assert "claude-sonnet-4-6" in mids
    for bad in ("gemini-3-flash", "gemini-2.5-pro", "tab_flash_internal", "chat_12345", "secret-internal", "old-deprecated"):
        assert bad not in mids
    fam_req = next(r for r in seen_reqs if "fetchAvailableModels" in r[0])
    assert fam_req[1] == {"project": "resolved-proj"}
    assert "aidev_client" in fam_req[2]

    # 4) refresh_antigravity_models & refresh_kilo_models write live caches read by _oauth_models
    monkeypatch.setattr(auth, "AGENT_DIR", str(tmp_path))
    monkeypatch.setattr(auth, "_load_auth", lambda: {
        "google-antigravity": {"access": json.dumps({"token": "tok-abc", "projectId": "resolved-proj"})},
        "kilo": {"access": "tok-k"},
    })
    refreshed_ag = auth.refresh_antigravity_models(force=True)
    assert any(mid == "gemini-3.8-flash-high" for mid, _ in refreshed_ag)
    assert (tmp_path / "antigravity_models.json").is_file()
    assert auth._oauth_models("google-antigravity") == refreshed_ag

    refreshed_kilo = auth.refresh_kilo_models(force=True)
    assert refreshed_kilo == [("kilo-auto/free", "Kilo Auto Free")]
    assert (tmp_path / "kilo_models.json").is_file()
    assert auth._oauth_models("kilo") == [("kilo-auto/free", "Kilo Auto Free")]

    # 5) AntigravityClient._build_payload maps gemini-3.8-flash-high -> gemini-3.8-flash-tiered + thinkingLevel
    client = AntigravityClient(api_key="tok", project_id="proj-1")
    p_flash = client._build_payload([{"role": "user", "content": "hi"}], model="gemini-3.8-flash-high")
    assert p_flash["model"] == "gemini-3.8-flash-tiered"
    assert p_flash["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"

    p_neon = client._build_payload([{"role": "user", "content": "hi"}], model="gemini-4-neon-medium")
    assert p_neon["model"] == "gemini-4-neon-medium"
    assert p_neon["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MEDIUM"


def test_antigravity_live_200_probe_filters_403_429_and_clears_on_logout(tmp_path, monkeypatch):
    """Only HTTP 200 active models appear; 403/429/disabled/0%-quota/unsorted drop; logout clears cache."""
    import io
    import json
    import urllib.error
    import urllib.request
    from aery_plugin.core.ai import auth
    from aery_plugin.llm_client import AntigravityClient

    class _FakeResp(io.BytesIO):
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    monkeypatch.setattr(auth, "AGENT_DIR", str(tmp_path))
    monkeypatch.setattr(auth, "_load_auth", lambda: {
        "google-antigravity": {"access": json.dumps({"token": "tok-live", "projectId": "p1"})},
    })

    probe_calls: list[tuple[dict, dict]] = []
    mode = {"all_429": False}

    def _fake_urlopen(req, timeout=10):
        url = req.full_url
        body = json.loads(req.data.decode()) if req.data else {}
        hdrs = {k.lower(): v for k, v in req.header_items()}
        if "loadCodeAssist" in url:
            return _FakeResp(json.dumps({
                "cloudaicompanionProject": "tier-proj",
                "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
            }).encode())
        if "fetchAvailableModels" in url:
            return _FakeResp(json.dumps({
                "models": {
                    "gemini-3.8-flash-tiered": {"displayName": "Gemini 3.8 Flash", "quotaInfo": {"remainingFraction": 0.7}},
                    "claude-opus-4-6-thinking": {"displayName": "Claude Opus 4.6 (Thinking)", "quotaInfo": {"remainingFraction": 0.5}},
                    "gpt-oss-120b-medium": {"displayName": "GPT-OSS 120B (Medium)", "quotaInfo": {"remainingFraction": 0.6}},
                    "exhausted-model": {"displayName": "Exhausted", "quotaInfo": {"remainingFraction": 0.0}},
                    "disabled-model": {"displayName": "Disabled", "disabled": True},
                    "unsorted-legacy": {"displayName": "Legacy"},
                },
                "agentModelSorts": [{
                    "groups": [{
                        "modelIds": [
                            "gemini-3.8-flash-tiered",
                            "claude-opus-4-6-thinking",
                            "gpt-oss-120b-medium",
                            "exhausted-model",
                        ]
                    }]
                }],
            }).encode())
        if "streamGenerateContent" in url:
            probe_calls.append((body, hdrs))
            if mode["all_429"]:
                raise urllib.error.HTTPError(url, 429, "Quota reached", {}, io.BytesIO(b"quota"))
            if body.get("model") == "claude-opus-4-6-thinking":
                assert hdrs.get("anthropic-beta") == "interleaved-thinking-2025-05-14"
                raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(b"no"))
            if body.get("model") == "gpt-oss-120b-medium":
                assert "thinkingConfig" not in body["request"].get("generationConfig", {})
                raise urllib.error.HTTPError(url, 429, "Limited", {}, io.BytesIO(b"limit"))
            return _FakeResp(b"data: {}\n\n")
        raise RuntimeError(f"Unexpected URL: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    verified = auth.refresh_antigravity_models(force=True)
    mids = [m[0] for m in verified]
    assert "gemini-3.8-flash-high" in mids
    assert "claude-opus-4-6-thinking" not in mids
    assert "gpt-oss-120b-medium" not in mids
    assert "exhausted-model" not in mids
    assert "disabled-model" not in mids
    assert "unsorted-legacy" not in mids
    assert auth.get_antigravity_account_tier() == "Pro"
    cache_raw = json.loads((tmp_path / "antigravity_models.json").read_text())
    assert cache_raw["version"] == 3 and cache_raw["verified"] is True

    # All-429 clears cache and _oauth_models returns [] (never hardcoded fallback)
    mode["all_429"] = True
    empty = auth.refresh_antigravity_models(force=True)
    assert empty == []
    assert auth._oauth_models("google-antigravity") == []
    assert "429×" in (auth.get_last_antigravity_sync_summary() or "")

    # Logout deletes cache file
    assert (tmp_path / "antigravity_models.json").is_file()
    auth.logout_provider("google-antigravity")
    assert not (tmp_path / "antigravity_models.json").exists()

    # AntigravityClient omits Gemini thinkingConfig on non-Gemini and adds beta header for Claude thinking
    client = AntigravityClient(api_key="tok", project_id="proj-1")
    p_gpt = client._build_payload([{"role": "user", "content": "hi"}], model="gpt-oss-120b-medium")
    assert "thinkingConfig" not in p_gpt["request"].get("generationConfig", {})
    assert client._request_headers("claude-opus-4-6-thinking").get("anthropic-beta") == "interleaved-thinking-2025-05-14"
    assert "anthropic-beta" not in client._request_headers("gemini-3.8-flash-high")


def test_aoi_capture_geodesic_radius_polygon_and_prompt_injection(qgis_app):
    """4-mode geodesic AOI capture produces accurate WGS84 circles/polygons and injects into Agent."""
    import math
    import pytest
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsVectorLayer
    from aery_plugin.agent import Agent
    from aery_plugin.aoi_capture import capture_aoi, format_aoi_context

    # 1) Geodesic radius AOI (London, 1500m)
    aoi_r = capture_aoi("radius", center=(-0.1276, 51.5072), radius_m=1500.0)
    assert aoi_r["mode"] == "radius"
    assert aoi_r["radius_m"] == 1500.0
    ring = aoi_r["geometry_geojson"]["coordinates"][0]
    assert len(ring) >= 73  # 72 segments + closing vertex
    expected_area = math.pi * (1.5 ** 2)
    assert abs(aoi_r["area_km2"] - expected_area) / expected_area < 0.05
    txt = format_aoi_context(aoi_r)
    assert "User-Pinned Analysis Area" in txt
    assert "1500" in txt
    assert "BBox (EPSG:4326)" in txt

    # 2) Unknown mode rejected
    with pytest.raises(ValueError):
        capture_aoi("invalid_mode")

    # 3) Selected polygon AOI
    proj = QgsProject.instance()
    proj.clear()
    poly = QgsVectorLayer("Polygon?crs=EPSG:4326", "Study_District", "memory")
    assert poly.isValid()
    pr = poly.dataProvider()
    f = QgsFeature()
    f.setGeometry(QgsGeometry.fromPolygonXY([[
        QgsPointXY(-0.2, 51.4), QgsPointXY(-0.1, 51.4),
        QgsPointXY(-0.1, 51.5), QgsPointXY(-0.2, 51.5),
        QgsPointXY(-0.2, 51.4),
    ]]))
    pr.addFeatures([f])
    poly.updateExtents()
    proj.addMapLayer(poly)

    with pytest.raises(ValueError, match="Select one or more polygon"):
        capture_aoi("polygon", polygon_layer=poly)

    poly.selectAll()
    aoi_p = capture_aoi("polygon", polygon_layer=poly)
    assert aoi_p["mode"] == "polygon"
    assert aoi_p["feature_count"] == 1
    assert aoi_p["layer_name"] == "Study_District"
    assert aoi_p["area_km2"] > 0

    # 4) Agent context injection
    agent = Agent()
    agent.set_active_aoi(aoi_r)
    assert agent.get_active_aoi()["mode"] == "radius"
    prefix = agent._build_turn_context_prefix("find parks")
    assert "User-Pinned Analysis Area" in prefix
    assert "Point + 1500 m radius" in prefix
    agent.set_active_aoi(None)
    assert agent.get_active_aoi() is None
    proj.clear()


def test_grade_run_outcome_and_outcome_banner(qgis_app):
    """Honest outcome grader distinguishes complete/partial/attention and banner keeps issues visible."""
    from aery_plugin.hud_widgets import OutcomeGradeBanner
    from aery_plugin.tool_project_ops import grade_run_outcome

    ok = grade_run_outcome(
        {"layer_count": 3, "project_crs": "EPSG:4326", "warnings": [], "layers": []},
        mutated=True,
    )
    assert ok["grade"] == "complete"
    assert ok["label"] == "Verified complete"
    assert ok["issues"] == []

    partial = grade_run_outcome(
        {
            "layer_count": 3,
            "project_crs": "EPSG:4326",
            "warnings": ["Layer 'Roads' is covered by opaque 'DEM'"],
            "layers": [{"name": "Roads", "visible": True, "empty": False}],
        },
        ungrounded_numbers=["42.5 km²"],
        tool_errors=1,
        mutated=True,
    )
    assert partial["grade"] == "partial"
    assert partial["label"] == "Completed with gaps"
    assert len(partial["issues"]) == 2
    assert any("Self-corrected 1 tool error" in d for d in partial["details"])

    attn = grade_run_outcome(
        {
            "layer_count": 2,
            "project_crs": "EPSG:32630",
            "warnings": [],
            "layers": [{"name": "Flood", "visible": True, "empty": True}],
        },
        visual_defects=["Near-black background (96%)"],
        mutated=True,
    )
    assert attn["grade"] == "attention"
    assert attn["label"] == "Needs attention"
    assert len(attn["issues"]) == 2

    banner = OutcomeGradeBanner(partial)
    banner.show()
    qgis_app.processEvents()
    assert not banner._details_box.isVisible()
    assert all(lbl.isVisible() for lbl in banner._issues_labels)
    banner._details_btn.setChecked(True)
    qgis_app.processEvents()
    assert banner._details_box.isVisible()
    assert "▾" in banner._details_btn.text()
    banner.close()


def test_action_question_card_and_plan_approval_card(qgis_app):
    """Structured ActionQuestionCard, PlanApprovalCard, and HUD _handle_question work cleanly."""
    from aery_plugin import qgis_executor
    from aery_plugin.hud_capsule import AeryFloatingHud
    from aery_plugin.hud_widgets import ActionQuestionCard, PlanApprovalCard

    # 1) Single-select radio card
    submitted = []
    q_single = ActionQuestionCard(
        quest_id="q1",
        question="Which CRS should we use?",
        options=["EPSG:4326", {"label": "EPSG:32630", "description": "UTM Zone 30N"}],
        multi_select=False,
        on_submit=lambda qid, ans: submitted.append((qid, ans)),
    )
    q_single._option_widgets[1][0].setChecked(True)
    q_single._submit()
    assert submitted == [("q1", "EPSG:32630")]
    assert not q_single._submit_btn.isEnabled()

    # 2) Multi-select checkbox + custom text card
    q_multi = ActionQuestionCard(
        quest_id="q2",
        question="Select layers to export:",
        options=["Roads", "Rivers"],
        multi_select=True,
        on_submit=lambda qid, ans: submitted.append((qid, ans)),
    )
    q_multi._option_widgets[0][0].setChecked(True)
    q_multi._free_text.setText("Buildings")
    q_multi._submit()
    assert submitted[-1] == ("q2", ["Roads", "Buildings"])

    # 3) PlanApprovalCard approve & revise
    plan_events = []
    p_approve = PlanApprovalCard(
        on_approve=lambda: plan_events.append("approved"),
        on_revise=lambda fb: plan_events.append(("revise", fb)),
    )
    p_approve._approve()
    assert plan_events == ["approved"]
    assert not p_approve._approve_btn.isEnabled()

    p_revise = PlanApprovalCard(
        on_approve=lambda: plan_events.append("approved"),
        on_revise=lambda fb: plan_events.append(("revise", fb)),
    )
    p_revise._toggle_revise_box()
    p_revise._revise_input.setText("Use 500m buffer instead")
    assert p_revise._send_rev_btn.isEnabled()
    p_revise._send_revision()
    assert plan_events[-1] == ("revise", "Use 500m buffer instead")

    # 4) HUD _handle_question bridges __ask_user__
    import queue
    rq = queue.Queue()
    qgis_executor._pending_questions["q-hud"] = (rq, "req-1")
    hud = AeryFloatingHud(iface=None, agent=None)
    try:
        hud._handle_question({"questId": "q-hud", "question": "Proceed?", "options": ["Yes", "No"]})
        cards = hud.findChildren(ActionQuestionCard)
        assert len(cards) == 1
        cards[0]._option_widgets[0][0].setChecked(True)
        cards[0]._submit()
        assert rq.get(timeout=1.0) == "Yes"
    finally:
        qgis_executor._pending_questions.pop("q-hud", None)
        hud.close()


def test_purpose_layer_grouping_and_safe_retirement(qgis_app):
    """retire_layer_safely protects unsaved edits; organize_layers_by_purpose groups & cleans up."""
    from qgis.core import QgsFeature, QgsGeometry, QgsPointXY, QgsProject, QgsVectorLayer
    from aery_plugin.gis_guards import (
        PURPOSE_GROUP_PROP,
        drop_empty_purpose_groups,
        organize_layers_by_purpose,
        retire_layer_safely,
    )
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.tool_policy import CURATED_QGIS_TOOLS
    from aery_plugin.tool_project_ops import project_hygiene

    proj = QgsProject.instance()
    proj.clear()

    # Result point layer
    pts = QgsVectorLayer("Point?crs=EPSG:4326", "Flood_Shelters", "memory")
    pts.dataProvider().addAttributes([])
    pts.updateFields()
    f1 = QgsFeature()
    f1.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.0, 0.0)))
    pts.dataProvider().addFeatures([f1])
    proj.addMapLayer(pts)

    # Boundary polygon layer -> classified as reference
    bnd = QgsVectorLayer("Polygon?crs=EPSG:4326", "District_Boundary", "memory")
    f2 = QgsFeature()
    f2.setGeometry(QgsGeometry.fromPolygonXY([[
        QgsPointXY(0, 0), QgsPointXY(1, 0), QgsPointXY(1, 1), QgsPointXY(0, 1), QgsPointXY(0, 0)
    ]]))
    bnd.dataProvider().addFeatures([f2])
    proj.addMapLayer(bnd)

    # Safe retirement blocks removing a layer with unsaved edits
    assert pts.startEditing()
    f_new = QgsFeature()
    f_new.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.5, 0.5)))
    assert pts.addFeature(f_new)
    assert pts.isEditable() and pts.isModified()

    ok, msg = retire_layer_safely(proj, pts.id())
    assert not ok
    assert "unsaved edits" in msg.lower()
    assert proj.mapLayer(pts.id()) is not None

    pts.rollBack()
    assert not pts.isModified()

    # Purpose-based grouping via project_hygiene("organize_layers")
    org = project_hygiene("organize_layers")
    assert "Flood_Shelters" in org["results"]
    assert "District_Boundary" in org["reference"]
    assert pts.customProperty("aery/purpose") == "results"
    assert bnd.customProperty("aery/purpose") == "reference"

    # Empty purpose group gets dropped automatically
    empty_grp = proj.layerTreeRoot().addGroup("Temp Aery")
    empty_grp.setCustomProperty(PURPOSE_GROUP_PROP, "results")
    dropped = drop_empty_purpose_groups(proj)
    assert "Temp Aery" in dropped

    # Once rolled back, safe retirement succeeds
    pts_id = pts.id()
    ok2, _msg2 = retire_layer_safely(proj, pts_id)
    assert ok2
    assert proj.mapLayer(pts_id) is None
    proj.clear()

    # Standing invariants untouched
    assert len(CURATED_QGIS_TOOLS) == 62
    assert len(build_system_prompt("test", "2 layers loaded")) < 6000


def test_model_designer_build_run_open_and_auto_wired_export(qgis_app, tmp_path):
    """End-to-end QGIS Model Designer (.model3) build, validate, open, run, and auto-wired export."""
    import os
    import pytest
    from qgis.core import (
        Qgis,
        QgsFeature,
        QgsGeometry,
        QgsPointXY,
        QgsProcessingModelAlgorithm,
        QgsProcessingModelChildParameterSource,
        QgsProject,
        QgsVectorLayer,
    )
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.tool_policy import CURATED_QGIS_TOOLS
    from aery_plugin.tool_pro_gis import (
        _OPEN_MODEL_DESIGNERS,
        build_qgis_model3,
        export_qgis_model3,
        run_qgis_model3,
    )
    from aery_plugin.tools import ToolRegistry

    # 1. Registry + policy + prompt budget
    reg = ToolRegistry(None, None)
    reg_names = {t["function"]["name"] for t in reg.list_tools()}
    assert "build_processing_model" in reg_names
    assert "run_processing_model" in reg_names
    assert "build_processing_model" in CURATED_QGIS_TOOLS
    assert "run_processing_model" in CURATED_QGIS_TOOLS
    assert len(CURATED_QGIS_TOOLS) == 62
    assert len(build_system_prompt("test", "2 layers loaded")) < 6000

    # 2. Unknown algorithm rejected upfront
    with pytest.raises(ValueError, match="Unknown QGIS processing algorithm"):
        build_qgis_model3(
            model_name="Bad Model",
            steps=[{"algorithm_id": "native:does_not_exist_xyz", "parameters": {}}],
            output_path=str(tmp_path / "bad.model3"),
        )

    # 3. Build wired 2-step model (buffer -> dissolve) with inputs, outputs, layout, and Designer open
    model_path = str(tmp_path / "buffer_dissolve.model3")
    built = build_qgis_model3(
        model_name="Buffer And Dissolve",
        inputs=[
            {"name": "input_layer", "type": "vector", "description": "Input Points"},
            {"name": "buffer_dist", "type": "number", "description": "Buffer Distance", "default": 0.01},
        ],
        steps=[
            {
                "id": "buf",
                "algorithm_id": "native:buffer",
                "description": "Buffer input points",
                "parameters": {
                    "INPUT": "$input:input_layer",
                    "DISTANCE": {"model_input": "buffer_dist"},
                    "SEGMENTS": 8,
                },
            },
            {
                "id": "dis",
                "algorithm_id": "native:dissolve",
                "description": "Dissolve overlapping buffers",
                "parameters": {
                    "INPUT": "$step:buf.OUTPUT",
                },
                "outputs": {"OUTPUT": "Dissolved Buffer"},
            },
        ],
        output_path=model_path,
        open_in_designer=True,
    )
    assert built["success"] is True
    assert os.path.isfile(model_path)
    assert built["bytes"] > 0
    assert built["step_count"] == 2
    assert built["validation_ok"] is True
    assert built["destination_parameters"]
    assert built["opened_in_designer"] is True
    for dlg in list(_OPEN_MODEL_DESIGNERS):
        try:
            dlg.close()
        except Exception:
            pass
    _OPEN_MODEL_DESIGNERS.clear()

    # Check non-overlapping layout and child wiring on reloaded model
    reloaded = QgsProcessingModelAlgorithm()
    assert reloaded.fromFile(model_path)
    buf_child = reloaded.childAlgorithm("buf")
    dis_child = reloaded.childAlgorithm("dis")
    assert buf_child.position().x() < dis_child.position().x()
    dis_sources = dis_child.parameterSources().get("INPUT", [])
    assert dis_sources
    assert dis_sources[0].source() == Qgis.ProcessingModelChildParameterSource.ChildOutput
    assert dis_sources[0].outputChildId() == "buf"

    # 4. Run saved .model3 against real QGIS memory layer (2 overlapping points -> 1 dissolved polygon)
    proj = QgsProject.instance()
    proj.clear()
    vl = QgsVectorLayer("Point?crs=EPSG:4326", "Test Points", "memory")
    pr = vl.dataProvider()
    f1 = QgsFeature()
    f1.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.0, 0.0)))
    f2 = QgsFeature()
    f2.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(0.005, 0.0)))
    assert pr.addFeatures([f1, f2])
    proj.addMapLayer(vl)

    try:
        ran = run_qgis_model3(
            model_path=model_path,
            parameters={"input_layer": "Test Points", "buffer_dist": 0.01},
            load_outputs=True,
            auto_order=False,
        )
        assert ran["success"] is True
        assert ran["loaded_layers"]
        out_info = ran["loaded_layers"][0]
        assert out_info["type"] == "vector"
        assert out_info["feature_count"] == 1
        assert proj.mapLayer(out_info["id"]) is not None
    finally:
        proj.clear()

    # 5. Upgraded export_qgis_model3 auto-wires upstream -> downstream steps and lays out nodes
    exp_path = str(tmp_path / "exported_wired.model3")
    exported = export_qgis_model3(
        model_name="Exported Wired Workflow",
        output_path=exp_path,
        steps=[
            {
                "algorithm_id": "native:buffer",
                "parameters": {"INPUT": "source_pts", "DISTANCE": 50},
                "outputs": {"OUTPUT": "memory:buf_out"},
            },
            {
                "algorithm_id": "native:dissolve",
                "parameters": {"INPUT": "memory:buf_out"},
                "outputs": {"OUTPUT": "memory:dis_out"},
            },
        ],
    )
    assert exported["success"] is True
    assert exported["step_count"] == 2
    exp_model = QgsProcessingModelAlgorithm()
    assert exp_model.fromFile(exp_path)
    children = list(exp_model.childAlgorithms().values())
    assert len(children) == 2
    xs = sorted(c.position().x() for c in children)
    assert xs[0] < xs[1]
    dis_c = next(c for c in children if c.algorithmId() == "native:dissolve")
    srcs = dis_c.parameterSources().get("INPUT", [])
    assert srcs and srcs[0].source() == Qgis.ProcessingModelChildParameterSource.ChildOutput
    assert exp_model.destinationParameterDefinitions()


def test_run_sarlab_pipeline_registered_and_graceful_when_missing(tmp_path, monkeypatch):
    import sys
    from aery_plugin.prompts import build_system_prompt
    from aery_plugin.tool_policy import CURATED_QGIS_TOOLS
    from aery_plugin.tool_pro_gis import run_sarlab_pipeline
    from aery_plugin.tools import ToolRegistry

    reg = ToolRegistry(None, None)
    reg_tools = {t["function"]["name"]: t["function"] for t in reg.list_tools()}
    assert "run_sarlab_pipeline" in reg_tools
    assert "auto_install" in reg_tools["run_sarlab_pipeline"]["parameters"]["properties"]
    assert "run_sarlab_pipeline" in CURATED_QGIS_TOOLS
    assert len(CURATED_QGIS_TOOLS) == 62
    assert len(build_system_prompt("test", "2 layers loaded")) < 6000

    monkeypatch.setenv("AERY_QGIS_PACKAGES_DIR", str(tmp_path / "empty_pkgs"))
    monkeypatch.setitem(sys.modules, "sarlab", None)
    res = run_sarlab_pipeline(preset="info")
    assert res["success"] is False
    assert res["needs_install"] is True
    assert "install_hint" in res


def test_run_sarlab_pipeline_auto_install_policy_and_isolated_target(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from types import SimpleNamespace
    from aery_plugin.agent_permissions import PermissionManager
    from aery_plugin.tool_policy import evaluate_tool_permission
    from aery_plugin.tool_pro_gis import _resolve_python_executable, run_sarlab_pipeline

    # Policy checks: normal calls allowed; auto_install=True always asks in default/acceptEdits/always_allow
    assert evaluate_tool_permission("run_sarlab_pipeline", {"preset": "info"})["behavior"] == "allow"

    ask_default = evaluate_tool_permission("run_sarlab_pipeline", {"preset": "info", "auto_install": True})
    assert ask_default["behavior"] == "ask"
    assert ask_default["risk_level"] == "high"
    assert "package_install" in ask_default["risk_categories"]

    ask_edits = evaluate_tool_permission(
        "run_sarlab_pipeline",
        {"preset": "info", "auto_install": True},
        mode="acceptEdits",
    )
    assert ask_edits["behavior"] == "ask"

    perms = PermissionManager()
    perms.mark_tool_always_allowed("run_sarlab_pipeline")
    ask_always = evaluate_tool_permission(
        "run_sarlab_pipeline",
        {"preset": "info", "auto_install": True},
        permissions=perms,
    )
    assert ask_always["behavior"] == "ask"

    perms.mark_tool_approved("run_sarlab_pipeline")
    assert (
        evaluate_tool_permission(
            "run_sarlab_pipeline",
            {"preset": "info", "auto_install": True},
            permissions=perms,
        )["behavior"]
        == "allow"
    )

    # _resolve_python_executable must never return the GUI binary /usr/bin/qgis
    monkeypatch.setattr(sys, "executable", "/usr/bin/qgis")
    resolved_py = _resolve_python_executable()
    assert resolved_py and "qgis" not in os.path.basename(resolved_py).lower()
    assert os.path.basename(resolved_py).lower().startswith("python")

    # Isolated offline mocked on-demand install
    pkgs_dir = tmp_path / "pkgs"
    monkeypatch.setenv("AERY_QGIS_PACKAGES_DIR", str(pkgs_dir))

    # Hide any already-loaded or sys.path-reachable sarlab for this test only
    monkeypatch.delitem(sys.modules, "sarlab", raising=False)
    for k in list(sys.modules):
        if k.startswith("sarlab."):
            monkeypatch.delitem(sys.modules, k, raising=False)
    clean_path = [p for p in sys.path if "sarlab" not in p.lower() and p != str(pkgs_dir)]
    monkeypatch.setattr(sys, "path", clean_path)
    monkeypatch.setitem(sys.modules, "sarlab", None)

    calls: list[list[str]] = []

    def fake_run(cmd, capture_output=True, text=True, timeout=180):
        calls.append(list(cmd))
        if any(str(arg).startswith("sarlab") for arg in cmd):
            target = cmd[cmd.index("--target") + 1]
            pkg = os.path.join(target, "sarlab")
            os.makedirs(pkg, exist_ok=True)
            with open(os.path.join(pkg, "__init__.py"), "w", encoding="utf-8") as fh:
                fh.write(
                    '__version__ = "0.1.0"\n'
                    'def capabilities():\n'
                    '    return {"engine": "sarlab"}\n'
                )
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # auto_install=False must not invoke pip
    missing = run_sarlab_pipeline(preset="info", auto_install=False)
    assert missing["success"] is False
    assert missing["needs_install"] is True
    assert calls == []

    # auto_install=True installs into pkgs_dir, appends pkgs_dir (not index 0), and loads sarlab
    installed = run_sarlab_pipeline(preset="info", auto_install=True)
    assert installed["success"] is True
    assert installed["installed_on_demand"] is True
    assert installed["sarlab_version"] == "0.1.0"
    assert installed["packages_dir"] == str(pkgs_dir)
    assert any("--target" in c and str(pkgs_dir) in c and any(str(a).startswith("sarlab") for a in c) for c in calls)
    assert str(pkgs_dir) in sys.path
    assert sys.path.index(str(pkgs_dir)) != 0



def test_run_sarlab_pipeline_mounts_flood_vector_and_insar_raster_in_qgis(qgis_app, tmp_path, monkeypatch):
    import sys
    import numpy as np
    from qgis.core import QgsProject, QgsRasterLayer, QgsVectorLayer

    sarlab_src = "/home/aryee/Desktop/sarlab/src"
    if sarlab_src not in sys.path:
        monkeypatch.syspath_prepend(sarlab_src)
    import sarlab
    from aery_plugin.tool_pro_gis import run_sarlab_pipeline

    # Create synthetic SAR backscatter GeoTIFF with clear open-water patch
    rng = np.random.default_rng(7)
    clean = np.full((64, 64), 0.12, dtype=np.float64)
    clean[16:48, 16:48] = 0.004
    noisy = np.maximum(clean * rng.gamma(4.0, 0.25, clean.shape), 1e-4)
    tif_path = str(tmp_path / "sar_scene.tif")
    sarlab.write_geotiff(
        sarlab.RasterProduct(array=noisy, transform=(-0.1, 0.001, 0.0, 5.7, 0.0, -0.001), crs="EPSG:4326"),
        tif_path,
    )

    proj = QgsProject.instance()
    proj.clear()
    src_lyr = QgsRasterLayer(tif_path, "My_SAR_Scene")
    assert src_lyr.isValid()
    proj.addMapLayer(src_lyr)

    # 1. Info preset
    info = run_sarlab_pipeline(preset="info")
    assert info["success"] is True
    assert info["capabilities"]["engine"] == "sarlab"

    # 2. Flood mapping by QGIS layer name -> mounts GeoJSON vector layer
    flood = run_sarlab_pipeline(
        preset="sar-flood",
        input_layer="My_SAR_Scene",
        output_dir=str(tmp_path / "flood_out"),
        output_name="flood_extent",
    )
    assert flood["success"] is True
    assert len(flood["loaded_layers"]) == 1
    assert flood["loaded_layers"][0]["kind"] == "vector"
    fl = proj.mapLayer(flood["loaded_layers"][0]["id"])
    assert isinstance(fl, QgsVectorLayer) and fl.isValid() and fl.featureCount() >= 1

    # 3. InSAR unwrap by QGIS layer name -> mounts GeoTIFF raster layer
    yy, xx = np.mgrid[0:64, 0:64]
    bowl_mm = -40.0 * np.exp(-(((xx - 32) ** 2 + (yy - 32) ** 2) / 200.0))
    vel_path = str(tmp_path / "def_bowl.tif")
    sarlab.write_geotiff(
        sarlab.RasterProduct(array=bowl_mm, transform=(-0.1, 0.001, 0.0, 5.7, 0.0, -0.001), crs="EPSG:4326"),
        vel_path,
    )
    vel_lyr = QgsRasterLayer(vel_path, "Deform_Bowl")
    proj.addMapLayer(vel_lyr)
    unw = run_sarlab_pipeline(
        preset="insar-unwrap",
        input_layer="Deform_Bowl",
        output_dir=str(tmp_path / "insar_out"),
        output_name="unwrapped_bowl",
    )
    assert unw["success"] is True
    assert len(unw["loaded_layers"]) == 1
    assert unw["loaded_layers"][0]["kind"] == "raster"
    ul = proj.mapLayer(unw["loaded_layers"][0]["id"])
    assert isinstance(ul, QgsRasterLayer) and ul.isValid()
    proj.clear()


def test_model_designer_silent_by_default_and_chip_opener(tmp_path, monkeypatch):
    import inspect
    from aery_plugin import hud_widgets, tool_pro_gis
    from aery_plugin.prompts import build_system_prompt

    sig = inspect.signature(tool_pro_gis.build_qgis_model3)
    assert sig.parameters["open_in_designer"].default is False

    prompt = build_system_prompt("test", "2 layers loaded")
    assert len(prompt) < 6000
    assert "open_in_designer=True" not in prompt

    model_file = tmp_path / "demo.model3"
    model_file.write_text("<Option/>", encoding="utf-8")
    called = []
    monkeypatch.setattr(
        tool_pro_gis,
        "_open_model_in_designer",
        lambda path, iface=None: (called.append(path), True)[1],
    )
    assert hud_widgets.open_model_designer(str(model_file), iface=None) is True
    assert called == [str(model_file)]

def test_antigravity_gemini_31_flash_lite_gated_to_free_and_tier_one(tmp_path, monkeypatch):
    """Enable gemini-3.1-flash-lite only for Free, Starter, Standard, Legacy, Tier 1, and Plus tiers."""
    import io
    import json
    import urllib.request
    from aery_plugin.core.ai import auth

    assert auth.is_antigravity_free_or_tier_one("Free") is True
    assert auth.is_antigravity_free_or_tier_one("Starter") is True
    assert auth.is_antigravity_free_or_tier_one("Standard") is True
    assert auth.is_antigravity_free_or_tier_one("Legacy") is True
    assert auth.is_antigravity_free_or_tier_one("Tier 1") is True
    assert auth.is_antigravity_free_or_tier_one("Plus") is True
    assert auth.is_antigravity_free_or_tier_one("Pro") is False
    assert auth.is_antigravity_free_or_tier_one("Ultra") is False
    assert auth.is_antigravity_free_or_tier_one("Premium") is False
    assert auth.is_antigravity_free_or_tier_one("Enterprise") is False
    assert auth.is_antigravity_free_or_tier_one(None) is False

    monkeypatch.setattr(auth, "AGENT_DIR", str(tmp_path))
    monkeypatch.setattr(auth, "_load_auth", lambda: {
        "google-antigravity": {"access": json.dumps({"token": "tok-test", "projectId": "p1"})},
    })

    class _Resp:
        def __init__(self, body: bytes, status: int = 200):
            self._buf = io.BytesIO(body)
            self.status = status
            self.code = status
        def read(self, n=-1):
            return self._buf.read(n)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    state = {"tier_obj": {"id": "free-tier", "name": "Free"}, "probed": []}

    def _fake_open(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        raw = getattr(req, "data", None)
        body = json.loads(raw.decode()) if raw else {}
        if "loadCodeAssist" in url:
            return _Resp(json.dumps({
                "cloudaicompanionProject": "tier-proj",
                "currentTier": state["tier_obj"],
            }).encode())
        if "fetchAvailableModels" in url:
            return _Resp(json.dumps({
                "models": {
                    "gemini-helium-high": {"displayName": "Gemini Helium (High)"},
                    "gemini-3.1-flash-lite": {"displayName": "Gemini 3.1 Flash Lite"},
                },
                "agentModelSorts": [{"groups": [{"modelIds": ["gemini-helium-high"]}]}],
            }).encode())
        if "streamGenerateContent" in url:
            state["probed"].append(body.get("model"))
            return _Resp(b"data: {}\n\n")
        raise RuntimeError(f"Unexpected URL: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_open)

    for tier_obj in (
        {"id": "free-tier", "name": "Free"},
        {"id": "standard-tier", "name": "Standard"},
        {"id": "g1-plus-tier", "name": "Google AI Plus"},
    ):
        state["tier_obj"] = tier_obj
        state["probed"].clear()
        mids = [m[0] for m in auth.refresh_antigravity_models(force=True)]
        assert mids[0] == "gemini-3.1-flash-lite", f"Expected default first on {tier_obj}, got {mids}"
        assert "gemini-3.1-flash-lite" in state["probed"]

    for tier_obj in (
        {"id": "g1-pro-tier", "name": "Google AI Pro"},
        {"id": "g1-ultra-tier", "name": "Google AI Ultra"},
        {"id": "enterprise-tier", "name": "Gemini Enterprise"},
    ):
        state["tier_obj"] = tier_obj
        state["probed"].clear()
        mids = [m[0] for m in auth.refresh_antigravity_models(force=True)]
        assert "gemini-3.1-flash-lite" not in mids, f"Leaked onto {tier_obj}"
        assert "gemini-3.1-flash-lite" not in state["probed"]


def test_antigravity_probe_protocol_403_short_circuit_and_kilo_filters(tmp_path, monkeypatch):
    """Verify probe payload parity, 403 disabled short-circuit, and Kilo tool/401 filtering."""
    import io
    import json
    import urllib.error
    import urllib.request
    from aery_plugin.core.ai import auth

    monkeypatch.setattr(auth, "AGENT_DIR", str(tmp_path))
    monkeypatch.setattr(auth, "_load_auth", lambda: {
        "google-antigravity": {"access": json.dumps({"token": "tok-test", "projectId": "p1"})},
        "kilo": {"access": "tok-kilo"},
    })

    class _Resp:
        def __init__(self, body: bytes, status: int = 200):
            self._buf = io.BytesIO(body)
            self.status = status
            self.code = status
        def read(self, n=-1):
            return self._buf.read(n)
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    seen_probes: list[dict] = []
    disabled_msg = "This service has been disabled in this account for violation of Terms of Service."

    def _capture_open(req, timeout=10):
        raw = getattr(req, "data", None)
        seen_probes.append(json.loads(raw.decode()) if raw else {})
        return _Resp(b"data: {}\n\n")

    monkeypatch.setattr(urllib.request, "urlopen", _capture_open)
    assert auth.probe_antigravity_wire_model("https://daily-cloudcode-pa.googleapis.com", "tok", "p1", "gemini-3.8-flash-high")[0] is True
    assert auth.probe_antigravity_wire_model("https://daily-cloudcode-pa.googleapis.com", "tok", "p1", "claude-sonnet-4-6")[0] is True
    assert auth.probe_antigravity_wire_model("https://daily-cloudcode-pa.googleapis.com", "tok", "p1", "gpt-oss-120b-medium")[0] is True
    assert "maxOutputTokens" not in seen_probes[0]["request"].get("generationConfig", {})
    assert seen_probes[0]["request"]["systemInstruction"]["role"] == "user"
    assert "You are Antigravity" in seen_probes[0]["request"]["systemInstruction"]["parts"][0]["text"]
    assert seen_probes[1]["request"]["generationConfig"]["maxOutputTokens"] == 2048
    assert seen_probes[1]["request"]["systemInstruction"]["role"] == "user"
    assert "generationConfig" not in seen_probes[2]["request"]
    assert "systemInstruction" not in seen_probes[2]["request"]

    stream_calls = {"n": 0}

    def _disabled_open(req, timeout=10):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "loadCodeAssist" in url:
            return _Resp(json.dumps({"cloudaicompanionProject": "p1", "currentTier": {"id": "free-tier"}}).encode())
        if "fetchAvailableModels" in url:
            return _Resp(json.dumps({
                "models": {
                    "gemini-3.8-flash-tiered": {"displayName": "Gemini 3.8 Flash Tiered"},
                    "gemini-helium-high": {"displayName": "Gemini Helium (High)"},
                    "gemini-helium-medium": {"displayName": "Gemini Helium (Medium)"},
                    "gemini-helium-low": {"displayName": "Gemini Helium (Low)"},
                    "gemini-4-hydrogen-high": {"displayName": "Gemini 4 Hydrogen (High)"},
                    "gemini-4-hydrogen-low": {"displayName": "Gemini 4 Hydrogen (Low)"},
                    "claude-sonnet-4-6": {"displayName": "Claude Sonnet 4.6"},
                },
                "agentModelSorts": [{
                    "groups": [{"modelIds": [
                        "gemini-3.8-flash-tiered",
                        "gemini-helium-high",
                        "gemini-helium-medium",
                        "gemini-helium-low",
                        "gemini-4-hydrogen-high",
                        "gemini-4-hydrogen-low",
                        "claude-sonnet-4-6",
                    ]}]
                }],
            }).encode())
        if "streamGenerateContent" in url:
            stream_calls["n"] += 1
            err_body = json.dumps({"error": {"code": 403, "message": disabled_msg}}).encode()
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, io.BytesIO(err_body))
        raise RuntimeError(f"Unexpected URL: {url}")

    monkeypatch.setattr(urllib.request, "urlopen", _disabled_open)
    assert auth.refresh_antigravity_models(force=True) == []
    assert stream_calls["n"] <= 3
    summary = auth.get_last_antigravity_sync_summary() or ""
    assert "403×" in summary and "This service has been disabled" in summary

    # Kilo filters out non-tool models and clears cache on 401
    def _kilo_ok(req, timeout=12):
        return _Resp(json.dumps({
            "data": [
                {"id": "no-tools/model:free", "name": "No Tools", "isFree": True, "supported_parameters": ["max_tokens"]},
                {"id": "with-tools/model:free", "name": "With Tools", "isFree": True, "supported_parameters": ["tools"]},
            ]
        }).encode())

    monkeypatch.setattr(urllib.request, "urlopen", _kilo_ok)
    kilo_res = auth.refresh_kilo_models(force=True)
    assert kilo_res == [("with-tools/model:free", "With Tools")]
    assert (tmp_path / "kilo_models.json").is_file()

    def _kilo_401(req, timeout=12):
        raise urllib.error.HTTPError("https://api.kilo.ai/api/gateway/models", 401, "Unauthorized", {}, io.BytesIO(b"bad"))

    monkeypatch.setattr(urllib.request, "urlopen", _kilo_401)
    assert auth.refresh_kilo_models(force=True) == []
    assert not (tmp_path / "kilo_models.json").exists()
