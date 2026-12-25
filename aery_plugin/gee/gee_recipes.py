"""Native Python ``ee`` recipes, color palettes, offline catalog, and saved scripts."""

from __future__ import annotations

import ast
import json
import os
import re
import time
from typing import Any, Optional

DEFAULT_SAVED_SCRIPTS_PATH = os.path.expanduser("~/.local/share/aery_qgis/gee_scripts.json")

GEE_PALETTES: list[dict[str, Any]] = [
    {
        "id": "rdylgn",
        "label": "RdYlGn (Vegetation / NDVI)",
        "colors": ["#d73027", "#fc8d59", "#fee08b", "#d9ef8b", "#91cf60", "#1a9850"],
    },
    {
        "id": "viridis",
        "label": "Viridis (Perceptual)",
        "colors": ["#440154", "#3b528b", "#21918c", "#5ec962", "#fde725"],
    },
    {
        "id": "turbo",
        "label": "Turbo (High Contrast)",
        "colors": ["#30123b", "#4662d7", "#36aaf9", "#1ae4b6", "#72fe5e", "#c8ef34", "#faba39", "#e4460a", "#7a0403"],
    },
    {
        "id": "inferno",
        "label": "Inferno (Thermal / LST)",
        "colors": ["#000004", "#420a68", "#932667", "#dd513a", "#fca50a", "#fcffa4"],
    },
    {
        "id": "blues",
        "label": "Blues (Precipitation / Water)",
        "colors": ["#f7fbff", "#c6dbef", "#6baed6", "#2171b5", "#08306b"],
    },
    {
        "id": "terrain",
        "label": "Terrain (Elevation / DEM)",
        "colors": ["#006837", "#78c679", "#ffffcc", "#d9b382", "#8c510a", "#f5f5f5"],
    },
    {
        "id": "dynamic_world",
        "label": "Dynamic World (9-Class LULC)",
        "colors": ["#419bdf", "#397d49", "#88b053", "#7a87c6", "#e49635", "#dfc35a", "#c4281b", "#a59b8f", "#b39fe1"],
    },
    {
        "id": "dnbr",
        "label": "dNBR (Burn Severity)",
        "colors": ["#1a9850", "#91cf60", "#d9ef8b", "#fee08b", "#fc8d59", "#d73027"],
    },
]

VIEWPORT_ROI_PYTHON_SNIPPET = """# Active QGIS viewport ROI (falls back to a compact region if zoomed out globally)
b = Map.getBounds()
span_lng = abs(b[2] - b[0]) if b else 999.0
span_lat = abs(b[3] - b[1]) if b else 999.0
is_zoomed_in = bool(b and 0 < span_lng <= 8 and 0 < span_lat <= 8)
cx = max(-179.0, min(179.0, (b[0] + b[2]) / 2.0)) if b else -0.20
cy = max(-60.0, min(60.0, (b[1] + b[3]) / 2.0)) if b else 5.56
if is_zoomed_in:
    roi = ee.Geometry.Rectangle([max(-179.9, b[0]), max(-85.0, b[1]), min(179.9, b[2]), min(85.0, b[3])])
else:
    roi = ee.Geometry.Rectangle([cx - 0.25, cy - 0.20, cx + 0.25, cy + 0.20])
    Map.setCenter(cx, cy, 10)"""

