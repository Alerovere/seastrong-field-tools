"""ATL24 bathymetry: download, quality control, locked training / validation tracks, cross-track consistency.

ICESat-2 is downloaded with [SlideRule](https://slideruleearth.io) (no login needed); cleaning is done here.

**Order of operations (why it matters).** Validation must not help decide how the data are cleaned, otherwise
validation errors look better than they are. So:

1. **download** ATL24 year by year (retries, per-year cache, coverage table), full schema (`compact: False`);
   required fields are checked and missing or non-finite values are flagged, never passed;
2. **independent QC**, using no information from other tracks: ATL24 class / confidence and product flags, depth
   bounds, land and distance to the shore (only with SHORELINE_FILE), along-track spikes;
   then **20 m segments** along each track (`f_segment`, SEG_CHECK): 'outliers' (default) drops photons far from the
   median of their segment; 'strict' also drops whole segments that are sparse, spread out or disagree with their
   neighbours (much cleaner, but about half the photons and most of the deep ones are lost);
3. **reserve validation** (`SPLIT`):
   - `'blocks'` (default): the area is divided into BLOCK_SIZE squares; in every BLOCK_GROUP x BLOCK_GROUP group
     one square (fixed by a seed) is validation and all the others are training, so validation is spread over the
     whole area and every track.
     Training segments closer than BLOCK_GAP to a validation square are left out (`set = 'gap'`). The seed is chosen
     once (share close to VALID_SHARE, similar depth distribution) and **locked** with the grid in a JSON file;
   - `'tracks'`: whole reference ground tracks (RGTs) by a rule `rgt % m == k`, locked the same way (needs many RGTs);
   if no feasible split exists, no training / validation files are written (never a random point split);
4. **cross-track consistency** of each photon against **training passes only**; validation photons get the flag
   for information but are not removed (`XT_APPLY_TO_VALID = False`);
5. **exports** (GeoPackages for QGIS and Bathymetrix-AI): clean photons and one median per clean segment,
   coverage tables, figures, README.

| Flag | Test |
|---|---|
| `f_missing` | a required value (`ortho_h`, `surface_h`, `class_ph`, `confidence`, ATL24 QC fields) is missing or not finite |
| `f_class` | `class_ph` != 40 (seabed) or `confidence` < MIN_CONFIDENCE |
| `f_atl24` | `low_confidence_flag`, `invalid_kd`, `sensor_depth_exceeded` set, or `sigma_tvu` > MAX_SIGMA_TVU |
| `f_depth` | depth < DEPTH_MIN or > DEPTH_MAX |
| `f_land` / `f_shore` | on land, or closer than SHORE_BUFFER to it (only with SHORELINE_FILE) |
| `f_spike` | > max(SPIKE_MIN, 3 x running MAD) from the along-track running median |
| `f_segment` | 'outliers': the photon is > max(SEG_PHOTON_TOL, SEG_PHOTON_TOL_REL x depth) from the median of its SEG_LEN segment (segments with >= SEG_MIN_PHOTONS); 'strict': also its segment has < SEG_MIN_PHOTONS photons, spread > max(SEG_MAX_MAD, SEG_MAX_MAD_REL x depth) or disagrees with its neighbours |
| `f_xtrack` | > max(XT_MIN, XT_REL x depth) from the median of >= XT_MIN_PASSES other training passes within XT_RADIUS |

**Depth and datum.** `ortho_h` is the seabed elevation relative to EGM2008 (negative below the geoid): the
Bathymetrix-AI training field. `depth = surface_h - ortho_h` is the instantaneous water depth. EGM2008 is neither
local mean sea level nor chart datum, and the tide at each pass is not removed.
"""
import os, json, hashlib, datetime as dt
import numpy as np
import pandas as pd
import geopandas as gpd
import matplotlib.pyplot as plt
from scipy import stats
from scipy.spatial import cKDTree
from .core import (sliderule_years, sliderule_versions, read_polygons, figure_style, save_fig, empty_panel, write_gpkg,
                   OKABE_ITO)
from .options import check

REQUIRED = ['ortho_h', 'surface_h', 'class_ph', 'confidence', 'rgt', 'cycle']
QC_ALIASES = {'sigma_tvu': ['sigma_tvu'], 'invalid_kd': ['invalid_kd'], 'sensor_depth_exceeded': ['sensor_depth_exceeded'],
              'low_confidence_flag': ['low_confidence_flag', 'low_conf_flag']}
INDEP = ['f_missing', 'f_class', 'f_atl24', 'f_depth', 'f_land', 'f_shore', 'f_spike', 'f_segment']
FLAGS = INDEP + ['f_xtrack']


def normalise(g, derive=True, min_conf=0.6):
    """Rename aliases, make numeric and, if derive, rebuild absent ATL24 flags from their NSIDC definitions:
    low_confidence_flag = seabed photon (class 40) with confidence < 0.6; invalid_kd = no valid Kd (VIIRS) value.
    sensor_depth_exceeded cannot be rebuilt: it stays in missing_qc."""
    rep = dict(columns=list(map(str, g.columns)), missing_required=[], missing_qc=[], aliases_used={}, derived={})
    for canon, al in QC_ALIASES.items():
        hit = next((a for a in al if a in g.columns), None)
        if hit is None: rep['missing_qc'].append(canon)
        elif hit != canon: g = g.rename(columns={hit: canon}); rep['aliases_used'][hit] = canon
    rep['missing_required'] = [k for k in REQUIRED if k not in g.columns]
    if 'time_ns' in g and ('time' not in g or pd.to_datetime(g['time'], errors='coerce', utc=True).isna().all()):
        g['time'] = pd.to_datetime(pd.to_numeric(g['time_ns'], errors='coerce'), unit='ns', utc=True)   # SlideRule 5.8
        rep['aliases_used']['time_ns'] = 'time'
    for k in REQUIRED + list(QC_ALIASES) + ['kd']:
        if k in g: g[k] = pd.to_numeric(g[k], errors='coerce')
    if derive and 'low_confidence_flag' in rep['missing_qc'] and {'class_ph', 'confidence'} <= set(g.columns):
        ok = g['class_ph'].notna() & g['confidence'].notna()
        g['low_confidence_flag'] = ((g['class_ph'] == 40) & (g['confidence'] < min_conf)).astype(float).where(ok)
        rep['derived']['low_confidence_flag'] = f'class_ph == 40 and confidence < {min_conf}'
    if derive and 'invalid_kd' in rep['missing_qc'] and 'kd' in g.columns:
        kd = g['kd']
        g['invalid_kd'] = (~(np.isfinite(kd) & (kd > 0) & (kd < 1e3))).astype(float)
        rep['derived']['invalid_kd'] = 'kd missing, <= 0 or a fill value'
    rep['missing_qc'] = [k for k in rep['missing_qc'] if k not in rep['derived']]
    return g, rep


