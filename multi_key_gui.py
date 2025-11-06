#!/usr/bin/env python3
import os
import json
import base64
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import binascii

import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

# ---- Optional deps with safe fallbacks ----
try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except Exception:
    requests = None  # type: ignore

try:
    from eth_account import Account
    from web3 import Web3
    from web3.middleware import geth_poa_middleware
except Exception:
    Account = None  # type: ignore
    Web3 = None  # type: ignore
    geth_poa_middleware = None  # type: ignore

# Fallback for EVM derivation without eth_account/web3
try:
    from ecdsa import SigningKey, SECP256k1
except Exception:
    SigningKey = None  # type: ignore
    SECP256k1 = None  # type: ignore
try:
    import sha3  # pysha3
except Exception:
    sha3 = None  # type: ignore

try:
    from tronpy import Tron
    from tronpy.keys import PrivateKey as TronPrivateKey
except Exception:
    Tron = None  # type: ignore
    TronPrivateKey = None  # type: ignore

try:
    from solana.keypair import Keypair as SolKeypair
except Exception:
    SolKeypair = None  # type: ignore

try:
    from stellar_sdk import Keypair as StellarKeypair
except Exception:
    StellarKeypair = None  # type: ignore

try:
    from xrpl.wallet import Wallet as XRPWallet
    from xrpl.clients import JsonRpcClient as XRPLClient
    from xrpl.models.requests import AccountInfo as XRPLAccountInfo
except Exception:
    XRPWallet = None  # type: ignore
    XRPLClient = None  # type: ignore
    XRPLAccountInfo = None  # type: ignore

try:
    # bitcoinlib is heavy; guard usage
    from bitcoinlib.keys import Key as BTCKey
except Exception:
    BTCKey = None  # type: ignore

# ---- HTTP client with retries ----
_session = None

def http_session():
    global _session
    if _session is None and requests is not None:
        s = requests.Session()
        retries = Retry(total=2, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504])
        adapter = HTTPAdapter(max_retries=retries)
        s.mount('http://', adapter)
        s.mount('https://', adapter)
        _session = s
    return _session

# ---- Balance checkers ----

def btc_balance_blockchain_info(addr: str):
    if requests is None:
        return "requests not installed"
    try:
        url = f'https://blockchain.info/rawaddr/{addr}'
        r = http_session().get(url, timeout=10)
        r.raise_for_status()
        return r.json().get('final_balance', 0) / 1e8
    except Exception as e:
        return f"Error: {e}"


def eth_balance_via_rpc(addr: str, rpc_url: str):
    # Prefer web3 if available, else JSON-RPC via requests
    if Web3 is not None:
        try:
            w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={'timeout': 10}))
            try:
                if geth_poa_middleware:
                    w3.middleware_onion.inject(geth_poa_middleware, layer=0)
            except Exception:
                pass
            if not w3.isConnected():
                # fallback to raw JSON-RPC
                raise RuntimeError("RPC not connected")
            bal = w3.eth.get_balance(addr)
            return float(w3.fromWei(bal, 'ether'))
        except Exception:
            pass
    # Fallback JSON-RPC
    if requests is None:
        return "requests not installed"
    try:
        payload = {"jsonrpc":"2.0","id":1,"method":"eth_getBalance","params":[addr, "latest"]}
        r = http_session().post(rpc_url, json=payload, timeout=10)
        r.raise_for_status()
        res = r.json().get('result')
        if not isinstance(res, str):
            return "RPC error"
        wei = int(res, 16)
        return wei / 1e18
    except Exception as e:
        return f"Error: {e}"


def tron_balance(addr: str):
    if Tron is None:
        return "tronpy not installed"
    try:
        client = Tron()
        info = client.get_account(addr)
        return info.get('balance', 0) / 1e6
    except Exception as e:
        return f"Error: {e}"


