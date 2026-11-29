# Project Amadeus

<img src="src/amadeus/web/assets/amadeus_logo_colored.webp" alt="Amadeus Logo" width="220">

Project Amadeus 是受《命运石之门》启发的自托管对话和科研助手。电脑端运行服务、连接你选择的语言模型，并在浏览器里显示牧濑红莉栖的 Live2D 形象。同一套服务也可以配对 [Android 客户端](https://github.com/Tachibana-Rui/ProjectAmadeus_Android)，在手机上继续使用。

## 主要功能

- **角色对话**。在角色沉浸与科研助手模式之间切换，支持多轮对话、Live2D 互动和角色语音。
- **资料与科研**。导入 PDF、Markdown 或文本，检索资料、查看回答引用，以及制定和跟踪文献综述、实验或数据分析任务。
- **图片和录音**。上传图片或录音，使用支持视觉的模型理解画面，也可以把录音转写为文字再发送。
- **手机连接**。用二维码或 4 位数字码配对 Android。手机可以发起语音和视频通话，电脑网页可选看手机摄像头画面。

## 界面截图

截图使用示例会话和演示配对码。

**桌面对话与 Live2D**

![电脑网页中的示例对话和红莉栖 Live2D](docs/screenshots/desktop-chat.png)

**Android 设备配对**

![电脑设置页的 Android 设备配对面板](docs/screenshots/desktop-pairing.png)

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

手机对话框的电话菜单用于语音或视频通话。手机工具和屏幕操作可在手机「设置 → 连接」独立开启。
