"""本地 RTX 4060 FunASR 语音转字幕引擎（中文 + 二次元梗高精度，带毫秒级句子时间戳）。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any


def format_srt_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    ms_total = int(round(seconds * 1000))
    hours = ms_total // 3_600_000
    minutes = (ms_total % 3_600_000) // 60_000
    secs = (ms_total % 60_000) // 1000
    ms = ms_total % 1000
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def format_mmss(seconds: float) -> str:
    seconds = max(0.0, seconds)
    total = int(seconds)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def extract_audio_wav(video_path: Path, wav_path: Path) -> None:
    """用 ffmpeg 极速抽取 16kHz 单声道 WAV 供 FunASR 使用。"""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(video_path),
        "-vn",
        "-acodec",
        "pcm_s16le",
        "-ar",
        "16000",
        "-ac",
        "1",
        str(wav_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg 抽音失败: {proc.stderr[-400:]}")


def _split_into_sentences(text: str, timestamps: list[list[int]]) -> list[dict[str, Any]]:
    """结合 FunASR 输出的标点文本和字级时间戳，切分成自然句子。"""
    if not text:
        return []
    punct_breaks = set("。！？!?；;\n")
    soft_breaks = set("，,、")

    # FunASR timestamp 对应去掉标点后的字/词序列
    clean_chars = [ch for ch in text if not ch.isspace()]
    if not timestamps:
        return [{"start": 0.0, "end": 0.0, "text": text.strip()}]

    segments: list[dict[str, Any]] = []
    ts_idx = 0
    ts_len = len(timestamps)
    buf_chars: list[str] = []
    seg_start_ms: int | None = None
    seg_end_ms: int = 0

    def flush_segment() -> None:
        nonlocal buf_chars, seg_start_ms, seg_end_ms
        content = "".join(buf_chars).strip()
        if content and seg_start_ms is not None:
            segments.append(
                {
                    "start": round(seg_start_ms / 1000.0, 3),
                    "end": round(max(seg_end_ms, seg_start_ms + 100) / 1000.0, 3),
                    "text": content,
                }
            )
        buf_chars = []
        seg_start_ms = None

    all_punct = punct_breaks | soft_breaks | set("：:（）()《》“”\"'—-…·~～")
    for ch in clean_chars:
        buf_chars.append(ch)
        is_p = ch in all_punct
        if not is_p and ts_idx < ts_len:
            st, ed = timestamps[ts_idx][0], timestamps[ts_idx][1]
            if seg_start_ms is None:
                seg_start_ms = st
            seg_end_ms = ed
            ts_idx += 1

        # 句末强标点立刻切分；长句在软标点处超过 26 字也切分，便于字幕阅读
        if ch in punct_breaks:
            flush_segment()
        elif ch in soft_breaks and len(buf_chars) >= 26:
            flush_segment()

    flush_segment()
    return segments


class FunASRTranscriber:
    """单例缓存 FunASR 模型，批量监听多段录播时无需重复加载到 4060 显存。"""

    def __init__(self, device: str = "cuda:0") -> None:
        self.device = device
        self._model = None

    def _ensure_loaded(self) -> None:
        if self._model is not None:
            return
        import torch
        from funasr import AutoModel

        use_device = self.device if (self.device.startswith("cuda") and torch.cuda.is_available()) else "cpu"
        print(f"⚡ 正在加载 FunASR (paraformer-zh + VAD + 标点) 到 {use_device}...")
        try:
            self._model = AutoModel(
                model="paraformer-zh",
                vad_model="fsmn-vad",
                punc_model="ct-punc",
                device=use_device,
                disable_update=True,
            )
        except Exception as exc:
            print(f"⚠️ 标点模型 ct-punc 加载失败 ({exc})，自动降级为 paraformer-zh + fsmn-vad 模式运行...")
            self._model = AutoModel(
                model="paraformer-zh",
                vad_model="fsmn-vad",
                device=use_device,
                disable_update=True,
            )

    def unload(self) -> None:
        """识别完毕立刻释放 4060 显存，防止长时间占用影响用户打游戏或其它任务。"""
        if self._model is not None:
            self._model = None
            import gc
            gc.collect()
            try:
                import torch
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
            except Exception:
                pass
            print("🧹 已释放 FunASR 模型显存（当前显存归零）。")

    def transcribe(
        self,
        video_path: Path,
        work_dir: Path,
        batch_size_s: int = 300,
        force: bool = False,
        release_after: bool = True,
    ) -> list[dict[str, Any]]:
        """对单个视频做语音识别，自动落盘 transcript.json 与 full.srt（二次运行直接复用缓存）。"""
        cache_json = work_dir / "transcript.json"
        full_srt = work_dir / "full.srt"
        if cache_json.exists() and not force:
            print(f"♻️ 检测到已有字幕缓存，跳过识别: {cache_json.name}")
            return json.loads(cache_json.read_text(encoding="utf-8"))

        work_dir.mkdir(parents=True, exist_ok=True)
        wav_path = work_dir / "_temp_16k.wav"
        print(f"🎵 正在抽取 16kHz 音频: {video_path.name}")
        extract_audio_wav(video_path, wav_path)

        self._ensure_loaded()
        from src.glossary import get_hotwords_string, load_hotwords

        hotwords = load_hotwords()
        hotword_str = get_hotwords_string(hotwords)
        print("🎙️ 正在使用 RTX 4060 运行 FunASR 语音识别..." + (f"（已注入 {len(hotwords)} 个优先听写词）" if hotwords else ""))
        try:
            gen_kwargs: dict[str, Any] = {
                "input": str(wav_path),
                "batch_size_s": batch_size_s,
                "sentence_timestamp": True,
            }
            if hotword_str:
                gen_kwargs["hotword"] = hotword_str
            res = self._model.generate(**gen_kwargs)
        finally:
            if wav_path.exists():
                wav_path.unlink(missing_ok=True)
            if release_after:
                self.unload()

        segments: list[dict[str, Any]] = []
        for item in res or []:
            # FunASR sentence_timestamp=True 时优先返回 sentence_info
            sent_info = item.get("sentence_info")
            if sent_info:
                for s in sent_info:
                    txt = (s.get("text") or "").strip()
                    if not txt:
                        continue
                    segments.append(
                        {
                            "start": round(float(s.get("start", 0)) / 1000.0, 3),
                            "end": round(float(s.get("end", 0)) / 1000.0, 3),
                            "text": txt,
                        }
                    )
            else:
                txt = (item.get("text") or "").strip()
                ts = item.get("timestamp") or []
                segments.extend(_split_into_sentences(txt, ts))

        segments.sort(key=lambda x: x["start"])
        cache_json.write_text(json.dumps(segments, ensure_ascii=False, indent=2), encoding="utf-8")
        write_srt(segments, full_srt)
        print(f"✅ 识别完成：共 {len(segments)} 句台词，已保存 {full_srt.name}")
        return segments


def clean_srt_punctuation(text: str) -> str:
    """B 站切片字幕极简标点清洗：去掉大部分标点（句号/逗号/感叹号/顿号等），只保留问号 ？ / ?。"""
    import re
    if not text:
        return ""
    # 句中常见停顿与句末标点转为空格（再统一压缩并去掉首尾空格），防止两句粘连
    s = re.sub(r"[，,、；;：:。\.！!…~～—\-]+", " ", text)
    # 去掉引号、括号、书名号等包裹符，只保留中英文问号 ？/?
    s = re.sub(r"[“”\"'‘’《》【】\[\]（）()]+", "", s)
    # 合并多余空格并去掉首尾空格，问号前不留多余空格
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"\s+([？?]+)", r"\1", s)
    return s


def write_srt(segments: list[dict[str, Any]], srt_path: Path, offset_sec: float = 0.0, keep_only_question: bool = True) -> None:
    """将句子列表写入标准 SRT 字幕文件（默认只保留问号，时间归零直接拖进剪映完美对齐！）。"""
    lines: list[str] = []
    idx = 1
    for seg in segments:
        st = max(0.0, seg["start"] - offset_sec)
        ed = max(st + 0.1, seg["end"] - offset_sec)
        text = (seg.get("text") or "").strip()
        if keep_only_question:
            text = clean_srt_punctuation(text)
        if not text:
            continue
        lines.append(f"{idx}\n{format_srt_time(st)} --> {format_srt_time(ed)}\n{text}\n")
        idx += 1
    srt_path.write_text("\n".join(lines), encoding="utf-8")
