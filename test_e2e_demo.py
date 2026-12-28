"""端到端自检脚本：造一段 25 秒模拟虚拟主播中文录播 + XML弹幕，真跑 4060 FunASR + 弹幕融合 + ffmpeg无损粗剪 + 归零SRT。"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import edge_tts

BASE_DIR = Path(__file__).resolve().parent
DEMO_DIR = BASE_DIR / "_demo_test"
DEMO_DIR.mkdir(parents=True, exist_ok=True)

SCRIPT_TEXT = (
    "哈喽大家好呀，今天先跟大家吐槽一个特别离谱的事。"
    "我中午点了一份特辣麻辣烫，结果商家给我发成了一碗纯白开水加青菜，我打开盒子当场就懵了，哈哈哈哈真的笑死我了。"
    "好，这个外卖话题先翻篇。哎谢谢老板发来的五十块醒目留言！老板问我昨晚打游戏是不是又破防了？"
    "哼，谁破防了，我那是战略性下播好不好！明明是队友不跟团，气得我差点把键盘拍碎，下次一定要把分打回来！"
)

DEMO_XML = """<?xml version="1.0" encoding="utf-8"?>
<i>
  <d p="3.2,1,25,16777215,1700000000,0,abc,0">哈哈哈哈真的假的</d>
  <d p="5.1,1,25,16777215,1700000000,0,abc,0">草，纯白开水麻辣烫</d>
  <d p="6.0,1,25,16777215,1700000000,0,abc,0">笑死我了这也太离谱了</d>
  <d p="6.5,1,25,16777215,1700000000,0,abc,0">哈哈哈哈哈哈</d>
  <d p="7.2,1,25,16777215,1700000000,0,abc,0">？？？商家在整活</d>
  <d p="8.0,1,25,16777215,1700000000,0,abc,0">草草草</d>
  <sc ts="14.0" price="50" user="热心舰长">主播昨晚打游戏是不是又破防下播了？</sc>
  <d p="18.5,1,25,16777215,1700000000,0,abc,0">急了急了</d>
  <d p="19.1,1,25,16777215,1700000000,0,abc,0">破防啦哈哈哈哈</d>
  <d p="20.0,1,25,16777215,1700000000,0,abc,0">经典甩锅队友666</d>
  <d p="20.8,1,25,16777215,1700000000,0,abc,0">草，战略性下播</d>
  <d p="21.5,1,25,16777215,1700000000,0,abc,0">绷不住了</d>
  <d p="22.0,1,25,16777215,1700000000,0,abc,0">典</d>
</i>
"""


async def make_demo_audio(mp3_path: Path) -> None:
    comm = edge_tts.Communicate(SCRIPT_TEXT, voice="zh-CN-XiaoyiNeural")
    await comm.save(str(mp3_path))


def main() -> None:
    mp3_path = DEMO_DIR / "demo_voice.mp3"
    mp4_path = DEMO_DIR / "demo_live.mp4"
    xml_path = DEMO_DIR / "demo_live.xml"
    topics_json = DEMO_DIR / "mock_topics.json"

    print("1️⃣ 正在合成模拟虚拟主播中文测试录播 + XML 弹幕...")
    asyncio.run(make_demo_audio(mp3_path))
    xml_path.write_text(DEMO_XML, encoding="utf-8")

    # 合成带真实画面的 720p MP4 测试视频
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", "color=c=#1e1b2e:s=1280x720:r=30",
        "-i", str(mp3_path),
        "-shortest",
        "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "aac", "-b:a", "128k",
        str(mp4_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)

    # 写一份模拟 DeepSeek 返回的完整话题 JSON（覆盖两段完整话题）
    mock_topics = {
        "clips": [
            {
                "title": "点特辣麻辣烫收到纯白开水，主播当场笑懵",
                "start_sec": 0.0,
                "end_sec": 13.5,
                "score": 8,
                "topic_type": "杂谈",
                "reason": "离谱外卖反差拉满，弹幕刷屏草和哈哈",
                "summary": "主播吐槽中午点特辣麻辣烫却收到白开水加青菜，现场笑到失控。"
            },
            {
                "title": "读舰长SC被问破防，经典甩锅队友战略性下播",
                "start_sec": 14.0,
                "end_sec": 27.0,
                "score": 9,
                "topic_type": "破防",
                "reason": "SC精准开团，主播嘴硬甩锅引发弹幕刷屏急了",
                "summary": "舰长SC发问昨晚是否破防，主播死鸭子嘴硬称战略性下播并甩锅队友。"
            }
        ]
    }
    topics_json.write_text(json.dumps(mock_topics, ensure_ascii=False, indent=2), encoding="utf-8")

    # 2️⃣ 跑真实主流程：4060 FunASR 抽字幕 + XML 弹幕融合 + 无损粗剪 + 归零 SRT
    print("2️⃣ 正在运行真实主流程（RTX 4060 FunASR 首次会自动下载模型并推理）...")
    test_cfg = json.loads((BASE_DIR / "config.json").read_text(encoding="utf-8"))
    test_cfg["output_dir"] = str(DEMO_DIR / "output")
    test_cfg["pad_before_sec"] = 0.5
    test_cfg["pad_after_sec"] = 0.5
    test_cfg_path = DEMO_DIR / "test_config.json"
    test_cfg_path.write_text(json.dumps(test_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    py_exe = BASE_DIR / ".venv" / "Scripts" / "python.exe"
    subprocess.run(
        [
            str(py_exe), str(BASE_DIR / "main.py"),
            "--config", str(test_cfg_path),
            "--video", str(mp4_path),
            "--cut-from-json", str(topics_json),
            "--force-asr",
        ],
        check=True,
    )

    out_dir = DEMO_DIR / "output" / "demo_live"
    print("\n✅ 端到端实跑验收产物：")
    for p in sorted(out_dir.rglob("*")):
        if p.is_file():
            print(f"   - {p.relative_to(out_dir)} ({p.stat().st_size} bytes)")
    print("\n--- 识别出的完整字幕 full.srt 预览 ---")
    print((out_dir / "full.srt").read_text(encoding="utf-8"))
    print("--- 切片 2 时间归零后的独立 SRT 预览 ---")
    srt2 = next((out_dir / "粗剪切片_拖进剪映").glob("02_*.srt"))
    print(srt2.read_text(encoding="utf-8"))


if __name__ == "__main__":
    main()