def sol_balance(addr: str, rpc_url: str = "https://api.mainnet-beta.solana.com"):
    if requests is None:
        return "requests not installed"
    try:
        payload = {"jsonrpc": "2.0", "id": 1, "method": "getBalance", "params": [addr]}
        r = http_session().post(rpc_url, json=payload, timeout=10)
        r.raise_for_status()
        return (r.json().get('result', {}).get('value', 0) or 0) / 1e9
    except Exception as e:
        return f"Error: {e}"


def xrp_balance(addr: str):
    if XRPLClient is None or XRPLAccountInfo is None:
        return "xrpl not installed"
    try:
        client = XRPLClient("https://s2.ripple.com:51234")
        resp = client.request(XRPLAccountInfo(account=addr, ledger_index="validated"))
        drops = float(resp.result['account_data']['Balance'])
        return drops / 1_000_000
    except Exception as e:
        return f"Error: {e}"


def evm_token_balance(address: str, token_contract: str, rpc_url: str, default_decimals: int = 18):
    if Web3 is None:
        return "web3 not installed"
    try:
        w3 = Web3(Web3.HTTPProvider(rpc_url, request_kwargs={'timeout': 10}))
        abi = [
            {"constant": True, "inputs": [{"name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"name": "", "type": "uint256"}], "payable": False, "stateMutability": "view", "type": "function"},
            {"constant": True, "inputs": [], "name": "decimals", "outputs": [{"name": "", "type": "uint8"}], "payable": False, "stateMutability": "view", "type": "function"}
        ]
        contract = w3.eth.contract(address=token_contract, abi=abi)
        try:
            decimals = contract.functions.decimals().call()
        except Exception:
            decimals = default_decimals
        bal = contract.functions.balanceOf(address).call()
        return bal / (10 ** decimals)
    except Exception as e:
        return f"Error: {e}"


def tron_trc20_balance(address: str, token_contract: str):
    if Tron is None:
        return "tronpy not installed"
    try:
        client = Tron()
        contract = client.get_contract(token_contract)
        bal = contract.functions.balanceOf(address)
        try:
            decimals = contract.functions.decimals()
        except Exception:
            decimals = 6
        return bal / (10 ** decimals)
    except Exception as e:
        return f"Error: {e}"

# ---- Derivation helpers ----

def derive_btc_like(s: str):
    if BTCKey is None:
        raise RuntimeError("bitcoinlib not installed")
    k = BTCKey(import_key=s)
    return {
        'wif': k.wif(),
        'address_compressed': k.address(),
        'address_uncompressed': k.address(compressed=False),
        'pubkey_hex': k.public_hex,
    }


def _to_checksum_address(addr_no_0x: str) -> str:
    # EIP-55 checksum without eth_utils
    a = addr_no_0x.lower()
    if sha3 is None:
        return "0x" + a
    k = sha3.keccak_256()
    k.update(a.encode('ascii'))
    digest = k.hexdigest()
    out = []
    for i, ch in enumerate(a):
        if ch.isdigit():
            out.append(ch)
        else:
            if int(digest[i], 16) >= 8:
                out.append(ch.upper())
            else:
                out.append(ch)
    return "0x" + ''.join(out)

def derive_eth_like(s: str):
    # Try eth_account first
    key_in = s
    if key_in.startswith('0x') and len(key_in) == 66:
        norm = key_in[2:]
    elif len(key_in) == 64 and all(c in '0123456789abcdefABCDEF' for c in key_in):
        norm = key_in
    else:
        raise ValueError("Not a hex private key")
    if Account is not None:
        try:
            acct = Account.from_key('0x' + norm)
            return {'address': acct.address, 'public_key': acct._key_obj.public_key.to_hex()}
        except Exception:
            pass
    # Fallback: ecdsa + keccak
    if SigningKey is None or SECP256k1 is None or sha3 is None:
        raise RuntimeError("Fallback EVM derivation requires ecdsa and pysha3")
    try:
        priv_bytes = binascii.unhexlify(norm)
        sk = SigningKey.from_string(priv_bytes, curve=SECP256k1)
        vk = sk.get_verifying_key()
        pub_bytes = b'\x04' + vk.to_string()  # uncompressed
        k = sha3.keccak_256()
        k.update(pub_bytes[1:])
        addr_no_0x = k.hexdigest()[-40:]
        checksum = _to_checksum_address(addr_no_0x)
        return {'address': checksum, 'public_key': pub_bytes.hex()}
    except Exception as e:
        raise RuntimeError(f"EVM fallback error: {e}")


def derive_tron(s: str):
    if TronPrivateKey is None:
        raise RuntimeError("tronpy not installed")
    raw = None
    if len(s) == 64 and all(c in '0123456789abcdefABCDEF' for c in s):
        raw = bytes.fromhex(s)
    elif s.startswith('0x') and len(s) == 66:
        raw = bytes.fromhex(s[2:])
    if not raw:
        raise ValueError("TRON expects 64-hex private key")
    priv = TronPrivateKey(raw)
    return {'address_base58': priv.public_key.to_base58check_address()}


def derive_solana(s: str):
    if SolKeypair is None:
        raise RuntimeError("solana not installed")
    try:
        arr = json.loads(s)
        if isinstance(arr, list) and (len(arr) in (64, 32)):
            sk = bytes(arr)
            kp = SolKeypair.from_secret_key(sk)
            return {'address': kp.public_key.to_base58()}
    except Exception:
        pass
    try:
        sk = base64.b64decode(s)
        kp = SolKeypair.from_secret_key(sk)
        return {'address': kp.public_key.to_base58()}
    except Exception:
        raise ValueError("Unsupported Solana private key format")


def derive_stellar(s: str):
    if StellarKeypair is None:
        raise RuntimeError("stellar_sdk not installed")
    kp = StellarKeypair.from_secret(s)
    return {'address': kp.public_key}


def derive_xrp(s: str):
    if XRPWallet is None:
        raise RuntimeError("xrpl not installed")
    try:
        w = XRPWallet.from_seed(s)
        return {'classic_address': w.classic_address}
    except Exception:
        w = XRPWallet.from_private_key(s)
        return {'classic_address': w.classic_address}

# ---- Keys extraction ----

def extract_private_keys_from_json(folder_path: str):
    keys = []
    for root, _dirs, files in os.walk(folder_path):
        for filename in files:
            if not filename.lower().endswith('.json'):
                continue
            file_path = os.path.join(root, filename)
            try:
                # If JSON file is huge, avoid json.load blocking: scan as text
                try:
                    size = os.path.getsize(file_path)
                except Exception:
                    size = 0
                if size and size > 20 * 1024 * 1024:
                    with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                        for line in f:
                            for k in _extract_from_text_line(line):
                                keys.append(k)
                else:
                    with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                        data = json.load(f)
                    if isinstance(data, dict):
                        for item in data.get('keys', []):
                            if isinstance(item, dict):
                                if item.get('category') == 'Private Key' and item.get('key'):
                                    keys.append(item['key'])
                        for k in ('private_key', 'wif', 'seed', 'secret', 'mnemonic'):
                            val = data.get(k)
                            if isinstance(val, str):
                                keys.append(val)
                    # scan all strings recursively
                    for s in _json_strings(data):
                        for k in _extract_from_text_line(s):
                            keys.append(k)
            except Exception:
                continue
    seen = set()
    out = []
    for k in keys:
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out

_RE_WIF = re.compile(r"\b[5KL][1-9A-HJ-NP-Za-km-z]{50,51}\b")
_RE_HEX64 = re.compile(r"\b0x[a-fA-F0-9]{64}\b|\b[a-fA-F0-9]{64}\b")
_RE_STELLAR = re.compile(r"\bS[0-9A-Z]{55}\b")
_RE_XRP_SEED = re.compile(r"\bs[0-9A-Za-z]{20,40}\b")

def _extract_from_text_line(line: str) -> list:
    found = []
    for m in _RE_WIF.findall(line):
        found.append(m)
    for m in _RE_HEX64.findall(line):
        found.append(m)
    for m in _RE_STELLAR.findall(line):
        found.append(m)
    for m in _RE_XRP_SEED.findall(line):
        found.append(m)
    return found

def _json_strings(obj):
    try:
        if isinstance(obj, dict):
            for v in obj.values():
                yield from _json_strings(v)
        elif isinstance(obj, list):
            for v in obj:
                yield from _json_strings(v)
        elif isinstance(obj, str):
            yield obj
    except Exception:
        return

def extract_private_keys_from_folder(folder_path: str, progress_cb=None):
    keys = []
    scanned = 0
    for root, _dirs, files in os.walk(folder_path):
        for filename in files:
            lower = filename.lower()
            file_path = os.path.join(root, filename)
            scanned += 1
            if progress_cb and scanned % 200 == 0:
                try:
                    progress_cb(scanned)
                except Exception:
                    pass
            try:
                if lower.endswith('.json'):
                    # large JSON -> line scan, small -> json.load then recurse
                    try:
                        size = os.path.getsize(file_path)
                    except Exception:
                        size = 0
                    if size and size > 20 * 1024 * 1024:
                        with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                            for line in f:
                                for k in _extract_from_text_line(line):
                                    keys.append(k)
                    else:
                        try:
                            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                                data = json.load(f)
                            if isinstance(data, dict):
                                for item in data.get('keys', []):
                                    if isinstance(item, dict) and item.get('category') == 'Private Key' and item.get('key'):
                                        keys.append(item['key'])
                            for s in _json_strings(data):
                                for k in _extract_from_text_line(s):
                                    keys.append(k)
                        except Exception:
                            # fallback to line scan on parse error
                            with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                                for line in f:
                                    for k in _extract_from_text_line(line):
                                        keys.append(k)
                elif lower.endswith(('.txt', '.log', '.csv')):
                    with open(file_path, 'r', encoding='utf-8', errors='ignore') as f:
                        for line in f:
                            for k in _extract_from_text_line(line):
                                keys.append(k)
            except Exception:
                continue
    if progress_cb:
        try:
            progress_cb(scanned)
        except Exception:
            pass
    # dedup
    seen = set()
    out = []
    for k in keys:
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out

# ---- GUI ----
class App:
    def __init__(self, root):
        self.root = root
        self.root.title("Инспектор приватных ключей")
        self.executor = ThreadPoolExecutor(max_workers=6)
        self.stop_requested = False
        self.safe_ui = tk.BooleanVar(value=True)
        self.ui_rows_limit_var = tk.StringVar(value="2000")
        self.stats_var = tk.StringVar(value="Ready")
        self.metrics = {'total': 0, 'processed': 0, 'errors': 0}
        self._build_ui()

    def _build_ui(self):
        frm = ttk.Frame(self.root)
        frm.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)

        ttk.Label(frm, text="Выберите папку с JSON ключами").grid(row=0, column=0, sticky=tk.W)
        self.folder_entry = ttk.Entry(frm, width=60)
        self.folder_entry.grid(row=1, column=0, sticky=tk.W)
        ttk.Button(frm, text="Обзор", command=self.browse_folder).grid(row=1, column=1, padx=5)

        ttk.Label(frm, text="RPC URL (EVM):").grid(row=2, column=0, sticky=tk.W, pady=(8,0))
        self.rpc_entry = ttk.Entry(frm, width=60)
        self.rpc_entry.insert(0, "https://bsc-dataseed.binance.org/")
        self.rpc_entry.grid(row=3, column=0, sticky=tk.W)

        net_row = ttk.Frame(frm)
        net_row.grid(row=4, column=0, columnspan=2, sticky=tk.W, pady=(6,0))
        ttk.Label(net_row, text="Пресеты:").pack(side=tk.LEFT)
        self.preset = ttk.Combobox(net_row, values=[
            "ETH: https://rpc.ankr.com/eth",
            "BSC: https://bsc-dataseed.binance.org",
            "Polygon: https://polygon-rpc.com",
            "Solana: https://api.mainnet-beta.solana.com",
            "TRON: https://api.trongrid.io",
            "XRP: https://s2.ripple.com:51234"
        ], width=45, state='readonly')
        self.preset.pack(side=tk.LEFT, padx=6)
        ttk.Button(net_row, text="Применить", command=self.apply_preset).pack(side=tk.LEFT)

        trc_row = ttk.Frame(frm)
        trc_row.grid(row=5, column=0, columnspan=2, sticky=tk.W, pady=(6,0))
        ttk.Label(trc_row, text="TRON TRC20 контракт (необязательно):").pack(side=tk.LEFT)
        self.trc20_entry = ttk.Entry(trc_row, width=50)
        self.trc20_entry.pack(side=tk.LEFT, padx=6)

        ctrl_row = ttk.Frame(frm)
        ctrl_row.grid(row=6, column=0, columnspan=2, sticky=tk.W, pady=8)
        self.start_btn = ttk.Button(ctrl_row, text="Обработать ключи и проверить балансы", command=self.process_keys)
        self.start_btn.pack(side=tk.LEFT)
        self.stop_btn = ttk.Button(ctrl_row, text="Стоп", command=self.stop, state=tk.DISABLED)
        self.stop_btn.pack(side=tk.LEFT, padx=6)
        ttk.Button(ctrl_row, text="Сохранить логи", command=self.save_logs).pack(side=tk.LEFT, padx=6)
        ttk.Checkbutton(ctrl_row, text="Безопасный интерфейс", variable=self.safe_ui).pack(side=tk.LEFT, padx=(12,4))
        ttk.Label(ctrl_row, text="Лимит строк:").pack(side=tk.LEFT)
        ttk.Entry(ctrl_row, textvariable=self.ui_rows_limit_var, width=8).pack(side=tk.LEFT, padx=4)

        stats_row = ttk.Frame(frm)
        stats_row.grid(row=7, column=0, columnspan=2, sticky=tk.EW)
        ttk.Label(stats_row, text="Статистика:").pack(side=tk.LEFT)
        ttk.Label(stats_row, textvariable=self.stats_var).pack(side=tk.LEFT, padx=6)

        # Лимит ключей (ограничить нагрузку при очень больших наборах)
        limit_row = ttk.Frame(frm)
        limit_row.grid(row=8, column=0, columnspan=2, sticky=tk.W)
        ttk.Label(limit_row, text="Лимит ключей (N):").pack(side=tk.LEFT)
        self.limit_keys_var = tk.StringVar(value="")
        ttk.Entry(limit_row, textvariable=self.limit_keys_var, width=10).pack(side=tk.LEFT, padx=6)

        self.result = ScrolledText(frm, width=80, height=24)
        self.result.grid(row=9, column=0, columnspan=2, sticky=tk.NSEW)

        frm.rowconfigure(9, weight=1)
        frm.columnconfigure(0, weight=1)

    def _resolve_deep_folder(self, base_path: str) -> str:
        try:
            path = base_path
            # Спускаемся на уровень ниже, если в папке только одна подпапка и нет явных файлов с ключами
            while True:
                if not os.path.isdir(path):
                    break
                entries = os.listdir(path)
                subdirs = [e for e in entries if os.path.isdir(os.path.join(path, e))]
                files = [e for e in entries if os.path.isfile(os.path.join(path, e))]
                # если есть JSON/TXT/LOG на этом уровне — остаёмся
                if any(f.lower().endswith(('.json', '.txt', '.log')) for f in files):
                    break
                # если ровно одна подпапка и почти пусто по файлам — спустимся
                if len(subdirs) == 1 and len(files) == 0:
                    path = os.path.join(path, subdirs[0])
                    continue
                break
            return path
        except Exception:
            return base_path

    def _find_best_subfolder(self, base_path: str) -> str:
        """Ищем подпапку с наибольшим количеством кандидатов (json/txt/log/csv).
        Если в base_path уже есть такие файлы — возвращаем base_path."""
        try:
            best = (base_path, 0)
            for root, _dirs, files in os.walk(base_path):
                cnt = sum(1 for f in files if f.lower().endswith(('.json', '.txt', '.log', '.csv')))
                if cnt > best[1]:
                    best = (root, cnt)
            return best[0]
        except Exception:
            return base_path

    def browse_folder(self):
        folder = filedialog.askdirectory()
        if folder:
            self.folder_entry.delete(0, tk.END)
            self.folder_entry.insert(0, folder)

    def apply_preset(self):
        p = (self.preset.get() or '')
        if not p:
            return
        if p.startswith('ETH:'):
            self.rpc_entry.delete(0, tk.END)
            self.rpc_entry.insert(0, p.split(':', 1)[1].strip())
        elif p.startswith('BSC:'):
            self.rpc_entry.delete(0, tk.END)
            self.rpc_entry.insert(0, p.split(':', 1)[1].strip())
        elif p.startswith('Polygon:'):
            self.rpc_entry.delete(0, tk.END)
            self.rpc_entry.insert(0, p.split(':', 1)[1].strip())
        # Solana/TRON/XRP are separate systems; keep EVM RPC as is

    def _append(self, text: str):
        try:
            limit = int(self.ui_rows_limit_var.get()) if self.ui_rows_limit_var.get().strip() else 0
        except Exception:
            limit = 0
        if limit:
            curr_lines = int(self.result.index('end-1c').split('.')[0])
            add_lines = text.count('\n') + 1
            if curr_lines + add_lines > limit:
                remaining = max(0, limit - curr_lines)
                if remaining <= 0:
                    return
                parts = text.splitlines(True)
                text = ''.join(parts[:remaining])
        if self.stop_requested:
            return
        self.result.insert(tk.END, text)
        self.result.see(tk.END)
        self.root.update_idletasks()

    def _append_ts(self, text: str):
        self.root.after(0, self._append, text)

    def _update_stats(self):
        t = self.metrics.get('total', 0)
        p = self.metrics.get('processed', 0)
        e = self.metrics.get('errors', 0)
        self.stats_var.set(f"Всего: {t}   Обработано: {p}   Ошибки: {e}")

    def _update_stats_ts(self):
        self.root.after(0, self._update_stats)

    def _set_controls(self, running: bool):
        def _apply():
            self.start_btn.config(state=(tk.DISABLED if running else tk.NORMAL))
            self.stop_btn.config(state=(tk.NORMAL if running else tk.DISABLED))
        self.root.after(0, _apply)

    def _process_single_key(self, key: str, rpc_url: str):
        lines = []
        def add(line):
            lines.append(line + "\n")
        add(f"--- Обработка ключа: {key[:10]}... ---")
        network_type = "Unknown"
        try:
            if self.stop_requested:
                return ''.join(lines)
            if key and (key.startswith('5') or key.startswith('K') or key.startswith('L')):
                if BTCKey is None:
                    add("  bitcoinlib не установлен\n")
                else:
                    info = derive_btc_like(key)
                    addr = info['address_compressed']
                    network_type = "BTC-like (WIF)"
                    add(f"  Тип: {network_type}")
                    add(f"  Адрес (сжатый): {addr}")
                    bal = btc_balance_blockchain_info(addr)
                    add(f"  Баланс BTC: {bal}")
                    return ''.join(lines)

            is_hex64 = (len(key) == 64 and all(c in '0123456789abcdefABCDEF' for c in key))
            if (key.startswith('0x') and len(key) == 66) or is_hex64:
                try:
                    info = derive_eth_like(key)
                    addr = info['address']
                    network_type = "EVM (ETH/BSC/Polygon)"
                    add(f"  Тип: {network_type}")
                    add(f"  Адрес: {addr}")
                    if rpc_url:
                        nb = eth_balance_via_rpc(addr, rpc_url)
                        add(f"  Нативный баланс: {nb}")
                        usdt_eth = '0xdAC17F958D2ee523a2206206994597C13D831ec7'
                        try:
                            tb = evm_token_balance(addr, usdt_eth, rpc_url)
                            add(f"  Баланс USDT (ERC20): {tb}")
                        except Exception as e:
                            add(f"  Ошибка проверки USDT: {e}")
                    return ''.join(lines)
                except Exception as e:
                    add(f"  Ошибка деривации EVM: {e}")
                    try:
                        info = derive_eth_like(key)
                        addr = info['address']
                        network_type = "EVM (ETH/BSC/Polygon)"
                        add(f"  Тип: {network_type}")
                        add(f"  Адрес: {addr}")
                        if rpc_url:
                            nb = eth_balance_via_rpc(addr, rpc_url)
                            add(f"  Нативный баланс: {nb}")
                            usdt_eth = '0xdAC17F958D2ee523a2206206994597C13D831ec7'
                            try:
                                tb = evm_token_balance(addr, usdt_eth, rpc_url)
                                add(f"  Баланс USDT (ERC20): {tb}")
                            except Exception as e:
                                add(f"  Ошибка проверки USDT: {e}")
                        return ''.join(lines)
                    except Exception as e:
                        add(f"  Ошибка EVM: {e}")
                if TronPrivateKey is not None and (is_hex64 or (key.startswith('0x') and len(key) == 66)):
                    try:
                        info = derive_tron(key)
                        addr = info['address_base58']
                        network_type = "TRON"
                        add(f"  Тип: {network_type}")
                        add(f"  Адрес: {addr}")
                        tb = tron_balance(addr)
                        add(f"  Баланс TRX: {tb}")
                        contract = (self.trc20_entry.get() or '').strip() if hasattr(self, 'trc20_entry') else ''
                        if contract:
                            tbal = tron_trc20_balance(addr, contract)
                            add(f"  Баланс TRC20: {tbal}")
                        return ''.join(lines)
                    except Exception as e:
                        add(f"  Ошибка деривации TRON: {e}")
                if XRPWallet is not None and is_hex64:
                    try:
                        info = derive_xrp(key)
                        addr = info['classic_address']
                        network_type = "XRP"
                        add(f"  Тип: {network_type}")
                        add(f"  Адрес: {addr}")
                        xb = xrp_balance(addr)
                        add(f"  Баланс XRP: {xb}")
                        return ''.join(lines)
                    except Exception as e:
                        add(f"  Ошибка XRP: {e}")

            if len(key) == 56 and key.startswith('S') and StellarKeypair is not None:
                try:
                    info = derive_stellar(key)
                    addr = info['address']
                    network_type = "Stellar"
                    add(f"  Тип: {network_type}")
                    add(f"  Адрес: {addr}")
                except Exception as e:
                    add(f"  Ошибка Stellar: {e}")
                return ''.join(lines)

            if key.startswith('s') and XRPWallet is not None:
                try:
                    info = derive_xrp(key)
                    addr = info['classic_address']
                    network_type = "XRP"
                    add(f"  Тип: {network_type}")
                    add(f"  Адрес: {addr}")
                    xb = xrp_balance(addr)
                    add(f"  Баланс XRP: {xb}")
                    return ''.join(lines)
                except Exception as e:
                    add(f"  Ошибка XRP (seed): {e}")

            if SolKeypair is not None:
                try:
                    info = derive_solana(key)
                    addr = info['address']
                    network_type = "Solana"
                    add(f"  Тип: {network_type}")
                    add(f"  Адрес: {addr}")
                    sb = sol_balance(addr)
                    add(f"  Баланс SOL: {sb}")
                    return ''.join(lines)
                except Exception as e:
                    add(f"  Ошибка Solana: {e}")

            if network_type == "Unknown":
                add("  Не удалось определить тип сети для ключа.")
        except Exception as e:
            add(f"  Ошибка: {e}")
        return ''.join(lines)

    def process_keys(self):
        threading.Thread(target=self._process_keys_worker, daemon=True).start()

    def _process_keys_worker(self):
        folder_path = self.folder_entry.get().strip()
        if not folder_path or not os.path.isdir(folder_path):
            if self.safe_ui.get():
                self._append_ts("Ошибка: укажите корректную папку с JSON файлами.\n")
            else:
                self.root.after(0, lambda: messagebox.showerror("Ошибка", "Укажите корректную папку с JSON файлами."))
            return
        resolved = self._resolve_deep_folder(folder_path)
        if resolved != folder_path:
            self._append_ts(f"Автовыбор подпапки: {resolved}\n")
        self.root.after(0, lambda: self.result.delete(1.0, tk.END))
        self._append_ts("Сканирование файлов на ключи...\n")
        self.stop_requested = False
        self._set_controls(True)
        try:
            keys = extract_private_keys_from_folder(
                resolved,
                progress_cb=lambda n: self._append_ts(f"Просканировано файлов: {n}\n")
            )
            if not keys:
                best = self._find_best_subfolder(folder_path)
                if best != resolved:
                    self._append_ts(f"Поиск подпапки с файлами: {best}\n")
                    keys = extract_private_keys_from_folder(
                        best,
                        progress_cb=lambda n: self._append_ts(f"Просканировано файлов: {n}\n")
                    )
            if not keys:
                if self.safe_ui.get():
                    self._append_ts("Приватные ключи не найдены в выбранной папке.\n")
                else:
                    self.root.after(0, lambda: messagebox.showwarning("Нет ключей", "Приватные ключи не найдены в выбранной папке."))
                return
            try:
                lim = int(self.limit_keys_var.get()) if self.limit_keys_var.get().strip() else 0
            except Exception:
                lim = 0
            if lim and len(keys) > lim:
                keys = keys[:lim]
                self._append_ts(f"Применён лимит ключей: {lim}\n")
            rpc_url = self.rpc_entry.get().strip()
            self.metrics = {'total': len(keys), 'processed': 0, 'errors': 0}
            self._update_stats_ts()
            self._append_ts(f"Найдено ключей: {len(keys)}. Обработка...\n")

            futures = []
            for k in keys:
                futures.append(self.executor.submit(self._process_single_key, k, rpc_url))
            for fut in as_completed(futures):
                if self.stop_requested:
                    break
                try:
                    out = fut.result()
                    self._append_ts(out + "\n")
                    self.metrics['processed'] += 1
                    self._update_stats_ts()
                except Exception as e:
                    self._append_ts(f"Ошибка воркера: {e}\n")
                    self.metrics['processed'] += 1
                    self.metrics['errors'] += 1
                    self._update_stats_ts()
        finally:
            self._set_controls(False)
            if self.stop_requested:
                self._append_ts("\n--- Остановлено пользователем ---\n")
            else:
                self._append_ts("\n--- Обработка завершена ---\n")

    def stop(self):
        self.stop_requested = True

    def save_logs(self):
        path = filedialog.asksaveasfilename(defaultextension=".txt", filetypes=[["Text Files","*.txt"],["All Files","*.*"]])
        if not path:
            return
        try:
            data = self.result.get(1.0, tk.END)
            with open(path, 'w', encoding='utf-8') as f:
                f.write(data)
            if not self.safe_ui.get():
                messagebox.showinfo("Сохранено", f"Логи сохранены в {path}")
        except Exception as e:
            if self.safe_ui.get():
                self._append(f"Ошибка сохранения логов: {e}\n")
            else:
                messagebox.showerror("Ошибка", f"Ошибка сохранения логов: {e}")


def main():
    root = tk.Tk()
    app = App(root)
    root.geometry('900x650')
    root.mainloop()


if __name__ == '__main__':
    main()
