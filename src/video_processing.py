"""
Video processing module for key frame extraction and similarity comparison.

Extracts representative frames from videos and computes perceptual hashes
for grouping similar video clips together.
"""

import logging
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple
from dataclasses import dataclass
from enum import Enum

import cv2
import numpy as np
from PIL import Image
import imagehash


class KeyFrameStrategy(Enum):
    """Strategy for extracting key frames from video."""
    SCENE_CHANGE = "scene_change"  # Detect scene changes (default)
    FIXED_INTERVAL = "fixed_interval"  # Every N seconds
    IFRAME = "iframe"  # Extract only I-frames (fastest)


@dataclass
class VideoInfo:
    """Information about a video file."""
    path: Path
    duration: float  # seconds
    fps: float
    frame_count: int
    width: int
    height: int
    codec: str


@dataclass
class VideoHash:
    """Perceptual hash data for a video."""
    frame_hashes: List[imagehash.ImageHash]
    thumbnail_hash: Optional[imagehash.ImageHash]
    duration: float
    frame_count: int

    def average_hash(self) -> Optional[imagehash.ImageHash]:
        """Get average of all frame hashes for quick comparison."""
        if not self.frame_hashes:
            return None
        # Use the first frame hash as representative
        return self.frame_hashes[0]


# Supported video formats
VIDEO_FORMATS = {
    '.mp4', '.mov', '.avi', '.mkv', '.webm', '.m4v',
    '.wmv', '.flv', '.mpg', '.mpeg', '.3gp', '.mts'
}


def is_video_file(path: Path) -> bool:
    """Check if a file is a supported video format."""
    return path.suffix.lower() in VIDEO_FORMATS


def get_video_info(video_path: Path) -> Optional[VideoInfo]:
    """Get information about a video file.

    Args:
        video_path: Path to the video file

    Returns:
        VideoInfo object or None if video cannot be read
    """
    try:
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return None

        fps = cap.get(cv2.CAP_PROP_FPS)
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        fourcc = int(cap.get(cv2.CAP_PROP_FOURCC))
        codec = "".join([chr((fourcc >> 8 * i) & 0xFF) for i in range(4)])

        duration = frame_count / fps if fps > 0 else 0

        cap.release()

        return VideoInfo(
            path=video_path,
            duration=duration,
            fps=fps,
            frame_count=frame_count,
            width=width,
            height=height,
            codec=codec,
        )
    except Exception as e:
        logging.error(f"Error getting video info for {video_path}: {e}")
        return None


def extract_key_frames(
    video_path: Path,
    strategy: KeyFrameStrategy = KeyFrameStrategy.SCENE_CHANGE,
    max_frames: int = 10,
    interval_seconds: float = 5.0,
    scene_threshold: float = 30.0,
) -> List[np.ndarray]:
    """Extract key frames from a video.

    Args:
        video_path: Path to the video file
        strategy: Frame extraction strategy
        max_frames: Maximum number of frames to extract
        interval_seconds: Interval between frames (for FIXED_INTERVAL)
        scene_threshold: Threshold for scene change detection (lower = more sensitive)

    Returns:
        List of frames as numpy arrays (BGR format)
    """
    try:
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            logging.error(f"Cannot open video: {video_path}")
            return []

        fps = cap.get(cv2.CAP_PROP_FPS)
        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))

        if frame_count == 0 or fps == 0:
            cap.release()
            return []

        frames = []

        if strategy == KeyFrameStrategy.FIXED_INTERVAL:
            frames = _extract_fixed_interval(cap, fps, frame_count, interval_seconds, max_frames)
        elif strategy == KeyFrameStrategy.SCENE_CHANGE:
            frames = _extract_scene_changes(cap, frame_count, scene_threshold, max_frames)
        elif strategy == KeyFrameStrategy.IFRAME:
            frames = _extract_iframes(cap, frame_count, max_frames)

        cap.release()
        return frames

    except Exception as e:
        logging.error(f"Error extracting frames from {video_path}: {e}")
        return []


def _extract_fixed_interval(
    cap: cv2.VideoCapture,
    fps: float,
    frame_count: int,
    interval_seconds: float,
    max_frames: int,
) -> List[np.ndarray]:
    """Extract frames at fixed time intervals."""
    frames = []
    interval_frames = int(fps * interval_seconds)

    if interval_frames == 0:
        interval_frames = 1

    # Always get first frame
    cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
    ret, frame = cap.read()
    if ret:
        frames.append(frame)

    # Get frames at intervals
    frame_positions = list(range(interval_frames, frame_count, interval_frames))

    for pos in frame_positions[:max_frames - 1]:
        cap.set(cv2.CAP_PROP_POS_FRAMES, pos)
        ret, frame = cap.read()
        if ret:
            frames.append(frame)

    return frames


