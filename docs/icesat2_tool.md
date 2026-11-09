# ICESat-2 tool: lidar depths and ground heights

## Overview

The **ICESat-2 tool** (`ICESat2_tool/`, Python package `icesat2_tool`) downloads ICESat-2 lidar data for an area with
[SlideRule](https://slideruleearth.io) (no account needed) and prepares:

- **ATL24 bathymetry**: seabed photons with one flag column per quality rule, and **training** and **validation**
  files split by 2 km squares spread over the whole area, chosen once and **locked**, ready for the
  [Bathymetrix-AI](https://github.com/Nasef2017/Bathymetrix-AI) QGIS plugin (see [Satellite-derived bathymetry workflow](sdb_workflow.md));
- **ATL08 / PhoREAL** ground elevation and canopy height per 100 m segment, e.g. over mangroves, converted to
  EGM2008 heights with a verified geoid transformation.

It runs in Google Colab from a folder in your Google Drive and does not use Earth Engine.

---

## Getting the tool

1. Download **[ICESat2_tool.zip](https://github.com/Alerovere/seastrong-field-tools/releases/download/icesat2-tool-latest/ICESat2_tool.zip)** (only this tool, latest version) and unzip it.
2. Upload the `ICESat2_tool` folder anywhere in your Google Drive.
3. Open `ICESat2_tool/notebooks/icesat2_colab.ipynb` from Drive (*Open with → Google Colaboratory*).
4. In the install cell set `TOOLKIT_DIR` to that folder and run the cells in order. Results go to
   `ICESat2_tool/outputs/<NAME>/`.

## Inputs

| Input | Required | Use |
| --- | --- | --- |
| area of interest polygon (GeoJSON, KML, shapefile, GeoPackage) | yes | where to download and clip |
| land polygons or coastline lines (`SHORELINE_FILE`) | no | reject photons on land or within `SHORE_BUFFER` m of it |
| mangrove polygons (`MANGROVE_FILE`) | no | keep only ATL08 segments in mangroves |
| DEMs in EGM2008 heights (`DEM_FILES`) | no | compare DEM and ICESat-2 ground |

```{note}
Without a shoreline file, photons on land or at the water's edge are removed only by ATL24's own classification and
the depth and spike rules. Around reef islands, mangrove fringes and river mouths a digitised shoreline (or
OpenStreetMap land polygons) makes the cleaning much more reliable.
```

---

## ATL24: how the photons are cleaned

The order keeps validation honest: the validation squares are fixed **before** any rule that compares tracks.

| Flag | Rejects a photon when |
| --- | --- |
| `f_missing` | a required value is missing or not finite |
| `f_class` | not classified as seabed (40), or confidence < `MIN_CONFIDENCE` (default 0.6, ATL24's own limit; 0.8 gives fewer, cleaner photons) |
| `f_atl24` | ATL24 marks it unreliable (low confidence, invalid Kd, deeper than clarity allows) or vertical uncertainty > `MAX_SIGMA_TVU` |
| `f_depth` | depth < `DEPTH_MIN` or > `DEPTH_MAX` |
| `f_land`, `f_shore` | on land, or closer than `SHORE_BUFFER` to it (only with `SHORELINE_FILE`) |
| `f_spike` | jumps from its neighbours along the track |
| `f_segment` | `SEG_CHECK='outliers'` (default): more than max(0.5 m, 10 % of the depth) from the median of its 20 m piece of track. `'strict'` also removes whole pieces that are sparse, spread out or disagree with their neighbours: much cleaner, but in southern Belize it halved the photons and removed most of those deeper than 10 m, and Bathymetrix-AI did worse |
| `f_xtrack` | disagrees with ≥ `XT_MIN_PASSES` other **training** passes nearby (information only on validation data) |

**Training and validation squares** (`SPLIT='blocks'`, default). The area is divided into 2 km squares
(`BLOCK_SIZE`). In every group of 3 × 3 squares (`BLOCK_GROUP`) one square is **validation** and the other eight
are **training**, so about 11 % of the data validate and validation is spread over the whole area and every
satellite track. Training data within 100 m (`BLOCK_GAP`) of a validation square are left out, so the same patch of
seabed is never in both sets. Each 20 m piece of track goes entirely to one set. The layout is chosen once (share
close to `VALID_SHARE`, similar depths in both sets) and saved in `<NAME>_ICESat2_holdout_blocks_lock.json`; later
runs re-use it. Delete the lock only to start a new hold-out on purpose. `BLOCK_GROUP=2` gives about 25 %
validation.

Splitting by whole satellite tracks (`SPLIT='tracks'`, the earlier method) needs many tracks over the area. In
southern Belize only four tracks cross the AOI, so one track ended up as validation, on one side of the area.

## Outputs

| File (`outputs/<NAME>/`) | Use |
| --- | --- |
| `<NAME>_ATL24_train.gpkg` | Bathymetrix-AI Phase 2 training (clean photons); depth field **`ortho_h`** (m, EGM2008, negative below) |
| `<NAME>_ATL24_valid.gpkg` | Bathymetrix-AI Phase 5 validation (never in the Phase 4 residual correction) |
| `<NAME>_ATL24_train_segments.gpkg`, `<NAME>_ATL24_valid_segments.gpkg` | the same data as one median depth per clean 20 m piece (`n_photons`, `depth_mad`): less noise, no clusters of near-duplicate points |
| `<NAME>_ATL24_all_with_QC_flags.gpkg` | every photon with its flags, to inspect in QGIS |
| `<NAME>_ICESat2_holdout_blocks_lock.json` | the locked validation squares (keep it with the project) |
| `<NAME>_ATL08_ground_canopy.gpkg` | ground (`ground_h_egm08`), canopy heights, QC |
| coverage CSVs, `figures/`, `README_<NAME>_*.md` | what was downloaded, QC summary, method |

## Limitations

- `ortho_h` and the converted ground heights are relative to EGM2008, not local mean sea level or chart datum; the
  tide at each pass is not removed.
- Thresholds are starting values: look at the flags in QGIS before training.
- Cross-track agreement can remove real relief or seabed change.
- Under dense mangrove canopy few photons reach the ground.
- The SDB depth limit and optically-shallow map of the earlier SDB toolkit (now removed) are not included (they need the
  Sentinel-2 composite).

## Sources

ICESat-2 ATL24 (NSIDC, doi:10.5067/ATLAS/ATL24.001), ATL03 / ATL08 (NSIDC); SlideRule (Shean et al. 2023, JOSS
8(81):4982); PhoREAL (Neuenschwander et al.); PROJ / EGM2008 (NGA).
