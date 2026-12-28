"""Classifies and formats tool execution errors with actionable hints."""

import re
import json
import traceback
from typing import Any


_PATTERNS: list[tuple[str, "re.Pattern[str]", str]] = [
    (
        "name_error",
        re.compile(r"^NameError:\s+name\s+'([^']+)'\s+is\s+not\s+defined"),
        "Variable {0} is not defined. If you created it earlier in this session, "
        "it may have been lost between turns — re-establish it. If it's a layer or "
        "algorithm parameter, use resolve_layer() / processing.run() helpers.",
    ),
    (
        "type_error_qgsfield",
        re.compile(r"^TypeError:\s+QgsField\(\):\s+arguments\s+did\s+not\s+match"),
        "QgsField does not accept raw integers or QVariant members for the type "
        "argument in PyQt6. Use QMetaType.Type.QString / .Int / .Double (e.g. "
        "QgsField('name', QMetaType.Type.QString)).",
    ),
    (
        "type_error",
        re.compile(
            r"^TypeError:\s+(\w+)\(\)\s+got\s+an\s+unexpected\s+keyword\s+argument\s+'([^']+)'"
        ),
        "Function {0} does not accept keyword argument '{1}'. Check the function "
        "signature — common offenders: set_layer_style_simple expects (layer_id, "
        "style_type, color_or_ramp, column), not (layer_id, color).",
    ),
    (
        "layer_tree_order_api",
        re.compile(r".*QgsLayerTree.*has no attribute 'setChildOrder'.*", re.I),
        "QgsLayerTree has no setChildOrder() in QGIS 4. Use the dedicated reorder_layers tool instead of manually modifying layerTreeRoot() or calling project.clear().",
    ),
    (
        "deleted_qgis_layer",
        re.compile(r".*wrapped C/C\+\+ object of type Qgs(?:Raster|Vector|Map)Layer has been deleted.*", re.I),
        "A layer object was deleted (often by removeChildNode/project.clear). Re-fetch layers via QgsProject.instance().mapLayers() and use the dedicated reorder_layers / remove_layer tools instead of project.clear().",
    ),
    (
        "renderer_classname_missing",
        re.compile(r".*Renderer.*has no attribute 'className'.*", re.I),
        "QGIS raster/vector renderers have no .className() attribute. Use renderer.type() or type(renderer).__name__.",
    ),
    (
        "simple_labeling_setformat",
        re.compile(r".*QgsVectorLayerSimpleLabeling.*has no attribute 'setFormat'.*", re.I),
        "Call setFormat(text_format) on QgsPalLayerSettings, not QgsVectorLayerSimpleLabeling (or use set_layer_style(..., label_field=...)).",
    ),
    (
        "savevectorlayer_not_found",
        re.compile(r".*Algorithm 'native:savevectorlayer' not found.*", re.I),
        "There is no 'native:savevectorlayer' algorithm; use the export_layer tool or 'native:savefeatures'.",
    ),
    (
        "layout_page_collection_setpagesize",
        re.compile(r".*QgsLayoutPageCollection.*has no attribute 'setPageSize'.*", re.I),
        "Call setPageSize(...) on layout.pageCollection().page(0) (after layout.initializeDefaults()), not on QgsLayoutPageCollection — or use the multi_map_layout tool.",
    ),
    (
        "blend_mode_type_mismatch",
        re.compile(r".*setBlendMode.*unexpected type.*BlendMode.*", re.I),
        "QgsMapLayer.setBlendMode() requires QPainter.CompositionMode (or QgsPainting.getCompositionMode(Qgis.BlendMode.X)), not Qgis.BlendMode directly. Prefer set_layer_style(layer_name=..., blend_mode='multiply'/'normal').",
    ),
    (
        "composition_mode_normal",
        re.compile(r".*CompositionMode.*has no attribute 'CompositionMode_Normal'.*", re.I),
        "QPainter.CompositionMode has no 'CompositionMode_Normal'. Use QPainter.CompositionMode.CompositionMode_SourceOver, or prefer set_layer_style(layer_name=..., blend_mode='normal').",
    ),
    (
        "gdal_co_options_misuse",
        re.compile(r".*(?:Too few arguments for '-co'|Unknown option name '-co'|gdaldem.*-co).*", re.I),
        "GDAL OPTIONS is strictly for KEY=VALUE creation options (e.g. COMPRESS=LZW|TILED=YES), not CLI flags like '-z 5.0'. Use dedicated parameters (Z_FACTOR, ALTITUDE, AZIMUTH, SCALE) or create_hillshade_layer.",
    ),
    (
        "qgsproject_setpath",
        re.compile(r".*QgsProject.*has no attribute 'setPath'.*", re.I),
        "QgsProject has no setPath() method. Use QgsProject.instance().setFileName(path) or QgsProject.instance().write(path).",
    ),
    (
        "map_theme_api",
        re.compile(
            r".*(?:QgsMapThemeCollection.*(?:createMapThemeRecords?|createMapThemeState|addMapTheme|mapThemeRecords|applyTheme\(\):|insert\(\):)|MapThemeLayerRecord.*has no attribute 'setVisible').*",
            re.I,
        ),
        "Use the dedicated save_map_theme(theme_name=...), load_map_theme(theme_name=...), and list_map_themes() tools instead of calling QgsMapThemeCollection methods directly.",
    ),
    (
        "processing_initialize",
        re.compile(r".*module 'processing' has no attribute 'initialize'.*", re.I),
        "Processing is already initialized inside QGIS — remove processing.initialize().",
    ),
    (
        "linesymbol_setsize",
        re.compile(r".*QgsLineSymbol.*has no attribute 'setSize'.*", re.I),
        "QgsLineSymbol uses setWidth(...), not setSize(...) (or use set_layer_style).",
    ),
    (
        "textformat_setbold",
        re.compile(r".*QgsTextFormat.*has no attribute 'setBold'.*", re.I),
        "Set bold on QFont (font.setBold(True); text_format.setFont(font)), not directly on QgsTextFormat.",
    ),
    (
        "pal_setfilter",
        re.compile(r".*QgsPalLayerSettings.*has no attribute '(?:setFilter|subExpression)'.*", re.I),
        "QgsPalLayerSettings has no setFilter()/subExpression. Use isExpression=True with fieldName=\"if(\\\"dist_km\\\" > 3.5, \\\"name\\\", '')\", or QgsRuleBasedLabeling.",
    ),
    (
        "pal_settextformat",
        re.compile(r".*QgsPalLayerSettings.*has no attribute 'setTextFormat'.*", re.I),
        "QgsPalLayerSettings uses setFormat(text_format), not setTextFormat() (or call set_layer_style with label_field).",
    ),
    (
        "action_on_existing_file",
        re.compile(r".*ActionOnExistingFile.*has no attribute.*", re.I),
        "Use QgsVectorFileWriter.ActionOnExistingFile.CreateOrOverwriteLayer to append/update a GPKG table, or call export_layer(..., table_name=..., append=True).",
    ),
    (
        "qgsfeature_items",
        re.compile(r".*QgsFeature.*has no attribute 'items'.*", re.I),
        "QgsFeature has no .items() in standard PyQGIS; use {f.name(): feat[f.name()] for f in feat.fields()}.",
    ),
    (
        "colorramp_item_case",
        re.compile(r".*QgsColorRampShader.*has no attribute 'ColorrampItem'.*", re.I),
        "In QGIS 4, use QgsColorRampShader.ColorRampItem (capital R), not ColorrampItem.",
    ),
    (
        "unknown_algorithm_param",
        re.compile(r".*Algorithm '[^']+' has no parameter '[^']+'.*", re.I),
        "Check valid parameter names in the error message or call get_algorithm_parameters before retrying.",
    ),
    (
        "qgsvectorlayer_already_layer",
        re.compile(r".*QgsVectorLayer\(\): argument 1 has unexpected type 'QgsVectorLayer'.*", re.I),
        "processing.run(..., {'OUTPUT': 'memory:...'}) already returns a live QgsVectorLayer object — use it directly instead of wrapping it in QgsVectorLayer(...) or str(...).",
    ),
    (
        "gdal_wkb_module",
        re.compile(r".*module 'osgeo\.gdal' has no attribute 'wkb.*", re.I),
        "Geometry type constants like wkbPolygon/wkbPoint/wkbLineString live in osgeo.ogr (e.g. ogr.wkbPolygon), not osgeo.gdal.",
    ),
    (
        "gpkg_provider_uri",
        re.compile(r".*Unable to load gpkg provider.*", re.I),
        "Do not pass 'gpkg:/path:layer' URIs as OUTPUT; pass a plain file path '/path/out.gpkg' or use export_layer(..., table_name=..., append=True).",
    ),
    (
        "label_placement_typo",
        re.compile(r".*LabelPlacement.*has no attribute 'OrderedPositionAroundPoint'.*", re.I),
        "Use Qgis.LabelPlacement.OrderedPositionsAroundPoint (plural 'Positions').",
    ),
    (
        "writeasvectorformat_v3",
        re.compile(r".*QgsVectorFileWriter\.writeAsVectorFormat\(\):.*", re.I),
        "Use QgsVectorFileWriter.writeAsVectorFormatV3(layer, path, QgsProject.instance().transformContext(), opts) with actionOnExistingFile=CreateOrOverwriteLayer to append GPKG tables, or call export_layer(..., append=True).",
    ),
    (
        "qgsstringvector_import",
        re.compile(r".*cannot import name 'QgsStringVector'.*", re.I),
        "QgsStringVector does not exist in QGIS 4 / PyQt6; pass a plain Python list[str].",
    ),
    (
        "qgis_core_qvariant_missing",
        re.compile(r".*module 'qgis\.core' has no attribute 'QVariant'.*", re.I),
        "QVariant is not in qgis.core in QGIS 4 / PyQt6. Use QMetaType.Type.QString / .Int / .Double (from PyQt6.QtCore import QMetaType).",
    ),
    (
        "layout_label_adjust_size",
        re.compile(r".*QgsLayoutItemLabel.*has no attribute 'adjustSizeTo(?:Content|Width)'.*", re.I),
        "Use label.adjustSizeToText() instead of adjustSizeToContent/Width, or call the multi_map_layout tool.",
    ),
    (
        "str_no_featurecount",
        re.compile(r".*'str' object has no attribute 'featureCount'.*", re.I),
        "processing.run()['OUTPUT'] returns a file path string when OUTPUT is a file path — wrap it in QgsVectorLayer(path, 'name', 'ogr') or use 'TEMPORARY_OUTPUT'.",
    ),
    (
        "no_module_gdal",
        re.compile(r".*No module named 'gdal'.*", re.I),
        "In QGIS Python, import GDAL via 'from osgeo import gdal' (not 'import gdal').",
    ),
    (
        "raster_band_stats_mean",
        re.compile(r".*QgsRasterBandStats.*has no attribute 'meanValue'.*", re.I),
        "QgsRasterBandStats uses .mean (not .meanValue), plus .minimumValue, .maximumValue, .stdDev.",
    ),
    (
        "ogr_driver_empty",
        re.compile(r".*OGR driver for '' not found.*", re.I),
        "Pass a plain file path '/path/out.gpkg' as OUTPUT plus LAYER_NAME='table' (not 'path.gpkg|layername=...' or 'ogr:dbname=...'), or use export_layer(..., table_name=..., append=True).",
    ),
    (
        "qgstextbuffer_typo",
        re.compile(r".*cannot import name 'QgsTextBuffer'.*", re.I),
        "Use QgsTextBufferSettings (from qgis.core import QgsTextBufferSettings), not QgsTextBuffer, or use set_layer_style(..., label_field=...).",
    ),
    (
        "layout_scalebar_setmap",
        re.compile(r".*QgsLayoutItemScaleBar.*has no attribute 'setMap'.*", re.I),
        "Use scalebar.setLinkedMap(map_item) instead of setMap(), or call the multi_map_layout tool.",
    ),
    (
        "layout_scalebar_segment_width",
        re.compile(r".*QgsLayoutItemScaleBar.*has no attribute 'setSegmentWidth'.*", re.I),
        "Use scalebar.setUnitsPerSegment(...) instead of setSegmentWidth(), or call the multi_map_layout tool.",
    ),
    (
        "attribute_error",
        re.compile(r"^AttributeError:\s+'([^']+)'\s+object\s+has\s+no\s+attribute\s+'([^']+)'"),
        "Object {0} has no attribute '{1}'. If this is a string holding a layer "
        "name/ID, resolve it first with resolve_layer(). If it's a real QGIS "
        "object, verify the API name against the QGIS version.",
    ),
    (
        "key_error",
        re.compile(r"^KeyError:\s+'([^']+)'"),
        "Key '{0}' is missing. For feature attributes, the field may not exist on "
        "the layer — use layer.fields().names() to list available fields. For "
        "dict keys, check the processing algorithm parameters.",
    ),
    (
        "index_error",
        re.compile(r"^IndexError:\s+list\s+index\s+out\s+of\s+range"),
        "List index out of range. Check that the list is non-empty before indexing "
        "(e.g. `if layers: layer = layers[0]`) or use `next(iter, None)`.",
    ),
    (
        "not_subscriptable",
        re.compile(r"^TypeError:\s+'([^']+)'\s+object\s+is\s+not\s+subscriptable"),
        "{0} is not subscriptable. layer.getFeatures() returns a "
        "QgsFeatureIterator — use `next(layer.getFeatures(), None)` instead of "
        "getFeatures()[0].",
    ),
    (
        "qgis_3d_import_module",
        re.compile(
            r".*cannot import name 'Qgs(?:3D|TerrainSettings|DemTerrain|FlatTerrain|OnlineDemTerrain|Camera|LayoutItem3D)[^']*' from 'qgis\.(?:gui|core)'.*",
            re.I,
        ),
        "In QGIS 4, 3D map/terrain classes (Qgs3DMapCanvas, Qgs3DMapSettings, QgsDemTerrainSettings, QgsCameraPose, etc.) live in 'qgis._3d', not 'qgis.gui' or 'qgis.core'. Use 'from qgis._3d import Qgs3DMapCanvas, Qgs3DMapSettings, QgsDemTerrainSettings'.",
    ),
    (
        "processing_import_from_core",
        re.compile(r".*cannot import name '[Pp]rocessing' from 'qgis\.core'.*", re.I),
        "Processing is not in 'qgis.core'. Use 'import processing' (already available in globals) or call run_processing_algorithm.",
    ),
    (
        "qwkb_import_error",
        re.compile(r".*cannot import name 'QWKB' from 'qgis\.core'.*", re.I),
        "Use 'QgsWkbTypes' instead of 'QWKB' in qgis.core.",
    ),
    (
        "maplayerfromstring_args",
        re.compile(r".*QgsProcessingUtils\.mapLayerFromString.*not enough arguments.*", re.I),
        "QgsProcessingUtils.mapLayerFromString(layer_str, context) requires a QgsProcessingContext as the second argument. Note processing.run() already returns live QgsMapLayer objects for memory:/TEMPORARY_OUTPUT.",
    ),
    (
        "qgs_module_typo",
        re.compile(r".*No module named 'qgs'.*", re.I),
        "Typo: module name is 'qgis' (e.g. 'from qgis.core import ...'), not 'qgs'.",
    ),
    (
        "import_error",
        re.compile(r"^ImportError:\s+(?:cannot\s+import\s+name\s+)'?([^'\s]+)'?"),
        "Cannot import {0}. If the error reads \"cannot import name X from "
        "'qgis.core'\", the symbol is a PyQt6 type, not a QGIS one — Qt, "
        "QMetaType, QVariant and QFont come from PyQt6.QtCore, and QColor from "
        "PyQt6.QtGui. Never `from qgis.core import QMetaType`. Otherwise "
        "verify the class exists in this QGIS version's API (PyQGIS docs). "
        "Known QGIS 4 / PyQt6 gotchas: QgsSymbolLayerList and "
        "QgsSymbolLayerV2 do NOT exist — use QgsFillSymbol/QgsLineSymbol/"
        "QgsMarkerSymbol.createSimple. Check discovery/help for the correct "
        "symbol name before importing.",
    ),
    (
        "sandbox_violation",
        re.compile(r"^.*Sandbox violation"),
        "Sandbox blocked this call. Check the TOOL RULES for forbidden builtins "
        "(type, open, __import__). Use the dedicated tool (run_shell, "
        "run_python_script) for unrestricted Python.",
    ),
    (
        "execution_timeout",
        re.compile(r"^(?:RuntimeError:\s+)?QGIS execution timed out after (\d+)s"),
        "Execution exceeded the {0}s deadline. The operation is too heavy to "
        "run whole: for remote rasters (COG over /vsicurl/, Azure/S3), "
        "constrain the region before processing — pass TARGET_EXTENT to "
        "gdal:warpreproject, clip to the area of interest first, or load a "
        "smaller COG overview. For heavy vector layers, add a spatial or "
        "attribute filter before the operation. Then retry the smaller job.",
    ),
    (
        "gpkg_unique_fid_constraint",
        re.compile(r".*UNIQUE constraint failed.*\.fid.*", re.I),
        "GeoPackage export failed due to duplicate 'fid' values (common after native:multiparttosingleparts). Use the export_layer tool (which auto-drops duplicate 'fid' so GPKG assigns fresh unique IDs), or drop 'fid' via native:deletecolumn before saving.",
    ),
    (
        "algorithm_failed",
        re.compile(r"^RuntimeError:\s+Algorithm\s+'([^']+)'\s+failed"),
        "Algorithm {0} failed. Consult the QGIS manual for this algorithm "
        "(its Help/Help in the Processing toolbox, or the online user-manual "
        "page for the installed QGIS version) before retrying. Common causes: "
        "(1) wrong parameter types — pass numbers as 150.0 not '150'; (2) "
        "'OUTPUT' must be 'TEMPORARY_OUTPUT' for memory layers, never "
        "'memory:'; (3) layer reference needs to be resolved from name/ID; "
        "(4) the algorithm's own wrapper may be unreliable in this QGIS "
        "version — check quickosm:* / native:* implementation, e.g. missing "
        "self. on an internal helper.",
    ),
]



