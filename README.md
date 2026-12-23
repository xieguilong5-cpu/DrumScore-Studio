# 鼓谱工坊 · DrumScore Studio

两只手都拿着鼓棒，怎么把视频拖回第 17 小节？把谱打出来，第五行就是。

**[下载 Mac 版](https://github.com/xieguilong5-cpu/DrumScore-Studio/releases/latest)**　·　[看一页成品](example/Night-Ride.pdf)　·　[下载示例视频](example/Night-Ride.mp4)　·　[非商业使用许可](LICENSE)

鼓谱工坊把**视频里已经显示的鼓谱**逐行截取、核对，排成可打印的 A4 PDF。音符保留原谱图像，谱行可手动调整。只有音频或演奏画面的视频无法生成鼓谱。

![Night Ride 的六行鼓谱按每行四小节排在一页 A4 纸上](example/preview.jpg)

## 试一次

1. 下载 Releases 里的 DrumScore-Studio-macOS.dmg，把鼓谱工坊拖入“应用程序”。把镜像里的 Night-Ride.mp4 也复制出来。
2. 打开鼓谱工坊。首次运行会询问是否下载环境。保持联网，等待本机浏览器页面打开。安装包未经 Apple 公证，系统可能阻止打开。也可审阅源码后按下文运行。
3. 选“鼓”，把 Night-Ride.mp4 拖到“选择本地视频”。这段原创练习长 48 秒，速度为 120 BPM。
4. 这份示例应显示 24 小节、6 行、1 页。点击“查看谱行”检查首尾，然后选择“排版与导出”并下载 PDF。可对照仓库中的样张检查第 17 至 20 小节。

## 适用范围

- 优先使用清晰、每行开头有连续小节号、结尾有终止线的动态谱。字幕遮挡、滚动切行和不透明播放条可能导致缺行或残影，请对照原谱。
- 有问题的谱行可手动核对。请检查自动识别的标题、速度和艺人，缺失时可手动补充。难度与教学阶段仅供参考。公开版保留本地难度分析，不含私人校准模型或曲库。
- 支持单个本地视频、部分平台链接和批量任务。在线导入取决于站点可用性、网络与账号权限，部分站点需要 Chrome，YouTube 可能需要 Deno。只处理自己创作或获准处理的素材，并遵守平台条款。
- 目标平台为 macOS 13 或更新版本。已在 Apple 芯片 Mac 上实测本地视频流程。Intel 和各平台在线导入尚未逐一验证。

## 数据和依赖

本机 OCR 使用 macOS Vision。视频不会上传到本项目的服务器。首次安装从 PyPI 下载并校验 uv 和固定版本依赖，通过 uv 获取独立的 Python 3.12.13，视频解码使用 imageio-ffmpeg。第三方组件按各自的许可证提供。使用在线链接时，程序会访问对应站点。

启动器把环境、任务、日志和可选的站点登录状态保存在 `~/Library/Application Support/DrumScore Studio NC/`。选择平台登录后，本机可能保存未加密的会话文件。请勿公开该目录、Cookie、带签名的链接或未经脱敏的日志。批量导出在该目录的 `output/批量/` 下。关闭所有页面后，空闲服务会自动退出。

## 从源码运行

下载并解压源码，在项目根目录运行以下命令。启动脚本仅在自己的应用目录中准备运行环境。

```sh
/bin/zsh Start.command
```

完成一次安装后，可在干净的源码目录运行测试。构建 DMG 需要 Xcode 命令行工具和 macOS。构建前请使用空的 dist 目录。

```sh
runtime="$HOME/Library/Application Support/DrumScore Studio NC"
PATH="$runtime/tools:$PATH" "$runtime/env/bin/python" -m unittest discover -s tests
/bin/bash mac/build.sh
```

## 使用许可

**源码公开，免费用于非商业目的，禁止商用。** 可在保留署名、许可并注明改动的条件下非商业分享和修改。不得用于收费教学、收费代处理、商业产品或其他营利活动。完整条款见 [LICENSE](LICENSE)。

DrumScore Studio extracts visible sheet music from video on macOS and lays it out for A4 printing. It does not transcribe audio. Source available for non-commercial use only.
