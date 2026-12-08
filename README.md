# get_my_jira_issues_token.py

一个单文件的 Jira 工单查询小工具：列出**当前登录用户名下**未解决的工单，并支持在终端里交互式搜索、直接下载附件、导出 CSV。

只依赖 Python 3.9+ 标准库，不需要 `pip install` 任何东西。

## 环境要求

- Python 3.9 或更高（Windows / Linux / macOS 均可）
- 能访问公司 Jira 的网络（内网或 VPN）

## 配置 Token

Token 的优先级从高到低：命令行 `--token` > 环境变量 `JIRA_TOKEN` > 脚本内置的 `EMBEDDED_TOKEN`。

脚本里的内置值默认是占位符，**第一次使用前必须替换成自己的 Personal Access Token**（通常在 Jira 页面右上角头像 → Profile → Personal Access Tokens 里创建）：

```python
EMBEDDED_TOKEN = "你的token"
```

更推荐的做法是不改脚本，改用环境变量，避免把 Token 写进文件：

```powershell
$env:JIRA_TOKEN = "你的token"
python get_my_jira_issues_token.py
```

```bash
export JIRA_TOKEN="你的token"
python get_my_jira_issues_token.py
```

也可以退回用户名密码的 Basic 认证（不推荐，密码会出现在命令历史里；不传 `-p` 时会交互式输入）：

```bash
python get_my_jira_issues_token.py -u 你的用户名
```

## 直接运行

Windows 下双击即可运行（脚本内有 `input()` 暂停，窗口不会一闪而过）；终端里运行效果一样：

```bash
python get_my_jira_issues_token.py
```

默认查询条件是「经办人是我，且未解决，按更新时间倒序」，最多 100 条。

## 命令行参数

| 参数 | 说明 |
| --- | --- |
| `-s, --server` | Jira 地址，默认使用脚本内置的公司地址；换环境时改这里 |
| `-t, --token` | Personal Access Token |
| `-u, --user` / `-p, --password` | 用户名 / 密码（Basic 认证） |
| `-q, --jql` | 自定义 JQL，默认 `assignee = currentUser() AND resolution = Unresolved` |
| `-n, --max-results` | 最多拉取条数，默认 100 |
| `-c, --csv FILE` | 同时导出 CSV |
| `--raw` | 直接输出 Jira 原始 JSON |
| `-k, --insecure` | 跳过 TLS 证书校验（内网自签证书时用） |
| `-d, --download` | 列出后立即下载当前列表所有工单的附件 |
| `--download-dir` | 附件保存根目录，默认系统「下载」目录 |
| `-w, --workers` | 附件并发下载数，默认 4 |
| `--download-key 工单号 ...` | 只下载指定工单的附件，下载完即退出 |
| `--pause` / `--no-pause` | 下载完后等待回车 / 只跑一次就退出（脚本、管道里用 `--no-pause`） |
| `--links auto\|osc8\|plain` | 终端超链接输出策略 |
| `--install-protocol` / `--uninstall-protocol` | 注册 / 卸载 `jira-dl://` 协议（仅当前用户，不需要管理员权限） |

常用示例：

```bash
# 列出后顺便把附件全下下来
python get_my_jira_issues_token.py -d

# 只下某一个工单的附件，下完就退出
python get_my_jira_issues_token.py --download-key DCHN-14552

# 导出 CSV，不进入交互模式（适合放进别的小脚本里）
python get_my_jira_issues_token.py -c my.csv --no-pause

# 换一条 JQL：我报的、最近 30 天创建的
python get_my_jira_issues_token.py -q "reporter = currentUser() AND created >= -30d"

# 拿原始 JSON 自己处理
python get_my_jira_issues_token.py --raw
```

## 交互命令

运行后停留在交互模式，输入下面的命令回车即可：

- 回车：刷新（重跑当前查询）
- `s 关键词`：按标题模糊搜索（不区分大小写）
- `sk 关键词`：标题 + 描述一起搜
- `sa 名字`：按经办人搜索
- `sr 名字`：按报告人搜索
- `sb 名字`：经办人或报告人
- `sc 名字`：按创建人搜索
- `me` / `mine`：回到「我的工单」默认视图
- `d`：下载当前列表里所有工单的附件
- `d DCHN-14552`：只下载指定工单（也可以直接输入工单号）
- `q`：退出

搜索类命令默认覆盖所有状态（含已解决、已关闭），条数上限受 `--max-results` 控制。

## 附件下载

- 保存位置：`<下载目录>/<工单号>/`，同名且大小相同的文件自动跳过，可以反复执行不怕重复下载。
- 下载目录默认取系统「下载」文件夹，Windows 上会跟随重定向（例如实际在 `D:\Downloads`）。
- 先在终端里 Ctrl+点击 `FILE` 列的数字即可下载该单全部附件：这依赖 `jira-dl://` 协议，需要先执行一次
  `python get_my_jira_issues_token.py --install-protocol`（写在 HKCU，不需要管理员权限）。
- 下载进度直接打印在当前窗口，不会弹新窗口。

## 注意事项

- **不要把带真实 Token 的版本提交到任何仓库或发给别人**。这个仓库里的版本是占位符，提交前请确认 `EMBEDDED_TOKEN` 没有被改成真实值。
- 内网 Jira 常用自签证书，遇到证书报错再考虑 `-k`；`-k` 会关闭证书校验，只在可信内网使用。
- 查询结果缓存和下载队列放在系统临时目录（`jira_board_cache.json`、`jira_dl_queue`），删掉不影响使用。
- 首次显示的可能是上次缓存的结果，随后会自动刷新。