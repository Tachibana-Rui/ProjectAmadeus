# 模型下载和安装

从电脑端仓库根目录运行命令。Android 客户端使用电脑上的模型。普通文本对话需要另行配置 LLM 地址、模型名和 API Key。

| 用途 | 固定版本下载 | 本地目录 |
| --- | --- | --- |
| 中文向量检索 | [BGE 文件列表](https://huggingface.co/Qdrant/bge-small-zh-v1.5/tree/46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59) · [ONNX 权重](https://huggingface.co/Qdrant/bge-small-zh-v1.5/resolve/46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59/model_optimized.onnx) | `models/fastembed/` |
| 关键词检索 | [Qdrant BM25 文件列表](https://huggingface.co/Qdrant/bm25/tree/22b8d2af71a76161e18dd432d2cee0eefa66e412) | `models/fastembed/` |
| 录音、通话转写 | [Whisper Small 文件列表](https://huggingface.co/Systran/faster-whisper-small/tree/536b0662742c02347bc0e980a01041f333bce120) · [Whisper 权重](https://huggingface.co/Systran/faster-whisper-small/resolve/536b0662742c02347bc0e980a01041f333bce120/model.bin) | `models/speech/whisper-small/` |
| 角色语音，默认 | [Christina TTS 1.5 文件列表](https://huggingface.co/Loke-60000/christina-TTS-1.5/tree/dec959661e3f30d2febffeea816e4d8c9db72c1a) · [主权重](https://huggingface.co/Loke-60000/christina-TTS-1.5/resolve/dec959661e3f30d2febffeea816e4d8c9db72c1a/model.safetensors) | `models/speech/christina-1.5/` |
| 备用日英声线 | [Christina TTS 1.0 文件列表](https://huggingface.co/Loke-60000/christina-TTS/tree/e370ab6e7d2c0fbf282aa4904b0f82d3745e4552) · [主权重](https://huggingface.co/Loke-60000/christina-TTS/resolve/e370ab6e7d2c0fbf282aa4904b0f82d3745e4552/model.safetensors) | `models/speech/christina-jp/` |

需要逐文件下载时，[完整模型清单](model-downloads.json) 列出了所有配置、词表、权重文件的直链、字节数、摘要和目标目录。常规安装用下文脚本即可下载并校验整套文件。检索模型约 95 MB，Whisper 约 486 MB，两套 TTS 合计约 5 GB。

## 检索模型

完成 README 的 Python 依赖安装后运行：

```sh
python scripts/setup_retrieval.py
python scripts/setup_retrieval.py --check
```

如从离线介质拷贝，按清单的 `snapshot_directory` 放置文件，并在每个 `reference_file` 写入对应的 `revision`。校验命令只读本地文件。

## 转写和角色语音

只用 CPU 录音转写：

```sh
python scripts/setup_speech.py --asr-only
```

需要角色语音与手机通话时，为项目准备专用语音环境。先执行 `python -m venv .venv-speech`。按 [PyTorch 官方安装页](https://pytorch.org/get-started/locally/) 选择适合 NVIDIA 驱动的 CUDA wheel，并用 `.venv-speech/bin/python` 安装，Windows 使用 `.venv-speech\Scripts\python.exe`。然后执行：

```sh
python scripts/setup_speech.py
```

完整脚本会安装 Whisper、Qwen TTS 和固定版本的 [TTS 加速依赖](https://pypi.org/project/faster-qwen3-tts/0.3.2/)，并校验三套模型。可以用 `--models-only` 仅下载校验模型，或用 `--dependencies-only` 仅安装依赖。配合 `--asr-only` 可只处理 Whisper。重启服务后，用 `GET /api/speech/status` 检查 `asr.ready` 和 `tts.ready`。

## 语料向量库

下载 [《命运石之门》预计算向量](https://github.com/Tachibana-Rui/ProjectAmadeus/releases/download/models-v1/steins-gate-vectors-v1.jsonl.gz) 和 [SHA-256 校验文件](https://github.com/Tachibana-Rui/ProjectAmadeus/releases/download/models-v1/steins-gate-vectors-v1.sha256)。向量包包含 30,892 段的稠密向量、稀疏向量、片段标识和说话人标注。语料原文由你的本地文件提供。

准备好 SHA-256 与下载包匹配的原始 UTF-8 文本后，把下面的 `SHA256_FROM_RELEASE` 替换成校验文件中的摘要，`path/to/your-corpus.txt` 替换成你的文件路径：

```sh
python scripts/corpus_vectors.py install steins-gate-vectors-v1.jsonl.gz --sha256 SHA256_FROM_RELEASE --source path/to/your-corpus.txt
python -m amadeus publish data/steins-gate-index.steins_gate_corpus_llm_v1.manifest.json
```

已持有对应的标注版 `segments.jsonl` 时，可把 `--source ...` 换成 `--segments path/to/segments.jsonl`。导入会输出本地清单路径，也可用 `--storage data/另一个新目录` 指定新位置。执行发布时先退出正在使用索引的服务，随后重启并访问 `GET /ready` 检查 `knowledge.ready`。

如果文本版本不同，可以用项目自带的解析和索引命令从本地文件重建。选择一个新目录，以便保留已有索引。

```sh
python -m amadeus_corpus.cli analyze --source path/to/your-corpus.txt --output-dir data/my-corpus
python -m amadeus_corpus.cli build-vector --input data/my-corpus/segments.jsonl --path data/my-vector --collection my_corpus
python -m amadeus publish data/my-vector.my_corpus.manifest.json
```
