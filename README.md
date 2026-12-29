# Card Issuance

自建自动发卡系统。当前版本提供前台匿名购买、后台商品/分类/卡密/支付通道管理、订单查询、工单提交和 Docker Compose 部署。

## 功能范围

- 前台无需登录购买
- 前台亮暗模式切换，默认跟随系统
- 商品分类、价格、库存展示；商品可选人民币 / 美元 / USDT 计价
- 联系邮箱下单和订单查询
- 订单查询需要联系邮箱 + 取卡密码，订单号选填（不填时只校验该邮箱最近 5 笔订单）
- 下单必须设置取卡密码；查单 / 取卡密码按 IP 和邮箱限制失败次数（`QUERY_MAX_FAILURES`，默认 15 分钟 8 次）
- 商品可以用人民币或 USD / USDT 计价：USDT 计价的商品按标价收 USDT（适合标整数 U 价），只能用 USDT 付；人民币计价的商品默认也能用 USDT 按汇率换算付，`ALLOW_USDT_FOR_CNY=0` 时只能用人民币通道付
- 防止未付款订单占光库存：同一邮箱最多 2 笔、同一 IP 最多 3 笔待支付订单，同一 IP 每小时最多下 10 单（`ORDER_MAX_PENDING_PER_CONTACT` / `ORDER_MAX_PENDING_PER_IP` / `ORDER_CREATE_LIMIT_PER_HOUR`）
- 同一 IP 的待支付订单合计最多预占 10 张卡密（`ORDER_MAX_PENDING_CARDS_PER_IP`），售后工单每 IP 每小时 5 张（`TICKET_LIMIT_PER_HOUR`），请求体上限 5MB
- 生产部署（HTTPS，或 `APP_BASE_URL` 不是 localhost 的 HTTP 直连）必须在 `.env` 设置 `ADMIN_USERNAME` 和至少 12 位的 `ADMIN_PASSWORD`、至少 32 位的 `APP_SECRET`，且不能开启模拟支付，否则拒绝启动；`.env` 之外的旧管理员账号启动时自动删除
- 后台退出或更换 `ADMIN_PASSWORD` 后，所有旧会话 Cookie 立即失效；登录满 `ADMIN_SESSION_HOURS`（默认 12）小时须重新登录；HTTPS 部署自动启用 Secure Cookie、HSTS 和防嵌入响应头；`APP_SECRET` 为示例值时拒绝启动
- 前台工单提交
- 后台管理员登录
- 后台分类新增、编辑、删除
- 后台商品新增、改价、排序、上架、下架
- 后台卡密批量导入、去重、作废
- Telegram 入群商品：付款后机器人自动发一条只能用一次的群邀请链接，进群后永久有效（见下文“Telegram 入群”）
- 多前端（可选）：一个后台挂多个域名的店面，每个站点有自己的站名、配色、用语和商品；后台可以单独放在一个域名上（见下文“多前端”）
- 后台订单、工单查看
- 后台支付通道启停和 JSON 配置
- 支付成功后自动发卡
- USDT 收款，支持 TRC20 和 BEP20（BSC）两个网络：只需一个钱包地址，链上到账后自动发卡
- 后台链上入账记录、手动指派入账、手动确认收款补单
- 支付宝、微信、聚合支付通道预留

真实可用的收款方式目前是 USDT（TRC20 / BEP20），见下文“USDT 收款”。支付宝/微信/聚合支付网关仍未接入。显式开启的模拟支付仅用于演示，生产环境默认关闭。

## 后台可配置项

以下内容可以直接在网页后台完成，不需要改代码：

- 分类：新增、编辑、启停、删除
- 商品：新增、编辑、价格、排序、状态、单次限购
- 卡密：批量导入、作废
- 支付通道：名称、费率、启停、JSON 配置
- 订单和工单：查看

需要说明：支付宝、微信或聚合支付的商户号、密钥、证书路径、回调地址等信息可以在后台支付通道 JSON 里保存；但如果要真正接入某个支付网关，仍需要为该网关实现“创建支付请求、验签、回调处理”的适配器代码。配置不等于网关协议已经实现。

## 技术栈

