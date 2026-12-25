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
    chip_texts = [b.text() for b in hud._chips_wrap.findChildren(QPushButton)]
    assert "Schema: parcels" in chip_texts
    assert "Style parcels" in chip_texts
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
    assert len(names) == 45
    assert names == CURATED_QGIS_TOOLS

    for required in (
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

    # Subsequent normal and layer-removing QGIS code auto-allow
    assert reg.check_permission("run_qgis_code", {}, "x = 2")["behavior"] == "allow"
    assert reg.check_permission(
        "run_qgis_code", {}, "QgsProject.instance().removeMapLayer(lid)"
    )["behavior"] == "allow"

    # Survives per-turn reset AND Clear Chat (reset_session)
    perms.reset()
    assert reg.check_permission("run_qgis_code", {}, "x = 3")["behavior"] == "allow"
    perms.reset_session()
    assert reg.check_permission(
        "run_qgis_code", {}, "QgsProject.instance().removeMapLayer(lid)"
    )["behavior"] == "allow"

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
    assert "Accra roads" in layers_txt and "Accra roads (vector/Line, 0 features, visible)" in layers_txt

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

        # Switch to GEE mode -> opens directly into IDE at GEE_IDE_WIDTH (no Bot submode)
        hud.toggle_workspace_mode()
        assert hud._workspace_mode == "gee"
        assert hud.is_expanded is True
        assert hud._mode_switch_btn.text() == "Aery"
        assert hud._brand_title.text() == "AERY GEE"
        assert hud._card.width() == GEE_IDE_WIDTH
        assert hud._gee_widget.current_submode() == "ide"

        # Toggle back to AeryQGIS
        hud.toggle_workspace_mode()
        assert hud._workspace_mode == "aery"
        assert hud._mode_switch_btn.text() == "GEE"
        assert hud._brand_title.text() == "AERYQGIS"
        assert hud._card.width() == CAPSULE_WIDTH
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
        assert "Load" in btn_texts
        assert "Save" in btn_texts
        assert not any("Suggest" in t for t in btn_texts)
        assert not w._load_btn.isHidden()
        assert not w._save_btn.isHidden()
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

        assert hasattr(w, "_ide_ai_input")
        assert hasattr(w, "_fix_ai_btn")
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

    # Adding another GEE layer places it at index 0 (above existing layer)
    base = QgsVectorLayer("Polygon?crs=EPSG:4326", "Base Poly", "memory")
    proj.addMapLayer(base, False)
    proj.layerTreeRoot().insertLayer(0, base)
    mount_gee_results_in_qgis({
        **run_res,
        "layers": [{
            "name": "Top NDVI",
            "tile_url": "https://earthengine.googleapis.com/v1/maps/ndvi/tiles/{z}/{x}/{y}",
            "shown": True,
            "opacity": 1.0,
        }],
    }, iface=_Iface())
    first_node = proj.layerTreeRoot().children()[0]
    assert first_node.name() == "Top NDVI"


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
