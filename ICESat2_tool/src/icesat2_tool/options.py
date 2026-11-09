"""Default options of every step. The notebook passes its own dictionaries; a misspelt name stops with a hint."""
import copy, difflib

DEFAULTS = {
    'site': dict(
        NAME='Belize_south',          # start of every file name and of the output subfolder
        AOI_FILE=None,                # polygon of the area of interest: GeoJSON, KML, shapefile or GeoPackage (any CRS)
        CRS=None,                     # projected CRS for distances and maps (None = UTM zone of the AOI)
        OUTPUT_DIR=None,              # where results go (the notebook sets <toolkit folder>/outputs)
    ),
    'atl24': dict(
        T0='2018-10-13',              # first day (ICESat-2 science data start 2018-10-13)
        T1=None,                      # last day (None = today)
        SR_RETRIES=3,                 # attempts per year if SlideRule fails
        ON_MISSING_QC_FIELD='derive', # absent ATL24 flags: 'derive' (rebuild low_confidence / invalid_kd, skip the rest), 'fail' or 'quarantine' (flag every photon)
        MIN_CONFIDENCE=0.6,           # ATL24 seabed confidence below this -> f_class (0.6 = ATL24's own limit; 0.8 = fewer, cleaner photons)
        MAX_SIGMA_TVU=1.0,            # total vertical uncertainty (m) above this -> f_atl24
        DEPTH_MIN=0.3,                # depth (m) below this -> f_depth (surface / foam confusion)
        DEPTH_MAX=40.0,               # depth (m) above this -> f_depth (beyond any plausible lidar return here)
        SHORELINE_FILE=None,          # land polygons (or coastline lines) for f_land / f_shore; None = those rules are not applied
        SHORE_BUFFER=20.0,            # photons closer than this (m) to land -> f_shore
        SPIKE_WINDOW=15,              # photons in the along-track running median
        SPIKE_MIN=0.5,                # m; spike if > max(SPIKE_MIN, 3 x running MAD) from the running median
        SEG_CHECK='outliers',         # 20 m piece check: 'outliers' (drop photons far from their piece median), 'strict' (also drop sparse / spread / inconsistent pieces), 'off'
        SEG_LEN=20.0,                 # m; along-track segments (about 2 Sentinel-2 pixels)
        SEG_MIN_PHOTONS=3,            # photons a segment needs
        SEG_MAX_MAD=0.25,             # m; robust spread (1.4826 x MAD) of a segment above max(SEG_MAX_MAD, SEG_MAX_MAD_REL x depth) -> f_segment
        SEG_MAX_MAD_REL=0.05,         # lidar depth errors grow with depth
        SEG_NEIGHBOURS=5,             # segments in the along-track neighbour median
        SEG_NB_MIN=0.3,               # m; segment median further than max(SEG_NB_MIN, SEG_NB_REL x depth) from its neighbours -> f_segment
        SEG_NB_REL=0.10,
        SEG_PHOTON_TOL=0.5,           # m; photon further than max(SEG_PHOTON_TOL, SEG_PHOTON_TOL_REL x depth) from its segment median -> f_segment
        SEG_PHOTON_TOL_REL=0.10,
        SPLIT='blocks',               # validation: 'blocks' (squares spread over the area) or 'tracks' (whole RGTs, needs many tracks)
        BLOCK_SIZE=2000.0,            # m; side of the squares
        BLOCK_GROUP=3,                # one validation square in every BLOCK_GROUP x BLOCK_GROUP squares (3 -> ~11 %, 2 -> ~25 %); all other squares are training
        BLOCK_GAP=100.0,              # m; training data closer than this to a validation square are left out
        SPLIT_TRIES=20,               # seeds tried once (share near VALID_SHARE, similar depths); the best is locked
        VALID_SHARE=0.11,             # target share of validation (blocks: about 1 / BLOCK_GROUP^2)
        MIN_RGT_TOTAL=4,              # SPLIT='tracks': fewer reference ground tracks than this -> no split
        MIN_RGT_VALID=1,              # SPLIT='tracks': validation tracks needed at least
        MIN_PHOTONS_SIDE=50,          # photons (tracks) or segments (blocks) needed on each side of the split
        HOLDOUT_LOCK=None,            # lock file (None = <outputs>/<NAME>/<NAME>_ICESat2_holdout_blocks_lock.json, or ..._holdout_lock.json for tracks)
        XT_RADIUS=30.0,               # m; training passes within this distance are compared
        XT_MIN=1.0,                   # m; flag if deviation > max(XT_MIN, XT_REL x reference depth)
        XT_REL=0.20,
        XT_MIN_PASSES=3,              # independent training passes needed for a reference
        XT_BIN=10.0,                  # m; along-track bins summarised before the comparison
        XT_APPLY_TO_VALID=False,      # remove cross-track outliers from the validation set too (False = flag only)
    ),
    'atl08': dict(
        RUN=True,                     # download and clean ATL08 / PhoREAL land segments
        T0='2018-10-13',
        T1=None,
        SR_RETRIES=3,
        ATL08_LEN=100,                # m; segment length (and step)
        MANGROVE_FILE=None,           # mangrove polygons (e.g. Global Mangrove Watch for the AOI); None = all land segments in the AOI
        MANGROVE_BUFFER_M=30,         # m; buffer around the mangrove polygons
        MIN_GROUND_PH=5,              # ground photons needed in a segment
        GROUND_RANGE=[-3.0, 6.0],     # m EGM2008; plausible ground elevations (mangroves: around sea level)
        DEM_FILES={},                 # optional {'name': '/content/drive/.../dem.tif'} in EGM2008 heights, compared with ICESat-2 ground
    ),
}


def check(section, given):
    ref = DEFAULTS[section]
    for k in given or {}:
        if k not in ref:
            hint = difflib.get_close_matches(k, ref, n=1)
            raise KeyError(f"[{section}] unknown option {k!r}" + (f" — did you mean {hint[0]!r}?" if hint else '') +
                           f". Options: {', '.join(ref)}")
    out = copy.deepcopy(ref)
    out.update(copy.deepcopy(given or {}))
    return out
