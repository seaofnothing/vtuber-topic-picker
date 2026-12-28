"""VTuber 虚拟主播 AI 完整话题自动切片神器（4060 FunASR + XML弹幕融合 + DeepSeek + ffmpeg无损粗剪）。

用法：
1. 处理单个录播文件：
   python main.py --video "./recordings/某场录播.mp4"
2. 自动监听 biliLive-tools 录播文件夹（录完 1 小时自动落盘后全自动开切）：
   python main.py --watch
3. 如果手动修改了 topics.json 或用网页版 DeepSeek 得到了 JSON，直接按 JSON 粗剪：
   python main.py --video "某场录播.mp4" --cut-from-json "topics.json"
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from src.asr_engine import FunASRTranscriber
from src.danmu_parser import find_matching_xml, parse_danmu_xml
from src.topic_finder import detect_topics
from src.video_cutter import export_clips_and_report

BASE_DIR = Path(__file__).resolve().parent
VIDEO_EXTS = {".mp4", ".flv", ".mkv", ".ts", ".mov"}


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        example_path = BASE_DIR / "config.example.json"
        if example_path.exists():
            config_path.write_text(example_path.read_text(encoding="utf-8"), encoding="utf-8")
            print(f"🆕 首次运行已自动创建 {config_path.name}（请填入 deepseek_api_key 与录播目录）")
    return json.loads(config_path.read_text(encoding="utf-8"))


def wait_until_file_stable(file_path: Path, check_interval: float = 5.0, stable_checks: int = 3) -> bool:
    """等待 biliLive-tools 录完并释放文件（连续 15 秒大小不变且可读，避免抢占正在录制的分段！）。"""
    last_size = -1
    stable = 0
    while stable < stable_checks:
        if not file_path.exists():
            return False
        size = file_path.stat().st_size
        if size > 0 and size == last_size:
            stable += 1
        else:
            stable = 0
            last_size = size
        if stable < stable_checks:
            time.sleep(check_interval)
    return True


def process_one_video(
    video_path: Path,
    config: dict[str, Any],
    transcriber: FunASRTranscriber,
    cut_from_json: Path | None = None,
    force_asr: bool = False,
) -> Path:
    video_path = video_path.resolve()
    if not video_path.exists():
        raise FileNotFoundError(f"找不到视频文件: {video_path}")

    out_root = Path(config.get("output_dir") or (BASE_DIR / "output"))
    work_dir = out_root / video_path.stem
    work_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 68)
    print(f"🎬 开始处理录播: {video_path.name}")
    print(f"📁 输出目录: {work_dir}")
    print("=" * 68)

    # 1. 解析同名 XML 弹幕与 SC
    xml_path = find_matching_xml(video_path)
    if xml_path:
        print(f"💬 找到同名弹幕文件: {xml_path.name}")
        danmu_data = parse_danmu_xml(xml_path, config.get("hot_keywords", []))
        print(
            f"   统计: 普通弹幕 {danmu_data['total_danmu']} 条 | SC {danmu_data['total_sc']} 条 | 高能点 {len(danmu_data['hot_spots'])} 处"
        )
    else:
        print("ℹ️ 未找到同名 .xml 弹幕文件，将纯按主播台词进行完整话题切分。")
        danmu_data = {"total_danmu": 0, "total_sc": 0, "hot_spots": [], "superchats": []}

    # 2. 本地 RTX 4060 FunASR 抽毫秒级台词
    segments = transcriber.transcribe(
        video_path=video_path,
        work_dir=work_dir,
        batch_size_s=int(config.get("asr_batch_size_s", 300)),
        force=force_asr,
    )

    # 3. DeepSeek 完整话题边界识别（或直接读取用户提供的 topics.json）
    if cut_from_json and cut_from_json.exists():
        print(f"📄 使用指定的话题 JSON 直接粗剪: {cut_from_json}")
        parsed = json.loads(cut_from_json.read_text(encoding="utf-8"))
        clips = parsed.get("clips", parsed) if isinstance(parsed, dict) else parsed
    else:
        clips = detect_topics(segments, danmu_data, config, work_dir)

    # 4. ffmpeg 无损秒切 + 归零 SRT + 切片总览报告
    if clips:
        export_clips_and_report(video_path, segments, clips, danmu_data, config, work_dir)
    else:
        print("⏸️ 尚未拿到话题列表，本次仅完成字幕与弹幕融合本导出。")

    # 写入已完成标记，供监听模式避免重复处理
    (work_dir / ".done").write_text(str(video_path), encoding="utf-8")
    print(f"🎉 全部处理完成！产物位置: {work_dir}\n")
    return work_dir


def run_watch_mode(config: dict[str, Any], transcriber: FunASRTranscriber) -> None:
    watch_dir = Path(config.get("watch_dir") or (BASE_DIR / "recordings"))
    if not watch_dir.is_absolute():
        watch_dir = (BASE_DIR / watch_dir).resolve()
    out_root = Path(config.get("output_dir") or (BASE_DIR / "output"))
    watch_dir.mkdir(parents=True, exist_ok=True)
    out_root.mkdir(parents=True, exist_ok=True)

    print("=" * 68)
    print(f"👀 全自动录播监听已启动！盯紧目录: {watch_dir}")
    print(f"📦 切片产出目录: {out_root}")
    print("💡 biliLive-tools 每录完一段（1小时落盘后），会自动触发 4060 抽字幕 + DeepSeek 切话题 + 粗剪！")
    print("   按 Ctrl + C 可随时停止监听。")
    print("=" * 68)

    seen_processed: set[str] = set()
    # 启动时记录已处理过的目录
    for done_flag in out_root.glob("*/.done"):
        seen_processed.add(done_flag.parent.name)

    try:
        while True:
            for file_path in sorted(watch_dir.rglob("*")):
                if not file_path.is_file():
                    continue
                if file_path.suffix.lower() not in VIDEO_EXTS:
                    continue
                if file_path.stem in seen_processed:
                    continue
                if (out_root / file_path.stem / ".done").exists():
                    seen_processed.add(file_path.stem)
                    continue
                # 忽略极小的临时/损坏文件（< 1MB）
                if file_path.stat().st_size < 1_000_000:
                    continue

                print(f"🆕 发现新录播文件: {file_path.name}，等待写入稳定（15秒）...")
                if wait_until_file_stable(file_path, check_interval=5.0, stable_checks=3):
                    try:
                        process_one_video(file_path, config, transcriber)
                        seen_processed.add(file_path.stem)
                    except Exception as exc:
                        print(f"❌ 处理 {file_path.name} 时出错: {exc}")
            time.sleep(10)
    except KeyboardInterrupt:
        print("\n👋 已停止录播监听。")


def main() -> None:
    parser = argparse.ArgumentParser(description="VTuber 虚拟主播 AI 完整话题自动切片工具")
    parser.add_argument("--config", type=Path, default=BASE_DIR / "config.json", help="配置文件路径")
    parser.add_argument("--video", type=Path, default=None, help="单个录播视频路径")
    parser.add_argument("--watch", action="store_true", help="开启录播文件夹全自动监听模式")
    parser.add_argument("--cut-from-json", type=Path, default=None, help="直接用已有 topics.json 粗剪")
    parser.add_argument("--force-asr", action="store_true", help="忽略字幕缓存强制重跑 FunASR")
    args = parser.parse_args()

    config = load_config(args.config)
    transcriber = FunASRTranscriber(device=config.get("asr_device", "cuda:0"))

    if args.video:
        process_one_video(
            video_path=args.video,
            config=config,
            transcriber=transcriber,
            cut_from_json=args.cut_from_json,
            force_asr=args.force_asr,
        )
    elif args.watch:
        run_watch_mode(config, transcriber)
    else:
        print("请拖入一个录播视频到【一键处理单个录播.bat】，或直接双击【开启全自动监听录播.bat】！")
        sys.exit(0)


if __name__ == "__main__":
    main()