- Python 3.12
- Flask
- SQLite
- Gunicorn
- Docker Compose

SQLite 数据默认挂载在宿主机 `./data` 目录，容器重建不会删除业务数据。

## 目录说明

```text
app/                  Flask 应用代码、模板和静态文件
data/                 SQLite 数据目录，本地运行后生成，不提交 Git
docs/                 架构说明、Telegram 入群手册（telegram.md）
scripts/install.sh    全新 VPS 一键安装入口
scripts/setup.sh      交互式部署配置脚本
scripts/deploy.sh     启动或重建脚本
scripts/update.sh     后续一键更新脚本
scripts/diagnose.sh   部署诊断脚本
scripts/dev.ps1       Windows 本地开发启动脚本
schema.sql            数据库结构
docker-compose.yml    Docker Compose 配置
Dockerfile            容器镜像构建文件
```

## VPS 环境要求

推荐系统：

- Ubuntu 22.04 LTS 或 Ubuntu 24.04 LTS
- 1 核 1G 起步，建议 1 核 2G
- 已开放 80/443 端口；如果直接访问容器端口，还需要开放 8080

必需软件：

- Git
- Docker Engine
- Docker Compose Plugin

建议在 VPS 上使用 `root` 登录，或先执行 `sudo -i` 后再运行安装脚本。脚本兼容 root 和 sudo 用户，但 Docker 权限最少会省掉一类常见问题。

## 推荐部署方式

