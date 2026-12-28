"""DeepSeek 完整话题边界切分引擎（融合语音台词 + XML 弹幕高能密度 + SC 锚点）。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from src.asr_engine import format_mmss


SYSTEM_PROMPT = """你是一位 B 站顶级的虚拟主播（VTuber）资深杂谈切片 man 与内容策划。
你的核心任务：从带时间戳的【主播台词 + 弹幕高能热度 + SC留言】记录中，精准找出具有【完整起承转合】的【聊天/杂谈话题】切片！

必须严格遵守以下 6 条铁律：
1. 【只切聊天话题，坚决过滤唱歌与纯游戏】：只挑选主播聊生活故事、吐槽、暴论、读 SC/弹幕互动、整活聊天等纯说话内容！**凡是唱歌歌词、练歌、或纯打游戏报点/操作感叹的片段，一律忽略不选！**
2. 【话题完整性第一】：绝不能拦腰截断！必须把主播引入该话题的开头（读弹幕/读SC/引出故事）到包袱落地、笑声收尾或明确切入下一个话题的真正结尾完整包进来。
3. 【善用弹幕与 SC 锚点】：标有 `[🔥弹幕高能]` 的位置往往是名场面/爆笑点，必须向前追溯找到铺垫起点；标有 `[💰SC]` 的位置往往是新聊天话题的起点。
4. 【去水留精】：跳过纯念ID感谢礼物、长时间沉默、调整设备、纯重复问好等无聊水段。
5. 【合理时长与跨小时断尾检测】：每个完整聊天话题建议控制在 {min_clip_sec} 秒到 {max_clip_sec} 秒之间。**特别注意**：如果最后一个聊天话题临近本段录播末尾（最后 90 秒内）明显还没讲完就被 1 小时分段硬切断了，请仍然输出它，并把 `incomplete_at_end` 设为 `true`（等下一小时录播落盘后由系统自动拼接补齐！）；已讲完的正常话题设为 `false`。
6. 【严格 JSON 输出】：只输出合法 JSON，格式如下：
{{
  "clips": [
    {{
      "title": "吸引点击的 B 站切片标题（10~24字，带梗、不说教）",
      "start_sec": 123.5,
      "end_sec": 245.0,
      "score": 8,
      "topic_type": "杂谈/读SC/吐槽/暴论/弹幕互动/破防",
      "incomplete_at_end": false,
      "reason": "一句话说明这个聊天话题为什么好看、核心爆点在哪",
      "summary": "2~3句话概括这个完整话题的起承转合"
    }}
  ]
}}
"""


def stitch_cross_hour_topic(
    prev_segments: list[dict[str, Any]],
    prev_tail_clip: dict[str, Any],
    prev_duration: float,
    curr_segments: list[dict[str, Any]],
    curr_danmu: dict[str, Any],
    config: dict[str, Any],
) -> dict[str, Any] | None:
    """当下一小时录播落盘后，将上一段末尾被截断的话题与本段开头无缝拼接，补齐完整结束时间！"""
    api_key = (config.get("deepseek_api_key") or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if not api_key or not curr_segments:
        return None

    from openai import OpenAI

    # 取上一段最后 3 分钟台词 + 本段前 6 分钟台词（统一映射到连续时间轴）
    tail_start = max(0.0, float(prev_tail_clip.get("start_sec", max(0.0, prev_duration - 180.0))) - 10.0)
    lines: list[str] = ["=== 上一小时末尾（截断前） ==="]
    for s in prev_segments:
        if s["end"] >= tail_start:
            lines.append(f"[上段 {s['start']:.1f}s] 主播: {s['text']}")

    lines.append("=== 下一小时开头（紧接上段，时间从 0.0s 重新开始） ===")
    head_limit = 360.0
    for s in curr_segments:
        if s["start"] <= head_limit:
            lines.append(f"[下段 {s['start']:.1f}s] 主播: {s['text']}")

    prompt = (
        "你在处理虚拟主播 1 小时分段录播的【跨小时截断话题补齐】任务。\n"
        f"上一小时末尾有一个没讲完的聊天话题：《{prev_tail_clip.get('title', '')}》（起点在上段约 {prev_tail_clip.get('start_sec', 0):.1f}s）。\n"
        "请阅读下面【上段末尾 + 下段开头】的台词，精准找出这个话题在【下段】中真正讲完结束的秒数 `curr_end_sec`，并更新完整标题、评分(1-10)和起承转合摘要。\n"
        "严格输出 JSON：{\"title\": \"...\", \"prev_start_sec\": 3510.0, \"curr_end_sec\": 95.5, \"score\": 8, \"reason\": \"...\", \"summary\": \"...\"}\n\n"
        + "\n".join(lines)
    )

    client = OpenAI(
        api_key=api_key,
        base_url=config.get("deepseek_base_url", "https://api.deepseek.com"),
    )
    resp = client.chat.completions.create(
        model=config.get("deepseek_model", "deepseek-chat"),
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        temperature=0.2,
    )
    raw = resp.choices[0].message.content or "{}"
    try:
        data = json.loads(raw)
        curr_end = float(data.get("curr_end_sec", 0))
        if curr_end <= 1.0:
            return None
        return {
            "title": data.get("title") or prev_tail_clip.get("title", "跨小时完整话题"),
            "start_sec": 0.0,
            "end_sec": curr_end,
            "score": data.get("score", prev_tail_clip.get("score", 8)),
            "topic_type": "跨段补齐",
            "incomplete_at_end": False,
            "is_cross_hour": True,
            "prev_start_sec": float(data.get("prev_start_sec", prev_tail_clip.get("start_sec", tail_start))),
            "prev_end_sec": prev_duration,
            "curr_start_sec": 0.0,
            "curr_end_sec": curr_end,
            "reason": data.get("reason") or prev_tail_clip.get("reason", ""),
            "summary": data.get("summary") or prev_tail_clip.get("summary", ""),
        }
    except Exception:
        return None


def build_fused_timeline(
    segments: list[dict[str, Any]],
    danmu_data: dict[str, Any],
    start_sec: float,
    end_sec: float,
) -> str:
    """将指定时间窗内的台词、弹幕高能点、SC 按时间顺序融合为紧凑文本。"""
    events: list[tuple[float, str]] = []

    for seg in segments:
        if seg["end"] < start_sec or seg["start"] > end_sec:
            continue
        ts_str = format_mmss(seg["start"])
        events.append((seg["start"], f"[{ts_str} ({seg['start']:.1f}s)] 主播: {seg['text']}"))

    for spot in danmu_data.get("hot_spots", []):
        s = spot["start_sec"]
        if start_sec <= s <= end_sec:
            samples = " / ".join(spot.get("samples", []))
            events.append(
                (
                    s,
                    f"[{format_mmss(s)} ({s:.1f}s)] [🔥弹幕高能: 15秒内{spot['count']}条, 关键词{spot['hot_hits']}次 | 代表弹幕: {samples}]",
                )
            )

    for sc in danmu_data.get("superchats", []):
        s = sc["time_sec"]
        if start_sec <= s <= end_sec:
            events.append(
                (
                    s,
                    f"[{format_mmss(s)} ({s:.1f}s)] [💰SC ¥{sc['price']} @{sc['user']}]: {sc['text']}",
                )
            )

    events.sort(key=lambda x: x[0])
    return "\n".join(line for _, line in events)


def _merge_overlapping_clips(clips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并跨滑动窗口产生的重复/高度重叠切片，保留评分更高、边界更完整的那一个。"""
    if not clips:
        return []
    clips.sort(key=lambda c: (float(c["start_sec"]), -float(c.get("score", 0))))
    merged: list[dict[str, Any]] = []
    for clip in clips:
        st = float(clip["start_sec"])
        ed = float(clip["end_sec"])
        if ed <= st:
            continue
        if not merged:
            merged.append(clip)
            continue
        prev = merged[-1]
        p_st, p_ed = float(prev["start_sec"]), float(prev["end_sec"])
        overlap = max(0.0, min(ed, p_ed) - max(st, p_st))
        min_len = max(1.0, min(ed - st, p_ed - p_st))
        if overlap / min_len >= 0.55:
            # 高度重叠：保留得分更高者，并取更完整边界
            if float(clip.get("score", 0)) > float(prev.get("score", 0)):
                clip["start_sec"] = min(st, p_st)
                clip["end_sec"] = max(ed, p_ed)
                merged[-1] = clip
            else:
                prev["start_sec"] = min(st, p_st)
                prev["end_sec"] = max(ed, p_ed)
        else:
            merged.append(clip)
    return merged