GEE_RECIPES: list[dict[str, Any]] = [
    {
        "id": "s2-ndvi",
        "slash": "/ndvi",
        "title": "Sentinel-2 Cloud-Free NDVI",
        "category": "Optical",
        "asset_id": "COPERNICUS/S2_SR_HARMONIZED",
        "description": "Cloud-filtered 10m Sentinel-2 vegetation vigor index for the active viewport.",
        "default_vis": {"min": 0.0, "max": 0.85, "palette_id": "rdylgn"},
        "code": f"""# Sentinel-2 Surface Reflectance — Cloud-Free NDVI
{VIEWPORT_ROI_PYTHON_SNIPPET}

s2 = (
    ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
    .filterBounds(roi)
    .filterDate('2025-01-01', '2026-01-01')
    .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 20))
    .median()
    .clip(roi)
)
ndvi = s2.normalizedDifference(['B8', 'B4']).rename('NDVI')

Map.addLayer(ndvi, {{
    'min': 0.0,
    'max': 0.85,
    'palette': ['#d73027', '#fc8d59', '#fee08b', '#d9ef8b', '#91cf60', '#1a9850'],
}}, 'Sentinel-2 NDVI')
print('Mounted Sentinel-2 NDVI over ROI')""",
    },
    {
        "id": "s2-rgb",
        "slash": "/rgb",
        "title": "Sentinel-2 True Color (RGB)",
        "category": "Optical",
        "asset_id": "COPERNICUS/S2_SR_HARMONIZED",
        "description": "10m natural color median composite using bands B4, B3, B2.",
        "default_vis": {"bands": "B4,B3,B2", "min": 0, "max": 3000, "palette_id": ""},
        "code": f"""# Sentinel-2 True Color Composite (10m)
{VIEWPORT_ROI_PYTHON_SNIPPET}

rgb = (
    ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
    .filterBounds(roi)
    .filterDate('2025-01-01', '2026-01-01')
    .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 15))
    .median()
    .clip(roi)
)

Map.addLayer(rgb, {{
    'bands': ['B4', 'B3', 'B2'],
    'min': 0,
    'max': 3000,
}}, 'Sentinel-2 RGB')
print('Mounted Sentinel-2 RGB')""",
    },
    {
        "id": "dynamic-world",
        "slash": "/lulc",
        "title": "Dynamic World 10m LULC",
        "category": "Land Cover",
        "asset_id": "GOOGLE/DYNAMICWORLD/V1",
        "description": "Near real-time 9-class global land cover mode mosaic.",
        "default_vis": {"bands": "label_mode", "min": 0, "max": 8, "palette_id": "dynamic_world"},
        "code": f"""# Dynamic World V1 — 10m Land Cover Mode Mosaic
{VIEWPORT_ROI_PYTHON_SNIPPET}

dw = (
    ee.ImageCollection('GOOGLE/DYNAMICWORLD/V1')
    .filterBounds(roi)
    .filterDate('2025-01-01', '2026-01-01')
    .select('label')
    .reduce(ee.Reducer.mode())
    .clip(roi)
)

Map.addLayer(dw, {{
    'min': 0,
    'max': 8,
    'palette': ['#419bdf', '#397d49', '#88b053', '#7a87c6', '#e49635', '#dfc35a', '#c4281b', '#a59b8f', '#b39fe1'],
}}, 'Dynamic World LULC')
print('Mounted Dynamic World 10m LULC')""",
    },
    {
        "id": "s1-sar",
        "slash": "/sar",
        "title": "Sentinel-1 SAR Backscatter",
        "category": "SAR",
        "asset_id": "COPERNICUS/S1_GRD",
        "description": "All-weather Sentinel-1 IW VV/VH median radar composite.",
        "default_vis": {"bands": "VV", "min": -20, "max": 0, "palette_id": ""},
        "code": f"""# Sentinel-1 C-Band SAR (VV Backscatter, dB)
{VIEWPORT_ROI_PYTHON_SNIPPET}

s1 = (
    ee.ImageCollection('COPERNICUS/S1_GRD')
    .filterBounds(roi)
    .filterDate('2025-01-01', '2026-01-01')
    .filter(ee.Filter.eq('instrumentMode', 'IW'))
    .filter(ee.Filter.listContains('transmitterReceiverPolarisation', 'VV'))
    .select('VV')
    .median()
    .clip(roi)
)

Map.addLayer(s1, {{'min': -20, 'max': 0}}, 'Sentinel-1 VV (dB)')
print('Mounted Sentinel-1 VV radar backscatter')""",
    },
    {
        "id": "copernicus-dem",
        "slash": "/dem",
        "title": "Copernicus 30m DEM & Hillshade",
        "category": "Terrain",
        "asset_id": "COPERNICUS/DEM/GLO30",
        "description": "Global 30m elevation model paired with shaded relief.",
        "default_vis": {"bands": "DEM", "min": 0, "max": 600, "palette_id": "terrain"},
        "code": f"""# Copernicus GLO-30 DEM & Hillshade
{VIEWPORT_ROI_PYTHON_SNIPPET}

dem = (
    ee.ImageCollection('COPERNICUS/DEM/GLO30')
    .filterBounds(roi)
    .select('DEM')
    .mosaic()
    .clip(roi)
)
hillshade = ee.Terrain.hillshade(dem)

Map.addLayer(dem, {{
    'min': 0,
    'max': 600,
    'palette': ['#006837', '#78c679', '#ffffcc', '#d9b382', '#8c510a', '#f5f5f5'],
}}, 'Copernicus 30m DEM')
Map.addLayer(hillshade, {{'min': 0, 'max': 255}}, 'Copernicus Hillshade', True, 0.45)
print('Mounted Copernicus 30m DEM and Hillshade')""",
    },
    {
        "id": "ndvi-stats",
        "slash": "/stats",
        "title": "Zonal NDVI Statistics",
        "category": "Stats",
        "asset_id": "COPERNICUS/S2_SR_HARMONIZED",
        "description": "Compute mean, min, and max NDVI JSON summary over the viewport.",
        "default_vis": {"min": 0.0, "max": 0.85, "palette_id": "rdylgn"},
        "code": f"""# Zonal NDVI Summary Statistics
{VIEWPORT_ROI_PYTHON_SNIPPET}

s2 = (
    ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
    .filterBounds(roi)
    .filterDate('2025-01-01', '2026-01-01')
    .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 20))
    .median()
)
ndvi = s2.normalizedDifference(['B8', 'B4']).rename('NDVI')
stats = ndvi.reduceRegion(
    reducer=ee.Reducer.mean().combine(ee.Reducer.minMax(), '', True),
    geometry=roi,
    scale=30,
    maxPixels=1e8,
)
print('NDVI stats:', stats.getInfo())""",
    },
    {
        "id": "rf-lulc",
        "slash": "/rf",
        "title": "Random Forest LULC",
        "category": "Land Cover",
        "asset_id": "COPERNICUS/S2_SR_HARMONIZED",
        "description": "Train a Random Forest classifier on Sentinel-2 using Dynamic World samples.",
        "default_vis": {"min": 0, "max": 8, "palette_id": "dynamic_world"},
        "code": f"""# Supervised Random Forest LULC (Sentinel-2 + Dynamic World labels)
{VIEWPORT_ROI_PYTHON_SNIPPET}

bands = ['B2', 'B3', 'B4', 'B8', 'B11', 'B12']
s2 = (
    ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED')
    .filterBounds(roi)
    .filterDate('2025-01-01', '2026-01-01')
    .filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 20))
    .select(bands)
    .median()
    .clip(roi)
)
labels = (
    ee.ImageCollection('GOOGLE/DYNAMICWORLD/V1')
    .filterBounds(roi)
    .filterDate('2025-01-01', '2026-01-01')
    .select('label')
    .reduce(ee.Reducer.mode())
    .rename('class')
    .clip(roi)
)
samples = s2.addBands(labels).stratifiedSample(
    numPoints=40,
    classBand='class',
    region=roi,
    scale=30,
    seed=42,
    geometries=False,
)
clf = ee.Classifier.smileRandomForest(50).train(samples, 'class', bands)
classified = s2.classify(clf)

Map.addLayer(classified, {{
    'min': 0,
    'max': 8,
    'palette': ['#419bdf', '#397d49', '#88b053', '#7a87c6', '#e49635', '#dfc35a', '#c4281b', '#a59b8f', '#b39fe1'],
}}, 'RF LULC Classification')
print('Mounted Random Forest LULC Classification')""",
    },
]

