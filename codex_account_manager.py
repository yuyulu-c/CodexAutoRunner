#!/usr/bin/env python3
"""
内置 Codex 原生账号池、OAuth 登录、Token 刷新、额度查询与原生切号模块

完全独立运行，不依赖外部 Cockpit Tools（同时支持一键导入本机 ~/.codex/auth.json
以及已有的 Cockpit Tools 实例凭据，零迁移成本）。
"""

from __future__ import annotations

import base64
import hashlib
import re
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

from filelock import FileLock

from relayshift_bridge import CodexAccountInfo, sort_accounts_by_priority

OPENAI_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
OPENAI_AUTH_URL = "https://auth.openai.com/oauth/authorize"
OPENAI_TOKEN_URL = "https://auth.openai.com/oauth/token"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
OAUTH_REDIRECT_URI = "http://localhost:1455/auth/callback"
OAUTH_LISTEN_HOST = "127.0.0.1"
OAUTH_LISTEN_PORT = 1455
USER_AGENT = "codex_cli_rs/0.1.0"

SUBSCRIPTION_INVALID_KEYWORDS = (
    "subscription_expired",
    "account_deactivated",
    "deactivated",
    "invalid_grant",
    "refresh_token_reused",
    "revoked",
    "suspended",
    "banned",
    "no active subscription",
    "payment_required",
    "billing",
)


