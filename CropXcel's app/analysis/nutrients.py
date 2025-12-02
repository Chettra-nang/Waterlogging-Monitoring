# analysis/nutrients.py
"""
Lightweight Sentinel-2 based nutrient estimator.

We derive vegetation/soil indices from recent Sentinel-2 images, then apply
heuristic regressions to approximate Nitrogen / Phosphorus / Potassium levels.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Dict

import ee

from analysis.engine import _require_ee


S2_COLLECTION = "COPERNICUS/S2_SR_HARMONIZED"


def _default_end() -> date:
    return date.today() - timedelta(days=1)


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _compose_s2_indices(geom: ee.Geometry, end_day: date, window_days: int) -> dict:
    _require_ee()
    end = ee.Date(end_day.strftime("%Y-%m-%d"))
    start = end.advance(-window_days, "day")

    collection = (
        ee.ImageCollection(S2_COLLECTION)
        .filterBounds(geom)
        .filterDate(start, end)
        .filter(ee.Filter.lte("CLOUDY_PIXEL_PERCENTAGE", 40))
        .map(lambda img: img.updateMask(img.select("QA60").bitwiseAnd(1024).eq(0)))
    )

    count = int(collection.size().getInfo())
    if count == 0:
        raise RuntimeError("No Sentinel-2 imagery available for nutrient estimation window.")

    composite = collection.median().clip(geom)

    ndvi = composite.normalizedDifference(["B8", "B4"]).rename("NDVI")
    ndre = composite.normalizedDifference(["B8A", "B5"]).rename("NDRE")
    ndwi = composite.normalizedDifference(["B8", "B11"]).rename("NDWI")
    bsi = composite.expression(
        "((swir + red) - (nir + blue)) / ((swir + red) + (nir + blue))",
        {
            "swir": composite.select("B11"),
            "nir": composite.select("B8"),
            "red": composite.select("B4"),
            "blue": composite.select("B2"),
        },
    ).rename("BSI")

    veg_indices = ee.Image.cat([ndvi, ndre, ndwi, bsi])
    reducer = ee.Reducer.mean().combine(
        reducer2=ee.Reducer.stdDev(),
        sharedInputs=True,
        outputPrefix="STD_",
    )

    stats = veg_indices.reduceRegion(
        reducer=reducer,
        geometry=geom,
        scale=20,
        maxPixels=5_000_000,
        bestEffort=True,
        tileScale=2,
    ).getInfo()

    results = {
        "NDVI": stats.get("NDVI"),
        "NDVI_STD": stats.get("STD_NDVI"),
        "NDRE": stats.get("NDRE"),
        "NDRE_STD": stats.get("STD_NDRE"),
        "NDWI": stats.get("NDWI"),
        "NDWI_STD": stats.get("STD_NDWI"),
        "BSI": stats.get("BSI"),
        "BSI_STD": stats.get("STD_BSI"),
        "images_used": count,
        "window_days": window_days,
        "composite_end": end_day.isoformat(),
    }
    return results


def _derive_nutrients(indices: dict[str, float]) -> dict[str, Any]:
    ndvi = float(indices.get("NDVI") or 0.0)
    ndre = float(indices.get("NDRE") or 0.0)
    ndwi = float(indices.get("NDWI") or 0.0)
    bsi = float(indices.get("BSI") or 0.0)

    nitrogen = _clamp((0.25 + 0.45 * ndvi + 0.35 * ndre + 0.15 * ndwi - 0.18 * bsi) * 280, 5, 400)
    phosphorus = _clamp((0.18 + 0.30 * ndre + 0.28 * ndwi + 0.12 * ndvi - 0.15 * bsi) * 140, 3, 180)
    potassium = _clamp((0.22 + 0.40 * ndvi + 0.18 * ndwi + 0.10 * ndre - 0.08 * bsi) * 220, 5, 260)

    def _band_label(value: float, low: float, high: float) -> str:
        if value < low:
            return "low"
        if value > high:
            return "high"
        return "optimal"

    status = {
        "nitrogen_status": _band_label(nitrogen, 80, 160),
        "phosphorus_status": _band_label(phosphorus, 15, 45),
        "potassium_status": _band_label(potassium, 70, 150),
    }
    return {
        "nitrogen_ppm": round(nitrogen, 1),
        "phosphorus_ppm": round(phosphorus, 1),
        "potassium_ppm": round(potassium, 1),
        **status,
    }


def estimate_field_nutrients(
    geom_geojson: dict,
    *,
    window_days: int = 45,
    end_date: date | None = None,
    out_json: str | None = None,
) -> Dict[str, Any]:
    """
    Compute NDVI/NDRE-derived nutrient estimates and optionally persist them to JSON.
    """
    end_day = end_date or _default_end()
    geom = ee.Geometry(geom_geojson)

    indices = _compose_s2_indices(geom, end_day, window_days)
    chemistry = _derive_nutrients(indices)

    confidence = min(1.0, indices["images_used"] / 6.0)

    payload: Dict[str, Any] = {
        "nitrogen_ppm": chemistry["nitrogen_ppm"],
        "phosphorus_ppm": chemistry["phosphorus_ppm"],
        "potassium_ppm": chemistry["potassium_ppm"],
        "nitrogen_status": chemistry["nitrogen_status"],
        "phosphorus_status": chemistry["phosphorus_status"],
        "potassium_status": chemistry["potassium_status"],
        "confidence": round(confidence, 2),
        "images_used": indices["images_used"],
        "window_days": indices["window_days"],
        "composite_end": indices["composite_end"],
        "indices": {
            "ndvi_mean": indices.get("NDVI"),
            "ndvi_std": indices.get("NDVI_STD"),
            "ndre_mean": indices.get("NDRE"),
            "ndre_std": indices.get("NDRE_STD"),
            "ndwi_mean": indices.get("NDWI"),
            "ndwi_std": indices.get("NDWI_STD"),
            "bsi_mean": indices.get("BSI"),
            "bsi_std": indices.get("BSI_STD"),
        },
    }

    if out_json:
        with open(out_json, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)

    return payload

