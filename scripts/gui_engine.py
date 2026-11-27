#!/usr/bin/env python3
"""
GUI Engine & Timeline Controller for Badminton AI Video Cutter (v1.7.0)

Separates video analysis (acoustic + optical motion + player ReID segmentation)
and multi-mode video export so that the visual desktop GUI can:
1. Run 1-click full automatic batch cutting & exporting, OR
2. Scan & preview the interactive rally timeline, fine-tune start/end timestamps
   (via buttons or direct mouse drag on the timeline), toggle individual clips,
   split/merge games, preview start/end video frames or play the rally inline,
   save/load `.timeline.json` caches instantaneously, and export all selected
   video modes at lossless / hardware-accelerated speed.
"""

import hashlib
import json
import os
import platform
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
import numpy as np

from badminton_cutter import (
    DEFAULT_FFMPEG,
    __version__,
    audio_cache_path,
    source_fingerprint,
    cut_exact,
    HAS_CV2,
    _MOTION_CACHE,
    check_clip_is_real_play,
    concat_clips,
    cut_lossless,
    detect_hits,
    detect_visual_deadball_cutoff,
    extract_audio_wav,
    extract_multi_shot_rallies,
    extract_true_serve_kills,
    fast_camera_match_window,
    format_time_zh,
    generate_broadcast_hud,
    open_video_capture,
    generate_gif,
    generate_slowmo_replay,
    get_video_duration,
    verify_multimodal_shots,
    calibrate_court_roi,
    find_matching_proxy,
    set_video_court_roi,
)
from quality_review import audit_timeline, write_review_reports
from match_segmenter import (
    extract_court_player_embeddings,
    extract_serve_keyframe,
    partition_rallies_by_game,
)
from modes_handler import (
    categorize_showcase_rallies,
    filter_solo_rallies,
    generate_condensed_reel,
    generate_vertical_clip,
)

if HAS_CV2:
    import cv2

_HW_ENCODER_CACHE: Dict[str, str] = {}


def detect_hw_video_encoder(ffmpeg_bin: str = DEFAULT_FFMPEG) -> str:
    """
    Probes available hardware H.264 encoders (NVIDIA NVENC, Intel QSV, AMD AMF on Windows;
    VideoToolbox on macOS) and falls back to `libx264`.
    """
    if ffmpeg_bin in _HW_ENCODER_CACHE:
        return _HW_ENCODER_CACHE[ffmpeg_bin]

    candidates = (
        ["h264_nvenc", "h264_qsv", "h264_amf"]
        if platform.system() == "Windows"
        else ["h264_videotoolbox", "h264_nvenc"]
    )
    for enc in candidates:
        cmd = [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=64x64:d=0.1",
            "-c:v",
            enc,
            "-f",
            "null",
            "-",
        ]
        try:
            res = subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=4
            )
            if res.returncode == 0:
                _HW_ENCODER_CACHE[ffmpeg_bin] = enc
                return enc
        except Exception:
            continue

    _HW_ENCODER_CACHE[ffmpeg_bin] = "libx264"
    return "libx264"


@dataclass
class CutterConfig:
    ffmpeg_bin: str = DEFAULT_FFMPEG
    modes: List[str] = field(default_factory=lambda: ["all"])
    player: str = "near_left"
    aspect_ratio: str = "9:16"
    split_by_game: bool = True
    reel: bool = False
    hud: bool = False
    slowmo: bool = False
    gif: bool = False
    strict_visual: bool = True
    min_hits: int = 5
    min_duration: float = 5.0
    lineup_threshold: float = 0.65
    rest_gap: float = 22.0
    long_intermission: float = 45.0
    min_rallies_per_game: int = 8
    exact: bool = False
    jobs: Optional[int] = None
    use_proxy: bool = True
    proxy_path: Optional[str] = None


@dataclass
class RallySegment:
    uid: int
    kind: str  # "rally" or "serve_kill"
    game_index: int
    s_cut: float
    e_cut: float
    peaks: List[Tuple[float, float]] = field(default_factory=list)
    enabled: bool = True
    surge: float = 0.0
    lead_quadrant: Optional[int] = None
    stroke_style: str = ""

    @property
    def dur(self) -> float:
        return self.e_cut - self.s_cut

    @property
    def hit_count(self) -> int:
        return len(self.peaks)

    @property
    def label(self) -> str:
        if self.kind == "serve_kill":
            return "【接发短分候选】"
        return "【多拍候选】"

    def to_rally_dict(self) -> dict:
        return {
            "s_cut": self.s_cut,
            "e_cut": self.e_cut,
            "dur": self.dur,
            "peaks": self.peaks,
            "surge": self.surge,
            "lead_quadrant": self.lead_quadrant,
            "is_smash": self.stroke_style == "smash",
            "is_drive": self.stroke_style == "drive",
        }

    def to_json_dict(self) -> dict:
        return {
            "uid": int(self.uid),
            "kind": str(self.kind),
            "game_index": int(self.game_index),
            "s_cut": float(self.s_cut),
            "e_cut": float(self.e_cut),
            "peaks": [[float(t), float(v)] for t, v in self.peaks],
            "enabled": bool(self.enabled),
            "surge": float(self.surge),
            "lead_quadrant": self.lead_quadrant,
            "stroke_style": self.stroke_style,
        }

    @classmethod
    def from_json_dict(cls, d: dict) -> "RallySegment":
        return cls(
            uid=int(d["uid"]),
            kind=str(d.get("kind", "rally")),
            game_index=int(d.get("game_index", 1)),
            s_cut=float(d["s_cut"]),
            e_cut=float(d["e_cut"]),
            peaks=[(float(p[0]), float(p[1])) for p in d.get("peaks", [])],
            enabled=bool(d.get("enabled", True)),
            surge=float(d.get("surge", 0.0)),
            lead_quadrant=d.get("lead_quadrant"),
            stroke_style=str(d.get("stroke_style", "")),
        )


