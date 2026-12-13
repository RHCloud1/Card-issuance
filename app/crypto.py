"""USDT 收款（TRC20 / BEP20）：固定收款地址 + 唯一金额匹配 + 链上到账自动发卡。

工作方式
--------
1. 下单时按后台配置的汇率把人民币金额换算为 USDT，并在同一收款地址的
   未完成订单之间分配一个唯一的“尾数”（例如 13.71 / 13.72 / 13.73）。
2. 买家向收款地址转入精确金额。
3. 后台线程（或买家停留在订单页时的状态轮询）拉取该地址已确认的 USDT 入账
   （TRON 用 TronGrid 接口，BSC 用公共节点的 eth_getLogs），按“金额 + 时间窗口”匹配订单并发卡。
4. 每笔链上交易号只会被使用一次；无法匹配的入账会记录下来，
   管理员可以在后台手动指派给订单。

不需要私钥，也不需要第三方支付商户号，只要一个钱包地址。每个网络是一个独立的收款通道，
唯一金额和匹配都按通道分开。
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_UP, Decimal, InvalidOperation
from functools import lru_cache

from flask import current_app

from .db import fetch_all, fetch_one, get_db, utcnow

PROVIDER_TYPE = "usdt_trc20"
BSC_PROVIDER_TYPE = "usdt_bep20"
CRYPTO_TYPES = (PROVIDER_TYPE, BSC_PROVIDER_TYPE)
# 订单和入账里的金额统一按 6 位小数的整数单位保存（BSC 的 18 位小数换算过来）。
USDT_DECIMALS = 6
UNIT = 10**USDT_DECIMALS
MAINNET_USDT_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
DEFAULT_API_BASE = "https://api.trongrid.io"
BSC_USDT_CONTRACT = "0x55d398326f99059ff775485246999027b3197955"
DEFAULT_BSC_RPC = "https://bsc-rpc.publicnode.com"
# ERC20 Transfer(address,address,uint256) 事件
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
# 下面三个时长都可以用环境变量改（分钟），默认值见 main.py 的配置：
# - CRYPTO_LATE_SCAN_MINUTES：订单过期后仍继续扫描多久，用来识别“按时付款但扫描滞后”和“迟到付款”。
# - 一个唯一金额用过之后，要过一段时间才再分给新订单（待支付的订单一直占着），
#   否则旧买家的重复付款或迟到付款会和复用同一金额的新订单混淆，把卡发给新买家。分两种：
#   CRYPTO_PAID_HOLD_MINUTES：已付款的订单（重复付款一般发生在付款后不久）；
#   CRYPTO_UNPAID_HOLD_MINUTES：没付款就过期的订单，至少要覆盖迟到扫描窗口（不够时按窗口算）。


def _minutes(key: str, default: int) -> timedelta:
    try:
        return timedelta(minutes=int(current_app.config.get(key, default)))
    except RuntimeError:  # 没有应用上下文（单独调用工具函数时）
        return timedelta(minutes=default)


def late_scan_window() -> timedelta:
    return _minutes("CRYPTO_LATE_SCAN_MINUTES", 360)


def paid_hold() -> timedelta:
    return _minutes("CRYPTO_PAID_HOLD_MINUTES", 1440)


def unpaid_hold() -> timedelta:
    return max(_minutes("CRYPTO_UNPAID_HOLD_MINUTES", 2880), late_scan_window())


def amount_both_ways() -> bool:
    """尾数两头用：10.00、10.01、9.99、10.02、9.98…，同样的名额下买家多付 / 少付的都只有一半。"""
    try:
        return bool(current_app.config.get("CRYPTO_AMOUNT_BOTH_WAYS"))
    except RuntimeError:
        return False

DEFAULT_CONFIG = {
    "address": "",
    "cny_per_usdt": "7.20",
    "amount_step": "0.01",
    "max_slots": 100,
    "trongrid_api_key": "",
    "api_base": DEFAULT_API_BASE,
    "token_contract": MAINNET_USDT_CONTRACT,
}

BSC_DEFAULT_CONFIG = {
    "address": "",
    "cny_per_usdt": "7.20",
    "amount_step": "0.01",
    "max_slots": 100,
    "rpc_url": DEFAULT_BSC_RPC,
    "token_contract": BSC_USDT_CONTRACT,
    "token_decimals": 18,
    # 公共节点每次 eth_getLogs 最多查多少个区块（publicnode 为 10000）
    "block_range": 10000,
}

# 网络名称（付款页、后台显示）和浏览器交易链接
NETWORKS = {
    PROVIDER_TYPE: {"label": "TRON (TRC20)", "short": "TRC20", "tx_url": "https://tronscan.org/#/transaction/{}"},
    BSC_PROVIDER_TYPE: {"label": "BNB Smart Chain (BEP20)", "short": "BEP20（BSC）", "tx_url": "https://bscscan.com/tx/0x{}"},
}
# 决定“这是哪条链”的配置项：还有未结清订单时不能改（换地址不受限制，旧地址会继续对账）。
NETWORK_KEYS = {PROVIDER_TYPE: ("token_contract", "api_base"), BSC_PROVIDER_TYPE: ("token_contract", "rpc_url")}

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class CryptoConfigError(ValueError):
    pass


@dataclass(frozen=True)
class CryptoConfig:
    address: str
    cny_per_usdt: Decimal
    step_units: int
    max_slots: int
    api_key: str
    api_base: str  # TRON：TronGrid 接口；BSC：节点 RPC 地址
    token_contract: str
    network: str = PROVIDER_TYPE
    token_decimals: int = USDT_DECIMALS
    block_range: int = 0


@dataclass(frozen=True)
class Transfer:
    tx_id: str
    from_address: str
    to_address: str
    units: int
    block_time: str  # 与 utcnow() 相同的 ISO 格式


def is_crypto_provider(provider) -> bool:
    return bool(provider) and provider["provider_type"] in CRYPTO_TYPES


PARITIES = ("any", "even", "odd")
CENT_UNITS = UNIT // 100  # 0.01 USDT


def normalize_parity(value: str | None) -> str:
    value = (value or "any").strip().lower()
    return value if value in PARITIES else "any"


def amount_parity_ok(units: int, parity: str) -> bool:
    """金额是否属于本店：按 0.01 USDT 的个数分奇偶。带更小零头的金额两家店都不会生成，算不属于。"""
    if parity == "any":
        return True
    if units % CENT_UNITS:
        return False
    return (units // CENT_UNITS) % 2 == (0 if parity == "even" else 1)


def current_parity() -> str:
    try:
        return current_app.config.get("CRYPTO_AMOUNT_PARITY", "any")
    except RuntimeError:  # 没有应用上下文（单独调用工具函数时）
        return "any"


def default_config(provider_type: str = PROVIDER_TYPE) -> dict:
    return dict(BSC_DEFAULT_CONFIG if provider_type == BSC_PROVIDER_TYPE else DEFAULT_CONFIG)


def default_config_json(provider_type: str = PROVIDER_TYPE) -> str:
    return json.dumps(default_config(provider_type), ensure_ascii=False, indent=2)


def network(provider_type: str) -> dict:
    return NETWORKS.get(provider_type, NETWORKS[PROVIDER_TYPE])


# ---------------------------------------------------------------- 地址与配置


def _b58decode(value: str) -> bytes:
    number = 0
    for char in value:
        index = _B58_ALPHABET.find(char)
        if index < 0:
            raise ValueError("invalid base58 character")
        number = number * 58 + index
    raw = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    pad = len(value) - len(value.lstrip("1"))
    return b"\x00" * pad + raw


def is_valid_tron_address(address: str) -> bool:
    if not isinstance(address, str) or len(address) != 34 or not address.startswith("T"):
        return False
    try:
        raw = _b58decode(address)
    except ValueError:
        return False
    if len(raw) != 25 or raw[0] != 0x41:
        return False
    payload, checksum = raw[:-4], raw[-4:]
    return hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] == checksum


_EVM_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


def is_valid_evm_address(address: str) -> bool:
    """0x 开头的 40 位十六进制地址（BSC / 以太坊系）。不校验大小写校验和，统一按小写比较。"""
    return isinstance(address, str) and bool(_EVM_ADDRESS.match(address))


def parse_config(config_json: str | dict, provider_type: str = PROVIDER_TYPE) -> CryptoConfig:
    try:
        raw = json.loads(config_json or "{}") if isinstance(config_json, str) else dict(config_json)
    except json.JSONDecodeError as exc:
        raise CryptoConfigError("配置必须是合法 JSON。") from exc
    if not isinstance(raw, dict):
        raise CryptoConfigError("配置必须是 JSON 对象。")
    merged = {**default_config(provider_type), **raw}

    address = str(merged["address"]).strip()
    contract = str(merged["token_contract"]).strip()
    if provider_type == BSC_PROVIDER_TYPE:
        if not is_valid_evm_address(address):
            raise CryptoConfigError("address 不是有效的 BSC 地址（应以 0x 开头，共 42 位）。")
        if not is_valid_evm_address(contract):
            raise CryptoConfigError("token_contract 不是有效的 BSC 合约地址。")
        address, contract = address.lower(), contract.lower()
    else:
        if not is_valid_tron_address(address):
            raise CryptoConfigError("address 不是有效的 TRON 地址（应以 T 开头，34 位）。")
        if not is_valid_tron_address(contract):
            raise CryptoConfigError("token_contract 不是有效的 TRON 合约地址。")
    try:
        rate = Decimal(str(merged["cny_per_usdt"]).strip())
        step = Decimal(str(merged["amount_step"]).strip())
        max_slots = int(merged["max_slots"])
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise CryptoConfigError("cny_per_usdt、amount_step、max_slots 必须是数字。") from exc
    if not rate.is_finite() or rate <= 0:
        raise CryptoConfigError("cny_per_usdt（1 USDT 兑多少人民币）必须大于 0。")
    if not step.is_finite() or step <= 0 or step > 1:
        raise CryptoConfigError("amount_step 必须在 0 到 1 之间，例如 0.01。")
    step_units = step * UNIT
    if step_units != step_units.to_integral_value():
        raise CryptoConfigError("amount_step 最多 6 位小数。")
    if not 1 <= max_slots <= 1000:
        raise CryptoConfigError("max_slots 必须在 1 到 1000 之间。")
    if provider_type == BSC_PROVIDER_TYPE:
        rpc_url = str(merged["rpc_url"]).strip()
        if not rpc_url.startswith("https://"):
            raise CryptoConfigError("rpc_url 必须是 https 地址。")
        try:
            decimals = int(merged["token_decimals"])
            block_range = int(merged["block_range"])
        except (TypeError, ValueError) as exc:
            raise CryptoConfigError("token_decimals、block_range 必须是整数。") from exc
        if not USDT_DECIMALS <= decimals <= 36:
            raise CryptoConfigError("token_decimals 应在 6 到 36 之间（BSC 上的 USDT 是 18）。")
        if not 100 <= block_range <= 100000:
            raise CryptoConfigError("block_range 应在 100 到 100000 之间。")
        return CryptoConfig(
            address=address, cny_per_usdt=rate, step_units=int(step_units), max_slots=max_slots,
            api_key="", api_base=rpc_url, token_contract=contract,
            network=BSC_PROVIDER_TYPE, token_decimals=decimals, block_range=block_range,
        )
    api_base = str(merged["api_base"]).strip().rstrip("/")
    if not api_base.startswith("https://"):
        raise CryptoConfigError("api_base 必须是 https 地址。")
    return CryptoConfig(
        address=address,
        cny_per_usdt=rate,
        step_units=int(step_units),
        max_slots=max_slots,
        api_key=str(merged["trongrid_api_key"]).strip(),
        api_base=api_base,
        token_contract=contract,
    )


def units_to_text(units: int | None) -> str:
    """6 位整数单位转展示文本，去掉多余的 0 但至少保留 2 位小数。"""
    if units is None:
        return ""
    text = f"{Decimal(units) / UNIT:.6f}".rstrip("0")
    whole, _, frac = text.partition(".")
    return f"{whole}.{frac.ljust(2, '0')}"


# ---------------------------------------------------------------- 唯一金额


def allocate_amount(
    db, provider_code: str, cfg: CryptoConfig, amount_cents: int, currency: str = "CNY"
) -> int:
    """在调用方已持有写锁（BEGIN IMMEDIATE）时调用，返回本订单应付的 USDT 单位数。

    USD / USDT 计价按 1:1 收 USDT；人民币计价按 cny_per_usdt 换算。
    """
    amount = Decimal(amount_cents) / 100
    if currency == "CNY":
        amount = amount / cfg.cny_per_usdt
    base = amount * UNIT
    base_units = int((base / cfg.step_units).to_integral_value(rounding=ROUND_UP)) * cfg.step_units
    base_units = max(base_units, cfg.step_units)
    now = datetime.now(UTC).replace(microsecond=0)
    paid_since = (now - paid_hold()).isoformat()
    unpaid_since = (now - unpaid_hold()).isoformat()
    used = {
        row["crypto_amount"]
        for row in db.execute(
            """SELECT crypto_amount FROM orders
               WHERE payment_provider = ? AND crypto_address = ? AND crypto_amount IS NOT NULL
                 AND (status = 'pending'
                      OR (status = 'fulfilled' AND COALESCE(paid_at, created_at) > ?)
                      OR (status != 'fulfilled' AND expires_at > ?))""",
            (provider_code, cfg.address, paid_since, unpaid_since),
        )
    }
    parity = current_parity()
    both_ways = amount_both_ways()
    tried = 0
    # 和另一家店共用收款地址时只用自己那一半金额（见 CRYPTO_AMOUNT_PARITY），max_slots 只数可用的金额。
    for candidate in _amount_candidates(base_units, cfg.step_units, both_ways):
        if tried >= cfg.max_slots:
            break
        if amount_parity_ok(candidate, parity):
            tried += 1
            if candidate not in used:
                return candidate
        elif cfg.step_units % CENT_UNITS:
            raise ValueError("amount_step 不是 0.01 的整数倍时不能按奇偶分金额。")
    raise ValueError("当前待支付订单过多，请稍后再试。")


def _amount_candidates(base: int, step: int, both_ways: bool):
    """标价本身，然后往上一档；两头用时再往下一档（不低于一档），如此交替。"""
    yield base
    k = 1
    while True:
        yield base + k * step
        if both_ways and base - k * step >= step:
            yield base - k * step
        k += 1


# ---------------------------------------------------------------- 链上查询


def fetch_transfers(cfg: CryptoConfig, min_time: datetime) -> list[Transfer]:
    """拉取收款地址自 min_time 起已确认的 USDT 入账。"""
    if cfg.network == BSC_PROVIDER_TYPE:
        return fetch_bep20_transfers(cfg, min_time)
    return fetch_trc20_transfers(cfg, min_time)


def _rpc(cfg: CryptoConfig, method: str, params: list):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    request = urllib.request.Request(
        cfg.api_base, data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "card-issuance/1.0"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        body = json.loads(response.read().decode("utf-8"))
    if "error" in body:
        raise RuntimeError(f"BSC RPC error: {body['error']}")
    return body["result"]


def fetch_bep20_transfers(cfg: CryptoConfig, min_time: datetime) -> list[Transfer]:
    """BSC：用 eth_getLogs 查 USDT 合约发往收款地址的 Transfer 事件，只看已最终确认（finalized）的区块。

    按出块时间估算 min_time 对应的起始区块（多留余量），再按 block_range 分段查询。
    """
    head = _rpc(cfg, "eth_getBlockByNumber", ["finalized", False])
    head_number, head_time = int(head["number"], 16), int(head["timestamp"], 16)
    seconds = max(0, head_time - int(min_time.timestamp()))
    if seconds == 0:
        return []
    sample = min(head_number, 10000)
    older = _rpc(cfg, "eth_getBlockByNumber", [hex(head_number - sample), False])
    block_time = max(0.1, (head_time - int(older["timestamp"], 16)) / sample)
    start = max(0, head_number - int(seconds / block_time * 1.2) - 200)
    recipient = "0x" + "0" * 24 + cfg.address[2:]
    transfers: list[Transfer] = []
    for begin in range(start, head_number + 1, cfg.block_range):
        end = min(head_number, begin + cfg.block_range - 1)
        logs = _rpc(cfg, "eth_getLogs", [{
            "fromBlock": hex(begin), "toBlock": hex(end), "address": cfg.token_contract,
            "topics": [TRANSFER_TOPIC, None, recipient],
        }])
        for item in logs:
            transfer = _parse_bep20_log(item, cfg, min_time)
            if transfer:
                transfers.append(transfer)
    return transfers


def _parse_bep20_log(item: dict, cfg: CryptoConfig, min_time: datetime) -> Transfer | None:
    try:
        topics = item["topics"]
        if item.get("removed") or str(item["address"]).lower() != cfg.token_contract or len(topics) != 3:
            return None
        if topics[0].lower() != TRANSFER_TOPIC or "0x" + topics[2][-40:].lower() != cfg.address:
            return None
        value = int(item["data"], 16)
        tx_id = str(item["transactionHash"]).lower().removeprefix("0x")
        stamp = int(item["blockTimestamp"], 16)
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    # 换算成 6 位小数的整数单位；更细的零头舍去（多付的零头不影响匹配）。
    units = value // 10 ** (cfg.token_decimals - USDT_DECIMALS)
    if units <= 0 or not tx_id or stamp < int(min_time.timestamp()):
        return None
    when = datetime.fromtimestamp(stamp, UTC).replace(microsecond=0).isoformat()
    return Transfer(tx_id, "0x" + topics[1][-40:].lower(), cfg.address, units, when)


def fetch_trc20_transfers(cfg: CryptoConfig, min_time: datetime) -> list[Transfer]:
    """TRON：拉取收款地址自 min_time 起已确认的 USDT 入账（TronGrid v1 接口）。"""
    params = {
        "only_confirmed": "true",
        "only_to": "true",
        "contract_address": cfg.token_contract,
        "min_timestamp": str(int(min_time.timestamp() * 1000)),
        "order_by": "block_timestamp,asc",
        "limit": "200",
    }
    headers = {"Accept": "application/json", "User-Agent": "card-issuance/1.0"}
    if cfg.api_key:
        headers["TRON-PRO-API-KEY"] = cfg.api_key
    url_base = f"{cfg.api_base}/v1/accounts/{cfg.address}/transactions/trc20"
    transfers: list[Transfer] = []
    for _ in range(10):  # 最多 2000 条，足够覆盖扫描窗口
        url = url_base + "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=10) as response:
            body = json.loads(response.read().decode("utf-8"))
        if not body.get("success", True):
            raise RuntimeError(f"TronGrid error: {body.get('error') or body}")
        for item in body.get("data", []):
            transfer = _parse_transfer(item, cfg)
            if transfer:
                transfers.append(transfer)
        fingerprint = (body.get("meta") or {}).get("fingerprint")
        if not fingerprint:
            break
        params["fingerprint"] = fingerprint
    return transfers


def assign_event_keys(transfers: list[Transfer]) -> list[Transfer]:
    """一笔链上交易可能包含多个 Transfer 事件（批量打款）。

    TronGrid 的入账列表不返回事件序号，这里按稳定顺序给同一交易的第 2、3…笔
    加上 “#2”、“#3” 后缀，每笔都单独记账；常见的单笔交易仍使用原交易号。
    """
    groups: dict[str, list[Transfer]] = {}
    for transfer in transfers:
        groups.setdefault(transfer.tx_id, []).append(transfer)
    keyed: list[Transfer] = []
    for tx_id, items in groups.items():
        items = sorted(items, key=lambda t: (t.to_address, t.units, t.from_address))
        for index, transfer in enumerate(items, start=1):
            keyed.append(transfer if index == 1 else replace(transfer, tx_id=f"{tx_id}#{index}"))
    return keyed


def extract_tx_hash(text: str) -> str | None:
    """从交易号或浏览器链接（如 tronscan / bscscan）中提取 64 位交易哈希（BSC 的 0x 前缀去掉）。"""
    match = re.search(r"(?<![0-9a-fA-F])[0-9a-fA-F]{64}(?![0-9a-fA-F])", text or "")
    return match.group(0).lower() if match else None


def _parse_transfer(item: dict, cfg: CryptoConfig) -> Transfer | None:
    token = item.get("token_info") or {}
    if item.get("type") != "Transfer" or item.get("to") != cfg.address:
        return None
    if token.get("address") != cfg.token_contract or int(token.get("decimals", -1)) != USDT_DECIMALS:
        return None
    try:
        units = int(item["value"])
        block_ms = int(item["block_timestamp"])
        tx_id = str(item["transaction_id"])
    except (KeyError, TypeError, ValueError):
        return None
    if units <= 0 or not tx_id:
        return None
    block_time = datetime.fromtimestamp(block_ms / 1000, UTC).replace(microsecond=0).isoformat()
    return Transfer(tx_id, str(item.get("from", "")), cfg.address, units, block_time)


# ---------------------------------------------------------------- 匹配与发卡


def _find_order_for_transfer(provider_code: str, transfer: Transfer):
    """只在唯一确定时自动匹配：按时付款的订单，或迟到窗口内唯一的过期订单。

    固定地址下只能靠“金额 + 时间”区分订单；只要有两笔订单都可能对应这笔入账，
    就不自动发卡，留给管理员在“链上入账”页人工核对指派。
    """
    candidates = fetch_all(
        """SELECT * FROM orders
           WHERE payment_provider = ? AND crypto_address = ? AND crypto_amount = ?
             AND status IN ('pending', 'expired') AND created_at <= ?
           ORDER BY id DESC LIMIT 20""",
        (provider_code, transfer.to_address, transfer.units, transfer.block_time),
    )
    late_since = (
        datetime.fromisoformat(transfer.block_time) - late_scan_window()
    ).isoformat()
    on_time = [o for o in candidates if transfer.block_time < o["expires_at"]]
    late = [
        o for o in candidates
        if o["expires_at"] <= transfer.block_time and o["expires_at"] >= late_since
    ]
    if len(on_time) + len(late) != 1:
        return None  # 无匹配或有歧义
    return (on_time or late)[0]


def record_and_apply(provider_code: str, transfer: Transfer) -> str:
    """登记一笔入账并尝试发卡，返回该入账的处理状态。可重复调用。"""
    db = get_db()
    now = utcnow()
    db.execute(
        """INSERT INTO crypto_transfers
               (provider_code, tx_id, from_address, to_address, amount_units, block_time,
                status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, 'unmatched', ?, ?)
           ON CONFLICT(provider_code, tx_id) DO NOTHING""",
        (provider_code, transfer.tx_id, transfer.from_address, transfer.to_address,
         transfer.units, transfer.block_time, now, now),
    )
    row = fetch_one(
        "SELECT * FROM crypto_transfers WHERE provider_code = ? AND tx_id = ?",
        (provider_code, transfer.tx_id),
    )
    if row["status"] != "unmatched":
        return row["status"]
    if not amount_parity_ok(transfer.units, current_parity()):
        # 尾数奇偶不是本店的：是共用收款地址的另一家店的收款，不认领。
        db.execute(
            "UPDATE crypto_transfers SET status = 'ignored', updated_at = ? WHERE id = ? AND status = 'unmatched'",
            (now, row["id"]),
        )
        return "ignored"
    order = _find_order_for_transfer(provider_code, transfer)
    if not order:
        return "unmatched"
    return assign_transfer(provider_code, transfer.tx_id, order["order_no"], admin_override=False)


def assign_transfer(provider_code: str, tx_id: str, order_no: str, *, admin_override: bool) -> str:
    """把一笔已登记的入账用于某个订单。admin_override 时允许迟到或金额不符（管理员已核实）。"""
    from .main import fulfill_order  # 避免循环导入

    row = fetch_one(
        "SELECT * FROM crypto_transfers WHERE provider_code = ? AND tx_id = ?",
        (provider_code, tx_id),
    )
    if not row:
        raise ValueError("找不到这笔入账。")
    if row["status"] == "matched" and row["order_no"] != order_no.upper():
        raise ValueError("这笔入账已用于其他订单。")
    order = fetch_one("SELECT * FROM orders WHERE order_no = ?", (order_no.upper(),))
    if not order or order["payment_provider"] != provider_code:
        raise ValueError("订单不存在或不是该收款通道的订单。")
    if not admin_override and order["crypto_amount"] != row["amount_units"]:
        raise ValueError("入账金额与订单应付金额不一致。")

    result = fulfill_order(
        order_no=order["order_no"],
        provider_code=provider_code,
        crypto_transfer_id=row["id"],
        trade_no=tx_id,
        amount_cents=order["amount_cents"],
        payload={
            "tx_id": tx_id,
            "from": row["from_address"],
            "to": row["to_address"],
            "amount_units": row["amount_units"],
            "block_time": row["block_time"],
            "admin_override": admin_override,
        },
        paid_at=row["block_time"],
        admin_override=admin_override,
    )
    # 入账状态已在 fulfill_order 的同一事务里更新。
    return "matched" if result["status"] == "fulfilled" else "late"


# ---------------------------------------------------------------- 扫描调度


def _acquire_lease(key: str, interval_seconds: float) -> bool:
    """跨 worker 节流：同一 key 在 interval 内只允许一个进程执行。"""
    db = get_db()
    now = time.time()
    db.execute("BEGIN IMMEDIATE")
    try:
        row = db.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
        if row and now - float(row["value"]) < interval_seconds:
            db.rollback()
            return False
        db.execute(
            """INSERT INTO app_state (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, repr(now)),
        )
        db.commit()
        return True
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


