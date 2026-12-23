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
    assert "gemini-3-fl" in hud._provider_btn.text()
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

    # Second turn with unchanged viewport & layers omits both
    asyncio.run(agent.run("Elaborate please"))
    assert "Current viewport:" not in seen_prompts[1]
    assert "Current layers:" not in seen_prompts[1]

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
        "capture_canvas",
        "PyQt6",
        "2 layers loaded",
    ):
        assert token in prompt


def test_curated_tool_registry_surface():
    from aery_plugin.tools import CURATED_QGIS_TOOLS, ToolRegistry

    reg = ToolRegistry(executor=None, iface=None, agent=None)
    names = set(reg._tools.keys())
    assert len(names) == 39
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
    ):
        schema = reg._tools[eo_tool]["parameters"]
        assert schema["type"] == "object"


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