def detect_topics(
    segments: list[dict[str, Any]],
    danmu_data: dict[str, Any],
    config: dict[str, Any],
    work_dir: Path,
) -> list[dict[str, Any]]:
    """调用 DeepSeek API 切分完整话题；若未配置 API Key，自动导出融合台词本与提示词供手动使用。"""
    if not segments:
        print("⚠️ 未识别到有效台词，跳过话题切分。")
        return []

    total_dur = max(seg["end"] for seg in segments)
    full_fused = build_fused_timeline(segments, danmu_data, 0.0, total_dur + 1.0)
    fused_path = work_dir / "融合台词与弹幕本.txt"
    fused_path.write_text(full_fused, encoding="utf-8")

    api_key = (config.get("deepseek_api_key") or os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    sys_prompt = SYSTEM_PROMPT.format(
        min_clip_sec=config.get("min_clip_sec", 25),
        max_clip_sec=config.get("max_clip_sec", 600),
    )

    if not api_key:
        prompt_out = work_dir / "待发送给DeepSeek网页版的提示词.txt"
        prompt_out.write_text(
            f"=== 系统指令 ===\n{sys_prompt}\n\n=== 直播背景 ===\n{config.get('streamer_context', '')}\n\n=== 融合台词与弹幕 ===\n{full_fused}",
            encoding="utf-8",
        )
        print("ℹ️ 未检测到 deepseek_api_key：已为你导出【融合台词与弹幕本.txt】和【待发送给DeepSeek网页版的提示词.txt】。")
        print("   👉 填入 config.json 的 deepseek_api_key 后重新运行，即可全自动切分并出片！")
        return []

    from openai import OpenAI

    client = OpenAI(
        api_key=api_key,
        base_url=config.get("deepseek_base_url", "https://api.deepseek.com"),
    )
    model = config.get("deepseek_model", "deepseek-chat")

    win_sec = float(config.get("window_minutes", 20)) * 60.0
    ov_sec = float(config.get("overlap_minutes", 2)) * 60.0
    step_sec = max(60.0, win_sec - ov_sec)

    all_clips: list[dict[str, Any]] = []
    cur = 0.0
    win_idx = 1
    while cur < total_dur:
        w_end = min(total_dur + 1.0, cur + win_sec)
        chunk_text = build_fused_timeline(segments, danmu_data, cur, w_end)
        if chunk_text.strip():
            print(f"🧠 DeepSeek 正在分析第 {win_idx} 窗口 ({format_mmss(cur)} ~ {format_mmss(w_end)})...")
            user_msg = (
                f"直播背景：{config.get('streamer_context', '')}\n"
                f"本段录播时间窗：{cur:.1f}s ~ {w_end:.1f}s（{format_mmss(cur)} ~ {format_mmss(w_end)}）。\n"
                f"请严格按 JSON 格式返回这段时间里所有完整、值得切片的话题：\n\n{chunk_text}"
            )
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": user_msg},
                ],
                response_format={"type": "json_object"},
                temperature=0.3,
            )
            raw = resp.choices[0].message.content or "{}"
            try:
                parsed = json.loads(raw)
                clips = parsed.get("clips", [])
                if isinstance(clips, list):
                    all_clips.extend(clips)
            except json.JSONDecodeError:
                print(f"⚠️ 第 {win_idx} 窗口 JSON 解析失败，已跳过。")
        if w_end >= total_dur:
            break
        cur += step_sec
        win_idx += 1

    merged = _merge_overlapping_clips(all_clips)
    topics_path = work_dir / "topics.json"
    topics_path.write_text(json.dumps({"clips": merged}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"🎯 话题分析完成：共发现 {len(merged)} 个完整话题，已保存 {topics_path.name}")
    return merged
