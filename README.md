# DSA 投研终端

一套可以在自己电脑运行的股票研究和持仓管理工具。它把行情、技术指标、新闻、DeepSeek 分析和个人成交账本放进同一个网页。适合日常看盘、问股、收盘复盘和整理自己的交易记录。

此项目基于 [ZhuLinsen/daily_stock_analysis](https://github.com/ZhuLinsen/daily_stock_analysis)。本版增加了分账户持仓分析、交易偏好、券商截图对账、飞书私聊记账和多格式分享。

## 能做什么

| 功能 | 用途 |
| --- | --- |
| 股票分析与日报 | 查看个股报告、大盘复盘、历史分析、自选股和风险提示 |
| 问股 | 用自然语言查询标的、行业和行情，有持仓时可指定账户分析 |
| 持仓与账本 | 分账户维护持仓、现金和交易偏好，支持手工记账与成交 CSV 预演导入 |
| 飞书私聊 | 多笔成交在确认后入账。Windows 可在本机识别资金股份截图，更新券商快照并提示股数、现金差异 |
| 报告分享 | 复制报告、导出 Markdown 或生成分享图片 |

成交账本依据录入、导入或确认后的成交计算。券商快照展示截图里的持仓和现金。系统不会向券商发送买卖委托。

## Windows 快速开始

准备 [Python 3.11](https://www.python.org/downloads/)、[Node.js 22（22.12 或更新版本）](https://nodejs.org/) 和 [Git](https://git-scm.com/downloads)。以下命令在 PowerShell 运行。

### 1. 下载源码与安装依赖

```powershell
git clone https://github.com/Initail/dsa-investment-terminal.git
cd dsa-investment-terminal
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

Push-Location apps/dsa-web
npm.cmd ci
npm.cmd run build
Pop-Location
```

没有 Git 时，可从 GitHub 仓库的 **Code → Download ZIP** 下载，解压后进入包含 `main.py` 的目录，从创建虚拟环境这行继续。

若 Windows 构建时报 esbuild 无法删除临时文件，可在项目根目录建立一个独立临时目录，再重试构建。

```powershell
$buildTemp = (New-Item -ItemType Directory -Force .build-tmp).FullName
$env:TEMP = $buildTemp
$env:TMP = $buildTemp
Push-Location apps/dsa-web
npm.cmd run build
Pop-Location
```

### 2. 配置自己的 DeepSeek

```powershell
Copy-Item .env.example .env
notepad .env
```

在 `.env` 里找到并取消注释 `DEEPSEEK_API_KEY`，填入自己的 Key，并把 `STOCK_LIST` 改为希望默认查看的自选股。每个键保留一个有效设置。

```dotenv
DEEPSEEK_API_KEY=YOUR_OWN_DEEPSEEK_API_KEY
STOCK_LIST=600519,300750,002594
```

单独配置这个 Key 即可使用默认的 `deepseek-flash`。Key 在 DeepSeek 平台创建，网页聊天账号和 API 额度独立管理。请把 Key 留在本机 `.env`。[DeepSeek API 文档](https://api-docs.deepseek.com/) · [API Key 管理](https://platform.deepseek.com/api_keys) · [项目模型配置](docs/LLM_CONFIG_GUIDE.md)

### 3. 启动与自检

```powershell
.\.venv\Scripts\python.exe main.py --serve-only --host 127.0.0.1 --port 8000
```

浏览器打开 [本地投研终端](http://127.0.0.1:8000)。可先在首页输入一个股票代码并点「分析」。若要从命令行只分析一个标的，在另一窗口从项目根目录执行：

```powershell
.\.venv\Scripts\python.exe main.py --stocks 600519 --no-notify
```

遇到安装、行情或模型配置问题，可运行 `.\.venv\Scripts\python.exe main.py --doctor` 或查阅 [常见问题](docs/FAQ.md)。本地默认监听 `127.0.0.1`，远程部署先配置管理员认证。[远程部署指南](docs/deploy-webui-cloud.md)

## 用 DeepSeek 协助安装

在能读本地目录并运行命令的工具中使用 DeepSeek 时，把项目目录和下面这段话交给它。普通网页聊天可根据 README 指导你操作，终端命令由你执行。

> 请先读这个项目的 README，检查我的操作系统、Python 和 Node.js 版本。按快速开始安装并构建前端，使用 .env.example 建立本地配置。需要 DeepSeek API Key 时请让我直接在本机编辑 .env。启动到 127.0.0.1，检查网页和 /api/v1/health，再告诉我如何跑第一只股票。请从空账本开始，使用 README 的演示代码。

## 持仓、飞书与数据

- 在「持仓 → 管理账户」添加自己的券商账户，再录入交易或上传成交 CSV。在「交易偏好」里可为不同账户设置风格、持有周期和风险约束。
- 飞书是可选功能。先在自己的飞书开放平台建应用，再使用本地授权配置绑定机器人的私聊用户和账户。截图识别当前支持中信、财信常见资金股份页，Windows 需安装简体中文和英语 OCR。[飞书机器人配置](docs/bot/feishu-bot-config.md)
- 首次启动创建本地 SQLite，默认保存在 `data/stock_analysis.db`，项目包不含初始账本。持仓、日志、报告和本机密钥都应存放在本地。如果在 DeepSeek 中选择了带持仓的分析，应用会将完成该分析所需的账户上下文交给配置的模型服务。
- 行情来自配置的数据源。数据时间以页面显示为准。报告、评分和建议供研究参考，投资决策由使用者自行判断。

更多入口可查阅 [完整使用指南](docs/full-guide.md)、[部署](docs/DEPLOY.md) 和 [上游项目](https://github.com/ZhuLinsen/daily_stock_analysis)。GitHub Actions 是可选的，需由维护者明确配置和启用。

## 许可证

项目代码遵循 [MIT License](LICENSE)。本仓库保留原有版权和许可证。选股模块所使用的第三方代码和许可证详见 [第三方声明](THIRD_PARTY_NOTICES.md)。
