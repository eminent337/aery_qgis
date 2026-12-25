"""Offline Python ``ee`` autocomplete catalog and Google Colab ``.ipynb`` exporter."""

from __future__ import annotations

from typing import Any

GEE_COMPLETIONS: list[dict[str, str]] = [
    # Namespaces & Constructors
    {"label": "ee.Image", "insert_text": "ee.Image('')", "kind": "namespace", "detail": "Load a single Earth Engine image by asset ID"},
    {"label": "ee.ImageCollection", "insert_text": "ee.ImageCollection('')", "kind": "namespace", "detail": "Load an Earth Engine image collection"},
    {"label": "ee.FeatureCollection", "insert_text": "ee.FeatureCollection('')", "kind": "namespace", "detail": "Load a vector feature collection"},
    {"label": "ee.Feature", "insert_text": "ee.Feature(geometry, {})", "kind": "namespace", "detail": "Create a vector feature"},
    {"label": "ee.Geometry.Rectangle", "insert_text": "ee.Geometry.Rectangle([west, south, east, north])", "kind": "namespace", "detail": "Create a rectangular bounding box ROI"},
    {"label": "ee.Geometry.Point", "insert_text": "ee.Geometry.Point([lon, lat])", "kind": "namespace", "detail": "Create a point geometry"},
    {"label": "ee.Geometry.Polygon", "insert_text": "ee.Geometry.Polygon([[[lon, lat], ...]])", "kind": "namespace", "detail": "Create a polygon geometry"},
    {"label": "ee.Date", "insert_text": "ee.Date('2025-01-01')", "kind": "namespace", "detail": "Construct an Earth Engine date object"},
    {"label": "ee.List", "insert_text": "ee.List([])", "kind": "namespace", "detail": "Create an Earth Engine list"},
    {"label": "ee.Number", "insert_text": "ee.Number(0)", "kind": "namespace", "detail": "Create an Earth Engine number"},
    {"label": "ee.Filter.lt", "insert_text": "ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 20)", "kind": "namespace", "detail": "Filter property less than threshold"},
    {"label": "ee.Filter.lte", "insert_text": "ee.Filter.lte('CLOUD_COVER', 20)", "kind": "namespace", "detail": "Filter property less than or equal"},
    {"label": "ee.Filter.gt", "insert_text": "ee.Filter.gt('property', 0)", "kind": "namespace", "detail": "Filter property greater than"},
    {"label": "ee.Filter.gte", "insert_text": "ee.Filter.gte('property', 0)", "kind": "namespace", "detail": "Filter property greater than or equal"},
    {"label": "ee.Filter.eq", "insert_text": "ee.Filter.eq('instrumentMode', 'IW')", "kind": "namespace", "detail": "Filter property equal to value"},
    {"label": "ee.Filter.date", "insert_text": "ee.Filter.date('2025-01-01', '2026-01-01')", "kind": "namespace", "detail": "Filter by date range"},
    {"label": "ee.Filter.listContains", "insert_text": "ee.Filter.listContains('transmitterReceiverPolarisation', 'VV')", "kind": "namespace", "detail": "Filter list property contains item"},
    {"label": "ee.Reducer.mean", "insert_text": "ee.Reducer.mean()", "kind": "namespace", "detail": "Mean reducer"},
    {"label": "ee.Reducer.median", "insert_text": "ee.Reducer.median()", "kind": "namespace", "detail": "Median reducer"},
    {"label": "ee.Reducer.minMax", "insert_text": "ee.Reducer.minMax()", "kind": "namespace", "detail": "Min & Max reducer"},
    {"label": "ee.Reducer.stdDev", "insert_text": "ee.Reducer.stdDev()", "kind": "namespace", "detail": "Standard deviation reducer"},
    {"label": "ee.Reducer.mode", "insert_text": "ee.Reducer.mode()", "kind": "namespace", "detail": "Mode reducer (categorical)"},
    {"label": "ee.Reducer.sum", "insert_text": "ee.Reducer.sum()", "kind": "namespace", "detail": "Sum reducer"},
    {"label": "ee.Reducer.first", "insert_text": "ee.Reducer.first()", "kind": "namespace", "detail": "First non-null value reducer"},
    {"label": "ee.Reducer.percentile", "insert_text": "ee.Reducer.percentile([10, 50, 90])", "kind": "namespace", "detail": "Percentile reducer"},
    {"label": "ee.Reducer.count", "insert_text": "ee.Reducer.count()", "kind": "namespace", "detail": "Pixel / feature count reducer"},
    {"label": "ee.Terrain.hillshade", "insert_text": "ee.Terrain.hillshade(dem, 315, 40)", "kind": "namespace", "detail": "Generate terrain hillshade from DEM"},
    {"label": "ee.Terrain.slope", "insert_text": "ee.Terrain.slope(dem)", "kind": "namespace", "detail": "Compute slope in degrees"},
    {"label": "ee.Terrain.aspect", "insert_text": "ee.Terrain.aspect(dem)", "kind": "namespace", "detail": "Compute terrain aspect in degrees"},
    {"label": "ee.Terrain.products", "insert_text": "ee.Terrain.products(dem)", "kind": "namespace", "detail": "Elevation, slope, aspect, hillshade"},
    {"label": "ee.Classifier.smileRandomForest", "insert_text": "ee.Classifier.smileRandomForest(100)", "kind": "namespace", "detail": "Random Forest supervised classifier"},
    {"label": "ee.Classifier.smileCart", "insert_text": "ee.Classifier.smileCart()", "kind": "namespace", "detail": "CART decision tree classifier"},
    {"label": "ee.Classifier.smileGradientTreeBoost", "insert_text": "ee.Classifier.smileGradientTreeBoost(50)", "kind": "namespace", "detail": "Gradient boosted trees classifier"},
    {"label": "ee.Clusterer.wekaKMeans", "insert_text": "ee.Clusterer.wekaKMeans(6)", "kind": "namespace", "detail": "Unsupervised K-Means clusterer"},
    # Chained Python methods
    {"label": ".filterBounds", "insert_text": ".filterBounds(roi)", "kind": "method", "detail": "Filter collection to ROI geometry"},
    {"label": ".filterDate", "insert_text": ".filterDate('2025-01-01', '2026-01-01')", "kind": "method", "detail": "Filter collection by date range"},
    {"label": ".filter", "insert_text": ".filter(ee.Filter.lt('CLOUDY_PIXEL_PERCENTAGE', 20))", "kind": "method", "detail": "Filter collection by metadata predicate"},
    {"label": ".select", "insert_text": ".select(['B4', 'B3', 'B2'])", "kind": "method", "detail": "Select specific image bands"},
    {"label": ".normalizedDifference", "insert_text": ".normalizedDifference(['B8', 'B4'])", "kind": "method", "detail": "Compute (A - B) / (A + B) index"},
    {"label": ".median", "insert_text": ".median()", "kind": "method", "detail": "Composite collection using median"},
    {"label": ".mean", "insert_text": ".mean()", "kind": "method", "detail": "Composite collection using mean"},
    {"label": ".mosaic", "insert_text": ".mosaic()", "kind": "method", "detail": "Mosaic collection using most recent pixel"},
    {"label": ".clip", "insert_text": ".clip(roi)", "kind": "method", "detail": "Clip image to geometry boundary"},
    {"label": ".updateMask", "insert_text": ".updateMask(mask)", "kind": "method", "detail": "Apply pixel mask"},
    {"label": ".rename", "insert_text": ".rename('NDVI')", "kind": "method", "detail": "Rename output band(s)"},
    {"label": ".expression", "insert_text": ".expression('(NIR - RED) / (NIR + RED)', {'NIR': img.select('B8'), 'RED': img.select('B4')})", "kind": "method", "detail": "Evaluate custom band math formula"},
    {"label": ".reduceRegion", "insert_text": ".reduceRegion(reducer=ee.Reducer.mean(), geometry=roi, scale=30, maxPixels=1e9, bestEffort=True)", "kind": "method", "detail": "Compute zonal statistics over a region"},
    {"label": ".reduceRegions", "insert_text": ".reduceRegions(collection=fc, reducer=ee.Reducer.mean(), scale=30)", "kind": "method", "detail": "Compute zonal stats per feature"},
    {"label": ".sampleRegions", "insert_text": ".sampleRegions(collection=training, properties=['class'], scale=10)", "kind": "method", "detail": "Sample image bands at labeled features"},
    {"label": ".stratifiedSample", "insert_text": ".stratifiedSample(numPoints=40, classBand='class', region=roi, scale=30, geometries=False)", "kind": "method", "detail": "Stratified random sampling by class"},
    {"label": ".classify", "insert_text": ".classify(classifier)", "kind": "method", "detail": "Classify image using trained classifier"},
    {"label": ".addBands", "insert_text": ".addBands(band)", "kind": "method", "detail": "Append band(s) to an image"},
    {"label": ".multiply", "insert_text": ".multiply(1)", "kind": "method", "detail": "Multiply pixel values"},
    {"label": ".subtract", "insert_text": ".subtract(0)", "kind": "method", "detail": "Subtract value or image"},
    {"label": ".divide", "insert_text": ".divide(1)", "kind": "method", "detail": "Divide value or image"},
    {"label": ".bandNames", "insert_text": ".bandNames()", "kind": "method", "detail": "List image band names"},
    {"label": ".size", "insert_text": ".size()", "kind": "method", "detail": "Count items in collection"},
    {"label": ".limit", "insert_text": ".limit(30)", "kind": "method", "detail": "Limit number of images/features"},
    {"label": ".getInfo", "insert_text": ".getInfo()", "kind": "method", "detail": "Evaluate Earth Engine object to Python"},
    {"label": ".map", "insert_text": ".map(lambda img: img)", "kind": "method", "detail": "Map Python lambda across collection"},
    # Map API
    {"label": "Map.addLayer", "insert_text": "Map.addLayer(image, {'min': 0, 'max': 1}, 'Layer Name')", "kind": "snippet", "detail": "Mount an Earth Engine layer on QGIS canvas"},
    {"label": "Map.getBounds", "insert_text": "Map.getBounds()", "kind": "method", "detail": "Get active QGIS viewport [w, s, e, n]"},
    {"label": "Map.getCenter", "insert_text": "Map.getCenter()", "kind": "method", "detail": "Get active QGIS viewport [lon, lat]"},
    {"label": "Map.setCenter", "insert_text": "Map.setCenter(-0.20, 5.56, 10)", "kind": "method", "detail": "Center QGIS map on (lon, lat, zoom)"},
    {"label": "Map.centerObject", "insert_text": "Map.centerObject(roi, 10)", "kind": "method", "detail": "Zoom QGIS map to geometry/object"},
    # Flagship Dataset IDs
    {"label": "COPERNICUS/S2_SR_HARMONIZED", "insert_text": "COPERNICUS/S2_SR_HARMONIZED", "kind": "dataset", "detail": "Sentinel-2 Surface Reflectance (10m)"},
    {"label": "COPERNICUS/S1_GRD", "insert_text": "COPERNICUS/S1_GRD", "kind": "dataset", "detail": "Sentinel-1 C-band SAR (VV/VH)"},
    {"label": "GOOGLE/DYNAMICWORLD/V1", "insert_text": "GOOGLE/DYNAMICWORLD/V1", "kind": "dataset", "detail": "Dynamic World 10m 9-class LULC"},
    {"label": "LANDSAT/LC09/C02/T1_L2", "insert_text": "LANDSAT/LC09/C02/T1_L2", "kind": "dataset", "detail": "Landsat 9 Collection 2 Level 2 (30m)"},
    {"label": "LANDSAT/LC08/C02/T1_L2", "insert_text": "LANDSAT/LC08/C02/T1_L2", "kind": "dataset", "detail": "Landsat 8 Collection 2 Level 2 (30m)"},
    {"label": "COPERNICUS/DEM/GLO30", "insert_text": "COPERNICUS/DEM/GLO30", "kind": "dataset", "detail": "Copernicus GLO-30 Digital Elevation Model"},
    {"label": "USGS/SRTMGL1_003", "insert_text": "USGS/SRTMGL1_003", "kind": "dataset", "detail": "SRTM Digital Elevation 30m"},
    {"label": "NASA/NASADEM_HGT/001", "insert_text": "NASA/NASADEM_HGT/001", "kind": "dataset", "detail": "NASADEM 30m Elevation"},
    {"label": "ESA/WorldCover/v200", "insert_text": "ESA/WorldCover/v200", "kind": "dataset", "detail": "ESA WorldCover 10m Land Cover"},
    {"label": "UMD/hansen/global_forest_change_2023_v1_11", "insert_text": "UMD/hansen/global_forest_change_2023_v1_11", "kind": "dataset", "detail": "Hansen Global Forest Change (2000-2023)"},
    {"label": "UCSB-CHG/CHIRPS/DAILY", "insert_text": "UCSB-CHG/CHIRPS/DAILY", "kind": "dataset", "detail": "CHIRPS Daily Rainfall Estimates"},
    {"label": "ECMWF/ERA5_LAND/DAILY_AGGR", "insert_text": "ECMWF/ERA5_LAND/DAILY_AGGR", "kind": "dataset", "detail": "ERA5-Land Daily Climate Reanalysis"},
    {"label": "MODIS/061/MOD11A2", "insert_text": "MODIS/061/MOD11A2", "kind": "dataset", "detail": "MODIS Terra 8-Day LST (1km)"},
    {"label": "JRC/GSW1_4/GlobalSurfaceWater", "insert_text": "JRC/GSW1_4/GlobalSurfaceWater", "kind": "dataset", "detail": "JRC Global Surface Water"},
    {"label": "COPERNICUS/S5P/OFFL/L3_NO2", "insert_text": "COPERNICUS/S5P/OFFL/L3_NO2", "kind": "dataset", "detail": "Sentinel-5P NO2 Air Quality"},
]


