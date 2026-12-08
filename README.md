# get-my-jira-issues

单文件 Jira 工单查询工具：在终端里列出**当前登录用户名下**的工单，支持模糊搜索、直接下载附件、导出 CSV / 原始 JSON。

只依赖 Python 3.9+ 标准库，不需要安装任何第三方包。

## 快速开始

1. 准备好 Jira 地址和 Personal Access Token（Jira 头像 → Profile → Personal Access Tokens）。
2. 设置环境变量：

   ```powershell
   $env:JIRA_SERVER = "https://jira.example.com"
   $env:JIRA_TOKEN  = "你的token"
   ```

   ```bash
   export JIRA_SERVER="https://jira.example.com"
   export JIRA_TOKEN="你的token"
   ```

3. 运行：

   ```bash
   python get_my_jira_issues_token.py
   ```

   出来列表后常用命令：`s 关键词` 搜标题、`sa 名字` 按经办人搜、`d` 下载全部附件、`q` 退出。

完整用法（参数表、交互命令、附件下载、常见问题）见 **[使用说明.md](使用说明.md)**。

## 特性

- 默认视图是「经办人 = 我 且 未解决」，按更新时间倒序
- 交互式搜索：标题、标题+描述、经办人、报告人、创建人
- 附件批量下载，按工单分目录，同名同大小自动跳过
- 可注册 `jira-dl://` 协议，终端里 Ctrl+点击就能下附件
- 支持自定义 JQL、CSV 导出、原始 JSON 输出
- 支持 Bearer Token 和用户名密码两种认证

## 注意

- 脚本本身不含任何真实服务器地址或 Token，这两项都需要你自己在环境变量或命令行里提供。
- 不要把带真实 Token 的副本提交到仓库或传给他人。