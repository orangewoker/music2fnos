# music2fnos

飞牛 OS 单容器曲库工具：下载当前网易云账号有权下载的歌曲，或转换本地 NCM 文件。镜像由 GitHub Actions 在 pytest 通过后发布到 GHCR，支持 amd64 和 arm64。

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

项目代码采用 Apache-2.0。随附字体、Alpine.js 和样式工具的许可见 `app/static/vendor/`；第三方组件保留各自许可。
