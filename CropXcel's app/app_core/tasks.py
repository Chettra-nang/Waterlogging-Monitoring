# app_core/tasks.py
from celery import shared_task
from django.conf import settings
from pathlib import Path
from datetime import datetime
import json

from .models import AnalysisJob
from analysis.analysis import run_analysis_from_notebook

# --- NEW: scale/area helpers ---
import rasterio
from pyproj import Geod
from analysis.insights import classify_and_area
from analysis.nutrients import estimate_field_nutrients

from app_core.utils.media import (
    copy_to_field_subdir,
    field_media_dir,
    media_root_path,
    media_url_from_path,
    move_to_field_subdir,
    resolve_media_path,
)


# ----------------------- main task -----------------------
@shared_task
def run_waterlogging_analysis(job_id: int):
    """End-to-end local analysis (no GEE here). Produces overlay, probe, hotspots,
    risk_tif + area_by_class + total_ha, and links the latest timeseries CSV for the field.
    """
    job = AnalysisJob.objects.get(id=job_id)
    job.status = "running"
    job.message = "Starting…"
    job.save(update_fields=["status", "message"])

    try:
        field = job.field

        # ---------- Resolve stack ----------
        media_root = media_root_path()
        legacy_stacks_dir = media_root / "stacks"
        legacy_stacks_dir.mkdir(parents=True, exist_ok=True)
        field_stack_dir = field_media_dir(field.id) / "stacks"

        search_dirs = [d for d in (field_stack_dir, legacy_stacks_dir) if d.exists()]
        if not search_dirs:
            search_dirs = [legacy_stacks_dir]

        # Prefer path saved on Field (if you use that), else search by field id
        tif_path = Path(getattr(field, "stack_path", "") or "")
        if not tif_path.is_file():
            matches: list[Path] = []

            def _gather(pattern: str) -> None:
                for base in search_dirs:
                    for candidate in base.glob(pattern):
                        if candidate not in matches:
                            matches.append(candidate)

            _gather(f"*field_{field.id}_*.tif")
            _gather(f"*_{field.id}_*.tif")
            _gather(f"*{field.id}*.tif")

            specific = sorted(matches, key=lambda p: p.stat().st_mtime, reverse=True)
            if specific:
                tif_path = specific[0]
            else:
                fallback = []
                for base in search_dirs:
                    fallback.extend(base.glob("*.tif"))
                fallback = sorted(fallback, key=lambda p: p.stat().st_mtime, reverse=True)
                if fallback:
                    tif_path = fallback[0]
                else:
                    raise FileNotFoundError(
                        f"No stack found for field {field.id}. "
                        f"Put a TIF in {legacy_stacks_dir} or fields/field_{field.id}/stacks containing 'field_{field.id}' in its name."
                    )

        job.message = f"Using stack: {tif_path.name}"
        job.save(update_fields=["message"])

        # ---------- Run notebook-like local analysis ----------
        aoi_geojson = field.geom
        result = run_analysis_from_notebook(
            aoi_geojson,
            stack_tif_path=str(tif_path),
        )

        def _relocate_url(url_value: str, label: str, subdir: str) -> str:
            if not url_value or url_value.startswith(("http://", "https://")):
                return url_value or ""
            local = resolve_media_path(url_value)
            if not local or not local.exists():
                raise FileNotFoundError(f"{label} missing on disk -> {local}")
            target = move_to_field_subdir(field.id, local, subdir) or local
            return media_url_from_path(target)

        def _relocate_path_value(ref: str | Path | None, subdir: str) -> Path | None:
            if not ref:
                return None
            path = resolve_media_path(ref) if not isinstance(ref, Path) else Path(ref)
            if not path or not path.exists():
                return None
            return move_to_field_subdir(field.id, path, subdir) or path

        # ---------- Normalize outputs ----------
        overlay_url    = _relocate_url(result.get("overlay_png_url", ""), "overlay", "overlays")
        hotspots_url   = _relocate_url(result.get("hotspots_url", ""), "hotspots", "hotspots")
        probe_bin_url  = _relocate_url(result.get("probe_bin_url", ""), "probe bin", "probes")
        probe_meta_url = _relocate_url(result.get("probe_meta_url", ""), "probe metadata", "probes")

        risk_target = _relocate_path_value(result.get("risk_tif_path") or result.get("risk_tif_url"), "rasters")
        risk_tif_path = str(risk_target) if risk_target else ""
        risk_tif_url = media_url_from_path(risk_target) if risk_target else ""

        # Fallback: discover a risk_*.tif for this field/job (search field + legacy dirs)
        overlay_dirs = [
            field_media_dir(field.id) / "overlays",
            media_root_path() / "overlays",
        ]
        candidates: list[Path] = []
        for base in overlay_dirs:
            if base.exists():
                candidates.extend(base.glob(f"risk_field_{field.id}_*.tif"))
                candidates.extend(base.glob(f"risk_job_{job.id}_*.tif"))
                candidates.extend(base.glob("risk_from_probe_*.tif"))
                candidates.extend(base.glob("risk_*.tif"))
        candidates = sorted(
            list(dict.fromkeys(candidates)),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        if (not risk_tif_path or not Path(risk_tif_path).exists()) and candidates:
            fallback_target = _relocate_path_value(candidates[0], "rasters")
            if fallback_target:
                risk_tif_path = str(fallback_target)
                risk_tif_url = media_url_from_path(fallback_target)

        # ---------- NEW: compute area_by_class & total_ha ----------
        area_by_class = None
        total_ha = None
        if risk_tif_path and Path(risk_tif_path).exists():
            with rasterio.open(risk_tif_path) as ds:
                rows, cols = ds.height, ds.width
                left, bottom, right, top = ds.bounds
            # geodesic bbox area (EPSG:4326 expected) → pixel area
            g = Geod(ellps="WGS84")
            area_m2, _ = g.polygon_area_perimeter(
                [left, right, right, left, left],
                [bottom, bottom, top, top, bottom]
            )
            px_area_m2 = abs(area_m2) / float(rows * cols)

            # thresholds align with UI (Healthy/Watch/Concern/Alert)
            area_by_class, total_ha = classify_and_area(
                risk_tif_path,
                thresholds=(0.20, 0.40, 0.60),
                scale_from=None,  # risk tif is already 0..1
                default_pixel_area_m2=px_area_m2
            )

        # ---------- Attach latest timeseries CSV if missing ----------
        merged = dict(job.result or {})
        if not merged.get("timeseries_path"):
            ts_dirs = [
                field_media_dir(field.id) / "timeseries",
                media_root_path() / "timeseries",
            ]
            candidates = []
            for base in ts_dirs:
                if base.exists():
                    candidates.extend(base.glob(f"timeseries_field_{field.id}_*.csv"))
            candidates = sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)
            if candidates:
                latest = candidates[0]
                stored = copy_to_field_subdir(field.id, latest, "timeseries") or latest
                merged["timeseries_path"] = str(stored)
                merged["timeseries_file"] = media_url_from_path(stored)

        # ---------- Nutrient estimation ----------
        nutrient_payload = None
        nutrient_file_url = None
        try:
            nutrients_dir = field_media_dir(field.id) / "nutrients"
            nutrients_dir.mkdir(parents=True, exist_ok=True)
            nutrient_path = nutrients_dir / f"nutrients_field_{field.id}_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json"
            nutrient_payload = estimate_field_nutrients(field.geom, out_json=str(nutrient_path))
            nutrient_file_url = media_url_from_path(nutrient_path)
        except Exception as exc:
            print(f"[WARN] Nutrient estimation skipped: {exc}")

        # ---------- Save job result ----------
        merged.update({
            "bounds": result.get("bounds"),
            "overlay_png_url": overlay_url,
            "hotspots_url": hotspots_url,
            "probe_bin_url": probe_bin_url,
            "probe_meta_url": probe_meta_url,
            "risk_tif_path": risk_tif_path,
            "risk_tif_url": risk_tif_url,
        })
        if nutrient_payload:
            merged["nutrients"] = nutrient_payload
            if nutrient_file_url:
                merged["nutrients_file"] = nutrient_file_url
        if area_by_class is not None:
            merged["area_by_class"] = area_by_class
        if total_ha is not None:
            merged["total_ha"] = total_ha

        job.result = merged
        job.status = "done"
        job.message = "Completed"
        job.save(update_fields=["result", "status", "message"])

    except Exception as e:
        job.status = "failed"
        job.message = f"{type(e).__name__}: {e}"
        job.save(update_fields=["status", "message"])
        raise
