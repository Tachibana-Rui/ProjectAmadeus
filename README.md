# Project Amadeus

Amadeus 的电脑服务和网页客户端。手机端见 [ProjectAmadeus_Android](https://github.com/Tachibana-Rui/ProjectAmadeus_Android)。

## 启动

在项目目录用 Python 3.12 执行：

```sh
python -m pip install -r requirements.lock
python -m pip install --no-deps --editable .
python scripts/setup_retrieval.py
python -m amadeus serve
```

打开 `http://127.0.0.1:8765`，在「设置 → 模型 → LLM 模型连接」填写服务商地址、模型名和 API Key，保存后即可聊天。Windows 也可双击 `amadeus_app.pyw` 启动。

需要录音识别和角色语音时，先安装支持 CUDA 的 PyTorch，再运行 `python scripts/setup_speech.py`。重启服务后在「设置 → 角色」配置语音。

## 连接 Android

1. 用手机可访问、证书受 Android 信任的 HTTPS 域名转发到 `127.0.0.1:8765`。IPv4 配置域名的 A 记录，IPv6 配置 AAAA 记录。以下是 Caddy 示例，部署时替换域名。

   ```caddyfile
   amadeus.example.com {
       reverse_proxy 127.0.0.1:8765
   }
   ```

2. 将 `config/settings.example.json` 复制为 `config/settings.json`，加入 `"mobile_origins": ["https://amadeus.example.com"]`，重启服务。
3. 在 PC 本机网页打开「设置 → 连接 → Android 设备」，选择访问地址并生成二维码，再用 Android App 扫码。也可输入 4 位配对码并在 PC 上确认。

手机对话框的电话菜单用于语音或视频通话。手机功能和屏幕操作可在手机「设置 → 连接」独立开启。