GEE_CATALOG: list[dict[str, Any]] = [
    {"id": "COPERNICUS/S2_SR_HARMONIZED", "title": "Sentinel-2 MSI Level-2A (SR)", "provider": "ESA / Copernicus", "type": "ImageCollection", "category": "Optical", "tags": ["sentinel", "s2", "optical", "ndvi", "10m"], "vis": {"bands": ["B4", "B3", "B2"], "min": 0, "max": 3000}},
    {"id": "COPERNICUS/S1_GRD", "title": "Sentinel-1 SAR GRD", "provider": "ESA / Copernicus", "type": "ImageCollection", "category": "SAR", "tags": ["sentinel", "s1", "radar", "sar", "flood", "vv", "vh"], "vis": {"bands": ["VV"], "min": -20, "max": 0}},
    {"id": "LANDSAT/LC09/C02/T1_L2", "title": "Landsat 9 OLI-2 Surface Reflectance", "provider": "USGS / NASA", "type": "ImageCollection", "category": "Optical", "tags": ["landsat", "l9", "optical", "30m", "thermal"], "vis": {"bands": ["SR_B4", "SR_B3", "SR_B2"], "min": 7000, "max": 18000}},
    {"id": "LANDSAT/LC08/C02/T1_L2", "title": "Landsat 8 OLI Surface Reflectance", "provider": "USGS / NASA", "type": "ImageCollection", "category": "Optical", "tags": ["landsat", "l8", "optical", "30m", "ndvi"], "vis": {"bands": ["SR_B4", "SR_B3", "SR_B2"], "min": 7000, "max": 18000}},
    {"id": "GOOGLE/DYNAMICWORLD/V1", "title": "Dynamic World V1 (10m LULC)", "provider": "Google / WRI", "type": "ImageCollection", "category": "Land Cover", "tags": ["lulc", "land cover", "dynamic world", "10m"], "vis": {"bands": ["label"], "min": 0, "max": 8, "palette": GEE_PALETTES[6]["colors"]}},
    {"id": "ESA/WorldCover/v200", "title": "ESA WorldCover 10m v200", "provider": "ESA", "type": "ImageCollection", "category": "Land Cover", "tags": ["esa", "worldcover", "lulc", "land cover"], "vis": {"bands": ["Map"]}},
    {"id": "COPERNICUS/DEM/GLO30", "title": "Copernicus DEM GLO-30 (30m)", "provider": "ESA / Airbus", "type": "ImageCollection", "category": "Terrain", "tags": ["dem", "elevation", "terrain", "hillshade", "30m"], "vis": {"bands": ["DEM"], "min": 0, "max": 600, "palette": GEE_PALETTES[5]["colors"]}},
    {"id": "USGS/SRTMGL1_003", "title": "SRTM Digital Elevation 30m", "provider": "NASA / USGS", "type": "Image", "category": "Terrain", "tags": ["srtm", "dem", "elevation", "terrain"], "vis": {"min": 0, "max": 600, "palette": GEE_PALETTES[5]["colors"]}},
    {"id": "NASA/NASADEM_HGT/001", "title": "NASADEM Merged DEM 30m", "provider": "NASA", "type": "Image", "category": "Terrain", "tags": ["nasadem", "dem", "elevation"], "vis": {"bands": ["elevation"], "min": 0, "max": 600, "palette": GEE_PALETTES[5]["colors"]}},
    {"id": "UMD/hansen/global_forest_change_2023_v1_11", "title": "Hansen Global Forest Change", "provider": "UMD", "type": "Image", "category": "Forest", "tags": ["forest", "deforestation", "tree cover", "loss"], "vis": {"bands": ["treecover2000"], "min": 0, "max": 100, "palette": GEE_PALETTES[0]["colors"]}},
    {"id": "UCSB-CHG/CHIRPS/DAILY", "title": "CHIRPS Daily Precipitation", "provider": "UC Santa Barbara", "type": "ImageCollection", "category": "Climate", "tags": ["rain", "precipitation", "climate", "chirps"], "vis": {"bands": ["precipitation"], "min": 0, "max": 25, "palette": GEE_PALETTES[4]["colors"]}},
    {"id": "ECMWF/ERA5_LAND/DAILY_AGGR", "title": "ERA5-Land Daily Aggregated", "provider": "ECMWF / Copernicus", "type": "ImageCollection", "category": "Climate", "tags": ["era5", "climate", "temperature", "weather", "soil moisture"], "vis": {"bands": ["temperature_2m"], "min": 280, "max": 310, "palette": GEE_PALETTES[3]["colors"]}},
    {"id": "MODIS/061/MOD13Q1", "title": "MODIS 16-Day NDVI (250m)", "provider": "NASA LP DAAC", "type": "ImageCollection", "category": "Optical", "tags": ["modis", "ndvi", "evi", "vegetation"], "vis": {"bands": ["NDVI"], "min": 0, "max": 8500, "palette": GEE_PALETTES[0]["colors"]}},
    {"id": "MODIS/061/MOD11A2", "title": "MODIS 8-Day Land Surface Temp", "provider": "NASA LP DAAC", "type": "ImageCollection", "category": "Climate", "tags": ["modis", "lst", "temperature", "thermal"], "vis": {"bands": ["LST_Day_1km"], "min": 14000, "max": 16500, "palette": GEE_PALETTES[3]["colors"]}},
    {"id": "NOAA/VIIRS/DNB/MONTHLY_V1/VCMSLCFG", "title": "VIIRS Nighttime Lights (Monthly)", "provider": "NOAA / Earth Obs", "type": "ImageCollection", "category": "Urban", "tags": ["viirs", "nightlights", "urban", "lights"], "vis": {"bands": ["avg_rad"], "min": 0, "max": 40, "palette": GEE_PALETTES[3]["colors"]}},
    {"id": "JRC/GSW1_4/GlobalSurfaceWater", "title": "JRC Global Surface Water", "provider": "EC JRC", "type": "Image", "category": "Water", "tags": ["water", "flood", "occurrence", "jrc"], "vis": {"bands": ["occurrence"], "min": 0, "max": 100, "palette": GEE_PALETTES[4]["colors"]}},
    {"id": "COPERNICUS/S5P/OFFL/L3_NO2", "title": "Sentinel-5P NO2 Air Quality", "provider": "ESA / Copernicus", "type": "ImageCollection", "category": "Atmosphere", "tags": ["sentinel", "s5p", "no2", "air quality", "pollution"], "vis": {"bands": ["tropospheric_NO2_column_number_density"], "min": 0, "max": 0.0002, "palette": GEE_PALETTES[2]["colors"]}},
    {"id": "GOOGLE/Research/open-buildings/v3/polygons", "title": "Google Open Buildings v3", "provider": "Google Research", "type": "Table", "category": "Urban", "tags": ["buildings", "footprints", "urban", "vector"], "vis": {}},
]