def _extract_scene_changes(
    cap: cv2.VideoCapture,
    frame_count: int,
    threshold: float,
    max_frames: int,
) -> List[np.ndarray]:
    """Extract frames at scene changes using histogram comparison."""
    frames = []
    prev_hist = None

    # Sample every Nth frame for efficiency
    sample_interval = max(1, frame_count // 500)

    for i in range(0, frame_count, sample_interval):
        cap.set(cv2.CAP_PROP_POS_FRAMES, i)
        ret, frame = cap.read()
        if not ret:
            continue

        # Convert to grayscale and compute histogram
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        hist = cv2.calcHist([gray], [0], None, [256], [0, 256])
        cv2.normalize(hist, hist)

        if prev_hist is None:
            # Always include first frame
            frames.append(frame)
            prev_hist = hist
            continue

        # Compare histograms
        diff = cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CHISQR)

        if diff > threshold:
            frames.append(frame)
            prev_hist = hist

            if len(frames) >= max_frames:
                break

    # If we didn't get enough frames, fall back to interval sampling
    if len(frames) < 3:
        fps = cap.get(cv2.CAP_PROP_FPS)
        return _extract_fixed_interval(cap, fps, frame_count, 5.0, max_frames)

    return frames


def _extract_iframes(
    cap: cv2.VideoCapture,
    frame_count: int,
    max_frames: int,
) -> List[np.ndarray]:
    """Extract I-frames (keyframes) from video.

    Note: OpenCV doesn't directly expose I-frame detection, so we sample
    at positions that are likely to be I-frames (every ~1 second typically).
    """
    frames = []
    fps = cap.get(cv2.CAP_PROP_FPS)

    # I-frames are typically every 1-2 seconds in most codecs
    iframe_interval = int(fps * 1.0) if fps > 0 else 30

    for i in range(0, frame_count, iframe_interval):
        cap.set(cv2.CAP_PROP_POS_FRAMES, i)
        ret, frame = cap.read()
        if ret:
            frames.append(frame)
            if len(frames) >= max_frames:
                break

    return frames


def compute_video_hash(
    video_path: Path,
    strategy: KeyFrameStrategy = KeyFrameStrategy.SCENE_CHANGE,
    max_frames: int = 10,
    hash_size: int = 8,
) -> Optional[VideoHash]:
    """Compute perceptual hash for a video.

    Args:
        video_path: Path to the video file
        strategy: Key frame extraction strategy
        max_frames: Maximum frames to hash
        hash_size: Size of perceptual hash

    Returns:
        VideoHash object or None if video cannot be processed
    """
    info = get_video_info(video_path)
    if info is None:
        return None

    frames = extract_key_frames(video_path, strategy, max_frames)
    if not frames:
        return None

    frame_hashes = []
    for frame in frames:
        # Convert BGR to RGB for PIL
        rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        pil_image = Image.fromarray(rgb_frame)

        # Compute perceptual hash
        phash = imagehash.phash(pil_image, hash_size=hash_size)
        frame_hashes.append(phash)

    # Create thumbnail hash from middle frame
    middle_idx = len(frames) // 2
    rgb_middle = cv2.cvtColor(frames[middle_idx], cv2.COLOR_BGR2RGB)
    pil_middle = Image.fromarray(rgb_middle)
    thumbnail_hash = imagehash.phash(pil_middle, hash_size=hash_size)

    return VideoHash(
        frame_hashes=frame_hashes,
        thumbnail_hash=thumbnail_hash,
        duration=info.duration,
        frame_count=info.frame_count,
    )


