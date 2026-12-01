#!/usr/bin/env python3
"""Tests for camera-shake scoring and steadiest-clip selection in video
groups. Clips are generated on the fly by moving a crop window over a
random textured scene, so the "camera" motion of each one is known."""
import sys
from pathlib import Path
from unittest.mock import MagicMock

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import video_processing as vp  # noqa: E402
from photo_sources import Photo  # noqa: E402

N_FRAMES = 60


def _scene(seed=0, h=600, w=900):
    rng = np.random.default_rng(seed)
    scene = (rng.random((h, w, 3)) * 255).astype(np.uint8)
    return cv2.GaussianBlur(scene, (0, 0), 3)


def _write_clip(path, offsets, size=(320, 180), scene=None, fps=30):
    """Write a clip whose frame i is the scene cropped at offsets[i] = (x, y)."""
    scene = _scene() if scene is None else scene
    w, h = size
    out = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'mp4v'), fps, (w, h))
    assert out.isOpened(), "OpenCV build can't write mp4v"
    cx, cy = (scene.shape[1] - w) // 2, (scene.shape[0] - h) // 2
    for x, y in offsets:
        x0, y0 = int(round(cx + x)), int(round(cy + y))
        out.write(np.ascontiguousarray(scene[y0:y0 + h, x0:x0 + w]))
    out.release()
    return path


def _tripod(n=N_FRAMES):
    return [(0, 0)] * n


def _pan(n=N_FRAMES):
    return [(-150 + 4 * i, 0) for i in range(n)]


def _shaky(sigma, n=N_FRAMES, seed=1):
    rng = np.random.default_rng(seed)
    return list(zip(rng.normal(0, sigma, n), rng.normal(0, sigma, n)))


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    d = tmp_path_factory.mktemp("clips")
    return {
        'tripod': _write_clip(d / 'tripod.mp4', _tripod()),
        'pan': _write_clip(d / 'pan.mp4', _pan()),
        'mild': _write_clip(d / 'mild.mp4', _shaky(2)),
        'shaky': _write_clip(d / 'shaky.mp4', _shaky(8)),
    }


def _photo_data(pid, path):
    photo = Photo(photo_id=pid, source='local', metadata={'filename': f'{pid}.mp4'})
    photo.cached_path = Path(path) if path else None
    return {'photo': photo, 'metadata': {}}


# --- compute_shake_score --------------------------------------------------

def test_shake_score_orders_tripod_pan_mild_shaky(clips):
    s = {name: vp.compute_shake_score(p) for name, p in clips.items()}
    assert all(v is not None for v in s.values()), s
    assert s['tripod'] < 0.5
    # A smooth pan moves a lot but steadily, so it should score near a tripod.
    assert s['pan'] < 1.0
    assert s['mild'] > 5 * s['pan']
    assert s['shaky'] > 2 * s['mild']


def test_shake_score_is_resolution_independent(tmp_path):
    scene = _scene(h=1200, w=1800)
    offsets = _shaky(6)
    small = vp.compute_shake_score(_write_clip(tmp_path / 's.mp4', offsets, (320, 180), scene))
    # Same motion scaled 2x with the frame, so the same relative shake.
    big_offsets = [(2 * x, 2 * y) for x, y in offsets]
    big = vp.compute_shake_score(_write_clip(tmp_path / 'b.mp4', big_offsets, (640, 360), scene))
    assert small and big
    assert 0.6 < big / small < 1.6


def test_shake_score_none_for_missing_file(tmp_path):
    assert vp.compute_shake_score(tmp_path / 'nope.mp4') is None


def test_shake_score_none_for_too_short_clip(tmp_path):
    assert vp.compute_shake_score(_write_clip(tmp_path / 'two.mp4', _tripod(2))) is None


def test_shake_score_none_for_textureless_clip(tmp_path):
    flat = np.full((600, 900, 3), 128, np.uint8)
    assert vp.compute_shake_score(_write_clip(tmp_path / 'flat.mp4', _shaky(5), scene=flat)) is None


# --- find_best_video ------------------------------------------------------

def test_find_best_video_picks_steadiest_and_records_scores(clips):
    group = [_photo_data('shaky', clips['shaky']),
             _photo_data('tripod', clips['tripod']),
             _photo_data('mild', clips['mild'])]
    best = vp.find_best_video(group)
    assert best['photo'].id == 'tripod'
    assert all(pd['shake_score'] is not None for pd in group)


def test_find_best_video_tie_goes_to_higher_resolution(tmp_path):
    scene = _scene(h=1200, w=1800)
    low = _write_clip(tmp_path / 'low.mp4', _tripod(), (320, 180), scene)
    high = _write_clip(tmp_path / 'high.mp4', _tripod(), (640, 360), scene)
    group = [_photo_data('low', low), _photo_data('high', high)]
    assert vp.find_best_video(group)['photo'].id == 'high'


def test_find_best_video_unscorable_falls_back_to_resolution(tmp_path):
    flat_small = np.full((600, 900, 3), 90, np.uint8)
    a = _write_clip(tmp_path / 'a.mp4', _tripod(), (320, 180), flat_small)
    b = _write_clip(tmp_path / 'b.mp4', _tripod(), (480, 270), flat_small)
    group = [_photo_data('a', a), _photo_data('b', b)]
    best = vp.find_best_video(group)
    assert best['photo'].id == 'b'
    assert group[0]['shake_score'] is None and group[1]['shake_score'] is None


def test_find_best_video_nothing_readable_returns_first(tmp_path):
    group = [_photo_data('x', tmp_path / 'x.mp4'), _photo_data('y', None)]
    assert vp.find_best_video(group)['photo'].id == 'x'


# --- resolve_local_video_path ---------------------------------------------

def test_resolve_local_video_path_prefers_existing_cache_then_metadata(tmp_path):
    real = tmp_path / 'real.mp4'
    real.write_bytes(b'')
    photo = Photo('p', 'local', metadata={'filepath': str(tmp_path / 'gone.mp4'),
                                          'local_path': str(real)})
    photo.cached_path = tmp_path / 'missing-cache.mp4'
    assert vp.resolve_local_video_path(photo) == real

    photo.metadata = {}
    assert vp.resolve_local_video_path(photo) is None


# --- organizer integration ------------------------------------------------

def test_organizer_video_group_uses_steadiest_and_reports_shake(clips, tmp_path):
    from organizer import PhotoOrganizer

    source = MagicMock()
    org = PhotoOrganizer(
        source, output_dir=tmp_path / 'out', media_type='video',
        enable_ml_quality=False, state_file=str(tmp_path / 'state.json'),
        report_dir=str(tmp_path / 'reports'),
    )
    group = [_photo_data('shaky', clips['shaky']),
             _photo_data('pan', clips['pan']),
             _photo_data('mild', clips['mild'])]
    org._process_groups([group])

    report_group = org.report['groups'][0]
    assert report_group['best_photo']['id'] == 'pan'
    shakes = {p['id']: float(p['shake_score']) for p in report_group['photos']}
    assert shakes['pan'] < shakes['mild'] < shakes['shaky']
    assert (tmp_path / 'out' / 'group_0001' / 'best_pan.mp4').exists()