# Extra GIS-specific patterns appended to _PATTERNS at import time.
_GIS_EXTRA_PATTERNS = [
    (
        "crs_mismatch",
        __import__("re").compile(r".*(?:crs|coordinate reference system).*(?:mismatch|differ|not match)", __import__("re").I),
        "CRS mismatch detected. Reproject one layer to match the other before spatial operations, or set the target CRS explicitly in the algorithm parameters.",
    ),
    (
        "invalid_geometry",
        __import__("re").compile(r".*invalid geometry.*", __import__("re").I),
        "Invalid geometry encountered. Run native:fixgeometries on the layer before analysis.",
    ),
    (
        "remote_cog_not_found",
        __import__("re").compile(r".*could not load source layer.*vsicurl.*not found.*", __import__("re").I),
        "Remote COG could not be loaded. Download it locally first or verify the URL is accessible. Use /vsicurl/ prefix for HTTP-accessible COGs.",
    ),
    (
        "layer_not_found",
        __import__("re").compile(r".*(?:layer|input).*(?:not found|does not exist|could not be loaded)", __import__("re").I),
        "Layer/input not found. Verify the layer name or id with get_project_context before retrying.",
    ),
    (
        "raster_nodata",
        __import__("re").compile(r".*(?:nodata|no data|empty raster|all values nodata).*", __import__("re").I),
        "Raster appears empty or all nodata. Check source path, band selection, and extent; clip to a valid study area first.",
    ),
    (
        "qgis_import_capitalization",
        __import__("re").compile(r".*cannot import name 'QGis' from 'qgis.core'.*", __import__("re").I),
        "QGIS 4 uses 'Qgis' (lowercase i), not 'QGis'. Use 'from qgis.core import Qgis' or avoid Qgis entirely. Prefer dedicated tools over run_qgis_code.",
    ),
    (
        "addmaplayer_str",
        __import__("re").compile(r".*addMapLayer.*unexpected type.*str.*", __import__("re").I),
        "QgsProject.addMapLayer() requires a QgsVectorLayer/QgsRasterLayer object, not a string ID/path. Resolve the layer first: layer = QgsProject.instance().mapLayer(id) or QgsVectorLayer(path, name, 'ogr').",
    ),
    (
        "treeroot_attribute",
        __import__("re").compile(r".*QgsProject.*treeRoot.*", __import__("re").I),
        "QgsProject has no 'treeRoot' attribute. Use QgsProject.instance().layerTreeRoot() instead.",
    ),
    (
        "clip_output_format",
        __import__("re").compile(r".*cliprasterbymasklayer.*output format.*invalid.*", __import__("re").I),
        "gdal:cliprasterbymasklayer output format invalid. Set OUTPUT to a .tif file path (not 'TEMPORARY_OUTPUT' or memory:). Use a local .tif path like '/tmp/clipped.tif'.",
    ),
    (
        "missing_import",
        __import__("re").compile(r".*name '(QgsStyle|QgsRasterTransparency|QgsRasterLayer|QgsVectorLayer)' is not defined.*", __import__("re").I),
        "Missing import. Add 'from qgis.core import QgsStyle, QgsRasterTransparency, QgsRasterLayer, QgsVectorLayer' at the top of your run_qgis_code. Prefer the set_layer_style tool instead of writing styling code manually.",
    ),
    (
        "raster_transparency_api",
        __import__("re").compile(r".*TransparentSingleValueRange.*", __import__("re").I),
        "QgsRasterTransparency has no 'TransparentSingleValueRange' in QGIS 4. Use 'TransparentSingleValuePixel' instead, or use the set_layer_style tool for simple styling.",
    ),
    (
        "degenerate_extent",
        __import__("re").compile(r".*(?:degenerate|extent.*invalid|xmin.*==.*xmax|ymin.*==.*ymax).*", __import__("re").I),
        "Raster has a degenerate extent (xmin==xmax or ymin==ymax). Clip it to a known boundary polygon first, then reload the clipped output.",
    ),
    (
        "raster_custom_transparency",
        __import__("re").compile(r".*customRasterTransparency.*", __import__("re").I),
        "QGIS 4 removed 'customRasterTransparency' from QgsRasterLayer. Use layer.renderer().setOpacity() for transparency, or use the set_layer_style tool instead of run_qgis_code.",
    ),
    (
        "raster_transparency_pixel_list",
        __import__("re").compile(r".*setTransparentPixelList.*", __import__("re").I),
        "QgsRasterTransparency has no 'setTransparentPixelList' in QGIS 4. Use addTransparentSingleValuePixel() or configure transparency via the layer renderer. Prefer set_layer_style tool.",
    ),
    (
        "undefined_shader",
        __import__("re").compile(r".*name 'shader' is not defined.*", __import__("re").I),
        "Undefined variable 'shader'. Define it first: 'shader = QgsColorRampShader()' with proper constructor args. Or better, use set_layer_style tool instead of run_qgis_code.",
    ),
    (
        "pseudo_color_renderer_arg",
        __import__("re").compile(r".*QgsSingleBandPseudoColorRenderer.*unexpected type.*QgsColorRampShader.*", __import__("re").I),
        "QgsSingleBandPseudoColorRenderer constructor expects a QgsColorRampShader as the shader arg, not a renderer. Check QGIS 4 signature: QgsSingleBandPseudoColorRenderer(provider, band, shader). Use set_layer_style tool instead.",
    ),
    (
        "raster_dataprovider_all",
        __import__("re").compile(r".*QgsRasterDataProvider.*has no attribute 'All'.*", __import__("re").I),
        "QgsRasterDataProvider has no 'All' in QGIS 4. Use Qgis.RasterBandStats.All (note: 'Qgis' lowercase i) or just omit stats flag. Prefer dedicated tools over run_qgis_code.",
    ),
    (
        "bbox_type_error",
        __import__("re").compile(r".*Parameter 'bbox' expected array, got str.*", __import__("re").I),
        "bbox must be a list/array of 4 numbers, not a string. Pass bbox=[west, south, east, north] as a Python list.",
    ),
    (
        "raster_setvisible",
        __import__("re").compile(r".*QgsRasterLayer.*has no attribute 'setVisible'.*", __import__("re").I),
        "QgsRasterLayer has no setVisible() in QGIS 4. Use the layer tree: layerTreeRoot().findLayer(layer.id()).setItemVisibilityChecked(True/False), or use the toggle_layer_visibility tool instead of run_qgis_code.",
    ),
    (
        "layer_tree_node_deleted",
        __import__("re").compile(r".*wrapped c/c\+\+ object of type qgslayertreelayer has been deleted.*", __import__("re").I),
        "Never call root.removeChildNode(node) to reorder layers — it deletes the layer permanently. Use the reorder_layers tool instead.",
    ),
    (
        "str_setname_gdal_output",
        __import__("re").compile(r".*'str' object has no attribute 'setName'.*", __import__("re").I),
        "gdal:* Processing algorithms return a file path string (not a QgsRasterLayer/QgsVectorLayer object). Load the path with QgsRasterLayer(out, name) or QgsVectorLayer(out, name, 'ogr') instead of calling .setName() on it.",
    ),
    (
        "clip_output_format_invalid",
        __import__("re").compile(r".*cliprasterbymasklayer.*output format.*invalid.*", __import__("re").I),
        "gdal:cliprasterbymasklayer output format invalid. Use a .tif output path like '/tmp/clipped.tif', not TEMPORARY_OUTPUT or memory:. Ensure mask and raster share the same CRS.",
    ),
    (
        "missing_odc_module",
        __import__("re").compile(r".*No module named 'odc'.*", __import__("re").I),
        "The 'odc' module is not installed. Use built-in QGIS processing or rasterio instead. Do not attempt to import odc.",
    ),
    (
        "undefined_variable",
        __import__("re").compile(r".*name '(v|shader|extent)' is not defined.*", __import__("re").I),
        "Undefined variable in generated code. Define all variables before use. Prefer dedicated tools over run_qgis_code to avoid variable scoping issues.",
    ),
]
_PATTERNS.extend(_GIS_EXTRA_PATTERNS)

