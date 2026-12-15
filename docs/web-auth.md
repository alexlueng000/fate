# 海外 Web 登录上线说明

海外正式站使用 `https://yifan.global`。Google Auth Platform 的授权域名填写 `yifan.global`，Web 客户端的已授权 JavaScript 来源填写 `https://yifan.global`。隐私政策和服务条款分别使用 `https://yifan.global/privacy` 和 `https://yifan.global/terms`。仅在实际启用其他来源时单独配置。

先在测试库执行仓库内的 `20261215_web_auth.sql`，再发布后端和前端。该 SQL 只执行一次。原账号的验证时间保持为空。仅更新 ORM 不会修改已有的 MySQL 表。

## 本地免验证码预览

本地后端同时设置 `APP_ENV=development` 和 `SKIP_EMAIL_VERIFICATION=true` 后重启，刷新注册页即可使用邮箱和密码。仅限隔离测试库。注册不会标记邮箱已验证。关闭开关并重启后，未验证账号下次密码登录需要验证码。Google 绑定、密码重置和注销始终保留原有验证。

## 服务端配置

- 按 requirements.txt 安装依赖。配置独立的 REDIS_URL 和强随机 JWT_SECRET。所有 API 副本应共用对应环境的 Redis 和密钥。Redis 不可用时登录会返回 503。反向代理应正确传递客户端地址，仅信任受控代理。
- 设置 SMTP_HOST、SMTP_PORT、SMTP_USERNAME、SMTP_PASSWORD、SMTP_SENDER。根据服务商选择 SMTP_USE_TLS 或 SMTP_START_TLS，二者不可同时开启。在测试环境确认发件人授权、收件和退信情况。
- 在 Google Cloud 配置 OAuth 同意屏幕和 Web 应用客户端。将实际前端来源（协议、域名及非默认端口，不带路径）加入已获授权的 JavaScript 来源。开发环境单独添加 http://localhost:3000。后端设置 GOOGLE_CLIENT_ID 并重启。此处使用 Google Identity Services 的 JavaScript 回调，不需要把客户端密钥提供给浏览器。若未配置 ID，页面仅显示邮箱表单。
- 前端使用同源代理时，NEXT_PUBLIC_API_BASE=/api，INTERNAL_API_ORIGIN 指向 FastAPI 服务根地址。确保允许加载 Google Identity Services 的脚本及框架。配置参考 [Google 官方说明](https://developers.google.com/identity/gsi/web/guides/get-google-api-clientid)。

## 验收

1. 邮箱注册需要六位验证码，十分钟有效，最多五次尝试。每个邮箱一分钟一次，24 小时最多十封。新密码和重置密码长度为 8 至 128 个字符。
2. 老账号首次输入正确密码后验证邮箱，后续密码登录无需重复验证。忘记密码可通过邮件重置。原先只有手机号的账号没有自动迁移，发布前应核对存量账号并保留其原有登录渠道。
3. Google 新账号按 sub 识别。已有同邮箱账号先完成原账号验证，再通过独立邮件确认关联。非 Gmail 且没有托管域声明的新 Google 身份也须验证邮箱。比对关联前后的用户 ID、档案和额度。
4. 从独立排盘进入登录，完成验证后应返回原预览。测试移动端 Google 弹窗、取消、过期与邮件失败。禁止把真实凭据写入测试或日志。

后端单测额外需要 pytest、httpx、fakeredis[lua]。浏览器测试 web-auth.spec.ts 使用模拟 Google 和邮件接口。

## 账户设置

网站只展示一个用户名。已有昵称优先显示，保存后同时更新 username 和 nickname。编辑用户名不会改变登录方式。

注销由当前登录用户发起，验证码只发往绑定的邮箱，只有手机号时使用正式短信服务。验证码与账号编号和注销用途绑定。确认后清除业务库中的个人资料、命盘、对话、相关请求、反馈与可用权益，清理会话缓存，并解除登录身份。原用户行仅作为交易历史的关联编号保留，状态为 2。新账号不会继承原权益。

上线前应在测试库验证实际 MySQL 外键与缓存配置。此操作不修改离线备份、第三方服务记录或其他设备的本地副本。恢复备份时应核对已注销的账号，避免重新启用。管理员操作与真实交易数据请勿用于自动化测试。
