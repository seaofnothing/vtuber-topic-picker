# 🎬 VTuber 聊天话题挑选台 (`vtuber-topic-picker`)

> **免重看 1 小时录播，只切纯聊天杂谈话题。**
> 专为 B 站 `biliLive-tools` / 录播姬用户打造的本地切片辅助工作台：自动识别台词、融合弹幕与 SC 密度、筛出完整聊天话题时间轴，**勾选即 2 秒无损导出 `.mp4` + 时间归零 `.srt`，直接拖进剪映精修。**

![VTuber 聊天话题挑选台演示预览](docs/demo_preview.gif)

---

## ✨ 解决什么痛点？

| 传统手搓切片 | VTuber 聊天话题挑选台 |
| :--- | :--- |
| 倍速重看 1–2 小时找笑点 | **本地 4060 约 70 秒出完整话题菜单**（含梗概、评分、时长徽章） |
| 唱歌、游戏、闲聊全混在一起 | **提示词专挑纯聊天/杂谈/读 SC**，自动跳过唱歌与纯游戏操作 |
| 切下来丢开头、吞尾巴、还要重对字幕 | **前后默认留 10 秒缓冲 + 2 秒无损粗剪 + 自动时间归零 `.srt`** |
| 挂后台跑模型卡死游戏 | **显存 ≥ 50% 自动暂停避让**，算完立刻清零显存 |
| 一场录播花几十块订阅费 | **BYOK 自带 Key，约 ¥0.07–0.10 / 小时** |

> 🎥 完整 30 秒带配音宣传视频：[`docs/demo_30s.mp4`](docs/demo_30s.mp4)  
> 📖 **不会敲代码？直接看保姆级教程：[`docs/小白零基础上手教程.md`](docs/小白零基础上手教程.md)**

---

## 🖼️ 真实界面预览（内置示例录播）

| 话题菜单 + 台词同步高亮 | 勾选导出 + 归零字幕 | 优先听写词库（只填正确词） |
| :---: | :---: | :---: |
| ![工作台总览](docs/ui_overview.png) | ![勾选导出](docs/ui_selected.png) | ![优先词库](docs/ui_glossary.png) |

---

## ⚙️ 核心功能（当前版本 v1）

- **自动唤醒监听**：配合 `biliLive-tools` / 录播姬，录完 1 小时分段或提前下播自动分析（**零轮询事件唤醒**，直播中途极低内存占用）。
- **跨小时断尾缝合**：1 小时整点分段把聊天话题硬截断时，等下一小时落盘自动拼接补齐。
- **智能场次归并**：相邻录播间隔 `<= 1 小时`（如午夜过零点重开或短断播）自动归进同一场直播；右侧滚轮到底轻滚两下顺滑切到下一小时。
- **优先听写词库**：只填正确词（如主播昵称、圈内梗词），FunASR `hotword` 事前引导 + 事后清洗双层纠错。
- **按需粗剪，不爆硬盘**：不盲目自动切完所有片段——先挑先试听，勾选想剪的 1–2 个再 `ffmpeg -c copy` 无损导出。
- **极简暗黑 UI + 音量记忆**：支持 `Space` 播放/暂停、`J/L` 快退/快进、`localStorage` 记忆音量。
- **内置合成演示**：首次打开且录播目录为空时，自动挂载内置示例 `demo_live.mp4`，立刻点开体验完整流程。

---

## 🚀 快速启动（v1 本地 N 卡版）

### 环境要求
- **系统**：Windows 10 / 11
- **硬件**：NVIDIA 显卡（推荐 6GB+ 显存，已在 RTX 4060 8GB 实测）
- **依赖**：Python 3.10+、[`ffmpeg`](https://www.gyan.dev/ffmpeg/builds/)（需加入系统 `PATH`）
- **API**：一个 DeepSeek API Key（或其他兼容 OpenAI 格式的 Endpoint）

### 3 步跑起来
```bash
# 1. 克隆仓库并安装依赖（推荐用 uv 或 venv）
git clone https://github.com/seaofnothing/vtuber-topic-picker.git
cd vtuber-topic-picker
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

# 2. 生成个人配置（首次启动也会自动从模板创建）
copy config.example.json config.json
# 打开 config.json，填入 deepseek_api_key、watch_dir（录播目录）、output_dir（导出目录）

# 3. 启动工作台
双击「启动话题挑选台.bat」   # 或运行 python server.py
```

浏览器打开 **`http://127.0.0.1:8788`** 即可使用。

其他入口：
- **`一键处理单个录播.bat`**：直接拖入单个 `.mp4 / .flv` 视频即可运行。
- **`开启全自动监听录播.bat`**：无网页后台监听模式。

> **🔒 隐私与安全**：`config.json` 与个人词库 `glossary.json` 均已加入 `.gitignore`，**绝不会上传到仓库**。原视频全程留在你的本地电脑，仅将提取的文字和弹幕摘要发送给大模型 API。

---

## 🗺️ 下一步路线图（v2 · 主攻“零门槛上手”）

调研完开源同类项目后，v2 不再卷底层算法，而是专注解决**普通切片手装不起来**的痛点：

- [ ] **免 N 卡轻量云端 ASR 模式**（可选接入硅基流动 `SenseVoiceSmall` 等免费/低价 API，让轻薄本也能跑，绿色包瘦身到 ~80MB）
- [ ] **首启网页设置向导**（可视化选文件夹 + 填 Key + 连通性检测，告别手动改 JSON）
- [ ] **主播 YAML 模板 + BV 号直接导入回放**（换主播不用重调热词与偏好）
- [ ] **二创授权确认提示 + 切/不切偏好记录**

---

## 🤝 同类项目与致谢

本项目站在开源社区的肩膀上，也强烈推荐一并了解以下优秀项目：
- [`Xiaoyi-ZHANG23/bili-autoclip`](https://github.com/Xiaoyi-ZHANG23/bili-autoclip)（弹幕泊松过程建模 + 漏斗降本 + 审核台与授权门禁）
- [`zhkzly/vtuber-clipper`](https://github.com/zhkzly/vtuber-clipper)（Agent-first 中文闲聊 VTuber 切片流水线）
- [`ET06731/stream-clipper-skill`](https://github.com/ET06731/stream-clipper-skill)（主播个性化 YAML 模板与回放分析）
- [`timerring/bilive`](https://github.com/timerring/bilive)（7×24 全自动录播与投稿流水线）

底层依赖：[FunASR](https://github.com/modelscope/FunASR) · [ModelScope](https://modelscope.cn/) · [FFmpeg](https://ffmpeg.org/) · [DeepSeek API](https://platform.deepseek.com/)

---

## 📄 许可协议

[MIT License](LICENSE) · 仅限合法二创与个人效率辅助，请务必遵守直播平台规则及主播本人的二创授权要求。