# Prepend highly specific patterns ahead of generic catch-alls (name_error, attribute_error, etc.)
_PATTERNS[:0] = [
    (
        "simulated_analysis_blocked",
        __import__("re").compile(r".*Blocked simulated/synthetic analysis in run_qgis_code.*", __import__("re").I),
        "Do NOT simulate, mock, or hardcode analysis statistics in run_qgis_code. Use real data and tools (run_gee_script, run_processing_algorithm, analyze_spatial_stats, analyze_hydrology, analyze_network) to compute every figure you report.",
    ),
    (
        "gee_roi_undefined",
        __import__("re").compile(r".*NameError:\s*name 'roi' is not defined.*", __import__("re").I),
        "'roi' is only pre-injected in run_gee_script when you pass clip_layer='<boundary layer name>'. Re-call run_gee_script with clip_layer set, or define roi = ee.Geometry.Rectangle([w, s, e, n]).",
    ),
    (
        "gee_project_not_found",
        __import__("re").compile(r".*Project 'projects/[^']+' not found.*", __import__("re").I),
        "Do not call ee.Initialize(project=...) manually in run_qgis_code — use the run_gee_script tool, which uses the user's authenticated GEE project automatically.",
    ),
    (
        "fillsinks_not_found",
        __import__("re").compile(r".*Algorithm 'native:fillsinks' not found.*", __import__("re").I),
        "Use 'native:fillsinkswangliu' (parameter MIN_SLOPE, not MINSLOPE) or the built-in Wave 2 hydrology tool instead of 'native:fillsinks'.",
    ),
    (
        "qgis_api_mismatch",
        __import__("re").compile(r".*has no attribute 'setMinimumMaximumEnhancement'.*", __import__("re").I),
        "QGIS API version mismatch (setMinimumMaximumEnhancement removed in QGIS 4). This is a QGIS internal styling issue, not a data problem. Skip raster auto-styling and proceed with the workflow; the layer is still loaded correctly.",
    ),
]
RETRYABLE_CATEGORIES = frozenset({
    "algorithm_failed",
})