def video_hash_distance(hash1: VideoHash, hash2: VideoHash) -> float:
    """Compute distance between two video hashes.

    Uses a combination of:
    - Frame hash comparison (weighted average of best matches)
    - Duration similarity
    - Thumbnail hash comparison

    Args:
        hash1: First video hash
        hash2: Second video hash

    Returns:
        Distance score (lower = more similar, 0-64 range like image hashes)
    """
    if not hash1.frame_hashes or not hash2.frame_hashes:
        return 64.0  # Maximum distance

    # Compare frame hashes - find best matches
    min_distances = []

    for h1 in hash1.frame_hashes:
        # Find minimum distance to any frame in hash2
        min_dist = min(h1 - h2 for h2 in hash2.frame_hashes)
        min_distances.append(min_dist)

    # Average of best matches
    frame_distance = sum(min_distances) / len(min_distances)

    # Thumbnail comparison (quick check)
    if hash1.thumbnail_hash and hash2.thumbnail_hash:
        thumb_distance = hash1.thumbnail_hash - hash2.thumbnail_hash
    else:
        thumb_distance = frame_distance

    # Duration similarity (penalize very different durations)
    if hash1.duration > 0 and hash2.duration > 0:
        duration_ratio = min(hash1.duration, hash2.duration) / max(hash1.duration, hash2.duration)
        duration_penalty = (1 - duration_ratio) * 10  # Up to 10 points penalty
    else:
        duration_penalty = 0

    # Combined score (weighted average)
    combined = (frame_distance * 0.6 + thumb_distance * 0.3 + duration_penalty * 0.1)

    return min(combined, 64.0)


def are_videos_similar(
    hash1: VideoHash,
    hash2: VideoHash,
    threshold: int = 10,
) -> bool:
    """Check if two videos are similar based on their hashes.

    Args:
        hash1: First video hash
        hash2: Second video hash
        threshold: Maximum distance to consider similar (default: 10)

    Returns:
        True if videos are similar
    """
    distance = video_hash_distance(hash1, hash2)
    return distance <= threshold


def resolve_local_video_path(photo) -> Optional[Path]:
    """Return a local, existing file path for a video Photo, or None.

    OpenCV needs a real file, so this checks (in order) the source's cache,
    the original filepath, and a local_path recorded in metadata. Remote-only
    videos (e.g. Immich assets that were never downloaded) return None.
    """
    candidates = []
    if getattr(photo, 'cached_path', None):
        candidates.append(Path(photo.cached_path))
    metadata = getattr(photo, 'metadata', None) or {}
    for key in ('filepath', 'local_path'):
        if metadata.get(key):
            candidates.append(Path(metadata[key]))
    for path in candidates:
        if path.exists():
            return path
    return None


# --- Camera shake scoring -------------------------------------------------
#
# Shake is high-frequency camera jitter, which is different from motion. A
# smooth pan moves the frame by a steady amount each frame, while handheld
# shake changes direction from one frame to the next. So the score is the
# frame-to-frame *change* in global camera motion (its acceleration), not the
# motion itself:
#
#   1. Read a few short runs of consecutive frames spread across the clip
#      (seeking once per run keeps it cheap on long or 4K clips).
#   2. Per consecutive frame pair, estimate global motion (dx, dy, rotation)
#      by tracking corner features with Lucas-Kanade optical flow and fitting
#      a RANSAC similarity transform, so moving subjects are mostly ignored.
#   3. Take the difference between successive motions. Rotation is
#      converted to pixel displacement at half the frame diagonal.
#   4. Average with the largest 10% trimmed, so a scene cut or a bad fit
#      can't dominate, and normalize to per-mille of the frame diagonal so
#      clips of different resolutions compare directly.
#
# The score is per frame, so a 60 fps clip of the same shake scores lower
# than a 30 fps one. Similar clips in one group usually come from the same
# device, which is the comparison this is meant for.

SHAKE_ANALYSIS_WIDTH = 320   # downscale before analysis; normalized away
SHAKE_RUNS = 6               # runs of consecutive frames sampled per clip
SHAKE_RUN_LENGTH = 12        # frames per run


def _global_motion(prev_gray: np.ndarray, gray: np.ndarray) -> Optional[Tuple[float, float, float]]:
    """Estimate camera motion (dx, dy, rotation radians) between two frames."""
    pts = cv2.goodFeaturesToTrack(prev_gray, maxCorners=200, qualityLevel=0.01,
                                  minDistance=8, blockSize=7)
    if pts is None or len(pts) < 8:
        return None
    nxt, status, _ = cv2.calcOpticalFlowPyrLK(prev_gray, gray, pts, None)
    if nxt is None or status is None:
        return None
    good = status.ravel() == 1
    if int(good.sum()) < 8:
        return None
    matrix, _ = cv2.estimateAffinePartial2D(pts[good], nxt[good], method=cv2.RANSAC)
    if matrix is None:
        return None
    dx, dy = float(matrix[0, 2]), float(matrix[1, 2])
    da = float(np.arctan2(matrix[1, 0], matrix[0, 0]))
    return dx, dy, da