def shore_distance(ctx, x, y, path):
    """(distance to land in m, on-land 1/0 or NaN, description). Land polygons: exact; lines: distance only."""
    import shapely
    if not path:
        n = len(x); return np.full(n, np.nan), np.full(n, np.nan), 'not applied (no SHORELINE_FILE)'
    g = read_polygons(path, 'SHORELINE_FILE').to_crs(ctx.crs).explode(index_parts=False)
    pts = shapely.points(x, y)
    is_poly = g.geom_type.isin(['Polygon', 'MultiPolygon'])
    geoms = g.geometry.values
    tree = shapely.STRtree(geoms)
    _, dist = tree.query_nearest(pts, return_distance=True, all_matches=False)
    if is_poly.all():
        return dist, (dist == 0).astype(float), f'land polygons {os.path.basename(path)} (exact distance)'
    if (~is_poly).all():
        return dist, np.full(len(x), np.nan), f'coastline lines {os.path.basename(path)} (distance only; on-land not tested)'
    poly_tree = shapely.STRtree(geoms[is_poly.values])
    _, dpoly = poly_tree.query_nearest(pts, return_distance=True, all_matches=False)
    return dist, (dpoly == 0).astype(float), f'shoreline file {os.path.basename(path)} (polygons + lines)'


def choose_holdout(df, c):
    rg = df['rgt'].astype(int)
    n_rgt = rg.nunique()
    diag = dict(n_rgt=int(n_rgt), photons_per_rgt=rg.value_counts().sort_index().to_dict())
    if n_rgt < c['MIN_RGT_TOTAL']:
        return None, dict(diag, reason=f"only {n_rgt} RGTs (< MIN_RGT_TOTAL {c['MIN_RGT_TOTAL']})")
    best = None
    for mod in (3, 4, 5, 6):
        for off in range(mod):
            v = (rg % mod) == off
            nv, nt = rg[v].nunique(), rg[~v].nunique()
            if nv < c['MIN_RGT_VALID'] or nt < 2 or v.sum() < c['MIN_PHOTONS_SIDE'] or (~v).sum() < c['MIN_PHOTONS_SIDE']:
                continue
            ks = stats.ks_2samp(df.depth[v], df.depth[~v]).statistic
            score = abs(v.mean() - c['VALID_SHARE']) + 0.5 * ks
            if best is None or score < best[0]: best = (score, mod, off, float(v.mean()), float(ks))
    if best is None:
        return None, dict(diag, reason='no rgt-modulo rule leaves enough RGTs and photons on both sides')
    return dict(mod=best[1], off=best[2], share=best[3], ks=best[4]), diag


def along_track(a):
    """Along-track distance (m) per track: x_atc if SlideRule gave it, else the position along each track's main axis."""
    if 'x_atc' in a and np.isfinite(pd.to_numeric(a['x_atc'], errors='coerce')).all():
        return pd.to_numeric(a['x_atc'], errors='coerce').values.astype(float)
    s = np.full(len(a), np.nan); x, y = a.geometry.x.values, a.geometry.y.values
    for _, idx in a.groupby('track_id').indices.items():
        X = np.c_[x[idx] - x[idx].mean(), y[idx] - y[idx].mean()]
        u = np.linalg.svd(X, full_matrices=False)[2][0] if len(idx) > 1 else np.array([1.0, 0.0])
        s[idx] = X @ u
    return s


def segment_qc(a, base, c):
    """f_segment and the segment table (one row per SEG_LEN piece of track, from photons that passed the other rules)."""
    a['seg_id'] = a['track_id'].astype(str) + '_' + np.floor(along_track(a) / c['SEG_LEN']).astype(np.int64).astype(str)
    b = a[base]
    g = b.groupby('seg_id')['depth']
    S = pd.DataFrame({'n': g.size(), 'med': g.median()})
    S['mad'] = 1.4826 * (b['depth'] - b['seg_id'].map(S['med'])).abs().groupby(b['seg_id']).median()
    S['track_id'] = b.groupby('seg_id')['track_id'].first()
    S['k'] = S.index.str.rsplit('_', n=1).str[1].astype(np.int64)
    S['ok'] = (S.n >= c['SEG_MIN_PHOTONS']) & (S.mad <= np.maximum(c['SEG_MAX_MAD'], c['SEG_MAX_MAD_REL'] * S.med))
    S['nb'] = np.nan
    good = S[S.ok].sort_values(['track_id', 'k'])
    nb = good.groupby('track_id')['med'].transform(
        lambda d: d.rolling(c['SEG_NEIGHBOURS'], center=True, min_periods=3).median())
    S.loc[nb.index, 'nb'] = nb
    tol = np.maximum(c['SEG_NB_MIN'], c['SEG_NB_REL'] * S['med'])
    S['ok'] &= (S['med'] - S['nb']).abs() <= tol           # also drops isolated segments (no neighbours to agree with)
    med = a['seg_id'].map(S['med']); ok = a['seg_id'].map(S['ok']).fillna(False).astype(bool)
    far = (a['depth'] - med).abs() > np.maximum(c['SEG_PHOTON_TOL'], c['SEG_PHOTON_TOL_REL'] * med)
    if c['SEG_CHECK'] == 'strict':          # whole pieces must be dense, tight and agree with their neighbours
        f = base & (~ok | far)
    elif c['SEG_CHECK'] == 'outliers':      # only photons far from the median of a piece with enough photons
        n = a['seg_id'].map(S['n']).fillna(0)
        f = base & (n >= c['SEG_MIN_PHOTONS']) & far
    elif c['SEG_CHECK'] == 'off':
        f = pd.Series(False, index=a.index)
    else:
        raise ValueError("ATL24['SEG_CHECK'] must be 'strict', 'outliers' or 'off'")
    return f.values, S


