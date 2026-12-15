# 2026-12-12 ~ 12-15 Telegram 机器人购买、多群套餐、USDT 尾数两头用

提交：29fd3dd、e19d3c3、5da2d44、1ba5152、6b5ceb4、b31d040、ac3e9ff、2d45fa1。使用说明见 [docs/telegram.md](../telegram.md)，这里记设计和取舍。

## 背景

ec63d79 起已有「Telegram 入群」商品：付款后生成一条 `member_limit=1` 的邀请链接，显示在订单页上。店主想要的是机器人优先的流程：推广群里放机器人 → 机器人列套餐 → 买家付 USDT → 到账后机器人私聊发入群按钮。另外一个商品要能包含多个群，并且唯一金额的尾数要尽量小。

## 改动

### 1. 多群套餐（29fd3dd）

- `products.tg_chat_id` 改为一行一个群 ID，最多 `MAX_CHATS = 10` 个；后台表单逐个校验。
- 发货时每个群各生成一条一次性链接。**要么全部成功，要么全部撤销**（`revokeChatInviteLink`）并整单重试，不会只发一半。
- 发货内容每行 `chat_id<TAB>群名<TAB>链接`（6b5ceb4 起带 chat_id）。旧格式 `群名<TAB>链接` 和单独一个链接仍能解析，旧订单照常显示。
- 生成链接有租约 `telegram:deliver`，同一时间只有一个进程在生成，避免一单拿到两套链接。

### 2. 订单绑定 Telegram 账号（29fd3dd、e19d3c3、5da2d44）

- 每笔入群订单下单时生成 `orders.tg_claim`（`token_urlsafe(24)`）。网页订单页的「用 Telegram 接收入群链接」按钮是 `t.me/<bot>?start=<claim>`。**第一个**用这个码打开机器人的账号绑定到 `orders.tg_user_id`，别的账号再用会被拒绝。付款前、付款后都能绑定；绑定后一到账就自动私聊发链接。
- 机器人里直接下单：`/start` 列出上架的入群商品 → 选商品 → 选 USDT 网络 → `create_order(tg_user_id=…)`。这种订单的联系人记为 `tg:<用户ID>`，没有邮箱和查询密码；机器人发来的付款页链接带 `?k=<claim>`，用来授权查看订单页。同一个人、同一商品、同一网络在付款时限内重复下单，会复用原来那笔待付款订单。
- 群里发 `/start` 或 `/buy`：机器人只回一个跳到私聊的按钮（订单必须绑定到个人账号）。
- 后台「设置机器人菜单和简介」按钮依次调用 `setMyCommands`、`setMyDescription`、`setMyShortDescription`。

### 3. 收消息：长轮询 + 租约

- 消息靠 `getUpdates` 长轮询收取，在后台线程里跑，`CRYPTO_WATCH_INTERVAL > 0` 时才开启。用租约 `telegram:poll`（90 秒，每轮续期）保证多个 gunicorn worker 里只有一个在收。消息位置存 `telegram:offset`，换进程也不会重复处理。
- 同一个 token 只能有一处在收消息：两台服务器同时收会 409 Conflict，错误存在 `telegram:poll_error`，后台「Telegram」页显示出来。
- 机器人在哪些群里存 `telegram:chats`（群里有消息或机器人被设为管理员时记下），后台列出来方便复制 ID。

### 4. 进群记录（e19d3c3）

- `allowed_updates` 包含 `chat_member`（机器人必须是管理员才收得到）。有人通过名字以「订单 」开头的链接进群时，记到那笔订单的 `orders.tg_joins`，每行 `时间、群名、用户ID、名字、chat_id`。
- 进群的人不是绑定账号时，后台订单列表标红「不是领取人」。只记得到通过订单链接进群的人。

### 5. 退群补发（6b5ceb4，b31d040 起默认关闭）