def classify(error: BaseException) -> dict[str, Any]:
    """Classify an exception and return a structured envelope."""
    raw = str(error)
    type_name = type(error).__name__
    first_line = raw.split("\n", 1)[0].strip()
    if not first_line.startswith(type_name + ":"):
        first_line = f"{type_name}: {first_line}"

    for category, pattern, hint_template in _PATTERNS:
        m = pattern.match(first_line)
        if m:
            try:
                hint = hint_template.format(*m.groups())
            except (IndexError, KeyError):
                hint = hint_template
            return {
                "category": category,
                "message": first_line,
                "hint": hint,
                "retryable": category in RETRYABLE_CATEGORIES,
                "traceback": traceback.format_exc(),
            }

    return {
        "category": "unknown",
        "message": first_line or raw,
        "hint": None,
        "retryable": False,
        "traceback": traceback.format_exc(),
    }


def format_for_agent(error: BaseException) -> str:
    """Return a human-readable string for the agent with hint appended."""
    env = classify(error)
    parts = [env["message"]]
    if env["hint"]:
        parts.append(f"\nHint: {env['hint']}")
    else:
        parts.append("\nHint: (no hint available for this error category)")
    parts.append(
        f"\nCategory: {env['category']} | Retryable: {'yes' if env['retryable'] else 'no'}"
    )
    return "\n".join(parts)