@dataclass
class VideoTimeline:
    video_path: str
    display_name: str
    folder_name: str
    duration: float
    stable_start: float = 0.0
    unstable_end: float = 0.0
    segments: List[RallySegment] = field(default_factory=list)
    analysis_key: str = ""
    source_identity: List[object] = field(default_factory=list)
    serve_kills_scanned: Optional[bool] = None
    analysis_diagnostics: dict = field(default_factory=dict)

    def get_segment(self, uid: int) -> Optional[RallySegment]:
        for seg in self.segments:
            if seg.uid == uid:
                return seg
        return None

    def adjust_segment_time(
        self, uid: int, delta_start: float = 0.0, delta_end: float = 0.0
    ) -> Optional[RallySegment]:
        seg = self.get_segment(uid)
        if not seg:
            return None
        max_dur = self.duration if self.duration > 0 else 999999.0
        new_s = max(0.0, min(seg.s_cut + delta_start, seg.e_cut - 1.0))
        new_e = min(max_dur, max(new_s + 1.0, seg.e_cut + delta_end))
        seg.s_cut = round(new_s, 2)
        seg.e_cut = round(new_e, 2)
        return seg

    def set_segment_time(
        self, uid: int, new_start: float, new_end: float
    ) -> Optional[RallySegment]:
        seg = self.get_segment(uid)
        if not seg:
            return None
        max_dur = self.duration if self.duration > 0 else 999999.0
        s = max(0.0, min(new_start, max_dur - 1.0))
        e = min(max_dur, max(s + 1.0, new_end))
        seg.s_cut = round(s, 2)
        seg.e_cut = round(e, 2)
        return seg

    def toggle_segment_enabled(
        self, uid: int, enabled: Optional[bool] = None
    ) -> Optional[RallySegment]:
        seg = self.get_segment(uid)
        if not seg:
            return None
        seg.enabled = (not seg.enabled) if enabled is None else bool(enabled)
        return seg

    def split_game_at_segment(self, uid: int) -> bool:
        """
        Splits a new game starting from the given rally segment `uid`.
        All rally segments at or after `uid` have their game_index incremented by 1.
        """
        rally_segs = [s for s in self.segments if s.kind == "rally"]
        target_pos = None
        for idx, s in enumerate(rally_segs):
            if s.uid == uid:
                target_pos = idx
                break
        if target_pos is None or target_pos == 0:
            return False
        for s in rally_segs[target_pos:]:
            s.game_index += 1
        self._normalize_game_indices()
        return True

    def merge_game_with_previous(self, uid: int) -> bool:
        """
        Merges the game containing `uid` into the previous game (`game_index - 1`).
        """
        seg = self.get_segment(uid)
        if not seg or seg.kind != "rally" or seg.game_index <= 1:
            return False
        target_game = seg.game_index
        for s in self.segments:
            if s.kind == "rally" and s.game_index >= target_game:
                s.game_index = max(1, s.game_index - 1)
        self._normalize_game_indices()
        return True

    def _normalize_game_indices(self) -> None:
        rally_segs = [s for s in self.segments if s.kind == "rally"]
        if not rally_segs:
            return
        unique_games = []
        for s in rally_segs:
            if s.game_index not in unique_games:
                unique_games.append(s.game_index)
        mapping = {old_g: new_g for new_g, old_g in enumerate(unique_games, 1)}
        for s in rally_segs:
            s.game_index = mapping[s.game_index]

    @property
    def enabled_rallies(self) -> List[RallySegment]:
        return [s for s in self.segments if s.kind == "rally" and s.enabled]

    @property
    def enabled_serve_kills(self) -> List[RallySegment]:
        return [s for s in self.segments if s.kind == "serve_kill" and s.enabled]

    @property
    def game_count(self) -> int:
        games = {s.game_index for s in self.enabled_rallies}
        return len(games) if games else (1 if self.enabled_rallies else 0)

    def to_dict(self) -> dict:
        return {
            "version": __version__,
            "analysis_key": self.analysis_key,
            "source_identity": self.source_identity,
            "serve_kills_scanned": self.serve_kills_scanned,
            "analysis_diagnostics": self.analysis_diagnostics,
            "boundary_method": "estimated_from_audio_and_court_motion",
            "video_path": self.video_path,
            "display_name": self.display_name,
            "folder_name": self.folder_name,
            "duration": float(self.duration),
            "stable_start": float(self.stable_start),
            "unstable_end": float(self.unstable_end),
            "segments": [s.to_json_dict() for s in self.segments],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "VideoTimeline":
        return cls(
            video_path=str(d["video_path"]),
            display_name=str(d["display_name"]),
            folder_name=str(d["folder_name"]),
            duration=float(d.get("duration", 0.0)),
            stable_start=float(d.get("stable_start", 0.0)),
            unstable_end=float(d.get("unstable_end", 0.0)),
            segments=[RallySegment.from_json_dict(s) for s in d.get("segments", [])],
            analysis_key=str(d.get("analysis_key", "")),
            source_identity=d.get("source_identity", []),
            serve_kills_scanned=d.get("serve_kills_scanned"),
            analysis_diagnostics=d.get("analysis_diagnostics", {}),
        )


def wants_serve_kills(config: CutterConfig) -> bool:
    return any(m in config.modes for m in ("all", "highlight", "serve_kill"))


def analysis_cache_key(vpath: str, config: CutterConfig) -> str:
    settings = (
        __version__, source_fingerprint(vpath), config.ffmpeg_bin, HAS_CV2, wants_serve_kills(config),
        config.strict_visual, config.min_hits, config.min_duration, config.split_by_game,
        config.lineup_threshold, config.rest_gap, config.long_intermission, config.min_rallies_per_game,
        bool(config.use_proxy), config.proxy_path or "",
    )
    return hashlib.sha256(json.dumps(settings).encode("utf-8")).hexdigest()


def _timeline_cache_path(key: str, edited: bool) -> str:
    namespace = "edited" if edited else "automatic"
    return os.path.join(tempfile.gettempdir(), "badminton_timeline_cache_v2", namespace, f"{key}.timeline.json")


def save_timeline_json(timeline: VideoTimeline, path: Optional[str] = None) -> str:
    if path is None:
        # Keep edits separate from reproducible analysis. Legacy imported timelines
        # can be saved explicitly with a path without treating them as scan caches.
        key = timeline.analysis_key
        if not key:
            key = hashlib.sha256(os.path.abspath(timeline.video_path).encode("utf-8")).hexdigest()
        path = _timeline_cache_path(key, edited=True)
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directory, delete=False) as f:
        temporary = f.name
        try:
            json.dump(timeline.to_dict(), f, ensure_ascii=False, indent=2, allow_nan=False)
            f.close()
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.remove(temporary)
    return path