def scan_provider(provider, *, min_interval: float = 0, fetch=None) -> dict:
    """扫描一个 USDT 通道。没有待匹配订单时不访问网络。

    按订单里保存的收款地址分别扫描：后台更换收款地址后，新订单用新地址，
    仍在付款期或迟到窗口内的旧订单继续按旧地址对账。
    """
    cfg = parse_config(provider["config_json"], provider["provider_type"])
    late_since = (datetime.now(UTC) - late_scan_window()).replace(microsecond=0).isoformat()
    open_addresses = fetch_all(
        """SELECT crypto_address AS address, MIN(created_at) AS t FROM orders
           WHERE payment_provider = ? AND crypto_address != ''
             AND (status = 'pending' OR (status = 'expired' AND expires_at > ?))
           GROUP BY crypto_address""",
        (provider["code"], late_since),
    )
    if not open_addresses:
        return {"scanned": False, "reason": "no_open_orders"}
    if min_interval and not _acquire_lease(f"scan:{provider['code']}", min_interval):
        return {"scanned": False, "reason": "throttled"}
    transfers: list[Transfer] = []
    for row in open_addresses:
        since = datetime.fromisoformat(row["t"]) - timedelta(minutes=1)
        address_cfg = replace(cfg, address=row["address"])
        transfers.extend((fetch or fetch_transfers)(address_cfg, since))
    transfers = assign_event_keys(transfers)
    results: dict[str, int] = {}
    for transfer in transfers:
        status = record_and_apply(provider["code"], transfer)
        results[status] = results.get(status, 0) + 1
    return {"scanned": True, "transfers": len(transfers), "results": results}