def format_structured(error: BaseException) -> str:
    """Return a JSON string with the structured envelope (no traceback)."""
    env = classify(error)
    out = {
        "category": env["category"],
        "message": env["message"],
        "hint": env["hint"],
        "retryable": env["retryable"],
    }
    return json.dumps(out, indent=2)


def classify_from_string(error_str: str) -> dict[str, Any]:
    """Classify a pre-formatted error string (no exception object available)."""
    raw = error_str or ""
    first_line = raw.split("\n", 1)[0].strip()

    for category, pattern, hint_template in _PATTERNS:
        m = pattern.match(first_line)
        if m:
            try:
                hint = hint_template.format(*m.groups())
            except (IndexError, KeyError):
                hint = hint_template
            return {
                "category": category,
                "message": first_line,
                "hint": hint,
                "retryable": category in RETRYABLE_CATEGORIES,
                "traceback": "",
            }

    return {
        "category": "unknown",
        "message": first_line or raw,
        "hint": None,
        "retryable": False,
        "traceback": "",
    }


def wrap_tool_error(tool_name: str, error_str: str) -> str:
    """Wrap a tool error string with hint and category for the agent.

    Returns the original string with hint and category appended on new lines.
    If the error is unknown, returns the original string unchanged.
    """
    env = classify_from_string(error_str)
    if env["category"] == "unknown" and not env["hint"]:
        return error_str
    parts = [
        error_str,
        "",
        f"[Aery error classifier] Category: {env['category']} | Tool: {tool_name}",
    ]
    if env["hint"]:
        parts.append(f"Hint: {env['hint']}")
    if env["retryable"]:
        parts.append("(This error category is often transient — retry may succeed.)")
    return "\n".join(parts)
