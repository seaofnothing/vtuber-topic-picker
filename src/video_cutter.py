"""ffmpeg 无损秒切粗剪 + 时间归零 SRT 独立字幕导出器（直接拖进剪映精加工）。"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from src.asr_engine import format_mmss, write_srt


def _sanitize_filename(name: str, max_len: int = 36) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", name).strip(" ._")
    return (cleaned or "未命名切片")[:max_len]


def cut_video_clip(
    video_path: Path,
    out_mp4: Path,
    start_sec: float,
    end_sec: float,
    precise: bool = False,
) -> None:
    """剪切单个视频片段：默认 -c copy 极速无损秒切；precise=True 则精准重编码。"""
    duration = max(1.0, end_sec - start_sec)
    if not precise:
        cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            f"{start_sec:.3f}",
            "-i",
            str(video_path),
            "-t",
            f"{duration:.3f}",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            str(out_mp4),
        ]
    else:
        cmd = [
            "ffmpeg",
            "-y",
            "-ss",
            f"{start_sec:.3f}",
            "-i",
            str(video_path),
            "-t",
            f"{duration:.3f}",
            "-c:v",
            "libx264",
            "-preset",
            "fast",
            "-crf",
            "20",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            str(out_mp4),
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 切片失败 ({out_mp4.name}): {proc.stderr[-300:]}")


def cut_and_concat_cross_hour(
    prev_video: Path,
    prev_start: float,
    prev_end: float,
    curr_video: Path,
    curr_start: float,
    curr_end: float,
    out_mp4: Path,
    precise: bool = False,
) -> float:
    """无损切下【上一段末尾】+【下一段开头】并无缝 concat 拼接成 1 条完整 MP4，返回上段实际切出时长用于对齐字幕。"""
    tmp_dir = out_mp4.parent / "_tmp_stitch"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    part1 = tmp_dir / "part1.mp4"
    part2 = tmp_dir / "part2.mp4"
    list_txt = tmp_dir / "concat.txt"

    try:
        cut_video_clip(prev_video, part1, prev_start, prev_end, precise=precise)
        cut_video_clip(curr_video, part2, curr_start, curr_end, precise=precise)
        p1_abs = part1.resolve().as_posix().replace("'", "'\\''")
        p2_abs = part2.resolve().as_posix().replace("'", "'\\''")
        list_txt.write_text(
            f"file '{p1_abs}'\nfile '{p2_abs}'\n",
            encoding="utf-8",
        )
        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_txt),
            "-c",
            "copy",
            str(out_mp4),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg 跨段拼接失败: {proc.stderr[-300:]}")

        # 精确探测 part1 实际时长，确保 part2 的字幕无缝接在 part1 后面不偏移
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(part1),
            ],
            capture_output=True,
            text=True,
        )
        part1_dur = float(probe.stdout.strip()) if (probe.returncode == 0 and probe.stdout.strip()) else max(0.0, prev_end - prev_start)
        return part1_dur
    finally:
        for p in (part1, part2, list_txt):
            p.unlink(missing_ok=True)
        try:
            tmp_dir.rmdir()
        except OSError:
            pass


def export_clips_and_report(
    video_path: Path,
    segments: list[dict[str, Any]],
    clips: list[dict[str, Any]],
    danmu_data: dict[str, Any],
    config: dict[str, Any],
    work_dir: Path,
) -> Path:
    """按评分筛选并导出【无损粗剪 MP4 + 时间归零 SRT 字幕 + 00-本场切片总览.md】。"""
    pad_before = float(config.get("pad_before_sec", 2.0))
    pad_after = float(config.get("pad_after_sec", 2.0))
    min_score = float(config.get("min_score", 6))
    precise = bool(config.get("precise_cut", False))

    clips_dir = work_dir / "粗剪切片_拖进剪映"
    clips_dir.mkdir(parents=True, exist_ok=True)

    rows: list[str] = []
    exported_count = 0

    for idx, clip in enumerate(clips, start=1):
        score = float(clip.get("score", 0))
        raw_start = max(0.0, float(clip["start_sec"]))
        raw_end = max(raw_start + 1.0, float(clip["end_sec"]))
        cut_start = max(0.0, raw_start - pad_before)
        cut_end = raw_end + pad_after
        dur = cut_end - cut_start
        title = str(clip.get("title") or f"话题{idx}")
        topic_type = str(clip.get("topic_type") or "杂谈")
        reason = str(clip.get("reason") or "")
        summary = str(clip.get("summary") or "")

        exported_flag = "跳过(低于阈值)"
        if score >= min_score:
            safe_title = _sanitize_filename(title)
            stem = f"{idx:02d}_[{int(score)}分]_{safe_title}"
            out_mp4 = clips_dir / f"{stem}.mp4"
            out_srt = clips_dir / f"{stem}.srt"

            print(f"✂️ 正在粗剪 {stem} ({format_mmss(cut_start)} -> {format_mmss(cut_end)}, {dur:.0f}s)...")
            cut_video_clip(video_path, out_mp4, cut_start, cut_end, precise=precise)

            # 抽取该时间段内的台词，并按 cut_start 归零时间戳，拖进剪映完美同步！
            clip_segs = [
                seg for seg in segments if seg["end"] >= cut_start and seg["start"] <= cut_end
            ]
            write_srt(clip_segs, out_srt, offset_sec=cut_start)
            exported_count += 1
            exported_flag = f"✅ `{stem}.mp4` + `.srt`"

        rows.append(
            f"| {idx:02d} | **{score:g}** | {topic_type} | **{title}** | `{format_mmss(cut_start)} ~ {format_mmss(cut_end)}` ({dur:.0f}s) | {reason} | {exported_flag} |"
        )

    report_md = work_dir / "00-本场切片总览.md"
    md_lines = [
        f"# 🎬 本场录播 AI 切片总览：{video_path.name}",
        "",
        f"- **原始录播**：`{video_path}`",
        f"- **弹幕统计**：普通弹幕 `{danmu_data.get('total_danmu', 0)}` 条｜SC `{danmu_data.get('total_sc', 0)}` 条｜高能点 `{len(danmu_data.get('hot_spots', []))}` 处",
        f"- **切分结果**：共发现 `{len(clips)}` 个完整话题，已自动粗剪 `{exported_count}` 条（阈值 ≥ `{min_score:g}` 分，前后各留 `{pad_before:g}s / {pad_after:g}s` 缓冲）",
        f"- **剪映精加工用法**：直接把 `粗剪切片_拖进剪映/` 里的同名 **`.mp4` 和 `.srt`** 一起拖进剪映时间轴，字幕已自动归零对齐！",
        "",
        "---",
        "",
        "| # | 评分 | 类型 | 推荐切片标题 | 起止时间（含缓冲） | 爆点理由 | 导出文件 |",
        "| :---: | :---: | :---: | :--- | :---: | :--- | :--- |",
        *rows,
        "",
        "---",
        "",
        "## 📝 各话题完整梗概",
    ]
    for idx, clip in enumerate(clips, start=1):
        md_lines.append(
            f"### {idx:02d}. [{clip.get('score', 0)}分] {clip.get('title', '')}（`{format_mmss(float(clip['start_sec']))} ~ {format_mmss(float(clip['end_sec']))}`）"
        )
        md_lines.append(f"- **梗点**：{clip.get('reason', '')}")
        md_lines.append(f"- **完整起承转合**：{clip.get('summary', '')}\n")

    report_md.write_text("\n".join(md_lines), encoding="utf-8")
    print(f"📋 切片总览已生成: {report_md}")
    return report_md