def compute_shake_score(
    video_path: Path,
    runs: int = SHAKE_RUNS,
    run_length: int = SHAKE_RUN_LENGTH,
    analysis_width: int = SHAKE_ANALYSIS_WIDTH,
) -> Optional[float]:
    """Score camera shake in a video (lower = steadier).

    Returns per-mille of the frame diagonal per frame: a tripod shot is near 0,
    a smooth pan stays low, handheld walking footage is typically several
    times higher. Returns None if the clip can't be read or has too little
    texture to track.
    """
    try:
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return None
        try:
            frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
            if frame_count < 3:
                return None
            run_length = max(3, min(run_length, frame_count))
            starts = sorted(set(
                int(s) for s in np.linspace(0, frame_count - run_length, max(1, runs))
            ))

            jitter: List[float] = []
            diag = None
            for start in starts:
                cap.set(cv2.CAP_PROP_POS_FRAMES, start)
                prev_gray = None
                prev_motion = None
                for _ in range(run_length):
                    ok, frame = cap.read()
                    if not ok:
                        break
                    h, w = frame.shape[:2]
                    if w > analysis_width:
                        scale = analysis_width / w
                        frame = cv2.resize(frame, (analysis_width, max(1, round(h * scale))),
                                           interpolation=cv2.INTER_AREA)
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    if diag is None:
                        diag = float(np.hypot(*gray.shape[:2]))
                    if prev_gray is not None:
                        motion = _global_motion(prev_gray, gray)
                        if motion is not None and prev_motion is not None:
                            ddx = motion[0] - prev_motion[0]
                            ddy = motion[1] - prev_motion[1]
                            dda = motion[2] - prev_motion[2]
                            jitter.append(float(np.hypot(ddx, ddy)) + abs(dda) * diag / 2)
                        # A failed estimate breaks the chain rather than
                        # bridging two non-adjacent frames.
                        prev_motion = motion
                    prev_gray = gray
        finally:
            cap.release()

        if len(jitter) < 2 or not diag:
            return None
        values = np.sort(np.asarray(jitter))
        keep = max(1, int(np.ceil(len(values) * 0.9)))
        return round(float(values[:keep].mean()) / diag * 1000.0, 3)

    except Exception as e:
        logging.error(f"Error computing shake score for {video_path}: {e}")
        return None


def find_best_video(group, path_resolver=resolve_local_video_path,
                    rel_tolerance: float = 0.10, abs_tolerance: float = 0.1):
    """Pick the steadiest clip in a group of similar videos.

    Each photo_data dict gets a 'shake_score' key (None if it couldn't be
    scored). Clips within rel_tolerance (or abs_tolerance, for near-tripod
    scores) of the steadiest count as tied, and ties go to the higher
    resolution, then the longer duration. If no clip can be scored, the
    highest-resolution/longest one wins, and group[0] if nothing is readable.

    Returns:
        The best photo_data dict from the group
    """
    scored = []
    for pd in group:
        path = path_resolver(pd['photo'])
        info = get_video_info(path) if path else None
        shake = compute_shake_score(path) if path else None
        pd['shake_score'] = shake
        scored.append((pd, shake, info))

    def size_key(entry):
        info = entry[2]
        if info is None:
            return (0, 0.0)
        return (info.width * info.height, info.duration)

    candidates = [s for s in scored if s[1] is not None]
    if not candidates:
        readable = [s for s in scored if s[2] is not None]
        return max(readable, key=size_key)[0] if readable else group[0]

    steadiest = min(c[1] for c in candidates)
    cutoff = max(steadiest * (1 + rel_tolerance), steadiest + abs_tolerance)
    tied = [c for c in candidates if c[1] <= cutoff]
    return max(tied, key=size_key)[0]


def extract_video_thumbnail(
    video_path: Path,
    output_path: Optional[Path] = None,
    position: float = 0.1,
) -> Optional[Path]:
    """Extract a thumbnail from a video.

    Args:
        video_path: Path to the video file
        output_path: Where to save thumbnail (temp file if None)
        position: Position in video (0.0-1.0) to extract frame

    Returns:
        Path to thumbnail image or None
    """
    try:
        cap = cv2.VideoCapture(str(video_path))
        if not cap.isOpened():
            return None

        frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        target_frame = int(frame_count * position)

        cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame)
        ret, frame = cap.read()
        cap.release()

        if not ret:
            return None

        # Convert to RGB
        rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        pil_image = Image.fromarray(rgb_frame)

        # Save thumbnail
        if output_path is None:
            fd, output_path = tempfile.mkstemp(suffix='.jpg')
            output_path = Path(output_path)

        pil_image.save(output_path, 'JPEG', quality=85)
        return output_path

    except Exception as e:
        logging.error(f"Error extracting thumbnail from {video_path}: {e}")
        return None
