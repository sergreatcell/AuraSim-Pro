# AuraSim Pro · v1.0.0

**跨平台、系统级、科学测量驱动的实时耳机模拟与音频健康诊断工具。**  
A cross-platform, system-wide headphone simulation and audio diagnostics workstation powered by real laboratory measurements.

## 概述 | Overview

AuraSim Pro 从虚拟声卡实时采集系统音频，在有状态 DSP 引擎中完成源耳机矫正与目标耳机模拟，再输出到物理耳机。内置全时代耳机博物馆、ABX 双盲测试、时钟漂移自适应补偿和可视化音频健康中心。

AuraSim Pro captures system audio through a virtual loopback device, applies source calibration and target headphone simulation in a stateful stereo DSP engine, and plays the result through a physical output. It includes a large headphone museum, exact-binomial ABX testing, adaptive clock-drift compensation, and a live diagnostics drawer.

**v1.0.0 正式封版**：完整中文说明书、全状态重启记忆、整页滚动博物馆、全量参考价与一键合并 PEQ 导出均已内置。

## 功能亮点 | Highlights

- **真实测量**：所有内置耳机参数均由脚本从 AutoEq 官方结果拉取并校验，不生成虚构频响。
- **全时代博物馆**：338 款目标耳机（另有 13 款源耳机，共 351 条预设），覆盖超旗舰大耳、中端监听、传奇 IEM、基准与潮流分类；v1.0 封版补全仅收录纯有线 HiFi 型号；含 70 款「⚡ 电子乐 / 清亮 U 型精选」专题；支持品牌、型号、中文标签搜索和本地收藏。
- **双向源/目标库**：任意 AutoEq 型号可设为目标或源耳机；支持外部 Equalizer APO、Squiglink、autoeq.app 风格 PEQ 文本。
- **科学 DSP**：RBJ 二阶节、左右声道独立状态、单块交叉淡化、ITU-R BS.1770 K 加权严格等响度、统一净空与透明软限幅。
- **稳定双流**：输入/输出解耦，采样级浮点环形缓冲，连续 PI 微重采样，180/240 ms 预灌注，蓝牙看门狗与五态启停。
- **健康诊断**：DSP 单块耗时、缓冲水位、Ring/PortAudio XRun、上游音源断流归因、最近事件和一键诊断报告。
- **跨平台桌面**：pywebview 原生窗口；不可用时降级至 Chrome/Edge 独立应用窗口。
- **v1.0.0 易用性封版**：338 款目标耳机均有参考价；设备、音量、预设、收藏与分类在 300ms 防抖后持久化，重启无缝恢复；博物馆整页滚动并默认展示 24 款。
- **说明书与移动联动**：顶部「使用说明」抽屉与 [USER_GUIDE.md](USER_GUIDE.md) 同源；LIVE TRANSFER FUNCTION 可导出当前源矫正 + 目标模拟的标准 Equalizer APO 合并 PEQ。

## 架构 | Architecture

```mermaid
flowchart LR
    A[Music App / System Audio] --> B[Virtual Loopback]
    B --> C[InputStream]
    C --> D[Adaptive Ring Buffer]
    D --> E[Stateful Stereo DSP]
    E --> F[OutputStream / Physical Headphones]
    E --> G[FastAPI Control API]
    E --> H[18 fps WebSocket Telemetry]
    H --> I[Native WebKit Desktop UI]
    J[AutoEq Official Measurements] --> K[Validated Preset Cache]
    K --> E
```

完整中文使用说明书：[USER_GUIDE.md](USER_GUIDE.md)。

## 三步安装 | Three-step setup

### macOS

1. 安装 Python 3.10–3.13 和 BlackHole 2ch。
2. 将 macOS「系统设置 → 声音 → 输出」设为 `BlackHole 2ch`，确认音量非静音。
3. 双击 `启动 AuraSim Pro.command`，在客户端选择 BlackHole 输入和物理耳机输出。

### Windows

1. 安装 Python 3.10–3.13 和 VB-Cable。
2. 将 Windows 默认播放设备设为 `CABLE Output`；程序优先使用 WASAPI。
3. 双击 `start_windows.bat`，选择 CABLE 输入和物理输出。

### Linux

1. 安装 Python 3.10–3.13、PipeWire 或 PulseAudio。
2. 确认物理输出对应的 `Monitor` 环回输入可用且非静音。
3. 执行 `chmod +x start_linux.sh`，然后运行 `./start_linux.sh`。

首次启动会创建 `.venv`、安装依赖并准备真实 AutoEq 数据。网络受限时可先设置 `HTTPS_PROXY`，再启动程序。

## 导入新耳机 PEQ

1. 打开「AutoEq Library」，搜索任意型号，选择「设为我的源耳机」或「★ 博物馆」。
2. 对暂未收录的新型号，在左侧源耳机区域展开「导入外部 PEQ 曲线 (.txt)」。
3. 选择 TXT 文件，或粘贴文本后点击「保存并使用」。支持 Equalizer APO `Filter` 行以及 `PK/LSC/HSC, Fc, Gain, Q` 文本。
4. 自定义目标保存在 `data/custom_presets.json`，自定义源保存在 `data/custom_sources.json`；两个文件均被 Git 忽略，避免上传个人配置。

设备联动会记住每个物理输出上次使用的源耳机。`open_ear` 默认开启低频保护，其他已知类型默认关闭；手动覆盖会按设备与源组合保存。

## 开发与验证 | Development

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

重新生成真实预装数据库：

```bash
python autoeq_fetcher.py --update
```

脚本会逐项打印真实匹配名称、下载失败与未命中清单；缺失型号绝不会由相似旧型号替代。

## 数据与隐私 | Data and privacy

- 所有处理默认仅监听本机 `127.0.0.1`。
- `data/autoeq_index.json` 为可重建的大型在线索引缓存，不纳入版本控制。
- `data/user_state.json` 保存个人设备、音量、预设与收藏状态，已加入 Git 忽略；删除即可恢复默认设置。
- 诊断报告仅包含音频状态、性能计数与设备事件，不包含音乐内容或个人身份信息。
- AutoEq 测量数据的上游权利与许可归原作者及相应测量社区所有；再分发前请同时遵守上游条款。

## 致谢 | Acknowledgements

特别感谢 [jaakkopasanen/AutoEq](https://github.com/jaakkopasanen/AutoEq) 及全球耳机测量社区提供的公开测量与均衡数据。  
Thanks to the AutoEq maintainers, measurement contributors, PortAudio, SciPy, FastAPI, and pywebview communities.

## 许可证 | License

本项目代码采用 [MIT License](LICENSE)。MIT for application code; upstream measurement data remains subject to its respective provenance and terms.
