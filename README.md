# 008163 红利低波50 每日交易日自动监控与 QQ 邮件提醒

基于 GitHub Actions 的免费云端监控系统：每个工作日 **北京时间 14:15–14:30** 自动检测 A 股是否开市，实时拉取母 ETF `515450` 盘中价格与成交额，按三层定投复合策略（底仓 + 偏离度高抛低吸 + 高温/拥挤度防御）判断是否触发 **008163（南方标普中国A股大盘红利低波50ETF联接A）** 的申购或赎回信号，仅在需要操作（或每月首个交易日定投确认）时向 QQ 邮箱推送操作提醒，留足 **15:00 前** 场外基金下单时间。

## 5 分钟上线步骤

### 1. 获取 QQ 邮箱 16 位 SMTP 授权码（不是 QQ 密码）
1. 电脑浏览器登录 [QQ 邮箱网页版](https://mail.qq.com)；
2. 点击顶部 **设置** → **账号**（或 **账号与安全** → **安全设置**）；
3. 向下找到 **POP3/IMAP/SMTP/Exchange/CardDAV/CalDAV 服务**；
4. 开启 **IMAP/SMTP 服务**（或 POP3/SMTP 服务），按提示用绑定手机发短信验证后，复制生成的 **16 位授权码**（妥善保存）。

### 2. 创建私有 GitHub 仓库并推送代码
建议创建 **Private（私有）** 仓库（例如 `dividend-dca-monitor`），保护你的个人持仓配置：

```bash
cd /Users/lang.mei/Documents/Invest
git init
git add .
git commit -m "init: 008163 daily monitor and GitHub Actions workflow"
git branch -M main
git remote add origin https://github.com/<你的GitHub用户名>/dividend-dca-monitor.git
git push -u origin main
```

### 3. 在 GitHub 仓库配置 3 个 Secrets
打开你的 GitHub 仓库页面 → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**，依次添加：

| Secret 名称 | 填写值 | 说明 |
| :--- | :--- | :--- |
| `QQ_EMAIL` | `248509700@qq.com` | 发件 QQ 邮箱 |
| `QQ_SMTP_AUTH_CODE` | 你的 16 位授权码 | 第一步从 QQ 邮箱获取的授权码 |
| `RECIPIENT_EMAIL` | `248509700@qq.com` | 收件邮箱（与发件相同即可） |

### 4. 手动触发一次测试邮件
进入仓库顶部 **Actions** → 左侧选择 **008163 每日交易日信号监控** → 点击右侧 **Run workflow**（默认已勾选 `force_email=true`），等待约 15 秒，检查 `248509700@qq.com` 收到测试邮件即部署成功！

## 日常如何同步你的真实仓位？

平时完全不用管；**只有当你实际执行了一次申购或赎回后**，在手机或电脑打开 GitHub 仓库里的 `portfolio.json` 点右上角铅笔图标修改 3 个数字保存即可（约 10 秒）：
- `fund_val`：最新持有的 `008163` 市值
- `cash_pool`：最新活期/货基蓄水池余额
- `last_deposit_month`：已计入月度 ¥4,000 的最新月份（如 `"2026-12"`；下个月 1 号系统会自动把新的 ¥4,000 计入测算）
- `last_rebalance_date`：本次申购/赎回的日期（如 `"2026-12-10"`，用于 7 个交易日冷却期）
- `manual_temp` / `manual_temp_date`（可选）：顺手填入南方基金红利温度计最新读数（14 天内有效，过期后自动切换为纯量化拥挤度监测，不填也能永久自动运行）
