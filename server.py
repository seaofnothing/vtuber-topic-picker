"""VTuber 聊天话题挑选台 + 后台自动录播监听服务（含 RTX 4060 显存 >=50% 自动避让）。"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import subprocess
import threading
import time
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from src.asr_engine import FunASRTranscriber, format_mmss, write_srt
from src.danmu_parser import find_matching_xml, parse_danmu_xml
from src.glossary import load_hotwords, save_hotwords
from src.gpu_guard import get_gpu_vram_status, is_gpu_busy, send_windows_notification
from src.topic_finder import detect_topics, stitch_cross_hour_topic
from src.video_cutter import _sanitize_filename, cut_and_concat_cross_hour, cut_video_clip

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
PUBLIC_DIR = BASE_DIR / "public"
VIDEO_EXTS = {".mp4", ".flv", ".mkv", ".ts", ".mov"}


def load_config() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        example_path = BASE_DIR / "config.example.json"
        if example_path.exists():
            CONFIG_PATH.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"🆕 首次运行已自动创建 {CONFIG_PATH.name}（请填入 deepseek_api_key 与录播目录后使用）")
        else:
            raise FileNotFoundError("缺少 config.json 与 config.example.json")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


class ClipperService:
    """统一管理后台录播监听、显存守卫、场次索引、按需分析与按需粗剪导出。"""

    def __init__(self) -> None:
        self.config = load_config()
        self.transcriber = FunASRTranscriber(device=self.config.get("asr_device", "cuda:0"))
        self.manual_paused = False
        self.current_job: dict[str, Any] | None = None
        self.watcher_note = "待命监听中"
        self._lock = threading.Lock()
        self._event_cond = threading.Condition()
        self._event_seq = 0
        self._last_event = "idle"
        self._recording_info: dict[str, Any] = {"active": False, "file": "", "started_at": 0.0}
        self._video_map: dict[str, Path] = {}
        self._stop_event = threading.Event()
        self.refresh_sessions()

    def _emit_event(self, kind: str) -> None:
        with self._event_cond:
            self._event_seq += 1
            self._last_event = kind
            self._event_cond.notify_all()

    def wait_for_event(self, since_seq: int, timeout: float = 55.0) -> dict[str, Any]:
        with self._event_cond:
            if self._event_seq <= since_seq and not self._stop_event.is_set():
                self._event_cond.wait(timeout=max(1.0, min(timeout, 60.0)))
            return {
                "seq": self._event_seq,
                "event": self._last_event,
                "recording_active": bool(self._recording_info.get("active")),
                "has_job": self.current_job is not None,
            }

    def _timing_stats_path(self) -> Path:
        _, out_root = self._get_roots()
        return out_root / "_timing_stats.json"

    def _load_timing_stats(self) -> list[dict[str, Any]]:
        p = self._timing_stats_path()
        if not p.exists():
            return []
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _record_timing_stat(self, sid: str, video_dur_sec: float, elapsed_sec: float) -> None:
        if video_dur_sec < 30.0 or elapsed_sec < 5.0:
            return
        stats = self._load_timing_stats()
        stats.append(
            {
                "sid": sid,
                "video_dur_sec": round(video_dur_sec, 1),
                "is_full_hour": video_dur_sec >= 3480.0,
                "elapsed_sec": round(elapsed_sec, 1),
                "rate": round(elapsed_sec / max(60.0, video_dur_sec), 5),
                "ts": round(time.time(), 1),
            }
        )
        # 仅保留最近 50 条历史记录，极省空间与内存
        stats = stats[-50:]
        try:
            self._timing_stats_path().write_text(
                json.dumps(stats, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass

    def _estimate_video_duration(self, video_path: Path) -> float:
        """零子进程、零内存开销估算录播时长：优先用录制起止时间差（准确到秒），兜底按码率估算。"""
        try:
            st = video_path.stat()
            span = st.st_mtime - st.st_ctime
            if 60.0 <= span <= 4500.0:
                return float(span)
            size_mb = st.st_size / (1024.0 * 1024.0)
            return float(max(60.0, min(3600.0, size_mb / 0.78)))
        except Exception:
            return 3600.0

    def estimate_extraction_wait_sec(self, video_dur_sec: float, did_asr: bool) -> tuple[float, bool]:
        """按历史用时推算前端开始轮询的最优等待时长（秒）：
        - 满 1 小时录播（>=58分）：按历史「满1小时最短提炼用时」开始轮询；
        - 未满 1 小时下播录播：按历史速率区间中相对短的那一端 × 本段时长推算后开始轮询。
        """
        is_full_hour = video_dur_sec >= 3480.0
        if not did_asr:
            return 10.0, is_full_hour

        stats = self._load_timing_stats()
        if is_full_hour:
            full_times = [
                float(r["elapsed_sec"])
                for r in stats
                if r.get("is_full_hour") and float(r.get("elapsed_sec", 0)) >= 15.0
            ]
            min_full = min(full_times) if full_times else 60.0
            return max(10.0, round(min_full - 4.0, 1)), True

        rates = [
            float(r["elapsed_sec"]) / max(60.0, float(r["video_dur_sec"]))
            for r in stats
            if float(r.get("video_dur_sec", 0)) >= 60.0 and float(r.get("elapsed_sec", 0)) >= 5.0
        ]
        short_rate = min(rates) if rates else (60.0 / 3600.0)
        est = max(6.0, min(240.0, video_dur_sec * short_rate - 3.0))
        return round(est, 1), False

    def _get_roots(self) -> tuple[Path, Path]:
        self.config = load_config()
        watch_dir = Path(self.config.get("watch_dir") or (BASE_DIR / "recordings"))
        if not watch_dir.is_absolute():
            watch_dir = (BASE_DIR / watch_dir).resolve()
        out_root = Path(self.config.get("output_dir") or (BASE_DIR / "output"))
        if not out_root.is_absolute():
            out_root = (BASE_DIR / out_root).resolve()
        watch_dir.mkdir(parents=True, exist_ok=True)
        out_root.mkdir(parents=True, exist_ok=True)
        return watch_dir, out_root

    def _session_work_dir(self, session_id: str) -> Path:
        _, out_root = self._get_roots()
        # 兼容演示测试目录
        demo_out = BASE_DIR / "_demo_test" / "output" / session_id
        if session_id == "demo_live" and demo_out.exists():
            return demo_out
        return out_root / session_id

    def refresh_sessions(self) -> list[dict[str, Any]]:
        watch_dir, out_root = self._get_roots()
        found: dict[str, dict[str, Any]] = {}

        # 1. 扫描正式录播目录
        if watch_dir.exists():
            for fp in sorted(watch_dir.rglob("*"), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
                if fp.is_file() and fp.suffix.lower() in VIDEO_EXTS and fp.stat().st_size >= 100_000:
                    sid = fp.stem
                    if sid not in found:
                        self._video_map[sid] = fp
                        found[sid] = self._build_session_summary(sid, fp, out_root / sid)

        # 2. 扫描已分析但原视频可能移动过的目录
        if out_root.exists():
            for d in sorted(out_root.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                if d.is_dir() and d.name not in found and (d / "transcript.json").exists():
                    meta_v = self._read_source_video(d)
                    if meta_v and meta_v.exists():
                        self._video_map[d.name] = meta_v
                    found[d.name] = self._build_session_summary(d.name, meta_v, d)

        # 3. 若正式录播尚为空，自动挂载内置端到端测试示例，方便首次打开就能体验！
        if not found:
            demo_vid = BASE_DIR / "_demo_test" / "demo_live.mp4"
            demo_work = BASE_DIR / "_demo_test" / "output" / "demo_live"
            if demo_vid.exists() and demo_work.exists():
                self._video_map["demo_live"] = demo_vid
                found["demo_live"] = self._build_session_summary("demo_live", demo_vid, demo_work, is_demo=True)

        return list(found.values())

    def get_grouped_sessions(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """将录播分段按【真实断播间隔】精准划分直播场次：
        计算【下一段开播时间(start_ts) - 上一段结束时间(end_ts)】：
        - <= 1 小时（默认 stream_gap_hours=1.0）：无缝分段、跨零点重开、被超管封禁短断播 → 归为同一场直播！
        - >  1 小时：自动划分为独立的新一场直播！
        """
        sessions = self.refresh_sessions()
        if not sessions:
            return [], []

        gap_sec = float(self.config.get("stream_gap_hours", 1.0)) * 3600.0
        # 按每段开始时间从早到晚排
        asc = sorted(sessions, key=lambda s: float(s.get("sort_ts", s.get("mtime", 0))))
        groups: list[list[dict[str, Any]]] = []
        for item in asc:
            curr_start = float(item.get("sort_ts", item.get("mtime", 0)))
            if not groups:
                groups.append([item])
                continue
            # 取上一组中所有已归入分段的最晚结束时间（mtime）
            prev_end = max(float(x.get("mtime", x.get("sort_ts", 0))) for x in groups[-1])
            gap = curr_start - prev_end
            if gap <= gap_sec:
                groups[-1].append(item)
            else:
                groups.append([item])

        # 组装分组元信息：最新场次排最前；单场次内按第 1 段 -> 第 N 段正序排列，最符合看录播习惯！
        formatted_groups: list[dict[str, Any]] = []
        for idx, g_items in enumerate(reversed(groups), start=1):
            first_ts = float(g_items[0].get("sort_ts", g_items[0].get("mtime", 0)))
            last_ts = float(g_items[-1].get("sort_ts", g_items[-1].get("mtime", 0)))
            lt_first = time.localtime(first_ts) if first_ts else None
            lt_last = time.localtime(last_ts) if last_ts else None
            if lt_first:
                hour = lt_first.tm_hour
                period = "凌晨场" if hour < 6 else ("上午场" if hour < 12 else ("下午场" if hour < 18 else "晚场"))
                date_label = f"{lt_first.tm_mon:02d}-{lt_first.tm_mday:02d} {period}"
                cross_day = bool(lt_last and (lt_first.tm_mday != lt_last.tm_mday))
                if cross_day:
                    date_label += " (含跨零点)"
            else:
                date_label = f"直播场次 #{idx}"

            total_topics = sum(int(x.get("topic_count", 0)) for x in g_items)
            for part_no, it in enumerate(g_items, start=1):
                it["part_no"] = part_no
            formatted_groups.append(
                {
                    "group_id": f"stream_{idx}",
                    "label": date_label,
                    "part_count": len(g_items),
                    "total_topics": total_topics,
                    "sessions": g_items,
                }
            )
        return sessions, formatted_groups

    def _read_source_video(self, work_dir: Path) -> Path | None:
        src_file = work_dir / ".source_video"
        if src_file.exists():
            p = Path(src_file.read_text(encoding="utf-8").strip())
            if p.exists():
                return p
        done_file = work_dir / ".done"
        if done_file.exists():
            p = Path(done_file.read_text(encoding="utf-8").strip())
            if p.exists():
                return p
        return None

    def _build_session_summary(
        self,
        sid: str,
        video_path: Path | None,
        work_dir: Path,
        is_demo: bool = False,
    ) -> dict[str, Any]:
        has_transcript = (work_dir / "transcript.json").exists()
        topics_path = work_dir / "topics.json"
        # 兼容演示目录里的 mock_topics.json
        if not topics_path.exists() and is_demo:
            mock_p = BASE_DIR / "_demo_test" / "mock_topics.json"
            if mock_p.exists():
                topics_path = mock_p
        topic_count = 0
        if topics_path.exists():
            try:
                data = json.loads(topics_path.read_text(encoding="utf-8"))
                topic_count = len(data.get("clips", []))
            except Exception:
                topic_count = 0

        clips_dir = work_dir / "粗剪切片_拖进剪映"
        exported_count = len(list(clips_dir.glob("*.mp4"))) if clips_dir.exists() else 0

        if self.current_job and self.current_job.get("session_id") == sid:
            status = "analyzing"
        elif topic_count > 0:
            status = "ready"
        elif has_transcript:
            status = "transcript_only"
        else:
            status = "pending"

        mtime = video_path.stat().st_mtime if (video_path and video_path.exists()) else (
            work_dir.stat().st_mtime if work_dir.exists() else 0
        )
        ctime = video_path.stat().st_ctime if (video_path and video_path.exists()) else mtime
        # 优先使用录制开始时间（取 ctime 与 mtime 较早者）来判断直播场次起点
        sort_ts = min(ctime, mtime) if (ctime and mtime) else mtime
        size_mb = round(video_path.stat().st_size / (1024 * 1024), 1) if (video_path and video_path.exists()) else 0.0
        ext = video_path.suffix.lower() if video_path else ""

        # 零开销计算本段大致时长：优先用录制起止时间差（mtime - ctime），兜底按码率估算
        span = mtime - ctime
        if 1.0 <= span <= 7200.0:
            duration_sec = round(span)
        elif size_mb > 0:
            duration_sec = max(1, round(size_mb / 0.78))
        else:
            duration_sec = 0

        if duration_sec <= 0:
            duration_str = ""
        elif duration_sec < 60:
            duration_str = f"约{duration_sec}秒"
        elif 3540 <= duration_sec <= 3660:
            duration_str = "1小时"
        elif duration_sec > 3660:
            h = duration_sec // 3600
            m = round((duration_sec % 3600) / 60)
            duration_str = f"{h}小时{m}分" if m > 0 else f"{h}小时"
        else:
            duration_str = f"约{max(1, round(duration_sec / 60))}分"

        return {
            "id": sid,
            "name": video_path.name if video_path else sid,
            "status": status,
            "topic_count": topic_count,
            "exported_count": exported_count,
            "size_mb": size_mb,
            "ext": ext,
            "is_demo": is_demo,
            "mtime": mtime,
            "sort_ts": sort_ts,
            "mtime_str": time.strftime("%m-%d %H:%M", time.localtime(mtime)) if mtime else "",
            "duration_sec": duration_sec,
            "duration_str": duration_str,
            "has_xml": bool(video_path and find_matching_xml(video_path)),
        }

    def get_session_detail(self, sid: str) -> dict[str, Any]:
        self.refresh_sessions()
        video_path = self._video_map.get(sid)
        work_dir = self._session_work_dir(sid)
        is_demo = sid == "demo_live"

        segments: list[dict[str, Any]] = []
        if (work_dir / "transcript.json").exists():
            segments = json.loads((work_dir / "transcript.json").read_text(encoding="utf-8"))

        clips: list[dict[str, Any]] = []
        topics_path = work_dir / "topics.json"
        if not topics_path.exists() and is_demo:
            mock_p = BASE_DIR / "_demo_test" / "mock_topics.json"
            if mock_p.exists():
                topics_path = mock_p
        if topics_path.exists():
            try:
                clips = json.loads(topics_path.read_text(encoding="utf-8")).get("clips", [])
            except Exception:
                clips = []

        danmu_meta = {"total_danmu": 0, "total_sc": 0, "hot_spots": [], "superchats": []}
        if video_path:
            xml_p = find_matching_xml(video_path)
            if xml_p:
                danmu_meta = parse_danmu_xml(xml_p, self.config.get("hot_keywords", []))

        clips_dir = work_dir / "粗剪切片_拖进剪映"
        exported_files = sorted([p.name for p in clips_dir.glob("*.mp4")]) if clips_dir.exists() else []

        return {
            "id": sid,
            "name": video_path.name if video_path else sid,
            "video_url": f"/media/{urllib.parse.quote(sid)}" if (video_path and video_path.exists()) else "",
            "video_ext": video_path.suffix.lower() if video_path else "",
            "work_dir": str(work_dir),
            "clips_dir": str(clips_dir),
            "segments": segments,
            "clips": clips,
            "danmu": {
                "total_danmu": danmu_meta.get("total_danmu", 0),
                "total_sc": danmu_meta.get("total_sc", 0),
                "hot_spots": danmu_meta.get("hot_spots", []),
                "superchats": danmu_meta.get("superchats", []),
            },
            "exported_files": exported_files,
            "has_api_key": bool((self.config.get("deepseek_api_key") or os.environ.get("DEEPSEEK_API_KEY") or "").strip()),
        }

    def _ensure_browser_playable_mp4(self, sid: str, video_path: Path) -> Path:
        """Chrome/Edge 原生 <video> 无法直接播 .ts/.flv，3 秒无损换壳成 .mp4 供挑选台秒跳播。"""
        if video_path.suffix.lower() == ".mp4":
            return video_path
        work_dir = self._session_work_dir(sid)
        work_dir.mkdir(parents=True, exist_ok=True)
        preview_mp4 = work_dir / "_preview.mp4"
        if preview_mp4.exists() and preview_mp4.stat().st_size > 100_000:
            return preview_mp4
        print(f"🔄 正在将 {video_path.name} 无损换壳为浏览器可播 MP4（约 3 秒）...")
        cmd = [
            "ffmpeg", "-y", "-i", str(video_path),
            "-c", "copy", "-movflags", "+faststart",
            str(preview_mp4),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        if proc.returncode == 0 and preview_mp4.exists():
            return preview_mp4
        return video_path

    def analyze_session(self, sid: str, force_asr: bool = False, respect_gpu_guard: bool = True) -> dict[str, Any]:
        """执行单场录播分析（仅生成字幕 + 完整聊天话题菜单，绝不提前乱切 MP4）。"""
        self.refresh_sessions()
        video_path = self._video_map.get(sid)
        if not video_path or not video_path.exists():
            raise FileNotFoundError(f"找不到录播文件: {sid}")

        work_dir = self._session_work_dir(sid)
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / ".source_video").write_text(str(video_path), encoding="utf-8")

        threshold = float(self.config.get("gpu_vram_pause_percent", 50.0))
        if respect_gpu_guard:
            busy, gpu = is_gpu_busy(threshold)
            if busy:
                raise RuntimeError(f"GPU 显存占用 {gpu['percent']}% >= {threshold}%，已自动避让暂停。")

        did_asr = force_asr or not (work_dir / "transcript.json").exists()
        est_video_dur = self._estimate_video_duration(video_path)
        est_wait_sec, is_full_hour = self.estimate_extraction_wait_sec(est_video_dur, did_asr)
        started_at = time.time()

        with self._lock:
            self.current_job = {
                "session_id": sid,
                "stage": "准备中",
                "started_at": started_at,
                "video_dur_sec": round(est_video_dur, 1),
                "is_full_hour": is_full_hour,
                "est_wait_sec": est_wait_sec,
                "did_asr": did_asr,
            }
        self._emit_event("job_started")
        try:
            # 0. 若为 .ts/.flv，先 3 秒无损换壳供浏览器秒跳播
            if video_path.suffix.lower() in {".ts", ".flv"}:
                self.current_job["stage"] = "无损换壳为浏览器可播 MP4..."
                self._ensure_browser_playable_mp4(sid, video_path)

            # 1. 解析弹幕
            self.current_job["stage"] = "解析 XML 弹幕与 SC"
            xml_path = find_matching_xml(video_path)
            danmu_data = (
                parse_danmu_xml(xml_path, self.config.get("hot_keywords", []))
                if xml_path
                else {"total_danmu": 0, "total_sc": 0, "hot_spots": [], "superchats": []}
            )

            # 2. 4060 FunASR 抽字幕（跑完立刻释放全部显存！）
            self.current_job["stage"] = "RTX 4060 语音转字幕中..."
            segments = self.transcriber.transcribe(
                video_path=video_path,
                work_dir=work_dir,
                batch_size_s=int(self.config.get("asr_batch_size_s", 300)),
                force=force_asr,
                release_after=True,
            )

            # 3. DeepSeek 分析纯聊天完整话题菜单
            self.current_job["stage"] = "DeepSeek 提取完整聊天话题中..."
            clips = detect_topics(segments, danmu_data, self.config, work_dir)

            # 3.5 自动检查上一场录播是否有“1小时结尾被截断”的待补齐话题，若有则自动缝合补齐！
            stitched_clip = self._try_stitch_previous_incomplete(sid, video_path, segments, danmu_data)
            if stitched_clip:
                clips = [stitched_clip, *clips]
                (work_dir / "topics.json").write_text(
                    json.dumps({"clips": clips}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )

            (work_dir / ".analyzed").write_text(str(video_path), encoding="utf-8")

            # 记录本次完整提炼真实耗时，供后续满 1h / 未满 1h 智能推算轮询起点
            if did_asr:
                actual_dur = max((float(s.get("end", 0)) for s in segments), default=est_video_dur)
                if actual_dur < 30.0:
                    actual_dur = est_video_dur
                self._record_timing_stat(sid, actual_dur, time.time() - started_at)

            # 4. 桌面通知（默认关闭，保持安静零打扰；仅在 config.json 显式开启 enable_desktop_notify=true 时才弹）
            if bool(self.config.get("enable_desktop_notify", False)):
                if clips:
                    top_score = max(int(c.get("score", 0)) for c in clips)
                    send_windows_notification(
                        "🎬 本小时聊天话题已出炉！",
                        f"{video_path.name} 共发现 {len(clips)} 个聊天话题（最高 {top_score} 分）。",
                    )
                else:
                    send_windows_notification(
                        "📝 本小时字幕已抽完",
                        f"{video_path.name} 字幕已就绪，请填入 DeepSeek Key 生成话题菜单。",
                    )

            return {"ok": True, "topic_count": len(clips), "segment_count": len(segments)}
        finally:
            with self._lock:
                self.current_job = None
            self._emit_event("job_finished")

    def _try_stitch_previous_incomplete(
        self,
        curr_sid: str,
        curr_video: Path,
        curr_segments: list[dict[str, Any]],
        curr_danmu: dict[str, Any],
    ) -> dict[str, Any] | None:
        """检查前一段紧邻录播（同目录按修改时间前一条，间隔 <= 2 小时）是否有结尾截断话题，若有则自动补齐。"""
        candidates = sorted(
            [p for p in curr_video.parent.glob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTS and p != curr_video],
            key=lambda p: p.stat().st_mtime,
        )
        prev_video: Path | None = None
        curr_mtime = curr_video.stat().st_mtime
        for p in reversed(candidates):
            delta = curr_mtime - p.stat().st_mtime
            if 0 < delta <= 7800:  # 同场直播上一小时分段（间隔不超过约 2 小时）
                prev_video = p
                break
        if not prev_video:
            return None

        prev_work = self._session_work_dir(prev_video.stem)
        prev_topics_p = prev_work / "topics.json"
        prev_trans_p = prev_work / "transcript.json"
        if not (prev_topics_p.exists() and prev_trans_p.exists()):
            return None

        try:
            prev_clips = json.loads(prev_topics_p.read_text(encoding="utf-8")).get("clips", [])
            tail_clip = next((c for c in reversed(prev_clips) if c.get("incomplete_at_end")), None)
            if not tail_clip:
                return None
            prev_segs = json.loads(prev_trans_p.read_text(encoding="utf-8"))
            prev_dur = max((s["end"] for s in prev_segs), default=float(tail_clip.get("end_sec", 3600.0)))
            stitched = stitch_cross_hour_topic(prev_segs, tail_clip, prev_dur, curr_segments, curr_danmu, self.config)
            if stitched:
                stitched["prev_session_id"] = prev_video.stem
                stitched["prev_video_path"] = str(prev_video)
                print(f"🔗 已自动补齐跨小时截断话题: 《{stitched['title']}》")
            return stitched
        except Exception as exc:
            print(f"⚠️ 跨小时话题补齐跳过: {exc}")
            return None

    def export_selected_clips(self, sid: str, selected_clips: list[dict[str, Any]]) -> dict[str, Any]:
        """按用户在前端勾选与微调后的起止时间，2 秒无损切出 MP4 + 归零 SRT（支持跨小时无损缝合！）。"""
        self.refresh_sessions()
        video_path = self._video_map.get(sid)
        if not video_path or not video_path.exists():
            raise FileNotFoundError(f"找不到原视频: {sid}")
        work_dir = self._session_work_dir(sid)
        segments: list[dict[str, Any]] = []
        if (work_dir / "transcript.json").exists():
            segments = json.loads((work_dir / "transcript.json").read_text(encoding="utf-8"))

        pad_before = float(self.config.get("pad_before_sec", 2.0))
        pad_after = float(self.config.get("pad_after_sec", 2.0))
        precise = bool(self.config.get("precise_cut", False))

        clips_dir = work_dir / "粗剪切片_拖进剪映"
        clips_dir.mkdir(parents=True, exist_ok=True)

        exported: list[dict[str, str]] = []
        for idx, clip in enumerate(selected_clips, start=1):
            score = int(float(clip.get("score", 8)))
            title = str(clip.get("title") or f"聊天话题{idx}")
            use_pad = bool(clip.get("use_pad", True))

            if clip.get("is_cross_hour") and clip.get("prev_video_path"):
                prev_vid = Path(clip["prev_video_path"])
                if prev_vid.exists():
                    p_start = max(0.0, float(clip.get("prev_start_sec", 0.0)) - (pad_before if use_pad else 0.0))
                    p_end = float(clip.get("prev_end_sec", 3600.0))
                    c_start = 0.0
                    c_end = max(1.0, float(clip.get("end_sec", clip.get("curr_end_sec", 60.0))) + (pad_after if use_pad else 0.0))
                    stem = f"{idx:02d}_[{score}分_跨段补齐]_{_sanitize_filename(title)}"
                    out_mp4 = clips_dir / f"{stem}.mp4"
                    out_srt = clips_dir / f"{stem}.srt"

                    part1_dur = cut_and_concat_cross_hour(
                        prev_vid, p_start, p_end, video_path, c_start, c_end, out_mp4, precise=precise
                    )
                    # 拼接两段字幕：上段按 p_start 归零，下段无缝顺延 part1_dur！
                    merged_segs: list[dict[str, Any]] = []
                    prev_sid = clip.get("prev_session_id", prev_vid.stem)
                    prev_trans = self._session_work_dir(prev_sid) / "transcript.json"
                    if prev_trans.exists():
                        for s in json.loads(prev_trans.read_text(encoding="utf-8")):
                            if s["end"] >= p_start and s["start"] <= p_end:
                                merged_segs.append({
                                    "start": max(0.0, s["start"] - p_start),
                                    "end": max(0.1, s["end"] - p_start),
                                    "text": s["text"],
                                })
                    for s in segments:
                        if s["start"] <= c_end:
                            merged_segs.append({
                                "start": round(part1_dur + s["start"], 3),
                                "end": round(part1_dur + s["end"], 3),
                                "text": s["text"],
                            })
                    write_srt(merged_segs, out_srt, offset_sec=0.0)
                    exported.append({"mp4": out_mp4.name, "srt": out_srt.name})
                    continue

            raw_start = max(0.0, float(clip["start_sec"]))
            raw_end = max(raw_start + 1.0, float(clip["end_sec"]))
            cut_start = max(0.0, raw_start - (pad_before if use_pad else 0.0))
            cut_end = raw_end + (pad_after if use_pad else 0.0)
            stem = f"{idx:02d}_[{score}分]_{_sanitize_filename(title)}"
            out_mp4 = clips_dir / f"{stem}.mp4"
            out_srt = clips_dir / f"{stem}.srt"

            cut_video_clip(video_path, out_mp4, cut_start, cut_end, precise=precise)
            clip_segs = [s for s in segments if s["end"] >= cut_start and s["start"] <= cut_end]
            write_srt(clip_segs, out_srt, offset_sec=cut_start)
            exported.append({"mp4": out_mp4.name, "srt": out_srt.name})

        return {"ok": True, "exported": exported, "clips_dir": str(clips_dir)}

    def start_background_watcher(self) -> None:
        t = threading.Thread(target=self._watch_loop, daemon=True)
        t.start()

    def _watch_loop(self) -> None:
        """后台静默盯紧监听目录：每录完 1 小时稳定落盘 + 显存 <50% 自动出菜单。"""
        size_tracker: dict[Path, tuple[int, int]] = {}  # path -> (last_size, stable_count)
        while not self._stop_event.is_set():
            try:
                watch_dir, out_root = self._get_roots()
                if self.manual_paused:
                    self.watcher_note = "已手动暂停自动分析"
                    time.sleep(5)
                    continue

                threshold = float(self.config.get("gpu_vram_pause_percent", 50.0))
                busy, gpu = is_gpu_busy(threshold)
                if busy:
                    self.watcher_note = f"GPU 显存 {gpu['percent']}% ≥ {threshold:.0f}%，自动避让暂停中"
                    time.sleep(15)
                    continue

                if self.current_job is not None:
                    time.sleep(5)
                    continue

                writing_any = False
                writing_file: Path | None = None
                pending_ready: Path | None = None

                for fp in sorted(watch_dir.rglob("*")):
                    if not fp.is_file() or fp.suffix.lower() not in VIDEO_EXTS:
                        continue
                    work_dir = out_root / fp.stem
                    if (work_dir / ".analyzed").exists() or (work_dir / ".done").exists():
                        continue
                    sz = fp.stat().st_size
                    if sz < 1_000_000:
                        continue
                    prev_sz, stable_cnt = size_tracker.get(fp, (-1, 0))
                    if sz == prev_sz:
                        stable_cnt += 1
                    else:
                        stable_cnt = 0
                        writing_any = True
                        writing_file = fp
                    size_tracker[fp] = (sz, stable_cnt)
                    if stable_cnt >= 3 and pending_ready is None:
                        pending_ready = fp

                was_rec = bool(self._recording_info.get("active"))
                if writing_any and writing_file is not None:
                    self._recording_info = {
                        "active": True,
                        "file": writing_file.name,
                        "started_at": round(writing_file.stat().st_ctime, 1),
                    }
                    if not was_rec:
                        self._emit_event("recording_started")
                elif was_rec and not writing_any:
                    self._recording_info = {"active": False, "file": "", "started_at": 0.0}
                    self._emit_event("recording_ended")

                if pending_ready is not None:
                    sid = pending_ready.stem
                    self._video_map[sid] = pending_ready
                    self.watcher_note = f"正在分析落盘录播：{pending_ready.name}"
                    try:
                        self.analyze_session(sid, force_asr=False, respect_gpu_guard=True)
                    except Exception as exc:
                        self.watcher_note = f"分析暂停/跳过: {exc}"
                elif writing_any:
                    self.watcher_note = "🔴 检测到主播录播写入中，落盘后自动分析"
                else:
                    self.watcher_note = "待命监听中（录完 1 小时或下播自动出话题）"
            except Exception as exc:
                self.watcher_note = f"监听异常: {exc}"
            time.sleep(5)


SERVICE = ClipperService()


class WorkbenchHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b"{}"
        return json.loads(body.decode("utf-8"))

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            html = (PUBLIC_DIR / "index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if path == "/api/status":
            threshold = float(SERVICE.config.get("gpu_vram_pause_percent", 50.0))
            busy, gpu = is_gpu_busy(threshold)
            self._send_json(
                {
                    "gpu": gpu,
                    "gpu_threshold": threshold,
                    "gpu_paused": busy,
                    "manual_paused": SERVICE.manual_paused,
                    "watcher_note": SERVICE.watcher_note,
                    "current_job": SERVICE.current_job,
                    "recording": SERVICE._recording_info,
                    "event_seq": SERVICE._event_seq,
                    "watch_dir": SERVICE.config.get("watch_dir", ""),
                    "output_dir": SERVICE.config.get("output_dir", ""),
                }
            )
            return

        if path == "/api/wait-event":
            qs = urllib.parse.parse_qs(parsed.query)
            try:
                since_seq = int((qs.get("since") or ["0"])[0])
            except ValueError:
                since_seq = 0
            self._send_json(SERVICE.wait_for_event(since_seq, timeout=55.0))
            return

        if path == "/api/sessions":
            sessions, groups = SERVICE.get_grouped_sessions()
            self._send_json({"sessions": sessions, "groups": groups})
            return

        if path == "/api/glossary":
            self._send_json({"words": load_hotwords()})
            return

        if path.startswith("/api/session/"):
            sid = urllib.parse.unquote(path[len("/api/session/"):])
            self._send_json(SERVICE.get_session_detail(sid))
            return

        if path.startswith("/media/"):
            sid = urllib.parse.unquote(path[len("/media/"):])
            self._serve_video_range(sid)
            return

        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            body = self._read_json()
            if path == "/api/toggle-pause":
                SERVICE.manual_paused = not SERVICE.manual_paused
                self._send_json({"ok": True, "manual_paused": SERVICE.manual_paused})
                return

            if path == "/api/analyze":
                sid = body.get("session_id", "")
                force = bool(body.get("force_asr", False))
                # 异步启动，避免阻塞前端请求
                t = threading.Thread(
                    target=SERVICE.analyze_session,
                    kwargs={"sid": sid, "force_asr": force, "respect_gpu_guard": False},
                    daemon=True,
                )
                t.start()
                self._send_json({"ok": True, "started": True})
                return

            if path == "/api/export":
                sid = body.get("session_id", "")
                clips = body.get("clips", [])
                if not clips:
                    self._send_json({"ok": False, "error": "请至少勾选 1 个话题"}, status=400)
                    return
                res = SERVICE.export_selected_clips(sid, clips)
                self._send_json(res)
                return

            if path == "/api/open-folder":
                folder = Path(body.get("folder", ""))
                folder.mkdir(parents=True, exist_ok=True)
                subprocess.Popen(["explorer", str(folder)])
                self._send_json({"ok": True})
                return

            if path == "/api/glossary":
                words = body.get("words", [])
                if not isinstance(words, list):
                    words = []
                saved = save_hotwords(words)
                self._send_json({"ok": True, "words": saved, "count": len(saved)})
                return

            self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "error": str(exc)}, status=500)

    def _serve_video_range(self, sid: str) -> None:
        video_path = SERVICE._video_map.get(sid)
        if not video_path or not video_path.exists():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        # 若有 .ts/.flv 换壳后的浏览器可播 MP4，优先流式提供该文件
        if video_path.suffix.lower() != ".mp4":
            preview_mp4 = SERVICE._session_work_dir(sid) / "_preview.mp4"
            if preview_mp4.exists() and preview_mp4.stat().st_size > 100_000:
                video_path = preview_mp4

        file_size = video_path.stat().st_size
        ctype, _ = mimetypes.guess_type(str(video_path))
        ctype = ctype or "video/mp4"
        range_header = self.headers.get("Range")

        start = 0
        end = file_size - 1
        status = HTTPStatus.OK

        if range_header:
            m = re.match(r"bytes=(\d*)-(\d*)", range_header)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                if m.group(2):
                    end = min(int(m.group(2)), file_size - 1)
                status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.end_headers()

        with video_path.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(262_144, remaining))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                remaining -= len(chunk)


def run_server(open_browser: bool = True) -> None:
    cfg = load_config()
    host = cfg.get("server_host", "127.0.0.1")
    port = int(cfg.get("server_port", 8788))

    SERVICE.start_background_watcher()
    httpd = ThreadingHTTPServer((host, port), WorkbenchHandler)
    httpd.daemon_threads = True
    url = f"http://{host}:{port}"
    print("=" * 64)
    print(f"🎬 VTuber 聊天话题挑选台已启动: {url}")
    print(f"👀 自动监听录播目录: {cfg.get('watch_dir')}")
    print(f"🛡️ RTX 4060 显存保护: 占用 ≥ {cfg.get('gpu_vram_pause_percent', 50)}% 时自动暂停避让")
    print("=" * 64)
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n👋 挑选台已安全关闭。")
    finally:
        SERVICE._stop_event.set()
        SERVICE._emit_event("shutdown")
        httpd.server_close()


if __name__ == "__main__":
    import sys
    no_browser = "--no-browser" in sys.argv
    run_server(open_browser=not no_browser)