- 需要 `TELEGRAM_REISSUE=1` 开启。补发前提：本人用这笔订单的链接进过这个群；`getChatMember` 显示 `left`（被移出 / 封禁的不补发）；这个群还没补发过（每群一次，记在 `orders.tg_reissues`）。补发时撤销旧链接。
- 默认关闭的原因：店主不想处理「链接最初是谁用掉的」这类争议，退群后需要重新进群的走人工。

### 6. USDT 唯一金额：两头用、占用时间可配（b31d040）

- `CRYPTO_AMOUNT_BOTH_WAYS=1` 时，候选金额按 标价、+0.01、−0.01、+0.02、−0.02… 的顺序取，永远不会低于一档（0.01）。同样多的名额，偏离标价的幅度减半。默认关闭，以免改变已经部署的站点的行为。
- 原来写死的时间改成可配置：迟到付款扫描窗口 `CRYPTO_LATE_SCAN_MINUTES`（默认 360）、已付款订单占用金额的时间 `CRYPTO_PAID_HOLD_MINUTES`（默认 1440）、没付款过期订单占用的时间 `CRYPTO_UNPAID_HOLD_MINUTES`（默认 2880，但不会短于迟到窗口）。
- 已付款订单也要占一段时间：防止买家重复转账时，这笔款被认到刚好分到同一金额的新订单上。没付款的订单占用时间跟迟到窗口一样长，就能在窗口结束后马上让出金额；窗口之后才到的付款留在「链上入账」页人工指派。

### 7. 网络重试（ac3e9ff）

`call()` 遇到网络层错误（连接被重置、超时）最多试 `NETWORK_ATTEMPTS = 3` 次，每次间隔 0.5 秒 × 第几次。Telegram 自己返回的错误（HTTPError）不重试。起因：部署环境到 Telegram 偶尔出现 IPv4 连接被重置，批量建商品时有一个套餐的群检查失败。

### 8. 加群限速提示、后台排版（2d45fa1）

- Telegram 会限制一个账号短时间内连续加入的群数（实测 14 秒内进了 5 个后，客户端提示「尝试次数过多，稍后再试」），没用过的链接不受影响。订单里的群数 ≥ `JOIN_LIMIT_HINT_FROM = 5` 时，机器人消息和订单页都加一句提示。
- 后台表格：套餐的多个群 ID 原来挤在一格里，按最大内容宽度撑开表格，中文短列（状态、排序）被压成一字一行。现在后台页面不限最大宽度，表头和短列不换行，单元格最小 4em，套餐的群 ID 折叠成「N 个群」，操作列 `td.actions` 不再是 flex（否则下边框和整行对不齐）。样式都限定在后台（`.with-admin-nav`），不影响前台。

## 数据变化

只加列和索引，旧代码也能读新库：

- `orders`：`tg_claim`、`tg_user_id`、`tg_joins`、`tg_reissues`，以及索引 `idx_orders_tg_claim`
- `app_state` 新键：`telegram:poll`、`telegram:offset`、`telegram:chats`、`telegram:username`、`telegram:poll_error`、`telegram:deliver`

## 已知限制

- 频道 / 群开了「需要审核」（join_by_request）不影响订单链接：带 `member_limit` 的链接不能同时要求审核。机器人不处理入群申请。
- 2026-12 之前发的链接没有记 chat_id，不能自动补发。
- 普通群升级为超级群后群 ID 会变，要在商品里改成新 ID。

## 测试

`tests/test_telegram.py` 用 `FakeTelegram`（按方法名返回结果，可以模拟没有权限、单个群失败、成员状态）覆盖：套餐、全撤销重试、绑定码只认第一个账号、机器人内下单、群里 `/start`、进群记录、补发开关和补发条件、两头尾数、短占用、网络重试、群多时的提示、后台套餐显示。共 136 个用例通过（Python 3.12）。跑测试的环境不能带部署用的 `ADMIN_HOST`，否则后台路由在测试里会 404：建议用 `env -i PATH=… HOME=/tmp python -m unittest discover -s tests`。