def search_gee_catalog(query: str = "") -> list[dict[str, Any]]:
    """Filter the curated offline Earth Engine catalog by keyword."""
    q = (query or "").strip().lower()
    if not q:
        return list(GEE_CATALOG)
    tokens = [t for t in q.split() if t]
    out: list[dict[str, Any]] = []
    for entry in GEE_CATALOG:
        hay = " ".join([
            entry["id"],
            entry["title"],
            entry["provider"],
            entry["category"],
            " ".join(entry.get("tags", [])),
        ]).lower()
        if all(tok in hay for tok in tokens):
            out.append(entry)
    return out


def build_catalog_python_snippet(entry: dict[str, Any]) -> str:
    """Generate a ready-to-run Python ``ee`` snippet for a catalog dataset."""
    asset_id = entry["id"]
    title = entry["title"]
    dtype = entry.get("type", "ImageCollection")
    vis = dict(entry.get("vis") or {})
    if dtype == "Table":
        return (
            f"# {title}\n"
            f"{VIEWPORT_ROI_PYTHON_SNIPPET}\n\n"
            f"fc = ee.FeatureCollection('{asset_id}').filterBounds(roi).limit(200)\n"
            f"print('Feature count (capped 200):', fc.size().getInfo())\n"
        )
    if dtype == "Image":
        loader = f"img = ee.Image('{asset_id}').clip(roi)"
    else:
        loader = (
            f"img = (\n"
            f"    ee.ImageCollection('{asset_id}')\n"
            f"    .filterBounds(roi)\n"
            f"    .filterDate('2025-01-01', '2026-01-01')\n"
            f"    .median()\n"
            f"    .clip(roi)\n"
            f")"
        )
    return (
        f"# {title}\n"
        f"{VIEWPORT_ROI_PYTHON_SNIPPET}\n\n"
        f"{loader}\n"
        f"Map.addLayer(img, {vis!r}, {title!r})\n"
        f"print('Mounted {title}')\n"
    )