def match_gee_completions(prefix: str, limit: int = 12) -> list[dict[str, str]]:
    """Return Python Earth Engine completions matching ``prefix`` case-insensitively."""
    p = (prefix or "").strip().lower()
    if not p:
        return GEE_COMPLETIONS[:limit]
    exact_start: list[dict[str, str]] = []
    contains: list[dict[str, str]] = []
    for item in GEE_COMPLETIONS:
        lbl = item["label"].lower()
        ins = item["insert_text"].lower()
        if lbl.startswith(p):
            exact_start.append(item)
        elif p in lbl or p in ins:
            contains.append(item)
    return (exact_start + contains)[:limit]


def _to_source_lines(text: str) -> list[str]:
    lines = text.splitlines(keepends=True)
    if not lines:
        return [""]
    return lines


def build_colab_notebook_json(code: str, project_id: str = "", title: str = "AeryQGIS Earth Engine Script") -> dict[str, Any]:
    """Build a valid nbformat 4.5 Jupyter / Google Colab ``.ipynb`` notebook dict."""
    pid = (project_id or "").strip()
    init_line = f"ee.Initialize(project={pid!r})" if pid else "ee.Initialize()  # or pass project='your-cloud-project-id'"
    setup_src = (
        "!pip install -q earthengine-api geemap\n"
        "import ee\n"
        "import geemap\n"
        "\n"
        "ee.Authenticate()\n"
        f"{init_line}\n"
        "\n"
        "Map = geemap.Map()\n"
        "# Provide fallback viewport bounds if script calls Map.getBounds()\n"
        "if not hasattr(Map, 'getBounds'):\n"
        "    Map.getBounds = lambda: [-0.35, 5.45, -0.05, 5.75]\n"
    )
    user_src = (code or "").rstrip() + "\n\nMap\n"
    md_src = f"# {title}\n\nExported from **AeryQGIS GEE Studio**. Run the cells below in Google Colab.\n"

    return {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3",
                "language": "python",
                "name": "python3",
            },
            "language_info": {"name": "python"},
            "colab": {"name": f"{title}.ipynb", "provenance": []},
        },
        "cells": [
            {
                "cell_type": "markdown",
                "metadata": {},
                "source": _to_source_lines(md_src),
            },
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": _to_source_lines(setup_src),
            },
            {
                "cell_type": "code",
                "metadata": {},
                "execution_count": None,
                "outputs": [],
                "source": _to_source_lines(user_src),
            },
        ],
    }