def load_timeline_json(path: str) -> Optional[VideoTimeline]:
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return VideoTimeline.from_dict(json.load(f))
    except (OSError, KeyError, ValueError, TypeError):
        return None


def try_load_cached_timeline(vpath: str, config: Optional[CutterConfig] = None) -> Optional[VideoTimeline]:
    if not os.path.isfile(vpath):
        return None
    key = analysis_cache_key(vpath, config or CutterConfig())
    for edited in (True, False):
        timeline = load_timeline_json(_timeline_cache_path(key, edited))
        if timeline is not None and timeline.analysis_key == key:
            timeline.video_path = os.path.abspath(vpath)
            return timeline
    return None


MATCH_MAPPING = {
    "VID_20261019_201713_046": "01_场次一_双打实战_201713",
    "VID_20261019_204324_047": "02_场次二_双打实战_204324",
    "VID_20261019_205459_048": "03_场次三_双打实战_205459",
    "VID_20261019_220708_049": "04_场次四_双打实战_220708",
    "VID_20261019_223559_050": "05_场次五_双打实战_223559",
    "VID_20261029_203442_050": "01_场次一_双打实战_050",
    "VID_20261029_203442_051": "02_场次二_双打实战_051",
    "VID_20261029_203442_052": "03_场次三_双打实战_052",
    "VID_20261102_215941_046": "01_场次一_双打实战_046",
    "VID_20261102_215941_047": "02_场次二_双打实战_047",
    "VID_20261102_215941_048": "03_场次三_双打实战_048",
    "VID_20261105_201253_049": "01_场次一_双打实战_049",
    "VID_20261105_201253_050": "02_场次二_双打实战_050",
    "VID_20261105_201253_051": "03_场次三_双打实战_051",
    "VID_20261105_201253_052": "04_场次四_双打实战_052",
    "VID_20261105_221924_053": "05_场次五_双打实战_053",
    "VID_20261105_225030_054": "06_场次六_双打实战_054",
}
ZH_NUMS = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]


def resolve_match_folder_name(vpath: str, idx: int = 1) -> Tuple[str, str]:
    vname = os.path.splitext(os.path.basename(vpath))[0]
    if vname in MATCH_MAPPING:
        folder_name = MATCH_MAPPING[vname]
    else:
        zh_idx = ZH_NUMS[idx - 1] if 1 <= idx <= len(ZH_NUMS) else str(idx)
        parts = vname.split("_")
        suffix = parts[-1] if len(parts) >= 2 else vname
        folder_name = f"{idx:02d}_场次{zh_idx}_双打实战_{suffix}"
    display_name = folder_name.split("_", 1)[1] if "_" in folder_name else vname
    return folder_name, display_name


def extract_preview_frame_rgb(
    vpath: str,
    t_sec: float,
    width: int = 440,
    height: int = 248,
    ffmpeg_bin: str = DEFAULT_FFMPEG,
) -> Optional[np.ndarray]:
    """
    Extracts a single RGB24 preview frame at `t_sec` scaled to `width x height`.
    Returns a numpy array of shape (height, width, 3) dtype uint8, or None on error.
    """
    if not vpath or not os.path.exists(vpath):
        return None
    cmd = [
        ffmpeg_bin,
        "-ss",
        f"{max(0.0, t_sec):.2f}",
        "-i",
        vpath,
        "-frames:v",
        "1",
        "-vf",
        f"scale={width}:{height}",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    try:
        res = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8
        )
        expected = width * height * 3
        if len(res.stdout) >= expected:
            arr = np.frombuffer(res.stdout[:expected], dtype=np.uint8)
            return arr.reshape((height, width, 3))
    except Exception:
        return None
    return None


def extract_clip_preview_frames(
    vpath: str,
    s_cut: float,
    dur: float,
    fps_out: int = 8,
    width: int = 360,
    height: int = 185,
    ffmpeg_bin: str = DEFAULT_FFMPEG,
) -> List[Tuple[float, np.ndarray]]:
    """
    Extracts a sequence of `(timestamp_sec, rgb_frame)` for inline GUI playback.
    """
    if not vpath or not os.path.exists(vpath) or dur <= 0:
        return []
    play_dur = min(25.0, max(1.0, dur))
    cmd = [
        ffmpeg_bin,
        "-ss",
        f"{max(0.0, s_cut):.2f}",
        "-i",
        vpath,
        "-t",
        f"{play_dur:.2f}",
        "-vf",
        f"fps={fps_out},scale={width}:{height}",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-",
    ]
    frames = []
    frame_bytes = width * height * 3
    try:
        res = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15
        )
        raw = res.stdout
        n_frames = len(raw) // frame_bytes
        for i in range(n_frames):
            chunk = raw[i * frame_bytes : (i + 1) * frame_bytes]
            arr = np.frombuffer(chunk, dtype=np.uint8).reshape((height, width, 3))
            t_cur = s_cut + (i / float(fps_out))
            frames.append((t_cur, arr))
    except Exception:
        pass
    return frames