def _default_app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def decode_jwt_payload(token: str) -> dict[str, Any]:
    """安全解析 JWT Payload（仅解码公开声明字段，不校验签名、不输出明文 Token）。"""
    if not token or "." not in token:
        return {}
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    try:
        seg = parts[1]
        pad = "=" * (-len(seg) % 4)
        raw = base64.urlsafe_b64decode(seg + pad)
        obj = json.loads(raw.decode("utf-8", errors="ignore"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def extract_identity_from_tokens(tokens: dict[str, Any]) -> dict[str, Any]:
    """从 Codex auth.json 的 tokens 字段中提取邮箱、account_id、套餐与过期时间。"""
    id_claims = decode_jwt_payload(str(tokens.get("id_token") or ""))
    acc_claims = decode_jwt_payload(str(tokens.get("access_token") or ""))

    id_auth = id_claims.get("https://api.openai.com/auth")
    acc_auth = acc_claims.get("https://api.openai.com/auth")
    id_auth = id_auth if isinstance(id_auth, dict) else {}
    acc_auth = acc_auth if isinstance(acc_auth, dict) else {}

    profile = acc_claims.get("https://api.openai.com/profile")
    profile = profile if isinstance(profile, dict) else {}

    email = str(
        id_claims.get("email")
        or profile.get("email")
        or acc_claims.get("email")
        or ""
    ).strip()
    name = str(
        id_claims.get("name")
        or profile.get("name")
        or (email.split("@")[0] if "@" in email else "")
    ).strip()
    chatgpt_account_id = str(
        tokens.get("account_id")
        or id_auth.get("chatgpt_account_id")
        or acc_auth.get("chatgpt_account_id")
        or ""
    ).strip()
    plan_type = str(
        id_auth.get("chatgpt_plan_type")
        or acc_auth.get("chatgpt_plan_type")
        or "unknown"
    ).strip()
    exp_ts = acc_claims.get("exp")
    try:
        exp_int = max(1, int(exp_ts)) if "exp" in acc_claims else 0
    except (TypeError, ValueError, OverflowError):
        exp_int = 1

    return {
        "email": email,
        "name": name or email,
        "chatgpt_account_id": chatgpt_account_id,
        "plan_type": plan_type,
        "access_exp": exp_int,
    }


def make_stable_account_id(email: str, chatgpt_account_id: str) -> str:
    seed = f"{chatgpt_account_id.strip().lower()}:{email.strip().lower()}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]
    return f"codex_{digest}"


def _atomic_write_json(path: Path, payload: dict[str, Any], make_backup: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if make_backup and path.is_file():
        bak = path.with_suffix(path.suffix + ".bak")
        try:
            bak.write_bytes(path.read_bytes())
        except Exception:
            pass
    tmp = path.with_suffix(path.suffix + ".tmp." + secrets.token_hex(12))
    try:
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        # Windows readers can briefly hold a handle without FILE_SHARE_DELETE.
        # Keep the old store intact on permanent failures, never truncate it.
        for attempt in range(6):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.025 * 2**attempt)
    finally:
        tmp.unlink(missing_ok=True)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never forward authorization or grant bodies


def redact_secrets(message: str) -> str:
    message = re.sub(r"""(?i)((?:access_token|refresh_token|id_token|authorization|api_key)["']?\s*[:=]\s*["']?(?:bearer\s+)?|bearer\s+)[^\s"&,']+""", r"\1[redacted]", message)
    return re.sub(r"\b(?:eyJ[\w-]+\.[\w-]+\.[\w-]+|(?:rt|sk)-[\w-]{8,})", "[redacted]", message)


def _same_identity(rec: dict, email: str, cid: str) -> bool:
    stored_id = str((rec.get("tokens") or {}).get("account_id") or "").casefold()
    stored_email = str(rec.get("email") or "").casefold()
    if cid and stored_id:
        return cid.casefold() == stored_id and (not email or not stored_email or email.casefold() == stored_email)
    return bool(email and stored_email == email.casefold())


def _freshness(payload: dict) -> tuple[float, int]:
    try:
        stamp = datetime.fromisoformat(str(payload["last_refresh"]).replace("Z", "+00:00")).timestamp()
    except (KeyError, ValueError, OSError, OverflowError):
        stamp = 0
    return stamp, extract_identity_from_tokens(payload.get("tokens") or {})["access_exp"]


def _format_iso_utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _http_json_request(
    url: str,
    method: str = "GET",
    headers: Optional[dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: int = 18,
) -> tuple[int, dict[str, Any], str]:
    try:
        req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw) if raw.strip() else {}
            except Exception:
                data = {}
            return int(resp.status), (data if isinstance(data, dict) else {}), raw
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        try:
            data = json.loads(raw) if raw.strip() else {}
        except Exception:
            data = {}
        exc.close()
        return int(exc.code), (data if isinstance(data, dict) else {}), raw
    except Exception:
        raise RuntimeError("认证服务连接失败，请检查网络或代理设置。") from None


class NativeAccountManager:
    """内置 Codex 账号池管理器：OAuth 登录 / 导入 / 额度查询 / Token 自动刷新 / 切号。"""

    def __init__(self, store_path: Optional[Path] = None, default_codex_home: Optional[Path] = None,
                 instances_root: Optional[Path] = None) -> None:
        self.store_path = (store_path or (_default_app_dir() / "accounts_store.json")).resolve()
        self.default_codex_home = default_codex_home or (Path.home() / ".codex")
        self.instances_root = instances_root or (Path.home() / ".codex_auto_runner" / "instances")
        self._lock = FileLock(str(self.store_path) + ".lock", timeout=15, is_singleton=True)

    def _load_store(self) -> dict[str, Any]:
        with self._lock:
            if not self.store_path.is_file():
                return {"version": 1, "bound_account_id": "", "accounts": {}}
            try:
                data = json.loads(self.store_path.read_text(encoding="utf-8-sig"))
                if not isinstance(data, dict) or not isinstance(data.get("accounts"), dict):
                    raise ValueError()
                if any(not isinstance(r, dict) or not isinstance(r.get("tokens"), dict) for r in data["accounts"].values()):
                    raise ValueError()
                return data
            except (ValueError, OSError):
                raise RuntimeError("账号库无法读取，已拒绝覆盖，请检查文件或从备份恢复。") from None

    def _save_store(self, store: dict[str, Any]) -> None:
        with self._lock:
            _atomic_write_json(self.store_path, store, make_backup=False)

    def _detect_default_auth_identity(self) -> tuple[str, str]:
        """读取默认 ~/.codex/auth.json 的 (email, chatgpt_account_id)。"""
        auth_file = self.default_codex_home / "auth.json"
        if not auth_file.is_file():
            return "", ""
        try:
            obj = json.loads(auth_file.read_text(encoding="utf-8"))
            tokens = obj.get("tokens") if isinstance(obj, dict) else None
            if not isinstance(tokens, dict):
                return "", ""
            ident = extract_identity_from_tokens(tokens)
            return ident["email"].lower(), ident["chatgpt_account_id"].lower()
        except Exception:
            return "", ""

    def _find_matching_account_id(
        self,
        store: dict[str, Any],
        email: str,
        chatgpt_account_id: str,
        preferred_id: str = "",
    ) -> str:
        accounts = store.get("accounts") or {}
        if preferred_id in accounts:
            if not _same_identity(accounts[preferred_id], email, chatgpt_account_id):
                raise ValueError("导入身份与指定账号不符")
            return preferred_id
        matches = [aid for aid, rec in accounts.items() if _same_identity(rec, email, chatgpt_account_id)]
        if len(matches) > 1:
            raise ValueError("账号身份不唯一，请明确选择工作区")
        return next(iter(matches), preferred_id or make_stable_account_id(email, chatgpt_account_id))

    def _record_to_account_info(
        self,
        rec: dict[str, Any],
        is_bound: bool = False,
    ) -> CodexAccountInfo:
        return CodexAccountInfo(
            account_id=str(rec.get("account_id") or ""),
            email=str(rec.get("email") or ""),
            name=str(rec.get("name") or rec.get("email") or ""),
            plan=str(rec.get("plan_type") or "unknown"),
            tags=list(rec.get("tags") or []),
            is_bound=is_bound,
            hourly_pct=rec.get("hourly_pct"),
            hourly_reset_at=rec.get("hourly_reset_at"),
            weekly_pct=rec.get("weekly_pct"),
            weekly_reset_at=rec.get("weekly_reset_at"),
            reset_credits=int(rec.get("reset_credits") or 0),
            quota_status=str(rec.get("quota_status") or "unknown"),
            updated_at=rec.get("updated_at"),
            is_subscription_invalid=bool(rec.get("is_subscription_invalid", False)),
            error_reason=str(rec.get("error_reason") or ""),
        )

    def upsert_auth_payload(
        self,
        auth_obj: dict[str, Any],
        preferred_account_id: str = "",
        automatic: bool = False,
    ) -> Optional[CodexAccountInfo]:
        """将标准 Codex auth.json 内容写入/更新到内置账号池。"""
        if not isinstance(auth_obj, dict):
            return None
        tokens = auth_obj.get("tokens")
        if not isinstance(tokens, dict) or not str(tokens.get("access_token") or "").strip():
            return None

        ident = extract_identity_from_tokens(tokens)
        email = ident["email"]
        chatgpt_aid = ident["chatgpt_account_id"]
        if not email and not chatgpt_aid:
            return None

        with self._lock:
            store = self._load_store()
            aid = self._find_matching_account_id(store, email, chatgpt_aid, preferred_id=preferred_account_id)
            prev = store["accounts"].get(aid, {})
            if automatic and prev and (
                tokens.get("access_token") == prev["tokens"].get("access_token")
                or _freshness(auth_obj) <= _freshness(prev)
            ):
                return self._record_to_account_info(prev, self.get_bound_account_id() == aid)
            clean_tokens = {
                "access_token": str(tokens.get("access_token") or ""),
                "refresh_token": str(tokens.get("refresh_token") or (prev.get("tokens") or {}).get("refresh_token") or ""),
                "id_token": str(tokens.get("id_token") or (prev.get("tokens") or {}).get("id_token") or ""),
                "account_id": chatgpt_aid or str((prev.get("tokens") or {}).get("account_id") or ""),
            }
            rec = dict(prev)
            rec.update(
                {
                    "account_id": aid,
                    "email": email or str(prev.get("email") or aid),
                    "name": ident["name"] or str(prev.get("name") or email or aid),
                    "plan_type": ident["plan_type"] or str(prev.get("plan_type") or "unknown"),
                    "quota_status": "unknown",
                    "auth_mode": str(auth_obj.get("auth_mode") or "chatgpt"),
                    "last_refresh": str(auth_obj.get("last_refresh") or _format_iso_utc_now()),
                    "tokens": clean_tokens,
                    "is_subscription_invalid": False,
                    "error_reason": "",
                }
            )
            store["accounts"][aid] = rec
            self._save_store(store)

        def_em, def_cid = self._detect_default_auth_identity()
        is_bound = _same_identity(rec, def_em, def_cid)
        return self._record_to_account_info(rec, is_bound=is_bound)

    def import_auth_file(self, auth_path: Path, preferred_account_id: str = "", *, automatic: bool = False) -> Optional[CodexAccountInfo]:
        if not auth_path.is_file():
            return None
        try:
            obj = json.loads(auth_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return self.upsert_auth_payload(obj, preferred_account_id=preferred_account_id, automatic=automatic)

    def auto_bootstrap_local_accounts(self) -> int:
        """
        自动导入本机默认 ~/.codex/auth.json 以及本地 Cockpit Tools 实例目录中的明文 auth.json
        （不触碰任何加密文件），实现老用户零配置平滑过渡。
        """
        imported = 0
        candidates: list[Path] = [self.default_codex_home / "auth.json"]

        cockpit_inst_root = Path.home() / ".cockpit_tools" / "instances" / "codex"
        if cockpit_inst_root.is_dir():
            for p in sorted(cockpit_inst_root.glob("*/auth.json")):
                candidates.append(p)

        auto_inst_root = self.instances_root
        if auto_inst_root.is_dir():
            for p in sorted(auto_inst_root.glob("*/codex_home/auth.json")):
                candidates.append(p)

        seen_ids: set[str] = set()
        for p in candidates:
            info = self.import_auth_file(p, automatic=True)
            if info is not None and info.account_id not in seen_ids:
                seen_ids.add(info.account_id)
                imported += 1
        return imported

    def get_bound_account_id(self, home: Optional[Path] = None) -> Optional[str]:
        # A cached binding is not evidence that the identity is still logged in.
        with self._lock:
            try:
                auth = json.loads(((home or self.default_codex_home) / "auth.json").read_text("utf-8-sig"))
                tokens = auth["tokens"]
                if not tokens.get("access_token"):
                    return None
                ident = extract_identity_from_tokens(tokens)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                return None
            matches = [aid for aid, rec in self._load_store()["accounts"].items()
                       if _same_identity(rec, ident["email"], ident["chatgpt_account_id"])]
            return matches[0] if len(matches) == 1 else None

    def map_legacy_ids(self, ids: list[str], items: list[Any]) -> list[str]:
        records = self._load_store()["accounts"]
        aliases = {}
        for item in items:
            old = item.get("target_account_id") if isinstance(item, dict) else item.target_account_id
            email = item.get("target_account_email") if isinstance(item, dict) else item.target_account_email
            if old and email:
                aliases.setdefault(old, set()).add(email.casefold())
        mapped = []
        for old in ids:
            emails = aliases.get(old, {old.casefold()})
            hits = [aid for aid, rec in records.items() if str(rec.get("email", "")).casefold() in emails]
            mapped.append(hits[0] if old not in records and len(emails) == len(hits) == 1 else old)
        return list(dict.fromkeys(mapped))

    def get_account_record(self, account_id: str) -> Optional[dict[str, Any]]:
        store = self._load_store()
        rec = (store.get("accounts") or {}).get(account_id)
        return dict(rec) if isinstance(rec, dict) else None

    def build_auth_json_dict(self, account_id: str) -> dict[str, Any]:
        rec = self.get_account_record(account_id)
        if not rec or not isinstance(rec.get("tokens"), dict):
            raise KeyError(f"内置账号池中未找到账号: {account_id}")
        tokens = rec["tokens"]
        return {
            "OPENAI_API_KEY": None,
            "auth_mode": str(rec.get("auth_mode") or "chatgpt"),
            "last_refresh": str(rec.get("last_refresh") or _format_iso_utc_now()),
            "tokens": {
                "id_token": str(tokens.get("id_token") or ""),
                "access_token": str(tokens.get("access_token") or ""),
                "refresh_token": str(tokens.get("refresh_token") or ""),
                "account_id": str(tokens.get("account_id") or ""),
            },
        }

    def write_auth_json(self, account_id: str, target_codex_home: Optional[Path] = None) -> Path:
        """将指定账号的 auth.json 原子写入目标 CODEX_HOME 目录（默认 ~/.codex）。"""
        with self._lock:
            home = target_codex_home or self.default_codex_home
            payload = self.build_auth_json_dict(account_id)
            target_file = home / "auth.json"
            _atomic_write_json(target_file, payload, make_backup=False)
            if home.resolve() == self.default_codex_home.resolve():
                store = self._load_store()
                store["bound_account_id"] = account_id
                self._save_store(store)
            return target_file

    def remove_account(self, account_id: str) -> bool:
        with self._lock:
            store = self._load_store()
            if account_id in (store.get("accounts") or {}):
                del store["accounts"][account_id]
                if store.get("bound_account_id") == account_id:
                    store["bound_account_id"] = ""
                self._save_store(store)
                return True
            return False

    def _account_lock(self, account_id: str) -> FileLock:
        suffix = hashlib.sha256(account_id.encode()).hexdigest()[:24]
        return FileLock(str(self.store_path) + "." + suffix + ".lock", timeout=65, is_singleton=True)

    def refresh_access_token(self, account_id: str) -> bool:
        """使用 refresh_token 自动刷新 access_token 并同步到账号池与已绑定 auth.json。"""
        rec = self.get_account_record(account_id)
        if not rec:
            return False
        with self._account_lock(account_id):
            latest = self.get_account_record(account_id)
            if not latest:
                return False
            if latest["tokens"] != rec["tokens"]:
                return True
            return self._refresh_locked(account_id, latest)

    def _refresh_locked(self, account_id: str, rec: dict) -> bool:
        if not rec:
            return False
        tokens = rec.get("tokens") if isinstance(rec.get("tokens"), dict) else {}
        refresh_token = str(tokens.get("refresh_token") or "").strip()
        if not refresh_token:
            return False

        form = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": OPENAI_CLIENT_ID,
            }
        ).encode("utf-8")
        status, data, raw = _http_json_request(
            OPENAI_TOKEN_URL,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            body=form,
            timeout=20,
        )
        if status != 200 or not isinstance(data.get("access_token"), str) or not data["access_token"].strip():
            low = raw.lower()
            if any(k in low for k in SUBSCRIPTION_INVALID_KEYWORDS) or status in (400, 401, 403):
                with self._lock:
                    store = self._load_store()
                    if store["accounts"].get(account_id, {}).get("tokens") == tokens:
                        store["accounts"][account_id]["quota_status"] = "error"
                        if any(k in low for k in SUBSCRIPTION_INVALID_KEYWORDS):
                            store["accounts"][account_id]["is_subscription_invalid"] = True
                            store["accounts"][account_id]["error_reason"] = "登录凭据已失效"
                        self._save_store(store)
            return False

        with self._lock:
            store = self._load_store()
            cur = store["accounts"].get(account_id)
            if not isinstance(cur, dict) or cur["tokens"] != tokens:
                return False
            cur_tokens = dict(cur.get("tokens") or {})
            cur_tokens["access_token"] = str(data.get("access_token") or "")
            if data.get("refresh_token"):
                cur_tokens["refresh_token"] = str(data["refresh_token"])
            if data.get("id_token"):
                cur_tokens["id_token"] = str(data["id_token"])
            ident = extract_identity_from_tokens(cur_tokens)
            if ident["access_exp"] and ident["access_exp"] <= time.time():
                return False
            for key in ("access_token", "id_token"):
                claim = extract_identity_from_tokens({key: cur_tokens.get(key)})
                if (claim["email"] or claim["chatgpt_account_id"]) and not _same_identity(cur, claim["email"], claim["chatgpt_account_id"]):
                    return False
            cur.update(is_subscription_invalid=False, error_reason="", quota_status="unknown")
            if ident["chatgpt_account_id"]:
                cur_tokens["account_id"] = ident["chatgpt_account_id"]
            if ident["email"]:
                cur["email"] = ident["email"]
            if ident["plan_type"] and ident["plan_type"] != "unknown":
                cur["plan_type"] = ident["plan_type"]
            cur["tokens"] = cur_tokens
            cur["last_refresh"] = _format_iso_utc_now()
            store["accounts"][account_id] = cur
            self._save_store(store)

            homes = [self.default_codex_home, *self.instances_root.glob("*/codex_home")]
            failed = False
            for home in homes:
                if home != self.default_codex_home and not home.resolve().is_relative_to(self.instances_root.resolve()):
                    continue
                if self.get_bound_account_id(home) != account_id:
                    continue
                try:
                    self.write_auth_json(account_id, home)
                except OSError:
                    failed = True
            if failed:
                raise RuntimeError("账号库已刷新，但部分实例凭据写入失败，请检查文件权限。")
        return True

    def refresh_single_quota(self, account_id: str) -> Optional[CodexAccountInfo]:
        with self._account_lock(account_id):
            return self._refresh_quota_locked(account_id)

    def _refresh_quota_locked(self, account_id: str) -> Optional[CodexAccountInfo]:
        try:
            return self._query_quota(account_id)
        except (ValueError, TypeError, OverflowError, RuntimeError, OSError):
            with self._lock:
                store = self._load_store()
                cur = store["accounts"].get(account_id)
                if not cur:
                    return None
                cur.update(quota_status="error", error_reason="凭据刷新或额度查询失败，请检查登录和网络")
                self._save_store(store)
                return self._record_to_account_info(cur, self.get_bound_account_id() == account_id)

    def _query_quota(self, account_id: str) -> Optional[CodexAccountInfo]:
        rec = self.get_account_record(account_id)
        if not rec:
            return None
        tokens = rec.get("tokens") if isinstance(rec.get("tokens"), dict) else {}
        ident = extract_identity_from_tokens(tokens)

        # 若 access_token 将在 2 分钟内过期，先主动刷新
        attempted = bool(ident["access_exp"] and ident["access_exp"] <= time.time() + 120)
        if attempted:
            refreshed = self.refresh_access_token(account_id)
            rec = self.get_account_record(account_id)
            if not rec:
                return None
            if not refreshed and (rec.get("is_subscription_invalid") or ident["access_exp"] <= time.time()):
                raise RuntimeError("登录凭据已过期")
            tokens = rec["tokens"]

        def _query(toks: dict[str, Any]) -> tuple[int, dict[str, Any], str]:
            hdrs = {
                "Authorization": f"Bearer {toks.get('access_token', '')}",
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
            }
            cid = str(toks.get("account_id") or "").strip()
            if cid:
                hdrs["ChatGPT-Account-Id"] = cid
            return _http_json_request(CODEX_USAGE_URL, method="GET", headers=hdrs, timeout=18)

        status, data, raw = _query(tokens)
        if status == 401 and not attempted and self.refresh_access_token(account_id):
            rec = self.get_account_record(account_id) or rec
            tokens = rec.get("tokens") if isinstance(rec.get("tokens"), dict) else {}
            status, data, raw = _query(tokens)

        with self._lock:
            store = self._load_store()
            cur = store["accounts"].get(account_id)
            if not isinstance(cur, dict):
                return None

            if cur["tokens"] != tokens:
                return self._record_to_account_info(cur, self.get_bound_account_id() == account_id)
            if status == 200 and isinstance(data, dict):
                rl = data.get("rate_limit") if isinstance(data.get("rate_limit"), dict) else {}
                pw = rl.get("primary_window") if isinstance(rl.get("primary_window"), dict) else {}
                sw = rl.get("secondary_window") if isinstance(rl.get("secondary_window"), dict) else {}

                if data.get("plan_type"):
                    cur["plan_type"] = str(data["plan_type"])
                for key, window in (("hourly", pw), ("weekly", sw)):
                    used = window.get("used_percent")
                    if (used is None and key == "hourly") or (used is not None and not 0 <= float(used) <= 100):
                        raise ValueError("无有效额度数据")
                    cur[key + "_pct"] = int(100 - float(used)) if used is not None else None
                    reset = int(window.get("reset_at") or 0)
                    cur[key + "_reset_at"] = reset if 0 < reset < 253402214400 else None
                if rl.get("allowed") is False and cur["hourly_pct"] and cur["weekly_pct"] != 0:
                    raise ValueError("服务端禁止使用")

                cur["quota_status"] = "available"
                cur["is_subscription_invalid"] = False
                cur["error_reason"] = ""
                cur["updated_at"] = int(time.time())
            else:
                low = raw.lower()
                cur["quota_status"] = "error"
                cur["updated_at"] = int(time.time())
                if status == 402 or any(k in low for k in SUBSCRIPTION_INVALID_KEYWORDS):
                    cur["is_subscription_invalid"] = True
                    cur["error_reason"] = f"订阅或凭据失效 (HTTP {status})"
                else:
                    cur["error_reason"] = f"查询失败 (HTTP {status})"

            store["accounts"][account_id] = cur
            self._save_store(store)

        bound_id = self.get_bound_account_id()
        return self._record_to_account_info(cur, is_bound=(account_id == bound_id))

    def list_accounts(
        self,
        refresh_quota: bool = False,
        only_refresh_ids: Optional[set[str]] = None,
        hidden_account_ids: Optional[set[str]] = None,
        priority_order: Optional[list[str]] = None,
        auto_bootstrap: bool = True,
    ) -> tuple[list[CodexAccountInfo], Optional[str]]:
        """
        返回 (accounts, bound_account_id)，签名与 RelayShiftClient.list_codex_accounts 对齐。
        """
        store = self._load_store()
        if auto_bootstrap and not (store.get("accounts") or {}):
            self.auto_bootstrap_local_accounts()
            store = self._load_store()

        hidden = hidden_account_ids or set()
        all_ids = [aid for aid in (store.get("accounts") or {}).keys() if aid not in hidden]

        if refresh_quota and all_ids:
            targets = [aid for aid in all_ids if (only_refresh_ids is None or aid in only_refresh_ids)]
            for aid in targets:
                self.refresh_single_quota(aid)
            store = self._load_store()

        bound_id = self.get_bound_account_id()
        infos: list[CodexAccountInfo] = []
        for aid, rec in (store.get("accounts") or {}).items():
            if aid in hidden or not isinstance(rec, dict):
                continue
            infos.append(self._record_to_account_info(rec, is_bound=(aid == bound_id)))

        infos = sort_accounts_by_priority(infos, priority_order=priority_order)
        return infos, bound_id

    def login_via_oauth(
        self,
        timeout_sec: int = 180,
        cancel_event: Optional[threading.Event] = None,
        log_cb: Optional[Callable[[str, str], None]] = None,
    ) -> CodexAccountInfo:
        """
        内置官方 Codex OAuth PKCE 登录：
        拉起本地 127.0.0.1:1455/auth/callback 回调服务并打开系统浏览器，
        登录完成后自动换取 Token、查询额度并写入 accounts_store.json。
        """
        code_verifier = secrets.token_urlsafe(48)
        challenge_digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
        code_challenge = base64.urlsafe_b64encode(challenge_digest).decode("ascii").rstrip("=")
        state_val = secrets.token_urlsafe(24)

        result_box: dict[str, Optional[str]] = {"code": None, "error": None}
        done_evt = threading.Event()

        class _CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path != "/auth/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                recv_state = (qs.get("state") or [""])[0]
                recv_err = (qs.get("error") or [""])[0]
                recv_code = (qs.get("code") or [""])[0]

                if recv_state != state_val or len(qs.get("state", [])) != 1 or done_evt.is_set() or len(qs.get("code", [])) > 1:
                    self.send_error(400, "Invalid OAuth state")
                    return
                if recv_err:
                    result_box["error"] = "授权取消或失败"
                    body = "<html><body>Authorization cancelled.</body></html>"
                elif not recv_code:
                    result_box["error"] = "未收到授权码"
                    body = "<html><body style='font-family:sans-serif;padding:32px;'><h2>未收到授权码</h2></body></html>"
                else:
                    result_box["code"] = recv_code
                    body = (
                        "<html><body style='font-family:sans-serif;padding:36px;text-align:center;"
                        "background:#FFF5F8;color:#631A3E;'>"
                        "<h2>Codex 账号授权成功</h2>"
                        "<p>已收到授权，请返回客户端确认登录结果。</p>"
                        "</body></html>"
                    )

                done_evt.set()
                raw_body = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw_body)))
                self.end_headers()
                self.wfile.write(raw_body)

        class CallbackServer(HTTPServer):
            allow_reuse_address = False

            def get_request(self):
                sock, addr = super().get_request()
                sock.settimeout(1)
                return sock, addr

            def handle_error(self, request, client_address):
                # Do not log callback URLs or aborted browser requests.
                pass

        try:
            server = CallbackServer((OAUTH_LISTEN_HOST, OAUTH_LISTEN_PORT), _CallbackHandler)
        except OSError as exc:
            raise RuntimeError(
                f"无法监听本地回调端口 {OAUTH_LISTEN_PORT}（可能正被其他登录窗口占用）：{exc}"
            ) from exc

        server.timeout = 0.5
        params = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": OPENAI_CLIENT_ID,
                "redirect_uri": OAUTH_REDIRECT_URI,
                "scope": "openid profile email offline_access",
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
                "id_token_add_organizations": "true",
                "codex_cli_simplified_flow": "true",
                "state": state_val,
                "originator": "codex_cli_rs",
            }
        )
        auth_url = f"{OPENAI_AUTH_URL}?{params}"

        with server:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("登录已取消")
            if log_cb:
                log_cb("INFO", "已启动本地 OAuth 回调服务，正在打开浏览器进行官方登录...")
            launch_failed = threading.Event()

            def open_browser():
                try:
                    if not webbrowser.open(auth_url):
                        launch_failed.set()
                except Exception:
                    launch_failed.set()

            threading.Thread(target=open_browser, daemon=True).start()
            deadline = time.monotonic() + max(0, timeout_sec)
            while not done_evt.is_set() and time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("登录已取消")
                if launch_failed.is_set():
                    raise RuntimeError("无法打开浏览器，请检查系统默认浏览器。")
                server.timeout = min(0.3, max(0, deadline - time.monotonic()))
                server.handle_request()
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("登录已取消")
            if not done_evt.is_set() and launch_failed.is_set():
                raise RuntimeError("无法打开浏览器，请检查系统默认浏览器。")

        if result_box["error"]:
            raise RuntimeError(result_box["error"])
        if not result_box["code"]:
            raise RuntimeError("浏览器登录超时（未收到回调），请重试。")

        form = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": result_box["code"],
                "redirect_uri": OAUTH_REDIRECT_URI,
                "client_id": OPENAI_CLIENT_ID,
                "code_verifier": code_verifier,
            }
        ).encode("utf-8")
        status, data, raw = _http_json_request(
            OPENAI_TOKEN_URL,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            body=form,
            timeout=20,
        )
        if status != 200 or not data.get("access_token"):
            raise RuntimeError(f"换取登录令牌失败 (HTTP {status})，请重新登录。")

        auth_payload = {
            "OPENAI_API_KEY": None,
            "auth_mode": "chatgpt",
            "last_refresh": _format_iso_utc_now(),
            "tokens": {
                "access_token": str(data.get("access_token") or ""),
                "refresh_token": str(data.get("refresh_token") or ""),
                "id_token": str(data.get("id_token") or ""),
                "account_id": extract_identity_from_tokens(data).get("chatgpt_account_id", ""),
            },
        }
        info = self.upsert_auth_payload(auth_payload)
        if info is None:
            raise RuntimeError("登录成功但无法解析账号身份信息。")
        refreshed = self.refresh_single_quota(info.account_id)
        return refreshed or info
