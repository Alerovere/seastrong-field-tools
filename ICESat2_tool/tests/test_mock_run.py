"""End-to-end run against a fake SlideRule. Run: python tests/test_mock_run.py"""
import os, sys, json
sys.path.insert(0, os.path.dirname(__file__)); sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
import mock_services as M
import icesat2_tool as it
import geopandas as gpd, numpy as np

SITE = dict(NAME='Test_site', AOI_FILE=M.AOI_FILE, OUTPUT_DIR=M.ROOT)
ATL24 = dict(T1='2026-10-31', SHORELINE_FILE=M.SHORE_FILE, XT_MIN_PASSES=2, SEG_LEN=60.0, SEG_CHECK='strict')   # synthetic tracks are sparse (~1.5 photons per 20 m)

ctx_strict_kept = [0]

def test_pipeline():
    ctx = it.setup(SITE)
    assert ctx.crs == 'EPSG:32616'
    it.atl24.run(ctx, ATL24)
    a = ctx.data['atl24']
    assert a.f_land.sum() > 0 and a.f_shore.sum() >= 0 and a.dist_shore_m.notna().all()
    assert a.xt_ref_depth.notna().sum() > 100                                                # cross-track check ran
    assert not (a.f_xtrack & (a.set == 'valid') & ~a.qc_ok & a.qc_indep_ok).any()           # validation not removed
    tr = gpd.read_file(ctx.path('Test_site_ATL24_train.gpkg')); va = gpd.read_file(ctx.path('Test_site_ATL24_valid.gpkg'))
    assert len(tr) and len(va) and not set(tr.seg_id) & set(va.seg_id)
    assert tr.qc_ok.all() and (tr.ortho_h < 0).all()
    assert set(va.rgt) & set(tr.rgt), 'block split: tracks should cross both sets'
    ctx_strict_kept[0] = int(a.qc_ok.sum())
    lock = json.load(open(ctx.path('Test_site_ICESat2_holdout_blocks_lock.json')))
    assert lock['method'] == 'blocks' and 0.04 < lock['share'] < 0.3
    # validation squares are where the lock says, and training segments stay BLOCK_GAP away from them
    # (a whole segment goes to one set by its centre, so single photons may lie just across a square's edge)
    from icesat2_tool.atl24 import block_sets
    ts = gpd.read_file(ctx.path('Test_site_ATL24_train_segments.gpkg')); vs = gpd.read_file(ctx.path('Test_site_ATL24_valid_segments.gpkg'))
    seg_xy = a[a.qc_ok].assign(ex=a.geometry.x, ey=a.geometry.y).groupby('seg_id')[['ex', 'ey', 'set']].agg({'ex': 'mean', 'ey': 'mean', 'set': 'first'})
    seg_xy = seg_xy[seg_xy.set.isin(['train', 'valid'])]
    assert (block_sets(seg_xy.ex.values, seg_xy.ey.values, lock) == seg_xy.set.values).mean() > 0.99
    assert len(ts) and len(vs) and (ts.n_photons >= 3).all() and (ts.depth_mad <= np.maximum(0.3, 0.1 * ts.depth)).all()
    assert a.f_segment.sum() > 0 and (a.confidence[a.qc_ok] >= 0.6).all()
    it.atl08.run(ctx, dict(T1='2026-10-31', MANGROVE_FILE=M.MANG_FILE))
    v = ctx.data['atl08']; assert 0 < len(v) < 300 * 9
    # second run: cached years, lock re-used and unchanged
    n = len(M.CALLS)
    ctx2 = it.setup(SITE); it.atl24.run(ctx2, ATL24)
    assert json.load(open(ctx.path('Test_site_ICESat2_holdout_blocks_lock.json')))['seed'] == lock['seed']
    assert len(M.CALLS) == n, 'cached years were downloaded again'

def test_without_shoreline():
    ctx = it.setup(dict(SITE, NAME='No_shore'))
    it.atl24.run(ctx, dict(T1='2026-10-31', SEG_LEN=60.0))
    a = ctx.data['atl24']
    assert not a.f_land.any() and not a.f_shore.any() and not a.f_missing.all()
    assert a.f_segment.any() and a.qc_ok.sum() > 1.2 * ctx_strict_kept[0], 'outliers mode should keep far more than strict'

def test_track_split():
    ctx = it.setup(dict(SITE, NAME='Tracks'))
    it.atl24.run(ctx, dict(ATL24, SPLIT='tracks'))
    tr = gpd.read_file(ctx.path('Tracks_ATL24_train.gpkg')); va = gpd.read_file(ctx.path('Tracks_ATL24_valid.gpkg'))
    assert len(tr) and len(va) and not set(tr.rgt) & set(va.rgt)
    assert 'valid_rgts' in json.load(open(ctx.path('Tracks_ICESat2_holdout_lock.json')))

def test_misspelt_option():
    ctx = it.setup(SITE)
    try:
        it.atl24.run(ctx, dict(DEPTH_MAXX=30)); raise AssertionError('no error')
    except KeyError as e:
        assert 'DEPTH_MAX' in str(e)

if __name__ == '__main__':
    test_pipeline(); test_without_shoreline(); test_track_split(); test_misspelt_option()
    print('ALL MOCK TESTS PASSED')