def analyze_video_file(
    vpath: str,
    idx: int = 1,
    config: Optional[CutterConfig] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    use_cache: bool = True,
) -> VideoTimeline:
    """
    Scans a badminton match video to build an interactive `VideoTimeline` containing
    verified multi-shot rallies (auto-grouped by game via player ReID) and serve-kill clips.
    Automatically saves `.timeline.json` cache on completion.
    """
    if config is None:
        config = CutterConfig()

    def _log(msg: str):
        if log_cb:
            log_cb(msg)

    def _prog(pct: float, status: str):
        if progress_cb:
            progress_cb(pct, status)

    def _cancelled() -> bool:
        return bool(cancel_check and cancel_check())

    vpath = os.path.abspath(vpath)
    source_identity = list(source_fingerprint(vpath))
    key = analysis_cache_key(vpath, config)
    folder_name, display_name = resolve_match_folder_name(vpath, idx)
    if use_cache:
        cached = try_load_cached_timeline(vpath, config)
        if cached is not None:
            cached.folder_name, cached.display_name = folder_name, display_name
            _prog(100.0, f"已从缓存加载：{len(cached.enabled_rallies)} 个多拍，{len(cached.enabled_serve_kills)} 个接发秒杀")
            _log(f"⚡ [{display_name}] 已加载时间轴缓存")
            return cached

    v_dur = get_video_duration(vpath, config.ffmpeg_bin)
    if v_dur <= 1.0:
        raise ValueError(f"视频不可读、时长不超过 1 秒或尚未写入完成: {vpath}")
    scan_path = vpath
    proxy_used = None
    if config.use_proxy or config.proxy_path:
        found_proxy = find_matching_proxy(vpath, config.ffmpeg_bin, explicit_proxy=config.proxy_path)
        if found_proxy:
            scan_path = found_proxy
            proxy_used = found_proxy
            _log(f"  ⚡ 已启用低码率代理加速扫描: {os.path.basename(found_proxy)}（导出仍读取原视频）")

    timeline = VideoTimeline(
        video_path=vpath, display_name=display_name, folder_name=folder_name,
        duration=v_dur, stable_start=0.0, unstable_end=v_dur,
        analysis_key=key, source_identity=source_identity,
    )
    timeline.analysis_diagnostics["analysis_proxy"] = proxy_used
    wav_path = audio_cache_path(scan_path, config.ffmpeg_bin)

    _prog(5.0, f"正在提取音频轨: {display_name}...")
    _log(f"🎬 开始扫描视频 [{display_name}] (总时长: {format_time_zh(v_dur)})")
    extract_audio_wav(scan_path, wav_path, config.ffmpeg_bin)
    if _cancelled():
        return timeline

    _prog(15.0, "正在分析高频击球声波峰值...")
    peaks = detect_hits(wav_path)
    _log(f"  🔊 检测到原始声学击球脉冲: {len(peaks)} 次")

    cap = None
    fps = 0.0
    if HAS_CV2:
        cap = open_video_capture(scan_path)
        fps = cap.get(cv2.CAP_PROP_FPS) if cap is not None else 0.0
        _MOTION_CACHE.clear()

    court_roi = None
    try:
        _prog(22.0, "正在校准固定机位实战时间窗...")
        stable_start, unstable_end = fast_camera_match_window(cap, fps, v_dur)
        timeline.stable_start = stable_start
        timeline.unstable_end = unstable_end
        court_roi = calibrate_court_roi(cap, fps, v_dur, stable_start=stable_start, unstable_end=unstable_end)
        set_video_court_roi(scan_path, court_roi)
        if cap is not None:
            set_video_court_roi(id(cap), court_roi)
        timeline.analysis_diagnostics["court_roi"] = court_roi
        if court_roi.get("calibrated"):
            _log(f"  📐 已自动校准斜视角球场区域 ({court_roi.get('layout')})")
        peaks = [p for p in peaks if stable_start <= p[0] <= unstable_end]
        _log(
            f"  📷 机位稳定时间窗: {format_time_zh(stable_start)} ~ {format_time_zh(unstable_end)} (有效击球 {len(peaks)} 次)"
        )
        if _cancelled():
            return timeline

        _prog(32.0, "正在提取候选多拍回合与死球截断...")
        rallies = extract_multi_shot_rallies(
            peaks, v_dur, min_dur=config.min_duration, min_hits=config.min_hits,
            cap=cap, fps=fps, vpath=scan_path, ffmpeg_bin=config.ffmpeg_bin,
            progress_cb=lambda fraction, message: _prog(22.0 + 10.0 * fraction, message),
        )
        _log(f"  🏸 初步聚合出候选多拍区间: {len(rallies)} 处")

        valid_rallies = []
        total_cand = max(1, len(rallies))
        for r_i, r in enumerate(rallies, 1):
            if _cancelled():
                return timeline
            if r_i % 5 == 0 or r_i == total_cand:
                pct = 32.0 + 30.0 * (r_i / total_cand)
                _prog(pct, f"正在精验多拍与死球切分 ({r_i}/{total_cand})...")

            s_cut = r["s_cut"]
            e_cut = r["e_cut"]
            r_peaks = r["peaks"]

            if s_cut < stable_start or e_cut > unstable_end:
                continue

            if config.strict_visual:
                if not check_clip_is_real_play(
                    cap,
                    fps,
                    s_cut,
                    e_cut,
                    min_dur=config.min_duration,
                    r_peaks=r_peaks,
                    stable_start=stable_start,
                    unstable_end=unstable_end,
                    vpath=scan_path,
                    min_hits=config.min_hits,
                    ffmpeg_bin=config.ffmpeg_bin,
                ):
                    continue
                e_cut, r_peaks = detect_visual_deadball_cutoff(
                    scan_path, s_cut, e_cut, r_peaks, cap=cap, fps=fps
                )

            s_cut_r = round(s_cut, 2)
            e_cut_r = round(e_cut, 2)
            dur = round(e_cut_r - s_cut_r, 2)
            r_peaks = [p for p in r_peaks if s_cut_r <= p[0] <= e_cut_r]
            if dur < config.min_duration or len(r_peaks) < config.min_hits:
                continue

            if valid_rallies:
                prev_r = valid_rallies[-1]
                # Boundary clamping: if dead-ball buffer overlaps with the next serve setup, resolve at midpoint
                # and trim acoustic peaks on both clips so peaks never fall outside [s_cut, e_cut].
                if s_cut_r < prev_r["e_cut"]:
                    mid_t = round((prev_r["e_cut"] + s_cut_r) / 2.0, 2)
                    cur_dur = round(e_cut_r - mid_t, 2)
                    cur_peaks = [p for p in r_peaks if mid_t <= p[0] <= e_cut_r]
                    if cur_dur < max(4.0, config.min_duration) or not cur_peaks:
                        continue
                    prev_r["e_cut"] = mid_t
                    prev_r["dur"] = round(prev_r["e_cut"] - prev_r["s_cut"], 2)
                    prev_r["peaks"] = [p for p in prev_r["peaks"] if prev_r["s_cut"] <= p[0] <= prev_r["e_cut"]]
                    s_cut_r = mid_t
                    dur = cur_dur
                    r_peaks = cur_peaks

            valid_rallies.append(
                {
                    "s_cut": s_cut_r,
                    "e_cut": e_cut_r,
                    "dur": round(dur, 2),
                    "peaks": r_peaks,
                }
            )

        timeline.analysis_diagnostics["rallies"] = {
            "acoustic_events_in_stable_window": len(peaks),
            "initial_candidates": len(rallies), "selected": len(valid_rallies),
        }
        # Assign game indices via Player ReID if enabled
        rally_game_map = {i: 1 for i in range(len(valid_rallies))}
        earliest_break = min(config.rest_gap, config.long_intermission)
        can_split = (
            config.split_by_game and len(valid_rallies) >= 2 * config.min_rallies_per_game
            and any(current["s_cut"] - previous["e_cut"] >= earliest_break
                    for previous, current in zip(valid_rallies, valid_rallies[1:]))
        )
        if can_split:
            _prog(68.0, f"正在提取 {len(valid_rallies)} 个回合的球员上衣色彩特征 (ReID)...")
            _log("  👕 正在分析四名球员球衣色彩特征与休息间隔，自动划分球局...")

            def _extract_one_emb(task):
                i_idx, s_t = task
                try:
                    frame = extract_serve_keyframe(
                        scan_path, s_t, ffmpeg_bin=config.ffmpeg_bin
                    )
                    embs = extract_court_player_embeddings(frame, num_players=4, court_roi=court_roi)
                except Exception:
                    embs = [np.zeros(512, dtype=np.float32) for _ in range(4)]
                return i_idx, embs

            tasks = [(i, vr["s_cut"]) for i, vr in enumerate(valid_rallies)]
            with ThreadPoolExecutor(max_workers=8) as executor:
                emb_results = list(executor.map(_extract_one_emb, tasks))
            emb_results.sort(key=lambda x: x[0])
            embeddings_list = [r[1] for r in emb_results]

            partition_input = [
                {
                    "index": i,
                    "start_time": vr["s_cut"],
                    "end_time": vr["e_cut"],
                    "data": vr,
                }
                for i, vr in enumerate(valid_rallies)
            ]
            game_groups = partition_rallies_by_game(
                partition_input,
                embeddings_list,
                threshold=config.lineup_threshold,
                rest_gap_seconds=config.rest_gap,
                long_intermission_seconds=config.long_intermission,
                min_rallies_per_game=config.min_rallies_per_game,
            )
            for g_idx, g_items in enumerate(game_groups, 1):
                for item in g_items:
                    rally_game_map[item["index"]] = g_idx
            _log(f"  🏆 自动识别并划分为 {len(game_groups)} 局实战对阵！")

        uid_counter = 1
        for i, vr in enumerate(valid_rallies):
            timeline.segments.append(
                RallySegment(
                    uid=uid_counter,
                    kind="rally",
                    game_index=rally_game_map.get(i, 1),
                    s_cut=vr["s_cut"],
                    e_cut=vr["e_cut"],
                    peaks=vr["peaks"],
                    enabled=True,
                )
            )
            uid_counter += 1

        # Also extract serve-and-kill clips if requested by modes
        timeline.serve_kills_scanned = False
        if wants_serve_kills(config):
            _prog(85.0, "正在扫描发球/接发球一拍定死名场面...")
            short_diagnostics = {}
            kills = extract_true_serve_kills(
                cap, fps, scan_path, peaks, rallies, stable_start, unstable_end, v_dur,
                diagnostics=short_diagnostics,
            )
            timeline.analysis_diagnostics["serve_kill"] = short_diagnostics
            _log(f"  接发短分筛选诊断: {json.dumps(short_diagnostics, ensure_ascii=False)}")
            for k in kills:
                timeline.segments.append(
                    RallySegment(
                        uid=uid_counter,
                        kind="serve_kill",
                        game_index=1,
                        s_cut=round(k["s_cut"], 2),
                        e_cut=round(k["e_cut"], 2),
                        peaks=k.get("peaks", []),
                        enabled=True,
                        surge=float(k.get("surge", 0.0)),
                    )
                )
                uid_counter += 1
            timeline.serve_kills_scanned = True
            _log(f"  ⚡ 识别到发球/接发秒杀回合: {len(kills)} 处")

        if list(source_fingerprint(vpath)) != source_identity:
            raise RuntimeError(f"扫描期间源文件发生变化，请重新扫描: {vpath}")
        if not _cancelled():
            save_timeline_json(timeline, _timeline_cache_path(key, edited=False))

        _prog(
            100.0,
            f"扫描完成：{len(timeline.enabled_rallies)} 个多拍 ({timeline.game_count} 局)，{len(timeline.enabled_serve_kills)} 个接发秒杀",
        )
        _log(
            f"✅ [{display_name}] 时间轴扫描完成：共 {len(timeline.enabled_rallies)} 个多拍回合（分为 {timeline.game_count} 局），{len(timeline.enabled_serve_kills)} 个接发秒杀"
        )
        return timeline
    finally:
        set_video_court_roi(scan_path, None)
        if cap is not None:
            set_video_court_roi(id(cap), None)
            cap.release()