def _group_choice(gi, gj, G, seed):
    """Position (0 .. G*G-1) of the validation square in the group (gi, gj): fixed by the seed, independent of the data."""
    return int(hashlib.sha256(f'{seed}_{gi}_{gj}'.encode()).hexdigest(), 16) % (G * G)


def block_sets(x, y, lock):
    """'train' / 'valid' / 'gap' for points (projected x, y) with a block lock."""
    B, G, gap = lock['block_size'], lock['group'], lock['gap']
    i = np.floor(np.asarray(x) / B).astype(np.int64); j = np.floor(np.asarray(y) / B).astype(np.int64)
    cache = {}
    def is_valid(ii, jj):
        out = np.zeros(len(ii), bool)
        for n, (p, q) in enumerate(zip(ii, jj)):
            key = (int(p) // G, int(q) // G)
            if key not in cache: cache[key] = _group_choice(*key, G, lock['seed'])
            out[n] = (int(p) - key[0] * G) * G + (int(q) - key[1] * G) == cache[key]
        return out
    valid = is_valid(i, j)
    dist = np.full(len(i), np.inf); fx = np.asarray(x) - i * B; fy = np.asarray(y) - j * B
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            if dx == dy == 0: continue
            nv = is_valid(i + dx, j + dy)
            ddx = np.where(dx == -1, fx, np.where(dx == 1, B - fx, 0.0)); ddy = np.where(dy == -1, fy, np.where(dy == 1, B - fy, 0.0))
            dist = np.where(nv, np.minimum(dist, np.hypot(ddx, ddy)), dist)
    return np.where(valid, 'valid', np.where(dist < gap, 'gap', 'train'))


def choose_blocks(S, c, crs):
    """Seed of the block split: validation share close to VALID_SHARE and similar depth distributions (segments)."""
    best = None
    for seed in range(c['SPLIT_TRIES']):
        lock = dict(block_size=c['BLOCK_SIZE'], group=c['BLOCK_GROUP'], gap=c['BLOCK_GAP'], seed=seed)
        st = block_sets(S.x.values, S.y.values, lock)
        v, t = st == 'valid', st == 'train'
        if v.sum() < c['MIN_PHOTONS_SIDE'] or t.sum() < c['MIN_PHOTONS_SIDE']: continue
        share = v.sum() / (v.sum() + t.sum()); ks = stats.ks_2samp(S.med[v], S.med[t]).statistic
        score = abs(share - c['VALID_SHARE']) + 0.5 * ks
        if best is None or score < best[0]: best = (score, seed, float(share), float(ks))
    if best is None:
        return None, dict(reason=f"no seed leaves {c['MIN_PHOTONS_SIDE']} segments on both sides "
                                 f"(segments: {len(S)}; try a smaller BLOCK_SIZE)")
    return dict(method='blocks', crs=str(crs), block_size=c['BLOCK_SIZE'], group=c['BLOCK_GROUP'], gap=c['BLOCK_GAP'],
                seed=best[1], share=best[2], ks=best[3]), {}


def segments_table(use, c):
    """One point per segment (median of its clean photons) for Bathymetrix-AI."""
    if not len(use): return gpd.GeoDataFrame(columns=['geometry'], geometry='geometry', crs=use.crs)
    u = use.assign(ex=use.geometry.x, ey=use.geometry.y)
    g = u.groupby('seg_id')
    T = g.agg(time=('time', 'first'), rgt=('rgt', 'first'), cycle=('cycle', 'first'), spot=('spot', 'first'),
              pass_id=('pass_id', 'first'), track_id=('track_id', 'first'), set=('set', 'first'),
              ortho_h=('ortho_h', 'median'), surface_h=('surface_h', 'median'), depth=('depth', 'median'),
              confidence=('confidence', 'median'), n_photons=('depth', 'size'), x=('ex', 'mean'), y=('ey', 'mean'))
    T['depth_mad'] = 1.4826 * (u['depth'] - u['seg_id'].map(T['depth'])).abs().groupby(u['seg_id']).median()
    T = T[T.n_photons >= c['SEG_MIN_PHOTONS']].reset_index()
    return gpd.GeoDataFrame(T.drop(columns=['x', 'y']), geometry=gpd.points_from_xy(T.x, T.y), crs=use.crs)


SEG_KEEP = ['seg_id', 'time', 'rgt', 'cycle', 'spot', 'pass_id', 'track_id', 'set', 'ortho_h', 'surface_h', 'depth',
            'depth_mad', 'n_photons', 'confidence', 'geometry']


def split_blocks(ctx, a, pre, c, lock_path, out):
    """Spatial split: one BLOCK_SIZE square in every BLOCK_GROUP x BLOCK_GROUP group is validation; locked seed."""
    seg = pre.assign(ex=pre.geometry.x, ey=pre.geometry.y).groupby('seg_id').agg(x=('ex', 'mean'), y=('ey', 'mean'), med=('depth', 'median'))
    old = os.path.join(os.path.dirname(lock_path), f'{ctx.name}_ICESat2_holdout_lock.json')
    if os.path.exists(old) and old != lock_path:
        print(f'  (the earlier track lock {os.path.basename(old)} is not used by the block split)')
    if os.path.exists(lock_path):
        lock = json.load(open(lock_path)); split_status = 'locked'
        if lock.get('crs') != str(ctx.crs):
            raise RuntimeError(f"The block lock {lock_path} was made in {lock.get('crs')}, this run uses {ctx.crs}: set the same CRS, or delete the lock to start a new hold-out")
        diff = {k: (lock[v], c[o]) for k, v, o in [('size', 'block_size', 'BLOCK_SIZE'), ('group', 'group', 'BLOCK_GROUP'), ('gap', 'gap', 'BLOCK_GAP')] if lock[v] != c[o]}
        print(f"3. Validation squares: lock re-used ({lock_path}): {lock['block_size']:g} m squares, 1 in {lock['group']}x{lock['group']}, seed {lock['seed']}"
              + (f"; options differ from the lock and are ignored: {diff}" if diff else ''))
    else:
        lock, diag = choose_blocks(seg, c, ctx.crs)
        if lock is None:
            print('3. NO FEASIBLE BLOCK SPLIT:', diag['reason']); out['split_diag'] = diag
            print('   -> training / validation files are NOT written.')
            return None, 'infeasible', None
        lock.update(created_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
                    note='Chosen once, before cross-track QC; do not retune after seeing results. Squares: floor(x / block_size), '
                         'floor(y / block_size) in crs; the validation square of each group is fixed by the seed.')
        json.dump(lock, open(lock_path, 'w'), indent=1); split_status = 'new_lock'
        print(f"3. Validation squares chosen and LOCKED: {lock['block_size']:g} m squares, 1 in {lock['group']}x{lock['group']}, "
              f"seed {lock['seed']} ({lock['share']:.0%} of the segments, depth KS {lock['ks']:.2f}) -> {lock_path}")
    allseg = a.assign(ex=a.geometry.x, ey=a.geometry.y).groupby('seg_id').agg(x=('ex', 'mean'), y=('ey', 'mean'))
    allseg['set'] = block_sets(allseg.x.values, allseg.y.values, lock)
    a['set'] = a['seg_id'].map(allseg['set']).values         # a whole segment goes to one set
    return lock, split_status, f"{lock['block_size']:g} m squares, 1 in {lock['group']}x{lock['group']}, seed {lock['seed']}, gap {lock['gap']:g} m"


def split_tracks(a, pre, c, lock_path, out):
    """Old split: whole RGTs to validation by rgt % m == k, locked."""
    rgts_now = sorted(pre['rgt'].astype(int).unique().tolist())
    if os.path.exists(lock_path):
        lock = json.load(open(lock_path))
        new = [r for r in rgts_now if r not in lock['all_rgts']]
        if new:
            lock['valid_rgts'] = sorted(set(lock['valid_rgts']) | {r for r in new if r % lock['mod'] == lock['off']})
            lock['all_rgts'] = sorted(set(lock['all_rgts']) | set(new))
            lock.setdefault('history', []).append(dict(added_rgts=new, utc=dt.datetime.now(dt.timezone.utc).isoformat()))
            json.dump(lock, open(lock_path, 'w'), indent=1)
        print(f"3. Validation tracks: lock re-used ({lock_path}): rgt % {lock['mod']} == {lock['off']}; {len(new)} new RGTs assigned by the rule")
        split_status = 'locked'
    else:
        rule, diag = choose_holdout(pre, c)
        if rule is None:
            lock, split_status = None, 'infeasible'
            print('3. NO FEASIBLE TRACK SPLIT:', diag['reason']); print('   photons per RGT:', diag['photons_per_rgt'])
            print('   -> training / validation files are NOT written. Extend the period, enlarge the AOI, or validate with echosounder data.')
            out['split_diag'] = diag
        else:
            lock = dict(created_utc=dt.datetime.now(dt.timezone.utc).isoformat(), **rule,
                        valid_rgts=[r for r in rgts_now if r % rule['mod'] == rule['off']], all_rgts=rgts_now,
                        note='Chosen once before cross-track QC; do not retune after seeing results.')
            json.dump(lock, open(lock_path, 'w'), indent=1)
            split_status = 'new_lock'
            print(f"3. Validation tracks chosen and LOCKED: rgt % {rule['mod']} == {rule['off']} "
                  f"({rule['share']:.0%} of photons, depth KS {rule['ks']:.2f}) -> {lock_path}")
    a['set'] = 'unsplit'
    if lock:
        a['set'] = 'train'; a.loc[a['rgt'].astype(int).isin(lock['valid_rgts']), 'set'] = 'valid'
    return lock, split_status, (f"rgt % {lock['mod']} == {lock['off']}" if lock else None)



def xtrack(df, c):
    d = df[df.qc_indep_ok].drop(columns=['xt_ref_depth', 'xt_n_passes', 'xt_ref_dist_m', 'f_xtrack'], errors='ignore').copy()
    d['bx'] = np.floor(d.geometry.x / c['XT_BIN']).astype(np.int64); d['by'] = np.floor(d.geometry.y / c['XT_BIN']).astype(np.int64)
    d['ex'], d['ey'] = d.geometry.x, d.geometry.y
    B = d.groupby(['track_id', 'bx', 'by']).agg(depth=('depth', 'median'), x=('ex', 'mean'), y=('ey', 'mean'),
                                                  pass_id=('pass_id', 'first'), set=('set', 'first')).reset_index()
    ref = B[B.set != 'valid'].reset_index(drop=True)
    out = pd.DataFrame(index=B.index, columns=['xt_ref_depth', 'xt_n_passes', 'xt_ref_dist_m'], dtype=float)
    if len(ref):
        tree = cKDTree(ref[['x', 'y']].values)
        hits = tree.query_ball_point(B[['x', 'y']].values, r=c['XT_RADIUS'], workers=-1)
        rp, rd, rx, ry = ref.pass_id.values, ref.depth.values, ref.x.values, ref.y.values
        for i, (h, own, bx_, by_) in enumerate(zip(hits, B.pass_id.values, B.x.values, B.y.values)):
            if not h: continue
            h = np.asarray(h); h = h[rp[h] != own]
            if not len(h): continue
            s = pd.Series(rd[h]).groupby(rp[h]).median()
            if len(s) >= c['XT_MIN_PASSES']:
                out.iloc[i] = [float(s.median()), len(s), float(np.hypot(rx[h] - bx_, ry[h] - by_).mean())]
    B = B.join(out)
    keep_idx = d.index
    d = d.merge(B[['track_id', 'bx', 'by', 'xt_ref_depth', 'xt_n_passes', 'xt_ref_dist_m']], on=['track_id', 'bx', 'by'], how='left')
    d.index = keep_idx
    r_ = d['xt_ref_depth'].values.astype(float)
    d['f_xtrack'] = np.isfinite(r_) & (np.abs(d['depth'].values - r_) > np.maximum(c['XT_MIN'], c['XT_REL'] * r_))
    return d[['xt_ref_depth', 'xt_n_passes', 'xt_ref_dist_m', 'f_xtrack']], int(np.isfinite(r_).sum())


KEEP = ['time', 'rgt', 'cycle', 'spot', 'gt', 'pass_id', 'track_id', 'seg_id', 'set', 'ortho_h', 'surface_h', 'depth', 'confidence',
        'sigma_tvu', 'sigma_thu', 'class_ph', 'low_confidence_flag', 'invalid_kd', 'sensor_depth_exceeded', 'dist_shore_m',
        'qc_indep_ok', 'qc_ok', *FLAGS, 'xt_ref_depth', 'xt_n_passes', 'xt_ref_dist_m', 'geometry']


def run(ctx, options=None):
    c = check('atl24', options); ctx.opts['atl24'] = c
    figure_style()
    t1 = c['T1'] or ctx.today.isoformat()
    lock_path = c['HOLDOUT_LOCK'] or ctx.path(f"{ctx.name}_ICESat2_holdout{'_blocks' if c['SPLIT'] == 'blocks' else ''}_lock.json")
    out = dict(sliderule=sliderule_versions(), period=[c['T0'], t1])
    print('1. Downloading ATL24 (SlideRule, full schema) ...')
    # SlideRule 5.8 / ATL24 release 003: the per-photon flags are not in the full schema, and asking for them with
    # anc_fields makes the server drop whole granules ("invalid dataframe"). Missing flags are rebuilt in normalise().
    a, cov = sliderule_years(ctx, 'atl24x', {'atl24': {'compact': False}}, c['T0'], t1, c['SR_RETRIES'])
    cov.to_csv(ctx.path(f'{ctx.name}_ATL24_download_coverage.csv'), index=False)
    failed = cov.loc[cov.status == 'failed', 'year'].tolist()
    if failed: print(f'  WARNING: years without data because the request failed: {failed} (run again later: the other years are cached)')
    if a is None or a.empty:
        raise RuntimeError('No ATL24 data returned for the AOI (see the coverage table)')
    a, schema = normalise(a, derive=c['ON_MISSING_QC_FIELD'] == 'derive'); out['schema'] = schema   # NSIDC definition: 0.6
    if schema['derived']: print(f"  ATL24 flags rebuilt from other fields: {schema['derived']}")
    if schema['missing_qc'] and c['ON_MISSING_QC_FIELD'] == 'derive':
        print(f"  ATL24 flags not available and not applied: {schema['missing_qc']} (depth, spike and cross-track rules still apply)")
    if schema['missing_required']:
        raise RuntimeError(f"ATL24 response lacks required fields {schema['missing_required']}; got {schema['columns']}")
    if schema['missing_qc'] and c['ON_MISSING_QC_FIELD'] == 'fail':
        raise RuntimeError(f"ATL24 response lacks QC fields {schema['missing_qc']}. Columns: {schema['columns']}. "
                           "Set ATL24['ON_MISSING_QC_FIELD'] = 'quarantine' to continue with every photon flagged.")
    a = a[a.intersects(ctx.aoi)].copy().reset_index(drop=True)
    print(f"  {len(a):,} ATL24 photons inside the AOI; {len(schema['columns'])} fields; aliases: {schema['aliases_used'] or 'none'}")
    if not len(a): raise RuntimeError('No ATL24 photons inside the AOI polygon')
    a['depth'] = a['surface_h'] - a['ortho_h']
    a['spot'] = a['spot'] if 'spot' in a else a.get('gt', 0)
    a['rgt'] = a['rgt'].astype('Int64'); a['cycle'] = a['cycle'].astype('Int64')
    a['pass_id'] = a['rgt'].astype(str) + '_' + a['cycle'].astype(str)
    a['track_id'] = a['pass_id'] + '_' + a['spot'].astype(str)
    a = a.to_crs(ctx.crs)
    x, y = a.geometry.x.values, a.geometry.y.values

    print('2. Independent quality control ...')
    F = pd.DataFrame(index=a.index); EVAL = {}
    num = lambda k: a[k].values.astype(float) if k in a else np.full(len(a), np.nan)
    req = ['ortho_h', 'surface_h', 'class_ph', 'confidence'] + [k for k in QC_ALIASES if k in a]
    fin = np.column_stack([np.isfinite(num(k)) for k in req])
    F['f_missing'] = ~fin.all(axis=1) | (bool(schema['missing_qc']) and c['ON_MISSING_QC_FIELD'] == 'quarantine'); EVAL['f_missing'] = len(a)
    cls, conf = num('class_ph'), num('confidence')
    ok = np.isfinite(cls) & np.isfinite(conf)
    F['f_class'] = ok & ((cls != 40) | (conf < c['MIN_CONFIDENCE'])); EVAL['f_class'] = int(ok.sum())
    f = np.zeros(len(a), bool); ev = np.zeros(len(a), bool)
    for flag in ['low_confidence_flag', 'invalid_kd', 'sensor_depth_exceeded']:
        v = num(flag); f |= np.isfinite(v) & (v != 0); ev |= np.isfinite(v)
    sig = num('sigma_tvu'); f |= np.isfinite(sig) & (sig > c['MAX_SIGMA_TVU']); ev |= np.isfinite(sig)
    F['f_atl24'] = f; EVAL['f_atl24'] = int(ev.sum())
    dep = a['depth'].values.astype(float)
    F['f_depth'] = np.isfinite(dep) & ((dep < c['DEPTH_MIN']) | (dep > c['DEPTH_MAX'])); EVAL['f_depth'] = int(np.isfinite(dep).sum())
    dist, in_land, shore_src = shore_distance(ctx, x, y, c['SHORELINE_FILE'])
    a['dist_shore_m'] = dist
    F['f_land'] = np.isfinite(in_land) & (in_land == 1)
    F['f_shore'] = ~F['f_land'] & np.isfinite(dist) & (dist < c['SHORE_BUFFER'])
    EVAL['f_land'] = int(np.isfinite(in_land).sum()); EVAL['f_shore'] = int(np.isfinite(dist).sum())
    out['shoreline'] = shore_src
    if not c['SHORELINE_FILE']:
        print('  no SHORELINE_FILE: land / shore rules not applied (ATL24 classification, depth and spike rules still apply)')
    order = 'x_atc' if 'x_atc' in a else 'time'
    spike = pd.Series(False, index=a.index)
    base = ~(F[['f_missing', 'f_class', 'f_atl24', 'f_depth', 'f_land']].any(axis=1))
    for _, g in a[base].sort_values(order).groupby('track_id'):
        med = g['depth'].rolling(c['SPIKE_WINDOW'], center=True, min_periods=5).median()
        mad = (g['depth'] - med).abs().rolling(c['SPIKE_WINDOW'], center=True, min_periods=5).median()
        spike.loc[g.index] = ((g['depth'] - med).abs() > np.maximum(c['SPIKE_MIN'], 3 * 1.4826 * mad)).fillna(False)
    F['f_spike'] = spike; EVAL['f_spike'] = int(base.sum())
    base2 = base & ~spike
    F['f_segment'], SEGS = segment_qc(a, base2, c); EVAL['f_segment'] = int(base2.sum())
    print(f"  {c['SEG_LEN']:g} m segments: {int(SEGS.ok.sum()):,} clean of {len(SEGS):,}")
    a = a.join(F)
    a['qc_indep_ok'] = ~F[INDEP].any(axis=1)
    print('  photons evaluated / flagged per rule:', {k: (EVAL[k], int(F[k].sum())) for k in INDEP})
    print(f"  passing independent QC: {int(a.qc_indep_ok.sum()):,} of {len(a):,}")

    pre = a[a.qc_indep_ok]
    a['set'] = 'unsplit'
    if c['SPLIT'] == 'blocks':
        lock, split_status, desc = split_blocks(ctx, a, pre, c, lock_path, out)
    elif c['SPLIT'] == 'tracks':
        lock, split_status, desc = split_tracks(a, pre, c, lock_path, out)
    else:
        raise ValueError("ATL24['SPLIT'] must be 'blocks' or 'tracks'")
    out.update(split_status=split_status, split=desc, split_method=c['SPLIT'], lock_file=lock_path,
               valid_rgts=lock.get('valid_rgts', []) if lock else [])

    print('4. Cross-track consistency (training passes as reference) ...')
    for k in ('xt_ref_depth', 'xt_n_passes', 'xt_ref_dist_m'): a[k] = np.nan
    a['f_xtrack'] = False
    if a.qc_indep_ok.any():
        xt, n_eval = xtrack(a, c)
        a.loc[xt.index, ['xt_ref_depth', 'xt_n_passes', 'xt_ref_dist_m']] = xt[['xt_ref_depth', 'xt_n_passes', 'xt_ref_dist_m']].values
        a.loc[xt.index, 'f_xtrack'] = xt['f_xtrack'].values.astype(bool)
    else:
        n_eval = 0
    a['f_xtrack'] = a['f_xtrack'].astype(bool); EVAL['f_xtrack'] = n_eval
    apply_xt = a['f_xtrack'] & ((a['set'] != 'valid') | c['XT_APPLY_TO_VALID'])
    a['qc_ok'] = a['qc_indep_ok'] & ~apply_xt
    print(f"  evaluated {n_eval:,} photons (with enough reference passes); flagged {int(a.f_xtrack.sum()):,} "
          f"(train {int((a.f_xtrack & (a.set != 'valid')).sum()):,}, valid {int((a.f_xtrack & (a.set == 'valid')).sum()):,}"
          f"{' - for information only on validation tracks' if not c['XT_APPLY_TO_VALID'] else ''})")
    summary = {k: dict(evaluated=EVAL.get(k), flagged=int(a[k].sum())) for k in FLAGS}
    summary['kept'] = int(a.qc_ok.sum()); summary['total'] = len(a)
    out['qc_summary'] = summary

    print('5. Files ...')
    write_gpkg(ctx, a, 'ATL24_all_with_QC_flags', KEEP)
    use = a[a.qc_ok]
    report = pd.DataFrame()
    if lock:
        rows = []
        segs = segments_table(use[use.set.isin(['train', 'valid'])], c)
        for s in ('train', 'valid'):
            sub = use[use.set == s]
            write_gpkg(ctx, sub, f'ATL24_{s}', KEEP)
            write_gpkg(ctx, segs[segs.set == s], f'ATL24_{s}_segments', SEG_KEEP)
            alls = a[a.set == s]
            rows.append(dict(set=s, photons=len(sub), segments=int((segs.set == s).sum()), rgts=int(sub.rgt.nunique()), passes=int(sub.pass_id.nunique()),
                             depth_min=float(sub.depth.min()) if len(sub) else None, depth_max=float(sub.depth.max()) if len(sub) else None,
                             depth_median=float(sub.depth.median()) if len(sub) else None,
                             **{f'excluded_{k}': int(alls[k].sum()) for k in FLAGS}))
        report = pd.DataFrame(rows)
        report.to_csv(ctx.path(f'{ctx.name}_ATL24_train_valid_coverage.csv'), index=False)
        if c['SPLIT'] == 'tracks':
            assert not set(use[use.set == 'train'].rgt.astype(int)) & set(use[use.set == 'valid'].rgt.astype(int)), 'RGT in both sets'
        assert not set(use[use.set == 'train'].seg_id) & set(use[use.set == 'valid'].seg_id), 'segment in both sets'
        n_gap = int((use.set == 'gap').sum())
        print(report[['set', 'photons', 'segments', 'rgts', 'passes', 'depth_min', 'depth_median', 'depth_max']].to_string(index=False))
        if n_gap: print(f"  {n_gap:,} clean photons within {c['BLOCK_GAP']:g} m of a validation square left out (set = 'gap')")
        print(f'  written: {ctx.name}_ATL24_all_with_QC_flags.gpkg; _ATL24_train / _valid.gpkg (photons); '
              f'_ATL24_train_segments / _valid_segments.gpkg (one median per {c["SEG_LEN"]:g} m segment); coverage CSV')
    else:
        print(f'  written: {ctx.name}_ATL24_all_with_QC_flags.gpkg only (no feasible track split)')
    figure(ctx, a, use, summary, out, c, t1)
    readme(ctx, c, t1, out, report, failed)
    ctx.data.update(atl24=a, atl24_summary=out, atl24_report=report)
    ctx.note('atl24', dict(period=[c['T0'], t1], sliderule=out['sliderule'], schema_missing_qc=schema['missing_qc'],
                           shoreline=shore_src, split=out['split'], failed_years=failed))
    return ctx


def figure(ctx, a, use, summary, out, c, t1):
    aoi = gpd.GeoSeries([ctx.aoi], crs='EPSG:4326').to_crs(ctx.crs)
    fig = plt.figure(figsize=(7.2, 5.6), constrained_layout=True)
    gs = fig.add_gridspec(2, 2, width_ratios=[1.4, 1])
    ax = fig.add_subplot(gs[:, 0])
    aoi.boundary.plot(ax=ax, color='k', lw=0.6)
    bad = a[~a.qc_ok]
    ax.scatter(bad.geometry.x, bad.geometry.y, s=0.3, color='0.75', label='rejected (QC)', rasterized=True)
    if len(use):
        sc = ax.scatter(use.geometry.x, use.geometry.y, c=use.depth, s=0.4, cmap='viridis_r', vmin=0,
                        vmax=np.nanpercentile(use.depth, 98), rasterized=True)
        fig.colorbar(sc, ax=ax, shrink=0.6, label='depth (m)')
        vv = use[use.set == 'valid']
        ax.scatter(vv.geometry.x, vv.geometry.y, s=0.2, facecolors='none', edgecolors=OKABE_ITO[1], lw=0.2,
                   label='validation', rasterized=True)
        if out.get('split_method') == 'blocks' and out['split'] and len(vv):
            lk = json.load(open(out['lock_file'])); B = lk['block_size']
            for i, j in {(int(np.floor(px / B)), int(np.floor(py / B))) for px, py in zip(vv.geometry.x, vv.geometry.y)}:
                ax.add_patch(plt.Rectangle((i * B, j * B), B, B, fill=False, ec=OKABE_ITO[1], lw=0.6))
    ax.set_aspect('equal'); ax.set_xlabel('Easting (m)'); ax.set_ylabel('Northing (m)')
    ax.ticklabel_format(style='plain'); ax.tick_params(axis='x', rotation=30)
    ax.legend(loc='upper center', bbox_to_anchor=(0.5, -0.2), ncol=3, markerscale=5)
    ax.set_title(f"ICESat-2 ATL24, {c['T0'][:4]}–{t1[:4]}", loc='left')
    axb = fig.add_subplot(gs[0, 1])
    cnt = [summary[f]['flagged'] for f in FLAGS]; ev_ = [summary[f]['evaluated'] or 0 for f in FLAGS]
    axb.barh(range(len(FLAGS)), cnt, color=OKABE_ITO[3], alpha=0.8); axb.set_yticks(range(len(FLAGS)))
    axb.set_yticklabels([f'{f[2:]} (of {e:,})' for f, e in zip(FLAGS, ev_)], fontsize=6.5); axb.invert_yaxis()
    axb.set_xlabel('photons flagged'); axb.set_title(f"kept {summary['kept']:,} of {summary['total']:,}", loc='left')
    axc = fig.add_subplot(gs[1, 1])
    if out['split'] and len(use):
        bins = np.arange(0, use.depth.max() + 1, 1)
        for s, col_ in (('train', OKABE_ITO[0]), ('valid', OKABE_ITO[1])):
            axc.hist(use.depth[use.set == s], bins=bins, density=True, histtype='step', lw=1.2, color=col_,
                     label=f"{s} ({(use.set == s).sum():,} photons; {use[use.set == s].rgt.nunique()} RGTs)")
        axc.set_xlabel('depth (m)'); axc.set_ylabel('density'); axc.legend(); axc.set_title(f"locked: {out['split']}", loc='left')
    else:
        empty_panel(axc, 'no feasible split')
    save_fig(ctx, fig, 'Fig_ATL24_QC_split'); plt.show()


def readme(ctx, c, t1, out, report, failed):
    qs = out['qc_summary']
    vr = report.to_markdown(index=False) if len(report) else 'no feasible split'
    txt = f"""# ICESat-2 ATL24 bathymetry — {ctx.name}

## Files
| File | Content |
|---|---|
| `{ctx.name}_ATL24_all_with_QC_flags.gpkg` | all ATL24 photons in the AOI: `set` (train / valid / unsplit), flags `f_*`, `qc_indep_ok`, `qc_ok`, cross-track reference (`xt_*`), `dist_shore_m` |
| `{ctx.name}_ATL24_train.gpkg`, `{ctx.name}_ATL24_valid.gpkg` | {'clean photons, split by the locked ' + ('squares' if out.get('split_method') == 'blocks' else 'RGTs') if out['split'] else '**not written: no feasible split**'}. **Depth field for Bathymetrix-AI: `ortho_h`** (m, EGM2008, negative = below); `depth` = instantaneous water depth (positive) |
| `{ctx.name}_ATL24_train_segments.gpkg`, `{ctx.name}_ATL24_valid_segments.gpkg` | one point per clean {c['SEG_LEN']:g} m segment: median `ortho_h` / `depth` of its clean photons, `n_photons`, `depth_mad` (less noise, no clusters of near-duplicate points) |
| `{ctx.name}_ATL24_train_valid_coverage.csv` | per set: photons, RGTs, passes, depth range, exclusions per rule |
| `{ctx.name}_ATL24_download_coverage.csv` | requested vs returned per year (ok / empty / failed, attempts) |
| `{os.path.basename(out['lock_file'])}` | the locked validation split ({'squares: grid, group, gap, seed' if out.get('split_method') == 'blocks' else 'rule and RGTs'}) |
| `figures/{ctx.name}_Fig_ATL24_QC_split.png/.pdf` | map, flags, depth distributions |

## Data ({c['T0']} – {t1})
SlideRule {json.dumps(out['sliderule'])}; ATL24 via `atl24x`, `compact: False`. Flags rebuilt: {out['schema'].get('derived') or 'none'}. Flags not available (not applied): {out['schema']['missing_qc'] or 'none'}.
Years that failed after {c['SR_RETRIES']} attempts: {failed or 'none'}.

## Quality control
f_missing; f_class (class_ph ≠ 40 or confidence < {c['MIN_CONFIDENCE']}); f_atl24 (low_confidence_flag / invalid_kd / sensor_depth_exceeded, or sigma_tvu > {c['MAX_SIGMA_TVU']} m);
f_depth (< {c['DEPTH_MIN']} or > {c['DEPTH_MAX']} m); f_land / f_shore (< {c['SHORE_BUFFER']} m; {out['shoreline']}); f_spike (> max({c['SPIKE_MIN']} m, 3·MAD), {c['SPIKE_WINDOW']}-point running median);
f_segment (mode '{c['SEG_CHECK']}'; {c['SEG_LEN']:g} m segment with < {c['SEG_MIN_PHOTONS']} photons, robust spread > max({c['SEG_MAX_MAD']} m, {c['SEG_MAX_MAD_REL']:.0%} of depth), or > max({c['SEG_NB_MIN']} m, {c['SEG_NB_REL']:.0%}) from the median of {c['SEG_NEIGHBOURS']} neighbouring segments; photon > max({c['SEG_PHOTON_TOL']} m, {c['SEG_PHOTON_TOL_REL']:.0%} of depth) from its segment median);
f_xtrack (> max({c['XT_MIN']} m, {c['XT_REL']:.0%}) from the median of ≥ {c['XT_MIN_PASSES']} other training passes within {c['XT_RADIUS']} m; {'applied to validation too' if c['XT_APPLY_TO_VALID'] else 'information only on validation tracks'}).
Evaluated / flagged: `{json.dumps(qs)}`

## Validation
Method **{out.get('split_method')}**, status **{out['split_status']}**: `{out['split']}`; lock `{out['lock_file']}` (chosen once, before cross-track QC; re-used by later runs).
{"Blocks: validation squares are spread over the whole area; training data within the gap of a validation square are left out, so nearby seabed does not appear in both sets." if out.get('split_method') == 'blocks' else ''}

{vr}

Keep datum-aligned echosounder data as the final external check; never use the validation data for Bathymetrix-AI residual correction (Phase 4).

## Limitations
- `ortho_h` is EGM2008, not local MSL or chart datum; the tide at each pass is not removed (decimetres in a microtidal setting).
- Without a shoreline file, land and shore photons are only removed by ATL24's own classification and the depth / spike rules.
- Thresholds are starting values: inspect the `f_*` columns in QGIS. Cross-track agreement can remove real relief or seabed change.

## Sources
ICESat-2 ATL24 (NSIDC, doi:10.5067/ATLAS/ATL24.001) via SlideRule (Shean et al. 2023, JOSS 8(81):4982).
"""
    open(ctx.path(f'README_{ctx.name}_ATL24.md'), 'w').write(txt)
