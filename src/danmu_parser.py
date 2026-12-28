"""解析 biliLive-tools / BililiveRecorder 录制的 B 站 XML 弹幕与 SC 文件。"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path
from typing import Any


def parse_danmu_xml(
    xml_path: Path,
    hot_keywords: list[str],
    bucket_sec: int = 15,
) -> dict[str, Any]:
    """解析 XML 弹幕，返回：
    - buckets: 按 bucket_sec 分桶的弹幕计数与高能代表词
    - hot_spots: 显著高能时间段列表
    - superchats: SC 醒目留言列表（往往是主播开启新话题的绝佳锚点！）
    """
    result: dict[str, Any] = {
        "total_danmu": 0,
        "total_sc": 0,
        "bucket_sec": bucket_sec,
        "buckets": {},
        "hot_spots": [],
        "superchats": [],
    }
    if not xml_path.exists():
        return result

    try:
        tree = ET.parse(xml_path)
        root = tree.getroot()
    except ET.ParseError:
        # 某些中断录播的 XML 末尾可能缺闭合标签，尝试宽松包裹修复
        raw = xml_path.read_text(encoding="utf-8", errors="ignore")
        if "</i>" not in raw:
            raw = raw + "\n</i>"
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            return result

    bucket_counts: dict[int, int] = defaultdict(int)
    bucket_hot_hits: dict[int, int] = defaultdict(int)
    bucket_samples: dict[int, list[str]] = defaultdict(list)

    for elem in root:
        tag = elem.tag.lower()
        if tag == "d":
            p_attr = elem.attrib.get("p", "")
            text = (elem.text or "").strip()
            if not p_attr or not text:
                continue
            try:
                ts = float(p_attr.split(",")[0])
            except (ValueError, IndexError):
                continue
            if ts < 0:
                continue
            b_idx = int(ts // bucket_sec)
            bucket_counts[b_idx] += 1
            result["total_danmu"] += 1
            if any(kw.lower() in text.lower() for kw in hot_keywords):
                bucket_hot_hits[b_idx] += 1
                if len(bucket_samples[b_idx]) < 5:
                    bucket_samples[b_idx].append(text[:30])
            elif len(bucket_samples[b_idx]) < 3:
                bucket_samples[b_idx].append(text[:30])

        elif tag == "sc":
            ts_raw = elem.attrib.get("ts") or elem.attrib.get("timestamp") or "0"
            try:
                ts = float(ts_raw)
            except ValueError:
                ts = 0.0
            price = elem.attrib.get("price", "")
            user = elem.attrib.get("user", "观众")
            text = (elem.text or "").strip()
            if text:
                result["total_sc"] += 1
                result["superchats"].append(
                    {
                        "time_sec": round(ts, 1),
                        "user": user,
                        "price": price,
                        "text": text[:120],
                    }
                )

    if not bucket_counts:
        return result

    avg_density = sum(bucket_counts.values()) / max(len(bucket_counts), 1)
    # 超过平均密度 1.8 倍且至少有 6 条弹幕的桶视为高能点
    threshold = max(avg_density * 1.8, 6.0)

    for b_idx, count in sorted(bucket_counts.items()):
        hot_hits = bucket_hot_hits[b_idx]
        start_s = b_idx * bucket_sec
        end_s = start_s + bucket_sec
        result["buckets"][b_idx] = {
            "start_sec": start_s,
            "end_sec": end_s,
            "count": count,
            "hot_hits": hot_hits,
            "samples": bucket_samples[b_idx],
        }
        if count >= threshold or hot_hits >= max(avg_density * 0.8, 4):
            result["hot_spots"].append(
                {
                    "start_sec": start_s,
                    "end_sec": end_s,
                    "count": count,
                    "hot_hits": hot_hits,
                    "samples": bucket_samples[b_idx][:4],
                }
            )

    result["superchats"].sort(key=lambda x: x["time_sec"])
    return result


def find_matching_xml(video_path: Path) -> Path | None:
    """自动寻找与录播视频同名的 XML 弹幕文件。"""
    direct = video_path.with_suffix(".xml")
    if direct.exists():
        return direct
    # biliLive-tools 某些转封装场景可能留有原前缀
    for cand in video_path.parent.glob(f"{video_path.stem}*.xml"):
        return cand
    return None