def _derived_name(path: str, match_dir: str) -> str:
    return os.path.relpath(path, match_dir).replace(os.sep, "_")


def _link_or_copy(source: str, destination: str) -> None:
    directory = os.path.dirname(destination)
    os.makedirs(directory, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".badminton-", dir=directory) as staging:
        staged = os.path.join(staging, os.path.basename(destination))
        try:
            os.link(source, staged)
        except OSError:
            shutil.copy2(source, staged)
        os.replace(staged, destination)


def export_video_timeline(
    timeline: VideoTimeline,
    output_root: str,
    config: Optional[CutterConfig] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, object]:
    """
    Exports all enabled segments in `timeline` to `output_root` across all selected `config.modes`.
    Returns a summary dictionary with exported paths and counts.
    """
    if config is None:
        config = CutterConfig()

    def _log(msg: str):
        if log_cb:
            log_cb(msg)

    def _prog(pct: float, status: str):
        if progress_cb:
            progress_cb(pct, status)

    def _cancelled() -> bool:
        return bool(cancel_check and cancel_check())

    vpath = timeline.video_path
    if timeline.source_identity and list(source_fingerprint(vpath)) != timeline.source_identity:
        raise RuntimeError(f"源文件已更新，请重新扫描后再导出: {vpath}")
    if os.path.basename(timeline.folder_name) != timeline.folder_name or timeline.folder_name in ("", ".", ".."):
        raise ValueError("无效的场次目录名")
    review = audit_timeline(timeline.to_dict())
    if review["summary"]["errors"]:
        reasons = "; ".join(i["message"] for i in review["issues"] if i["severity"] == "error")
        raise ValueError(f"时间轴不能导出: {reasons}")
    match_dir = os.path.join(os.path.abspath(output_root), timeline.folder_name)
    os.makedirs(match_dir, exist_ok=True)
    timeline_path = save_timeline_json(timeline, os.path.join(match_dir, "match_timeline.json"))
    review_paths = write_review_reports(timeline.to_dict(), match_dir)
    enabled_rallies = timeline.enabled_rallies if set(config.modes) != {"serve_kill"} else []
    enabled_kills = timeline.enabled_serve_kills
    cut = cut_exact if config.exact else cut_lossless
    jobs = config.jobs if config.jobs is not None else (2 if config.exact else 8)

    export_summary = {
        "match_dir": match_dir, "rally_clips": [], "kill_clips": [],
        "grand_rallies": [], "artifacts": [timeline_path, *review_paths], "warnings": [],
    }

    def _record(path):
        if not os.path.isfile(path) or not os.path.getsize(path):
            raise RuntimeError(f"导出未生成有效文件: {path}")
        export_summary["artifacts"].append(path)

    def _warn(message):
        export_summary["warnings"].append(message)
        _log(f"⚠️ {message}")

    def _concat(paths, destination):
        concat_clips(config.ffmpeg_bin, paths, destination)
        _record(destination)

    def _condense(paths, destination):
        if not generate_condensed_reel(config.ffmpeg_bin, paths, destination):
            raise RuntimeError(f"没有可用于拼接的片段: {destination}")
        _record(destination)

    if wants_serve_kills(config) and timeline.serve_kills_scanned is False:
        _warn("当前时间轴未扫描接发秒杀，若需要该类型请以默认模式重新扫描。")
    if review["summary"]["long_segments"] or review["summary"]["overlap_pairs"]:
        _warn(f"待复核：{review['summary']['long_segments']} 个长片段，{review['summary']['overlap_pairs']} 对重叠；见 review_report.md。")
    solo_ids = set()
    if "solo" in config.modes:
        candidates = [{**seg.to_rally_dict(), "uid": seg.uid} for seg in enabled_rallies]
        solo_ids = {item["uid"] for item in filter_solo_rallies(candidates, config.player)}
        if not solo_ids:
            _warn(f"没有标注为 {config.player} 的回合，跳过个人高光。")
        if set(config.modes) == {"solo"}:
            enabled_rallies = [seg for seg in enabled_rallies if seg.uid in solo_ids]

    # 1. Cut base multi-shot rally clips (grouped by game if split_by_game is True)
    cut_tasks = []
    all_game_dirs = []

    if config.split_by_game and enabled_rallies:
        games_dict: Dict[int, List[RallySegment]] = {}
        for seg in enabled_rallies:
            games_dict.setdefault(seg.game_index, []).append(seg)
        sorted_game_indices = sorted(games_dict.keys())

        summary_lines = [
            "=" * 60,
            "🏸 羽毛球候选回合与估算分局报告 (Match Summary)",
            "=" * 60,
            f"视频源文件: {os.path.basename(vpath)}",
            f"输出总多拍: {len(enabled_rallies)} 处",
            f"估算分局数: {len(sorted_game_indices)} 局（需复核）",
            "-" * 60,
        ]

        global_order = 1
        for new_g_idx, orig_g_idx in enumerate(sorted_game_indices, 1):
            g_segs = games_dict[orig_g_idx]
            g_start = g_segs[0].s_cut
            g_end = g_segs[-1].e_cut
            g_dur = max(0.0, g_end - g_start)
            g_dir_name = f"第{new_g_idx:02d}局_估算_{len(g_segs)}回合"
            g_dir_path = os.path.join(match_dir, g_dir_name)
            os.makedirs(g_dir_path, exist_ok=True)
            all_game_dirs.append((g_dir_path, new_g_idx, len(g_segs)))

            summary_lines.append(
                f"第{new_g_idx:02d}局（估算，共 {len(g_segs):02d} 个候选回合）:\n"
                f"  时间跨度: {format_time_zh(g_start)} 至 {format_time_zh(g_end)} (比赛时长: {int(g_dur // 60)}分{int(round(g_dur % 60))}秒)\n"
                f"  多拍序号: 多拍01 ~ 多拍{len(g_segs):02d}\n"
                f"  保存目录: {g_dir_name}/\n"
            )

            gpad = 2 if len(g_segs) < 100 else 3
            for r_idx, seg in enumerate(g_segs, 1):
                dur = seg.dur
                name = f"多拍{r_idx:0{gpad}d}_{format_time_zh(seg.s_cut)}至{format_time_zh(seg.e_cut)}_{seg.label}_{int(round(dur))}秒.mp4"
                clip_p = os.path.join(g_dir_path, name)
                cut_tasks.append(
                    (global_order, seg.s_cut, dur, clip_p, dur >= 15.0, g_dir_path, seg)
                )
                global_order += 1

        summary_lines.append("=" * 60)
        summary_path = os.path.join(match_dir, "game_summary.txt")
        with open(summary_path, "w", encoding="utf-8") as f_sum:
            f_sum.write("\n".join(summary_lines) + "\n")
        _record(summary_path)
    else:
        pad = 2 if len(enabled_rallies) < 100 else 3
        for r_idx, seg in enumerate(enabled_rallies, 1):
            dur = seg.dur
            name = f"多拍{r_idx:0{pad}d}_{format_time_zh(seg.s_cut)}至{format_time_zh(seg.e_cut)}_{seg.label}_{int(round(dur))}秒.mp4"
            clip_p = os.path.join(match_dir, name)
            cut_tasks.append(
                (r_idx, seg.s_cut, dur, clip_p, dur >= 15.0, match_dir, seg)
            )

    _prog(5.0, f"导出多拍 0/{len(cut_tasks)}")
    _log(f"  正在以 {jobs} 路并发{'精剪' if config.exact else '流复制'}导出 {len(cut_tasks)} 段多拍")

    clip_paths = []
    dir_to_clips: Dict[str, List[str]] = {}
    seg_to_clip: Dict[int, str] = {}

    if cut_tasks:
        import threading
        _cut_lock = threading.Lock()
        _cut_done = [0]
        _total_cuts = max(1, len(cut_tasks))

        def _do_cut(task):
            c_idx, s, d, out, is_long, pdir, seg_obj = task
            if _cancelled():
                return None
            cut(config.ffmpeg_bin, vpath, s, d, out)
            with _cut_lock:
                _cut_done[0] += 1
                cur_n = _cut_done[0]
                pct_val = 5.0 + (cur_n / _total_cuts) * 50.0
                _prog(pct_val, f"导出多拍 {cur_n}/{_total_cuts}")
            return c_idx, out, is_long, pdir, seg_obj.uid

        with ThreadPoolExecutor(max_workers=jobs) as executor:
            results = [result for result in executor.map(_do_cut, cut_tasks) if result is not None]
        results.sort(key=lambda x: x[0])
        for c_idx, out, is_long, pdir, seg_uid in results:
            _record(out)
            clip_paths.append(out)
            seg_to_clip[seg_uid] = out
            dir_to_clips.setdefault(pdir, []).append(out)
            if is_long:
                export_summary["grand_rallies"].append(out)

    export_summary["rally_clips"] = clip_paths
    if _cancelled():
        return export_summary

    # 2. Optional Multi-shot Reels
    if clip_paths and config.reel:
        _prog(45.0, "正在拼接纯多拍连贯大合集...")
        if all_game_dirs:
            for g_dir_path, g_idx, _ in all_game_dirs:
                g_clips = dir_to_clips.get(g_dir_path, [])
                if g_clips:
                    reel_name = f"00_【第{g_idx:02d}局_纯多拍合集】_全{len(g_clips)}段精选版.mp4"
                    _concat(g_clips, os.path.join(g_dir_path, reel_name))
        else:
            reel_name = f"00_【{timeline.display_name}_多拍候选合集】_全{len(clip_paths)}段精选版.mp4"
            _concat(clip_paths, os.path.join(match_dir, reel_name))

    # 3. Optional Broadcast HUD
    if clip_paths and config.hud:
        _prog(52.0, "正在渲染转播级实时拍数 HUD 视频...")
        hud_dir = os.path.join(match_dir, "转播级HUD特效")
        os.makedirs(hud_dir, exist_ok=True)
        for clip_p in clip_paths[:3]:
            if _cancelled():
                break
            hud_out = os.path.join(hud_dir, f"HUD_{os.path.basename(clip_p)}")
            dur = get_video_duration(clip_p, config.ffmpeg_bin)
            clip_wav = audio_cache_path(clip_p, config.ffmpeg_bin)
            extract_audio_wav(clip_p, clip_wav, config.ffmpeg_bin)
            c_peaks = detect_hits(clip_wav, th_val=5.0e6)
            verified = verify_multimodal_shots(c_peaks)
            if len(verified) >= 3:
                generate_broadcast_hud(
                    config.ffmpeg_bin,
                    clip_p,
                    verified,
                    hud_out,
                    title=f"焦点拉锯_{int(round(dur))}秒",
                    total_dur=dur,
                )
                _record(hud_out)

    # 4. Additional Selected Modes (condensed, vertical, solo, showcase)
    if "condensed" in config.modes and clip_paths:
        _prog(60.0, "正在生成【多拍纯享】连贯长片...")
        _log("  ⏱️ 正在合成【多拍纯享】连贯视频...")
        if all_game_dirs:
            for g_dir_path, g_idx, _ in all_game_dirs:
                g_clips = dir_to_clips.get(g_dir_path, [])
                if g_clips:
                    c_name = f"00_【第{g_idx:02d}局_多拍纯享】_全{len(g_clips)}段连贯版.mp4"
                    _condense(g_clips, os.path.join(g_dir_path, c_name))
        else:
            c_name = f"00_【{timeline.display_name}_多拍纯享】_全{len(clip_paths)}段连贯版.mp4"
            _condense(clip_paths, os.path.join(match_dir, c_name))

    if "vertical" in config.modes and clip_paths:
        _prog(68.0, f"正在生成【{config.aspect_ratio} 比例裁剪】...")
        _log(f"  📱 正在裁剪生成【{config.aspect_ratio} 比例裁剪】...")
        folder = {"9:16": "竖屏9比16自媒体短视频", "1:1": "方形1比1短视频", "16:9": "横屏16比9短视频"}
        vert_dir = os.path.join(match_dir, folder[config.aspect_ratio])
        os.makedirs(vert_dir, exist_ok=True)
        for c_path in clip_paths[:5]:
            if _cancelled():
                break
            v_out = os.path.join(vert_dir, f"比例转换_{_derived_name(c_path, match_dir)}")
            if not generate_vertical_clip(config.ffmpeg_bin, c_path, v_out, aspect_ratio=config.aspect_ratio):
                raise RuntimeError(f"比例转换缺少源片段: {c_path}")
            _record(v_out)

    if solo_ids:
        _prog(74.0, f"正在导出【个人高光 Solo 视角 ({config.player})】...")
        _log(f"  🌟 正在筛选导出【个人高光 Solo 视角 ({config.player})】...")
        solo_dir = os.path.join(match_dir, f"个人高光Solo视角_{config.player}")
        solo_clips = []
        for uid, src_clip in seg_to_clip.items():
            if uid not in solo_ids:
                continue
            if src_clip and os.path.exists(src_clip):
                dst_clip = os.path.join(solo_dir, _derived_name(src_clip, match_dir))
                _link_or_copy(src_clip, dst_clip)
                _record(dst_clip)
                solo_clips.append(dst_clip)
        if solo_clips:
            solo_reel = os.path.join(
                solo_dir,
                f"00_【个人高光Solo合集_{config.player}】_全{len(solo_clips)}段.mp4",
            )
            _condense(solo_clips, solo_reel)

    if "showcase" in config.modes and enabled_rallies:
        _prog(86.0, "正在分拣导出【球风分类视频库】...")
        _log("  💥 正在按重杀突破/多拍拉锯/平抽快攻分拣视频...")
        rally_dicts = [
            {**seg.to_rally_dict(), "_uid": seg.uid} for seg in enabled_rallies
        ]
        showcase_cats = categorize_showcase_rallies(rally_dicts)
        showcase_dir = os.path.join(match_dir, "战术风格分类集锦")
        os.makedirs(showcase_dir, exist_ok=True)
        for cat_name, cat_rallies in showcase_cats.items():
            if not cat_rallies:
                continue
            cat_sub = os.path.join(showcase_dir, cat_name)
            os.makedirs(cat_sub, exist_ok=True)
            cat_clip_paths = []
            for cr in cat_rallies:
                src_cp = seg_to_clip.get(cr.get("_uid"))
                if src_cp and os.path.exists(src_cp):
                    dst_cp = os.path.join(cat_sub, _derived_name(src_cp, match_dir))
                    _link_or_copy(src_cp, dst_cp)
                    _record(dst_cp)
                    cat_clip_paths.append(dst_cp)
            if cat_clip_paths:
                c_reel = f"00_【{cat_name}】_全{len(cat_clip_paths)}段大合集.mp4"
                _condense(cat_clip_paths, os.path.join(cat_sub, c_reel))

    # 5. Serve-and-kill clips export
    if wants_serve_kills(config) and enabled_kills:
        _prog(92.0, f"正在导出 {len(enabled_kills)} 段接发秒杀视频...")
        kill_dir = os.path.join(match_dir, "接发秒杀一拍定死")
        os.makedirs(kill_dir, exist_ok=True)
        kpad = 2 if len(enabled_kills) < 100 else 3
        kill_tasks = []
        for k_idx, kseg in enumerate(enabled_kills, 1):
            dur = kseg.dur
            kname = f"秒杀{k_idx:0{kpad}d}_{format_time_zh(kseg.s_cut)}至{format_time_zh(kseg.e_cut)}_{kseg.label}_{int(round(dur))}秒.mp4"
            kclip_p = os.path.join(kill_dir, kname)
            kill_tasks.append((k_idx, kseg.s_cut, dur, kclip_p))

        def _do_kill_cut(task):
            k_i, s, d, out = task
            if _cancelled():
                return None
            cut(config.ffmpeg_bin, vpath, s, d, out)
            return k_i, out

        with ThreadPoolExecutor(max_workers=jobs) as executor:
            k_results = [result for result in executor.map(_do_kill_cut, kill_tasks) if result is not None]
        k_results.sort(key=lambda x: x[0])
        kill_clips = [r[1] for r in k_results]
        export_summary["kill_clips"] = kill_clips
        for clip in kill_clips:
            _record(clip)
        if _cancelled():
            return export_summary

        if config.gif:
            for k_i, kclip_p in enumerate(kill_clips[:5], 1):
                gif_path = os.path.join(kill_dir, f"表情包_{k_i:02d}.gif")
                generate_gif(config.ffmpeg_bin, kclip_p, gif_path, "接发秒杀候选")
                _record(gif_path)

        if config.slowmo and kill_clips:
            slowmo_path = os.path.join(kill_dir, "慢动作回放_01.mp4")
            generate_slowmo_replay(config.ffmpeg_bin, kill_clips[0], slowmo_path)
            _record(slowmo_path)

        if config.reel and kill_clips:
            kill_reel_name = f"00_【{timeline.display_name}_发球被一拍定死合集】_全{len(kill_clips)}个名场面.mp4"
            _concat(kill_clips, os.path.join(kill_dir, kill_reel_name))

    if not clip_paths and not export_summary["kill_clips"]:
        _warn("没有符合条件的回合，仅保存时间轴。")
    if _cancelled():
        return export_summary

    _prog(
        100.0,
        f"导出完成！共输出 {len(clip_paths)} 段多拍、{len(export_summary['kill_clips'])} 段秒杀",
    )
    _log(f"🎉 [{timeline.display_name}] 视频导出完毕！保存目录: {match_dir}")
    return export_summary