如果是全新 Ubuntu VPS，推荐直接运行一键安装入口：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/RHCloud1/Card-issuance/main/scripts/install.sh)
```

如果已经克隆过仓库，可以进入项目目录后重新跑交互配置：

```bash
git pull --ff-only
chmod +x scripts/*.sh
./scripts/setup.sh
```

脚本会依次处理：

1. 安装 Git、Docker 和 Docker Compose Plugin
2. 克隆项目到 `/opt/card-issuance`（非 root 用户为 `~/card-issuance`；需要其他目录时在命令前加 `INSTALL_DIR=/你的目录`）
3. 询问部署模式
4. 询问域名（或端口）、管理员账号和密码，并核对域名解析、端口占用和密码强度
5. 生成 `.env`
6. 生成 `docker-compose.override.yml`
7. 如果选择 HTTPS，自动生成 Caddy 配置并申请证书
8. 构建并启动容器
9. 输出真实前台和后台访问地址

### 容器 DNS 默认值

`setup.sh` 会在 `.env` 中写入以下默认 DNS。这些设置只作用于本项目的 Docker Compose 容器，不会修改 VPS、Docker 守护进程或同机其他容器的 DNS：

```dotenv
CONTAINER_DNS_PRIMARY=1.1.1.1
CONTAINER_DNS_SECONDARY=8.8.8.8
```

如需使用自己的 DNS，编辑 `.env` 中这两个值后重新创建容器：

```bash
docker compose up -d --force-recreate
```

## 443 和 8080 的区别

`8080` 是应用容器内部 HTTP 服务端口。直接访问时地址类似：

```text
http://你的域名或IP:8080/
```

如果浏览器访问 `https://域名:8080`，通常会失败，因为 8080 上跑的是 HTTP，不是 HTTPS。

如果想使用常规的：

```text
https://你的域名/
```

就需要在应用前面放一个能处理 HTTPS 证书的入口。本项目交互脚本默认推荐 **Caddy**，它会监听 80/443，自动申请 Let's Encrypt 证书，并反向代理到应用容器。

选择 HTTPS 模式时，宿主机 TCP `80` 和 `443` 默认明确由 Card Issuance 的 Caddy 使用。安装程序会在构建前检查这两个端口；发现已有监听时会输出 `ss` 监听信息和 Docker 端口映射，但不会停止或修改任何现有服务。

同一台 VPS 上运行的 V2bX 等节点不能同时占用 TCP `80` 或 `443`。请将这些节点改用其他 TCP 端口，或者在 setup.sh 中选择模式 3，由现有的 Nginx、宝塔或外部反向代理负责 HTTPS。

也就是说：

- 临时测试：可以选 HTTP 直连端口，例如 8080
- 正式使用：建议选 HTTPS + Caddy，直接走 443

无论哪种方式，都需要确认 VPS 防火墙和云厂商安全组放行对应端口。

## 部署后打不开的排查

先确认访问地址和部署模式匹配：

- HTTPS + Caddy：访问 `https://你的域名/`，不要加 `:8080`
- HTTP 直连端口：访问 `http://你的域名或IP:端口/`
- `https://域名:8080` 基本一定不对，因为 8080 默认不是 HTTPS

然后在项目目录执行诊断：

```bash
cd /path/to/card-issuance
chmod +x scripts/diagnose.sh
./scripts/diagnose.sh
```

常见原因：

- DNS 还没有指向当前 VPS
- 云厂商安全组或系统防火墙没有放行 80/443 或直连端口
- 域名开启了代理/CDN，但源站端口没有放行
- Caddy 申请证书失败，可以看 `docker compose logs -f caddy`
- 应用容器没启动，可以看 `docker compose ps` 和 `docker compose logs -f card-issuance`

## 手动安装 Docker

Ubuntu/Debian 可以使用项目内脚本：

```bash
curl -fsSL https://raw.githubusercontent.com/RHCloud1/Card-issuance/main/scripts/install-docker-ubuntu.sh -o install-docker-ubuntu.sh
bash install-docker-ubuntu.sh
```

也可以在克隆项目后执行：

```bash
chmod +x scripts/install-docker-ubuntu.sh
./scripts/install-docker-ubuntu.sh
```

安装完成后检查：

```bash
docker --version
docker compose version
```

## 手动首次部署

克隆仓库：

```bash
git clone https://github.com/RHCloud1/Card-issuance.git card-issuance
cd card-issuance
```

运行交互式配置：

```bash
chmod +x scripts/*.sh
./scripts/setup.sh
```

脚本只询问部署必须的信息：

- 部署模式：
  1. HTTPS + 内置 Caddy（推荐）
  2. HTTP 直连端口（仅测试）
  3. 本机已有 Nginx / 宝塔等反向代理
- 模式 1：域名。脚本会核对 A / AAAA 记录是否指向本服务器，解析不到或指向别处时默认停下让你修改（证书反复申请失败会被 Let's Encrypt 限流）
- 模式 2：公开 IP 或域名（默认自动检测的公网 IP）、端口（检查是否被占用）
- 模式 3：买家访问的地址（如 `https://shop.example.com`）、本机端口
- 管理员账号（3-64 位，不含空格，建议用邮箱）和管理员密码（至少 12 位、两次一致、不能是示例密码或与账号相同）

写入配置前会显示汇总并要求确认。其余设置使用默认值：后台路径随机生成（部署完成时显示），站点名称默认 `Card Issuance`、订单 15 分钟过期，可在 `.env` 中修改 `APP_NAME`、`ORDER_EXPIRE_MINUTES` 后执行 `docker compose up -d`。管理员账号是有效邮箱时会作为 Let's Encrypt 联系邮箱。

再次运行 `setup.sh` 会先确认，并把旧的 `.env`、`Caddyfile`、`docker-compose.override.yml` 备份为 `*.bak-时间`，原 `APP_SECRET` 保留不变；数据库不受影响。只升级程序请用 `update.sh`。

访问：

- 前台：脚本结束时输出的 `前台`
- 后台：脚本结束时输出的 `管理后台`

## 宝塔、Nginx 或 Caddy

如果你不用本项目内置 Caddy，在 `setup.sh` 中选择模式 3（已有反向代理）：应用端口只绑定 `127.0.0.1`，并自动设置 `TRUSTED_PROXY_COUNT=1`，由宝塔、Nginx 或外部反向代理负责域名和 HTTPS。这种架构适用于需要保留同机 V2bX、Nginx 或其他服务占用 TCP `80/443` 的场景。

如果反代服务和应用在同一个 Docker 网络里，反向代理目标可以是：

```text
http://card-issuance:8080
```

如果宝塔或 Nginx 在宿主机上运行，并选择了 HTTP 直连端口，则目标通常是：

```text
http://127.0.0.1:8080
```

Nginx 宿主机示例：

```nginx
server {
    listen 80;
    server_name example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

手动配置时，端口映射请只绑定本机，例如 `docker-compose.override.yml` 里写 `"127.0.0.1:8080:8080"`，并在 `.env` 设置 `TRUSTED_PROXY_COUNT=1`。如果端口仍对公网开放，任何人都能绕过 Nginx 直连并伪造 `X-Forwarded-For`，使登录和取卡密码的失败次数限制失效；反过来不设 `TRUSTED_PROXY_COUNT`，所有买家会被识别成同一个 IP，一个人就能把所有人锁住。

生产环境请务必启用 HTTPS：HTTP 下管理员密码、取卡密码和卡密都以明文在网络上传输。

## 后续一键更新

进入项目目录：

```bash
cd /path/to/card-issuance
```

执行：

```bash
chmod +x scripts/update.sh
./scripts/update.sh
```

更新脚本会执行：

1. 检查当前目录是否为 Git 仓库
2. 检查 `.env` 是否存在
3. 通过运行中的应用容器生成 SQLite 一致性快照，再归档到 `backups/`
4. `git pull --ff-only`（忽略文件权限差异）
5. `docker compose up -d --build`
6. 检查应用 HTTP 服务（内置 Caddy 模式同时验证 HTTPS）后清理无用 Docker 镜像

2026-11-19 之前用一键脚本安装的，第一次更新若提示 `Your local changes to the following files would be overwritten by merge: scripts/check-ready.sh`，是旧版安装脚本改了文件权限所致，先执行一次 `git checkout -- scripts/check-ready.sh` 再运行 `./scripts/update.sh` 即可，之后不会再出现。

备份失败或启动检查失败时脚本会返回非零退出码，不会报告更新成功。执行更新前应用容器需要处于运行状态；当前脚本不提供自动版本回滚。

业务数据在 `data/` 中，不会因为容器重建而丢失。

### 安装全局更新命令（推荐）

在服务器上执行一次（把路径换成实际项目目录）：

```bash
cat > /usr/local/bin/card-update <<'EOF'
#!/usr/bin/env bash
exec /opt/card-issuance/scripts/update.sh "$@"
EOF
chmod +x /usr/local/bin/card-update
```

以后 GitHub 上有新提交，在服务器任意目录执行 `card-update` 即可完成备份、拉取、重建和健康检查。

### 与使用 80 端口的服务共存（只用 443）

如果同机的 V2bX/Xray 等以 HTTP 模式申请证书（需要临时占用 TCP 80），内置 Caddy 可以只占 443，用 TLS-ALPN 方式申请证书：

- `docker-compose.override.yml` 的 `caddy.ports` 只保留 `"443:443"`
- `Caddyfile` 在全局块加 `auto_https disable_redirects`，站点块加：

```caddy
tls {
    issuer acme {
        disable_http_challenge
    }
}
```

代价是 `http://` 不会自动跳转，买家需直接访问 `https://`。

## 常用维护命令

查看容器状态：

```bash
docker compose ps
```

查看日志：

```bash
docker compose logs -f
```

重启：

```bash
docker compose restart
```

停止：

```bash
docker compose down
```

重新构建：

```bash
docker compose up -d --build
```

备份数据库：

```bash
mkdir -p backups
umask 077
snapshot="backups/card-issuance-$(date +%Y%m%d-%H%M%S).sqlite3"
docker compose exec -T card-issuance python - --output - < scripts/backup.py > "$snapshot"
```

请检查命令退出状态并保留成功生成的快照，不要直接打包运行中的数据库和 WAL 文件。快照是独立 SQLite 数据库；恢复时先停止应用、保留现有数据，再将快照放回配置的数据库路径，移走旧的 `-wal`/`-shm` 文件，并恢复容器需要的文件权限。正式使用前应先在隔离环境演练恢复。

## 本地开发

Windows PowerShell：

```powershell
.\scripts\dev.ps1
```

默认本地开发账号：

- 用户名：`admin@example.com`
- 密码：`admin-dev-password`

生产账号密码不要写入代码仓库，应通过 `.env` 设置。

`dev.ps1` 会显式开启模拟支付，仅供本地演示。其他启动方式需要设置 `ENABLE_MOCK_PAYMENTS=1`，并确认后台模拟通道已开启；生产部署保持 `ENABLE_MOCK_PAYMENTS=0`（`APP_BASE_URL` 不是 localhost 时开启会拒绝启动）。这个环境开关关闭时，即使数据库通道被开启，模拟下单和模拟成功接口仍不可用。

本地回归检查：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

Linux 下另外执行部署脚本回归：

```bash
bash tests/scripts/deployment_scripts_test.sh
```

应用测试使用临时数据库；部署脚本回归使用模拟命令，不执行真实安装或申请证书。仓库附带 GitHub Actions 工作流，覆盖 Python 3.12 和 3.13。

## 后台路径安全

后台登录按 IP 限制失败次数（默认 15 分钟内失败 5 次即锁定，可用 `LOGIN_MAX_FAILURES` / `LOGIN_LOCK_MINUTES` 调整）。应用在反向代理后面时需设置 `TRUSTED_PROXY_COUNT=1` 才能识别真实 IP；端口直接对外时保持 0，否则攻击者可以伪造 `X-Forwarded-For` 绕过限制。

后台路径不要写死在代码或公开文档里。项目通过 `.env` 的 `ADMIN_PATH` 配置后台入口：

```env
ADMIN_PATH=/替换成你自己的后台路径
```

后台登录地址为：

```text
https://你的域名 + ADMIN_PATH + /login
```

示例：如果 `ADMIN_PATH=/my-panel-2026`，后台就是：

```text
https://你的域名/my-panel-2026/login
```

不要把真实 `ADMIN_PATH` 提交到 Git。生产服务器只需要把它写在 `.env` 里。隐藏后台路径只能减少扫描噪音，不能替代强密码、HTTPS、备份、最小权限和必要的访问控制。

## USDT 收款（TRC20）

不需要申请任何支付接口，也不需要把私钥放到服务器上，只需要一个 TRON 钱包地址。

**开启步骤**

1. 后台 → 支付 → `usdt_trc20` → 配置，至少填写：
   ```json
   {
     "address": "你的 TRON 收款地址（T 开头）",
     "cny_per_usdt": "7.20",
     "trongrid_api_key": "在 trongrid.io 免费申请，强烈建议填写"
   }
   ```
2. 勾选启用并保存。地址或汇率不合法时无法启用。
3. 买家下单选择 USDT，订单页会显示应付的精确金额、收款地址和二维码，页面自动轮询到账状态。

**工作原理**

- 商品仍以人民币定价，下单时按 `cny_per_usdt` 换算并锁定 USDT 金额（向上取到 `amount_step`，默认 0.01）。
- 同一时间的待支付订单会分配不同尾数，例如 1.72 / 1.73 / 1.74，系统按“精确金额 + 时间窗口”识别是哪一单。尾数只有两位小数（`amount_step` 0.01），先用标价本身，被占用才往上加 0.01；`CRYPTO_AMOUNT_BOTH_WAYS=1` 时上下交替（10.00、10.01、9.99、10.02、9.98…），同样的名额下买家多付或少付都只有一半。每个网络最多 `max_slots`（默认 100）个尾数。
- 一个尾数用过后要过一段时间才再分配（防止旧买家的重复付款或迟到付款记到新订单上）：已付款的订单 `CRYPTO_PAID_HOLD_MINUTES`（默认 1440，即 1 天），没付款过期的订单 `CRYPTO_UNPAID_HOLD_MINUTES`（默认 2880），但不会短于迟到扫描窗口 `CRYPTO_LATE_SCAN_MINUTES`（默认 360）。想让没付款的订单尽快让出金额，就把后两个一起调小（例如都设 20）；超过窗口才到的付款不会自动对上，留在“链上入账”页人工指派。一笔入账若可能对应多笔订单，也不自动发卡。后台更换收款地址后，旧地址上的未完成订单会继续按旧地址对账。
- 每个 worker 有一个后台线程每 `CRYPTO_WATCH_INTERVAL` 秒（Docker 默认 30）查询 TronGrid 已确认的 USDT 入账，数据库租约保证多个 worker 不会重复查询；没有待支付订单时不发任何请求。买家停留在订单页时也会在后台线程触发最多每 10 秒一次的查询，状态接口本身只读数据库，不会占住 Web worker。
- 每笔链上交易号只能使用一次；只认官方 USDT 合约，假币转账会被忽略。
- 商品按 USD 或 USDT 计价时按 1:1 收 USDT，不经过汇率；只有人民币计价才使用 `cny_per_usdt`。
- 订单页超时后再到账：如果区块时间早于订单截止时间（只是扫描滞后），会重新预占库存并正常发卡；真正迟到的付款会标记订单为异常、不发卡，并在后台“链上入账”里留下记录。
- 金额输错、迟到或无法匹配的入账：后台“链上入账”可填订单号“指派并发卡”；“订单”页也可以填写收款凭证手动“确认收款并发卡”。
- 后台“订单”页可以“关闭订单”（待付款的立即过期、释放库存；关闭后才到账的钱仍会被识别，记为异常）和“删除”已过期且没有任何收款记录的订单（要等迟到付款的观察期 `CRYPTO_UNPAID_HOLD_MINUTES` 过去）。

**注意事项**

- 不填 `trongrid_api_key` 时 TronGrid 免费额度很低，容易返回 429。
- 买家从交易所提币时，部分交易所会从提币金额中扣手续费，导致到账金额不对，订单页已提示买家。
- 汇率是固定配置，币价波动时请在后台更新 `cny_per_usdt`。
- 测试可以把 `api_base` 改为 `https://nile.trongrid.io`、`token_contract` 改为 Nile 测试网 USDT 合约地址。
- 收款地址建议使用单独的钱包，定期把余额转到冷钱包。

### BEP20（BSC）

后台另有一个「USDT (BEP20 / BSC)」通道，和 TRC20 可以同时启用，买家下单时自选网络。两个通道的唯一金额各自分配，互不挤占。
- 配置填 0x 开头的 BSC 收款地址即可（不校验大小写校验和，请仔细核对）。默认用公共节点 `https://bsc-rpc.publicnode.com` 的 `eth_getLogs` 查 USDT 合约（`0x55d3…7955`，18 位小数）发往收款地址的 Transfer 事件，只看已最终确认（finalized）的区块，不需要 API key；`block_range` 是节点单次查询的区块数上限（publicnode 为 10000）。
- 金额按 6 位小数保存，18 位小数里更细的零头舍去。
- 付款页会醒目提示只能用 BSC 网络：以太坊、Polygon、Arbitrum 等网络的地址和 BSC 一样，钱包不会报错，但钱不会到这条链上。

## 面板付款（易支付网关）

本站可以当作“易支付”网关，让 Xboard 等面板直接用自带的易支付插件收 USDT（TRC20 / BEP20），钱直接进你的地址，不经过第三方。
1. `.env` 设置 `EPAY_PID`、`EPAY_KEY`（至少 16 位随机字符），按需设置价格表 `EPAY_PRICE_MAP`（例如 `25:3.5,70:10`，面板金额正好等于表里的人民币价时按表收 USDT）、`EPAY_CNY_PER_USDT`、`EPAY_ROUND_TO`，重启。
2. 面板后台新增支付方式，选“易支付”插件：网关地址填本站网址（不带末尾斜杠），商户号、密钥同上。
3. 用户在面板结账后跳到本站，选网络、按页面金额转账；到账后本站带签名回调面板（返回 `success` 才算送达，失败会按 1 分钟到 24 小时的间隔重试），付款页提供“返回面板”。

细节：
- 只接受签名正确的请求；同一面板订单号的金额和回调地址不能改。面板只校验签名、不核对金额，所以只有收足钱的订单才会回调。
- 面板订单和卡密订单在同一张订单表里，共用唯一金额分配和链上匹配，同一地址上不会撞金额。
- 过期后才到账的付款不会自动回调（面板订单可能已被取消），在后台「订单」里核实后确认收款即可补发回调；换网络后旧网络也付了钱的，记为异常提醒退款。
- 后台「面板付款」页可以看到每笔请求、回调状态，并可重发回调。

## 客户端 App 购买接口

`/api/app/*`（代码在 `app/api.py`）让客户端 App 直接列商品、下单、显示收款地址、取卡密，不用打开网页。只在默认站点上提供，只卖发卡密的商品，每单 1 件。
- `GET /api/app/products`：在售商品、价格文字、每个商品能用的付款方式
- `POST /api/app/orders`：表单 `product_id`、`contact`（邮箱）、`query_password`（6-20 位）、`payment_provider`，返回付款信息和查看凭证 `token`
- `GET /api/app/orders/<订单号>`：请求头 `X-Order-Token` 带凭证，返回状态和剩余付款秒数 `seconds_left`，付款成功后带卡密

下单限额、唯一金额、到账匹配和网页完全一样，邮箱 + 取卡密码也能在网页上查到这张订单。价格、币种、付款方式都由接口下发，后台改了不用更新 App；没有任何通道收这个币种时，商品的 `methods` 为空，和网页一样买不了。

App 通过别的反向代理访问时，要让本站拿到买家真实 IP，否则所有人会共用同一个 IP 的下单限额。

## Telegram 入群

商品的「发货方式」可以选「Telegram 入群」：不用导入卡密，买家付款到账后，机器人给商品里的每个群 / 频道各生成一条 `member_limit=1` 的邀请链接，私聊发给买家。链接只能进一个人；进群后就是普通成员，永久有效。完整的配置和使用步骤见 [docs/telegram.md](docs/telegram.md)。

- 机器人 token 在后台「Telegram」页填写，存在数据库里；同一页可以一键设置机器人的菜单命令和简介。
- 一个商品可以填多个群 ID（一行一个），就是套餐；付款后每个群一条链接，任何一个失败就整单撤销重试。
- 买家可以直接在机器人里买：`/start` 列出套餐 → 选 USDT 网络 → 机器人下单并发金额和地址 → 到账后自动发入群按钮；`/orders` 重新获取。网页下单的买家在付款页点「用 Telegram 接收入群链接」，也由机器人私聊发。
- 付款验证仍然是发卡系统的链上对账；只有记为已付款的订单才会生成链接。
- 订单绑定买家的 Telegram 账号；有人用订单链接进群会记在订单上，不是下单账号的在后台标红。
- 退群补发（`TELEGRAM_REISSUE=1` 开启，默认关闭）：本人用订单链接进过群、现在确认已退出（不是被移出），每个群可以在机器人里自助补发一次。
- 机器人用长轮询收消息，跟扫描线程一起开关（`CRYPTO_WATCH_INTERVAL` > 0）。同一个机器人只能在一台服务器上收消息，也不要设 webhook。

## 多前端

默认一个部署就是一个店。需要时可以在后台「站点」页加站点，一个后台、一个数据库挂多个域名的店面：
- 每个站点一个域名，有自己的站名、配色（`sites.THEMES`）和用语（卖卡密 / 自助入群）。没有对上任何站点的域名（包括直接用 IP 访问）显示「默认站点」，也就是 `.env` 里的 `APP_NAME` / `SITE_THEME` / `SITE_KIND`。
- 每个商品只属于一个站点（商品编辑页的「所属站点」），只在那个站点的域名上显示和购买；别的域名上访问它的购买页是 404。
- 订单、工单记下站点；订单页、订单查询只认本站的订单，买家看不出几个站是一起的。后台订单、工单、商品列表都显示站点。
- 收款地址、唯一金额、链上对账、Telegram 机器人所有站点共用，几个站的订单不会撞金额（不需要 `CRYPTO_AMOUNT_PARITY`）。易支付网关只在默认站点上。
- 停用的站点，它的域名整站 404（不会退回去显示默认站点）。有商品的站点不能删除。
- `ADMIN_HOST`：后台专用域名。设置后后台只在这个域名上开放，其他域名访问后台路径 404；这个域名上除了后台也只有 404，不会暴露后台地址。
- 新站点的域名要解析到本机，并加到反向代理里（内置 Caddy 就在 Caddyfile 里加一个站点块，反代到同一个 `card-issuance:8080`）。

### 站点主题和用语

同一套代码可以部署成外观不同的店（多前端时在「站点」页给每个站点选；单站时用下面两个变量）：
- `SITE_THEME=nightfall`：夜幕紫配色（深色模式偏影院感）和电影票 + 播放键图标；图标文件在 `app/static/sites/nightfall/`，其中 `avatar-640.png` 可以直接当 Telegram 机器人头像，`logo.svg` 是原稿。新加主题：在 `style.css` 里加一组 `:root[data-site="名字"]` 变量，在 `app/static/sites/名字/` 放同名图标文件，再登记到 `main.py` 的 `SITE_THEMES`。
- `SITE_KIND=telegram`：自助入群站，前台标题和“卡密 / 取卡密码”改叫“自助入群 / 入群链接 / 查询密码”。

### 首页教程链接

`GUIDE_LINK_TEXT` 是首页说明文字下面那行链接的文字，`GUIDE_LINK_URLS` 是网址，每个站点一个：`default=https://example.com/guide,join.example.com=https://example.net/guide`。站点没写网址就不显示，不会用默认站点的。

### 两家店共用一个收款地址

两个独立部署的店（比如一个卖卡密、一个卖入群）用同一个 USDT 地址时，两边都按金额认领入账，同时有相同金额的待付订单就可能认错。设置 `CRYPTO_AMOUNT_PARITY`：一家 `even`、一家 `odd`，各自只生成偶数分 / 奇数分的金额（例如 10.00、10.02… 和 10.01、10.03…），并把另一种尾数的入账记为「已忽略」，不会认领。两家都要设置才能保证不撞；只设一家时，另一家的金额仍可能落到它那一半。

## 支付接入策略

当前 `mock` 是模拟支付，只用于测试自动发卡流程，默认关闭。模拟接口同时检查环境开关、通道启用状态和订单通道，不能给其他支付通道的订单发货。

真实支付宝/微信/聚合支付接入需要：

- 商户号
- 应用 ID
- API 密钥或证书
- 支付回调地址
- 支付返回地址
- 签名和验签规则
- 金额校验
- 幂等处理

后台支付通道配置页可以保存这些参数，但网关适配器代码仍需要按具体支付服务商文档实现。

不建议把错报类目或规避风控作为系统设计的一部分。实际申请类目应尽量和真实业务一致。

## 自动发卡流程

1. 用户选择商品并填写联系邮箱。
2. 系统创建订单并预占对应数量卡密。
3. 用户进入收银台。
4. 支付成功回调进入系统（USDT 为链上入账扫描）。
5. 系统验签、校验金额并执行发卡。
6. 预占卡密改为已售。
7. 用户在订单页或订单查询页看到卡密。

支付宝/微信的第 3—5 步仍需开发；USDT (TRC20) 已实现完整流程。设置过取卡密码的订单由下单浏览器自动获得查看权限；其他浏览器必须正确验证密码，订单页和查询页使用同一套授权检查。旧版本留下的无密码订单只能由下单浏览器查看，其他情况请通过工单由管理员处理。后台“确认收款”可填交易号或 tronscan 链接，系统会提取交易哈希并直接认领已登记的入账，同一笔钱不能补发第二单；已发货订单不能再认领新的入账（多付的钱留在“未匹配”里提醒退款）。认领入账、记录支付和发卡在同一个数据库事务里完成。一笔交易里有多笔转账时，第 2 笔起记为 `交易号#2`。还有未结清的 USDT 订单时，不能修改代币合约和接口地址。

库存预占、履约和过期释放在事务中处理；已预占或已售出的卡密不能作废。过期、金额不符或预占缺失的异常履约会保留支付事件并释放剩余预占，避免库存一直被占用。异常订单可在后台手动确认收款补单发卡；退款需要线下处理。

## GitHub 上传

首次上传建议使用 GitHub CLI：

```bash
gh auth login
gh repo create RHCloud1/Card-issuance --public --source=. --remote=origin --push
```

如果仓库名必须显示为 `Card issuance`，GitHub URL 中仍会转成类似 `Card-issuance` 的路径；仓库展示名可以在 GitHub 网页设置里调整。

## 参考

业务逻辑参考了 dujiaoka 的商品、卡密、订单和支付回调模型，但没有 fork 旧项目。支付层采用统一适配器设计，避免每个网关散落一套发货逻辑。
