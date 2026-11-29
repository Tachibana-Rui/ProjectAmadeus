# Project Amadeus 部署说明

供 Codex、Claude Code 等编程工具使用。完成用户选中的功能，并逐项报告实测结果。命令从电脑端仓库根目录执行。Android APK、PC 服务和本地模型是三份独立的部署内容。

## 1. 安装电脑端

1. 确认 Python 3.12 可用。在原项目已部署时，先读取现有的 `config/settings.json` 和服务端口。将新增字段合并到现有配置。
2. 创建 `.venv` 并选用该环境的 Python。Windows 路径为 `..venv\Scripts\python.exe`，Linux/macOS 为 `./.venv/bin/python`。以下代码块中的 `python` 指这个解释器。
3. 执行以下命令。文本对话和本地检索共用此环境。

```sh
python -m pip install -r requirements.lock
python -m pip install --no-deps --editable .
python scripts/setup_retrieval.py
python scripts/setup_retrieval.py --check
```

逐文件下载链接、目录和摘要见 [模型清单](model-downloads.json)。完整人工安装步骤见 [模型下载说明](MODEL_DOWNLOADS.md)。下载可以分阶段完成，失败时先检查网络和可重用的下载文件，保留通过校验的缓存。

## 2. 配置语音

- **只需要录音转写**。运行 `python scripts/setup_speech.py --asr-only`。使用 CPU，下载 Whisper Small 约需 486 MB。
- **需要角色语音或完整通话**。运行 `python -m venv .venv-speech`。用该环境的解释器安装适合主机 NVIDIA 驱动的 CUDA PyTorch。驱动、操作系统和 wheel 版本按 PyTorch 官方页选择。用语音环境解释器运行下面的检查，再从项目根目录运行完整安装脚本。 [PyTorch 安装页](https://pytorch.org/get-started/locally/)

```sh
python -c "import torch; print(torch.__version__, torch.cuda.is_available())"
```

CUDA 检查返回 `True` 后，用项目环境解释器运行：

```sh
python scripts/setup_speech.py
```

完整模型约 5.5 GB。想提前只下载模型时追加 `--models-only`，离线准备完成后用 `--dependencies-only` 补依赖。代用户启动测试前确认推理所需的设备和磁盘可用。

## 3. 安装语料索引

先完成检索模型校验，再按用户手头文件选择流程。

- **有匹配的原始 UTF-8 文本或标注版 `segments.jsonl`**。下载 GitHub Release 的向量包和 SHA-256 文件。运行 `python scripts/corpus_vectors.py install <archive> --sha256 <digest> --source <file>`。标注文件改用 `--segments <file>`。脚本校验下载和文本摘要，并在 `data/` 中组装本机语料和 Qdrant 库。
- **有其他版本的授权文本**。用 `python -m amadeus_corpus.cli analyze` 和 `build-vector` 在新的 `data/` 子目录生成索引，完整参数见 [语料说明](MODEL_DOWNLOADS.md#语料向量库)。
- **没有本地文本**。可完成聊天、语音和 Android 配对。需要内置剧情检索时，在交付结果中指出仍需语料。

让旧服务正常退出后，用 `python -m amadeus publish <manifest>` 启用脚本输出的清单，避免两个进程同时打开本地 Qdrant。索引原文、配置、模型缓存、用户数据和密钥都放在本地。 [向量发布页](https://github.com/Tachibana-Rui/ProjectAmadeus/releases/tag/models-v1)

## 4. 启动与 Android 配对

1. 保持单进程运行 `python -m amadeus serve`。默认电脑网页是 `http://127.0.0.1:8765`。如果配置已有端口，以配置为准。
2. 打开「设置 → 模型 → LLM 模型连接」，由用户填写服务商地址、模型名和 API Key。图像、视频和屏幕识别需要支持图片输入的模型。屏幕操作还需要函数调用。
3. 需要手机连接时，在反向代理配置手机可访问的 HTTPS 入口，证书须受 Android 信任。双栈域名使用 A 和 AAAA 记录。将 HTTPS 来源写入 `config/settings.json` 的 `mobile_origins`，保留 PC 的环回监听和代理传入的原始 Host。使用 README 的 Caddy 示例。
4. 手机安装公开 APK。在电脑网页「设置 → 连接 → Android 设备」生成二维码，再用手机扫码。屏幕操作需要 Android 14+，并由用户在系统设置启用无障碍服务。 [Android APK](https://github.com/Tachibana-Rui/ProjectAmadeus_Android/releases/latest)

## 5. 验收

| 功能 | 如何确认 |
| --- | --- |
| 服务 | `GET /health` 返回 `alive` |
| LLM | `GET /api/config` 显示 `provider_configured: true`。用户授权发起付费请求后，发送一条短消息验证模型能回答。 |
| 检索 | `python scripts/setup_retrieval.py --check` 成功。已启用语料时，`GET /ready` 的 `knowledge.ready` 为 `true`，再发一条本地检索请求。 |
| ASR | `GET /api/speech/status` 的 `asr.ready` 为 `true`。用一段测试录音确认能转写。 |
| TTS | `tts.ready` 为 `true`，暖机结束后实际播放一段角色语音。 |
| Android | 在手机确认 HTTPS 可访问、二维码可配对。需要通话时再实测麦克风、播放和视频。 |