def get_recipe_by_id(recipe_id: str) -> Optional[dict[str, Any]]:
    for r in GEE_RECIPES:
        if r["id"] == recipe_id:
            return r
    return None


def get_recipe_by_slash(command: str) -> Optional[dict[str, Any]]:
    cmd = (command or "").strip().lower().split()[0] if command and command.strip() else ""
    for r in GEE_RECIPES:
        if r.get("slash") == cmd:
            return r
    return None


def extract_python_code_block(markdown_text: str) -> Optional[str]:
    """Extract the first fenced Python (or plain) code block from LLM markdown."""
    if not markdown_text:
        return None
    m = re.search(r"```(?:python|py)?\s*\n(.*?)```", markdown_text, flags=re.IGNORECASE | re.DOTALL)
    if m:
        code = m.group(1).strip()
        return code or None
    return None


def preflight_validate_gee_python(code: str) -> list[str]:
    """Return human-readable warnings/errors if ``code`` has syntax or JS-isms."""
    issues: list[str] = []
    text = (code or "").strip()
    if not text:
        return ["Script is empty."]

    # Catch common pasted Google Earth Engine JavaScript patterns early
    js_patterns = [
        (r"(?m)^\s*var\s+[A-Za-z_]\w*\s*=", "JavaScript 'var' declaration detected — use plain Python assignment."),
        (r"===", "JavaScript '===' operator detected — use Python '=='."),
        (r"\bfunction(?:\s+[A-Za-z_]\w*)?\s*\(", "JavaScript 'function(' detected — use Python 'def'."),
        (r"(?m)(?:^|[\s;])//", "JavaScript '//' comment detected — use Python '#' comments."),
    ]
    for pat, msg in js_patterns:
        if re.search(pat, text):
            issues.append(msg)

    try:
        ast.parse(text)
    except SyntaxError as exc:
        issues.append(f"Python syntax error on line {exc.lineno}: {exc.msg}")

    return issues