def export_batch_timelines(
    timelines: List[VideoTimeline],
    output_root: str,
    config: Optional[CutterConfig] = None,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, object]:
    """
    Exports a batch of `VideoTimeline` objects and compiles cross-match grand
    collections (`00_特别精选_发球被一拍定死大赏` and `00_【全场巅峰超长多拍TOP大集锦】`).
    """
    if config is None:
        config = CutterConfig()

    all_grand_rallies: List[str] = []
    all_grand_kills: List[str] = []
    match_summaries = []
    batch_artifacts = []
    total_v = max(1, len(timelines))

    for idx, tl in enumerate(timelines, 1):
        if cancel_check and cancel_check():
            break

        def _sub_prog(pct: float, msg: str, i=idx):
            if progress_cb:
                overall = ((i - 1) + pct / 100.0) / total_v * 95.0
                progress_cb(overall, f"[{i}/{total_v}] {msg}")

        res = export_video_timeline(
            tl,
            output_root=output_root,
            config=config,
            progress_cb=_sub_prog,
            log_cb=log_cb,
            cancel_check=cancel_check,
        )
        match_summaries.append(res)
        all_grand_rallies.extend(res.get("grand_rallies", []))
        all_grand_kills.extend(res.get("kill_clips", []))

    if all_grand_kills and not (cancel_check and cancel_check()):
        grand_kill_dir = os.path.join(output_root, "00_特别精选_发球被一拍定死大赏")
        os.makedirs(grand_kill_dir, exist_ok=True)
        for g_idx, kclip in enumerate(all_grand_kills, 1):
            if os.path.exists(kclip):
                base_k = os.path.basename(kclip)
                dest_k = os.path.join(grand_kill_dir, f"全场秒杀{g_idx:02d}_{base_k}")
                _link_or_copy(kclip, dest_k)
                batch_artifacts.append(dest_k)
        for match in match_summaries:
            for artifact in match["artifacts"]:
                if artifact.lower().endswith(".gif"):
                    dest = os.path.join(grand_kill_dir, "微信表情包GIF",
                                        os.path.basename(match["match_dir"]) + "_" + os.path.basename(artifact))
                    _link_or_copy(artifact, dest)
                    batch_artifacts.append(dest)
        if config.reel:
            grand_kill_reel = os.path.join(
                grand_kill_dir, "00_【发球被一拍定死_接发秒杀连贯大赏】_全场纯净原画版.mp4"
            )
            concat_clips(config.ffmpeg_bin, all_grand_kills, grand_kill_reel)
            batch_artifacts.append(grand_kill_reel)

    if config.reel and all_grand_rallies and not (cancel_check and cancel_check()):
        grand_reel_path = os.path.join(
            output_root, "00_【全场巅峰超长多拍TOP大集锦】_原画候选无字幕版.mp4"
        )
        concat_clips(config.ffmpeg_bin, all_grand_rallies, grand_reel_path)
        batch_artifacts.append(grand_reel_path)

    if progress_cb and not (cancel_check and cancel_check()):
        progress_cb(100.0, f"🎉 全部 {len(match_summaries)} 场视频剪辑与导出完成！")

    return {
        "matches": match_summaries,
        "grand_rallies": all_grand_rallies,
        "grand_kills": all_grand_kills,
        "artifacts": batch_artifacts,
    }