def has_open_orders(provider_code: str) -> bool:
    late_since = (datetime.now(UTC) - late_scan_window()).replace(microsecond=0).isoformat()
    return bool(fetch_one(
        """SELECT 1 FROM orders
           WHERE payment_provider = ?
             AND (status = 'pending' OR (status = 'expired' AND expires_at > ?))
           LIMIT 1""",
        (provider_code, late_since),
    ))


def enabled_crypto_providers():
    return fetch_all(
        "SELECT * FROM payment_providers WHERE provider_type IN (?, ?) AND is_enabled = 1",
        CRYPTO_TYPES,
    )


def scan_all(min_interval: float) -> None:
    for provider in enabled_crypto_providers():
        try:
            scan_provider(provider, min_interval=min_interval)
        except Exception:  # 网络或配置问题不能影响其它通道和网页
            current_app.logger.exception("USDT scan failed for %s", provider["code"])


_on_demand_lock = threading.Lock()


def request_background_scan(app, provider_code: str, *, min_interval: float) -> None:
    """订单页轮询触发的扫描放到后台线程执行，不阻塞 Web worker。

    每个进程同时最多一个按需扫描线程；数据库租约再限制全局频率。
    """
    if not _on_demand_lock.acquire(blocking=False):
        return

    def run():
        try:
            with app.app_context():
                provider = fetch_one(
                    "SELECT * FROM payment_providers WHERE code = ? AND is_enabled = 1",
                    (provider_code,),
                )
                if is_crypto_provider(provider):
                    scan_provider(provider, min_interval=min_interval)
        except Exception:
            app.logger.exception("On-demand USDT scan failed")
        finally:
            _on_demand_lock.release()

    try:
        threading.Thread(target=run, name="usdt-on-demand", daemon=True).start()
    except Exception:
        _on_demand_lock.release()
        raise


def start_background_watcher(app, interval: float) -> None:
    """每个 worker 启动一个守护线程；数据库租约保证同一时间只有一个真正扫描。"""
    if interval <= 0 or getattr(app, "_crypto_watcher_started", False):
        return
    app._crypto_watcher_started = True

    def loop():
        while True:
            time.sleep(interval)
            try:
                with app.app_context():
                    scan_all(min_interval=interval * 0.8)
                    from . import gateway, telegram  # 避免循环导入

                    gateway.process_notifications()
                    telegram.deliver_pending()
            except Exception:
                app.logger.exception("USDT watcher iteration failed")

    threading.Thread(target=loop, name="usdt-watcher", daemon=True).start()


@lru_cache(maxsize=32)
def address_qr_svg(address: str) -> str:
    try:
        import segno
    except ImportError:
        return ""
    return segno.make(address, error="m").svg_inline(scale=5, border=2, dark="#111", light="#fff")