def _scripts_path(scripts_path: Optional[str] = None) -> str:
    return scripts_path or os.environ.get("AERY_GEE_SCRIPTS_PATH") or DEFAULT_SAVED_SCRIPTS_PATH


def load_saved_scripts(scripts_path: Optional[str] = None) -> list[dict[str, Any]]:
    path = _scripts_path(scripts_path)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_script(title: str, code: str, script_id: Optional[str] = None, scripts_path: Optional[str] = None) -> dict[str, Any]:
    """Create or update a saved GEE Python script on disk."""
    clean_title = (title or "").strip() or "Untitled GEE Script"
    scripts = load_saved_scripts(scripts_path)
    sid = script_id or re.sub(r"[^a-z0-9]+", "-", clean_title.lower()).strip("-") or f"script-{int(time.time())}"
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    entry = {"id": sid, "title": clean_title, "code": code, "updated_at": now}
    for idx, existing in enumerate(scripts):
        if existing.get("id") == sid:
            scripts[idx] = entry
            break
    else:
        scripts.insert(0, entry)
    path = _scripts_path(scripts_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(scripts, fh, indent=2)
    os.replace(tmp, path)
    return entry


def delete_script(script_id: str, scripts_path: Optional[str] = None) -> bool:
    scripts = load_saved_scripts(scripts_path)
    new_scripts = [s for s in scripts if s.get("id") != script_id]
    if len(new_scripts) == len(scripts):
        return False
    path = _scripts_path(scripts_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(new_scripts, fh, indent=2)
    os.replace(tmp, path)
    return True
