# music2fnos

飞牛 OS 单容器曲库工具：下载当前网易云账号有权下载的歌曲，或转换本地 NCM 文件。镜像由 GitHub Actions 在 pytest 通过后发布到 GHCR，支持 amd64 和 arm64。

## 使用范围：仅限本人账号、个人非商业使用

仅使用你本人合法持有的账号，且仅处理你对相应操作具有明确授权的内容。能播放、是会员、已付款、持有文件或能取得下载地址，都不等于有权永久保存、转换格式、解密、公开播放或再分发。具体以作品授权、平台条款及适用法律为准；无法确认时请使用官方客户端，不要下载或转换。

- 不得使用借用、购买或共享的账号、Cookie；不得绕过付费、试听、地区限制、有效期、验证码或其他技术保护措施。对受保护的 NCM，除非你已获准进行该转换，否则不要使用解密功能。
- 不提供代下、收费托管、广告变现、商用曲库或面向他人的下载服务。不要上传、分享、出售或公开传播音频、歌词、译文、封面等内容。
- 仅部署在自己的设备或可信局域网，不要将端口映射到公网。控制台共享服务端账号；能访问它的人可能使用你的会话。不要提交真实音乐样本、二维码、Cookie、会话文件、数据库、个人歌单或未脱敏的日志。
- 本项目非官方，与网易云音乐无隶属、合作或背书关系。软件许可不授予任何音乐、商标或平台服务权利。权利人可通过 GitHub Issue 提供公开链接说明问题，请勿附带凭据或受保护文件。

## 部署实拍

以下截图来自 GHCR 发布镜像启动的全新 Docker 实例，未登录，也未挂载个人曲库。

### 账号与设置 · 浅色

![浅色模式的账号与运行设置](docs/screenshots/settings-light.png)

### NCM 解密 · 深色

![深色模式的上传与收件箱](docs/screenshots/inbox-dark.png)

### 任务队列 · 深色

![深色模式的任务队列与筛选](docs/screenshots/queue-dark.png)

## 飞牛 OS：SSH 安装

首次安装，在可持久化的位置执行（已有旧版请看下一节）：

```sh
mkdir -p music2fnos && cd music2fnos
curl -fsSLo docker-compose.yml https://raw.githubusercontent.com/orangewoker/music2fnos/main/docker-compose.yml
curl -fsSLo .env https://raw.githubusercontent.com/orangewoker/music2fnos/main/.env.example
read -rp '飞牛局域网 IPv4: ' ip
sed -i "s/^HOST_BIND_ADDRESS=.*/HOST_BIND_ADDRESS=$ip/;s/^ALLOWED_HOSTS=.*/ALLOWED_HOSTS=localhost,127.0.0.1,$ip/;s/^HOST_PORT=.*/HOST_PORT=18767/" .env
docker compose pull && docker compose up -d --wait
```

访问 `http://飞牛局域网IP:18767/`。仅限可信局域网，不要转发到公网。按需要设置 `.env` 中的 `PUID` 和 `PGID`，以及 `NAS_MUSIC` 和 `NAS_INBOX`（默认当前目录下的 music、inbox）。账号会话和队列保存在 state 命名卷中。额外扫码验证需要配置独立的 `QR_VERIFICATION_HOST` 指向同一服务，不要将它加入 `ALLOWED_HOSTS`。

## 从旧离线包升级

在原 Compose 项目目录、使用原项目名执行；保留原 `.env`、端口、卷和目录映射，只替换镜像来源。旧服务名为 `fnos-ncm-downloader`：

```sh
cp -p compose.yaml compose.yaml.before-ghcr
sed -i -E 's|^([[:space:]]*)image:.*fnos-ncm-downloader:.*|\1image: ghcr.io/orangewoker/music2fnos:latest|;s/pull_policy: never/pull_policy: missing/' compose.yaml
docker compose -f compose.yaml pull && docker compose -f compose.yaml up -d --wait
```

后续更新只需执行 `docker compose pull && docker compose up -d --wait`。不要执行 `down -v`，否则会删除状态卷。

## 许可证

当前版本的原创代码按 LICENSE 限个人非商业使用，是源码公开项目，不是 OSI 定义的开源软件。历史提交按当时附带的许可提供。随附字体、Alpine.js 和样式工具的许可见 `app/static/vendor/`；第三方组件保留各自许可。
