# 相机资讯晨报 · 相机爆料自动收集桌面小工具

一个大按钮，自动把昨天晚上到现在的相机圈爆料收齐：抓 19 个中英文相机资讯站 → 去重 → 下配图 → 存原文 → 翻成中文 → 生成一份可以直接看的晨报网页。每天一个日期文件夹，不会覆盖旧内容。

Windows 桌面工具（Tkinter），纯 Python 源码，双击即用。

## 功能

- 一键抓取多个相机资讯站（中英文都有），按 48 小时窗口过滤
- 标题/内容去重，重复条目自动复用上次的译文不重复翻译
- 自动分级：重点 / 产业与新奇 / 其他
- 短文（不超过设定字数）：配图、原文、中文全文都留着
- 长文：只给中文标题 + 摘要 + 原文链接
- 翻译走 Anthropic 兼容的 `/v1/messages` 接口，默认连本机 cc-switch 中转（`http://127.0.0.1:15721`），中转按请求路由，不用真实 Key
- 设置窗口里可以改：成品保存位置、回看天数、接口地址 / 模型 / Key、短文上限
- 全程不弹黑色控制台窗口（`nowin.py` 统一隐藏子进程窗口）

## 运行

需要 Python 3.9+，并安装依赖：

```bash
pip install requests lxml
python app.py
```

翻译需要一个 Anthropic 兼容接口。默认值是为「本机 cc-switch」这类的本地中转准备的；用别家的中转或官方 API，在界面右下角「设置」里改地址、模型、Key 即可。

使用的系统自带命令：`curl`（Windows 10 1803 以后自带）。打包成 exe 可用仓库里的 PyInstaller spec（`app.py` + `pipeline/` 作为入口）。

## 配置说明

配置文件 `config.json` 放在 `app.py` 旁边（首次运行会按默认值生成 / 保存）：

| 键 | 默认 | 说明 |
|----|------|------|
| `output_dir` | 桌面\相机资讯晨报 | 成品保存位置，每天一个日期子文件夹 |
| `api_base` | `http://127.0.0.1:15721` | 翻译接口地址（Anthropic 兼容） |
| `api_model` | `cn:minimax-m3.1-flash` | 翻译用的模型名 |
| `api_key` | `PROXY_MANAGED` | 接口 Key，本地中转用占位符即可 |
| `timeout` | 120 | 单次翻译请求超时秒数 |
| `window_hours` | 48 | 抓取的资讯时间窗（小时） |
| `short_text_chars` | 1200 | 不超过这个字数算「短文」，翻全文 |
| `workers` | 8 | 每种站点的请求并发数 |

用户数据（缓存、存档、工作区、翻译缓存）放在 `%LOCALAPPDATA%\相机晨报` 下。

## 目录结构

| 文件 | 作用 |
|------|------|
| `app.py` | 桌面界面主程序 |
| `nowin.py` | 隐藏子进程控制台窗口的小封装 |
| `pipeline/config.py` | 所有路径、默认配置、读写工具 |
| `pipeline/steps.py` | 抓取、去重、分级、配图、正文提取等步骤 |
| `pipeline/translate.py` | 翻译（Anthropic 兼容接口，带缓存、重试、并发） |
| `pipeline/run.py` | 整条流水线编排 |
| `icon.ico` | 图标 |

## 许可

MIT License
