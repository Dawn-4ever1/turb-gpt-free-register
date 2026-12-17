# -*- coding: utf-8 -*-
"""外购 GPT Plus 账号批量加入 sub2api「GPT PLUS号池」分组。

复用 core.codex_oauth 的 Codex OAuth 登录链：全新 session → 邮箱 → 密码 → TOTP →
手机接码（core.sms_provider）→ workspace → callback → sub2api create-from-oauth。

对现有链路的三个补丁（见 core/codex_oauth.py）：
  - account_credentials_scope：临时提供购买账号的密码 / TOTP，不写本地 accounts 表；
  - sub2_group_scope：给 create-from-oauth 请求带 group_ids；
  - 本模块：输入解析、分类、去重、状态落盘、dry-run、批量并发。

约定：状态文件和日志都不写密码 / TOTP。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import pyotp
import requests

from core import codex_oauth

logger = logging.getLogger(__name__)

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_STATE_PATH = _PROJECT_ROOT / "cache" / "plus_pool_import" / "state.json"
DEFAULT_GROUP = "GPT PLUS号池"

_TOTP_SECRET_RE = re.compile(r"^[A-Z2-7]+=*$")
_TWO_FA_MARKER_RE = re.compile(r"2FA\s*[:=]\s*(.+)$", re.IGNORECASE)


class PlusPoolImportError(RuntimeError):
    """Plus 账号导入的配置 / 接口错误。"""


@dataclass
class PlusAccount:
    email: str
    password: str
    totp_secret: str
    line_no: int = 0


def normalize_totp_secret(value: str) -> str:
    """规范化 2FA 密钥：去前缀 / 空白 / 短横线并转大写。"""
    text = str(value or "").strip()
    text = re.sub(r"^(?:2FA|OTP)\s*[:=]\s*", "", text, flags=re.IGNORECASE)
    return re.sub(r"[\s-]+", "", text).upper()


def _make_account(email: str, password: str, secret: str, line_no: int) -> PlusAccount:
    email_n = str(email or "").strip().lower()
    if not email_n or "@" not in email_n or any(ch.isspace() for ch in email_n):
        raise ValueError("邮箱格式无效")
    pw = str(password or "").strip()
    if not pw:
        raise ValueError("密码为空")
    sec = normalize_totp_secret(secret)
    if not sec:
        raise ValueError("2FA 密钥为空")
    if not _TOTP_SECRET_RE.match(sec):
        raise ValueError("2FA 密钥格式无效")
    try:
        pyotp.TOTP(sec).now()
    except Exception:
        raise ValueError("2FA 密钥无法生成验证码")
    return PlusAccount(email=email_n, password=pw, totp_secret=sec, line_no=line_no)


def _parse_line(line: str) -> tuple[str, str, str]:
    """解析单行，返回 (email, password, secret)；错误信息不含密码原文。"""
    text = line.strip()

    # 项目完整导出行：email---<email_api>---password---https://2fa.run/----2FA:<secret>
    marker = _TWO_FA_MARKER_RE.search(text)
    if marker:
        secret = normalize_totp_secret(marker.group(1))
        prefix = text[: marker.start()].strip().rstrip("-").strip()
        parts = [p.strip() for p in re.split(r"-{3,}", prefix) if p.strip()]
        if not parts:
            raise ValueError("缺少邮箱和密码")
        email = parts[0]
        candidates = [p for p in parts[1:] if "://" not in p]
        if not candidates:
            raise ValueError("缺少密码")
        return email, candidates[-1], secret

    for sep_re in (r"\t+", r"-{3,}", r"\s+", r",+"):
        parts = [p.strip() for p in re.split(sep_re, text) if p.strip()]
        if len(parts) < 3:
            continue
        if len(parts) == 3:
            return parts[0], parts[1], normalize_totp_secret(parts[2])
        # 多于 3 段：倒数第一段是 secret，密码取中间最后一个非 URL 段（导出行的 2fa.run 链接）。
        candidates = [p for p in parts[1:-1] if "://" not in p]
        password = candidates[-1] if candidates else parts[1]
        return parts[0], password, normalize_totp_secret(parts[-1])
    raise ValueError("无法识别账号行格式")


def parse_plus_accounts(text: str) -> tuple[list[PlusAccount], list[dict]]:
    """解析账号文本，返回 (有效账号, 错误列表)。错误项只含行号和原因。"""
    accounts: list[PlusAccount] = []
    errors: list[dict] = []
    seen: set[str] = set()
    raw = str(text or "").lstrip("\ufeff")
    stripped = raw.strip()
    if not stripped:
        return accounts, errors

    records: list[tuple[int, str, str, str]] = []
    parsed_json = False
    if stripped[0] in "[{":
        try:
            payload = json.loads(stripped)
            parsed_json = True
        except json.JSONDecodeError:
            payload = None
        if parsed_json:
            items = payload.get("accounts") if isinstance(payload, dict) else payload
            if isinstance(items, list):
                for i, item in enumerate(items, 1):
                    if not isinstance(item, dict):
                        errors.append({"line": i, "reason": "JSON 项不是对象"})
                        continue
                    records.append((
                        i,
                        str(item.get("email") or ""),
                        str(item.get("password") or ""),
                        str(item.get("totp_secret") or item.get("totp") or ""),
                    ))
            else:
                errors.append({"line": 1, "reason": "JSON 根节点不是账号数组"})

    if not parsed_json:
        for line_no, line in enumerate(raw.splitlines(), 1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            try:
                email, password, secret = _parse_line(s)
            except ValueError as exc:
                errors.append({"line": line_no, "reason": str(exc)})
                continue
            records.append((line_no, email, password, secret))

    for line_no, email, password, secret in records:
        try:
            acc = _make_account(email, password, secret, line_no)
        except ValueError as exc:
            errors.append({"line": line_no, "reason": str(exc)})
            continue
        if acc.email in seen:
            errors.append({"line": line_no, "reason": "重复邮箱，已跳过"})
            continue
        seen.add(acc.email)
        accounts.append(acc)

    return accounts, errors


# ============================================================
# sub2api 管理接口
# ============================================================

class Sub2AdminClient:
    """sub2api 管理接口的最小封装（只读列表 + 账号分组）。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        auth_header: str | None = None,
        auth_prefix: str | None = None,
        timeout: float | None = None,
    ):
        from config import sub2api as cfg

        self.base_url = str(
            base_url if base_url is not None else getattr(cfg, "SUB2API_API_BASE", "") or ""
        ).strip().rstrip("/")
        if not self.base_url:
            raise PlusPoolImportError("SUB2API_API_BASE 未配置，无法访问 sub2api")
        self.api_key = str(
            api_key
            if api_key is not None
            else (getattr(cfg, "SUB2API_API_KEY", "") or getattr(cfg, "SUB2API_API_TOKEN", "") or "")
        ).strip()
        self.auth_header = str(
            auth_header if auth_header is not None else getattr(cfg, "SUB2API_API_AUTH_HEADER", "x-api-key") or "x-api-key"
        ).strip() or "x-api-key"
        self.auth_prefix = str(
            auth_prefix if auth_prefix is not None else getattr(cfg, "SUB2API_API_AUTH_PREFIX", "") or ""
        ).strip()
        self.timeout = float(timeout if timeout is not None else getattr(cfg, "SUB2API_API_TIMEOUT", 20) or 20)
        self._session = requests.Session()
        self._session.headers.update({
            "Accept": "application/json",
            "User-Agent": "turb-gpt-free-register/plus-pool-import",
        })
        if self.api_key:
            self._session.headers[self.auth_header] = (
                f"{self.auth_prefix} {self.api_key}".strip() if self.auth_prefix else self.api_key
            )

    def close(self) -> None:
        self._session.close()

    def _request(self, method: str, path: str, *, params: dict | None = None, body: dict | None = None) -> dict:
        url = f"{self.base_url}{path}"
        try:
            resp = self._session.request(method, url, params=params, json=body, timeout=self.timeout)
        except requests.RequestException as exc:
            raise PlusPoolImportError(
                f"sub2api 请求失败 {method} {path}: {type(exc).__name__}: {str(exc)[:200]}"
            ) from exc
        text = resp.text or ""
        try:
            payload = resp.json()
        except Exception:
            payload = None
        if resp.status_code < 200 or resp.status_code >= 300:
            detail = ""
            if isinstance(payload, dict):
                detail = str(payload.get("message") or payload.get("error") or "")
            raise PlusPoolImportError(
                f"sub2api {method} {path} HTTP {resp.status_code}: {(detail or text)[:300]}"
            )
        if isinstance(payload, dict) and payload.get("code") not in (0, None):
            raise PlusPoolImportError(
                f"sub2api {method} {path} 返回 code={payload.get('code')}: {str(payload.get('message') or '')[:200]}"
            )
        return payload if isinstance(payload, dict) else {}

    def list_groups(self) -> list[dict]:
        payload = self._request("GET", "/api/v1/admin/groups/all")
        data = payload.get("data")
        return [g for g in data if isinstance(g, dict)] if isinstance(data, list) else []

    def list_openai_oauth_accounts(self) -> list[dict]:
        out: list[dict] = []
        page = 1
        while page <= 100:
            payload = self._request(
                "GET",
                "/api/v1/admin/accounts",
                params={"page": page, "page_size": 200, "platform": "openai", "type": "oauth"},
            )
            data = payload.get("data") or {}
            items = data.get("items") or []
            out.extend(i for i in items if isinstance(i, dict))
            pages = int(data.get("pages") or 0)
            if not items or page >= pages:
                break
            page += 1
        return out

    def get_account(self, account_id: int) -> dict:
        payload = self._request("GET", f"/api/v1/admin/accounts/{int(account_id)}")
        data = payload.get("data")
        return data if isinstance(data, dict) else {}

    def add_account_to_group(self, account_id: int, group_ids: Iterable[int]) -> dict:
        """把已有账号补绑到指定分组（保留它原来的分组）。"""
        account = self.get_account(account_id)
        merged = sorted(account_group_ids(account) | {int(g) for g in group_ids})
        return self._request(
            "PUT",
            f"/api/v1/admin/accounts/{int(account_id)}",
            body={"group_ids": merged, "confirm_mixed_channel_risk": True},
        )


def account_group_ids(account: dict) -> set[int]:
    ids: set[int] = set()
    raw = account.get("group_ids")
    if isinstance(raw, list):
        for value in raw:
            try:
                ids.add(int(value))
            except (TypeError, ValueError):
                pass
    for group in account.get("groups") or []:
        if isinstance(group, dict) and group.get("id") is not None:
            try:
                ids.add(int(group["id"]))
            except (TypeError, ValueError):
                pass
    return ids


def index_accounts(accounts: Iterable[dict]) -> dict[str, dict]:
    """按 credentials.email（小写；退化用 name）建索引。"""
    out: dict[str, dict] = {}
    for item in accounts:
        if not isinstance(item, dict):
            continue
        cred = item.get("credentials") if isinstance(item.get("credentials"), dict) else {}
        email = str(cred.get("email") or "").strip().lower()
        if not email:
            email = str(item.get("name") or "").strip().lower()
        if email and email not in out:
            out[email] = item
    return out


def resolve_group(groups: Iterable[dict], group_arg: str) -> dict:
    """按数字 id 或名称解析 openai 分组，返回 {id, name, platform}。"""
    arg = str(group_arg or "").strip()
    if not arg:
        raise PlusPoolImportError("分组不能为空")
    all_groups = [g for g in groups if isinstance(g, dict)]
    openai_groups = [g for g in all_groups if str(g.get("platform") or "").lower() == "openai"]

    if arg.isdigit():
        for g in all_groups:
            if int(g.get("id") or 0) == int(arg):
                if str(g.get("platform") or "").lower() != "openai":
                    raise PlusPoolImportError(f"分组 id={arg} 不是 openai 分组: {g.get('name')}")
                return {"id": int(g["id"]), "name": g.get("name"), "platform": g.get("platform")}
        raise PlusPoolImportError(f"找不到分组 id={arg}")

    exact = [g for g in openai_groups if str(g.get("name") or "").strip() == arg]
    if not exact:
        exact = [g for g in openai_groups if str(g.get("name") or "").strip().lower() == arg.lower()]
    if not exact:
        exact = [g for g in openai_groups if arg.lower() in str(g.get("name") or "").lower()]
    if len(exact) == 1:
        g = exact[0]
        return {"id": int(g["id"]), "name": g.get("name"), "platform": g.get("platform")}
    if len(exact) > 1:
        names = "、".join(f"{g.get('name')}(id={g.get('id')})" for g in exact)
        raise PlusPoolImportError(f"分组名 {arg!r} 匹配到多个: {names}")
    names = "、".join(f"{g.get('name')}(id={g.get('id')})" for g in openai_groups) or "无"
    raise PlusPoolImportError(f"找不到 openai 分组 {arg!r}；可选: {names}")


# ============================================================
# 状态文件
# ============================================================

def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class _StateStore:
    """状态文件：{version, updated_at, accounts: {email: {status, message, account_id, updated_at}}}。"""

    def __init__(self, path: str | os.PathLike[str] | None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self.data: dict[str, Any] = {"version": 1, "updated_at": "", "accounts": {}}
        if self.path and self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
            if isinstance(loaded, dict) and isinstance(loaded.get("accounts"), dict):
                self.data = {
                    "version": int(loaded.get("version") or 1),
                    "updated_at": str(loaded.get("updated_at") or ""),
                    "accounts": loaded["accounts"],
                }

    def update(self, email: str, *, status: str, message: str = "", account_id: int | None = None) -> None:
        key = str(email or "").strip().lower()
        if not key:
            return
        with self._lock:
            self.data["accounts"][key] = {
                "status": status,
                "message": str(message or "")[:500],
                "account_id": account_id,
                "updated_at": _now_iso(),
            }
            self.data["updated_at"] = _now_iso()
            self._write_locked()

    def _write_locked(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"{self.path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)


def _scrub(message: str, account: PlusAccount | None) -> str:
    text = str(message or "")
    if account:
        for secret in (account.password, account.totp_secret):
            if secret:
                text = text.replace(secret, "***")
    return text


def _email_otp_unavailable(email: str, after_ts: float = 0.0) -> str:
    raise RuntimeError("该账号登录要求邮箱验证码，但购买账号没有邮箱取码渠道")


# ============================================================
# 主流程
# ============================================================

def _result(email: str, action: str, message: str = "", account_id: int | None = None) -> dict:
    return {"email": email, "action": action, "message": message, "account_id": account_id}


def _count_actions(results: Iterable[dict]) -> dict:
    counts: dict[str, int] = {}
    for r in results:
        action = str(r.get("action") or "unknown")
        counts[action] = counts.get(action, 0) + 1
    return counts


def run_plus_pool_import(
    accounts: list[PlusAccount],
    *,
    group_arg: str = DEFAULT_GROUP,
    dry_run: bool = False,
    workers: int = 1,
    state_path: str | os.PathLike[str] | None = None,
    parse_errors: list[dict] | None = None,
    client: Sub2AdminClient | None = None,
    run_oauth: Callable[..., dict] | None = None,
    on_result: Callable[[dict], None] | None = None,
) -> dict:
    """批量导入入口。

    dry_run=True 时只读 sub2api 列表并返回计划，不登录、不 PUT、不写状态文件。
    """
    client = client or Sub2AdminClient()
    group = resolve_group(client.list_groups(), group_arg)
    gid = int(group["id"])
    index = index_accounts(client.list_openai_oauth_accounts())

    results: list[dict] = []
    by_email = {a.email: a for a in accounts}

    def record(result: dict) -> None:
        result["message"] = _scrub(result.get("message") or "", by_email.get(result.get("email") or ""))
        results.append(result)
        if on_result:
            on_result(result)

    for err in parse_errors or []:
        record(_result("", "invalid", f"第 {err.get('line')} 行: {err.get('reason')}"))

    classified: list[tuple[PlusAccount, str]] = []
    for acc in accounts:
        acct = index.get(acc.email)
        if acct is None:
            classified.append((acc, "needs_oauth"))
        elif gid in account_group_ids(acct):
            classified.append((acc, "skipped"))
        else:
            classified.append((acc, "needs_group"))

    if dry_run:
        labels = {"needs_oauth": "would_create", "needs_group": "would_group", "skipped": "skipped"}
        for acc, kind in classified:
            record(_result(acc.email, labels[kind]))
        return {
            "dry_run": True,
            "group": group,
            "total": len(accounts),
            "counts": _count_actions(results),
            "results": results,
        }

    state = _StateStore(state_path)

    def record_and_state(result: dict) -> None:
        record(result)
        if result["action"] in ("created", "grouped", "skipped", "failed"):
            state.update(
                result.get("email") or "",
                status="success" if result["action"] in ("created", "grouped", "skipped") else "failed",
                message=result.get("message") or "",
                account_id=result.get("account_id"),
            )

    for acc, kind in classified:
        if kind == "skipped":
            record_and_state(_result(acc.email, "skipped", "已在目标分组"))

    for acc, kind in classified:
        if kind != "needs_group":
            continue
        acct = index.get(acc.email) or {}
        account_id = int(acct.get("id") or 0) or None
        try:
            client.add_account_to_group(int(acct["id"]), [gid])
            record_and_state(_result(acc.email, "grouped", "已存在，已补绑到目标分组", account_id))
        except Exception as exc:
            record_and_state(_result(
                acc.email, "failed",
                f"补绑分组失败: {type(exc).__name__}: {str(exc)[:200]}", account_id,
            ))

    oauth_accounts = [acc for acc, kind in classified if kind == "needs_oauth"]
    if oauth_accounts:
        runner = run_oauth or codex_oauth.run_codex_oauth

        def _run_one(acc: PlusAccount) -> dict:
            with codex_oauth.account_credentials_scope(acc.email, acc.password, acc.totp_secret):
                with codex_oauth.sub2_group_scope([gid]):
                    return runner(acc.email, otp_provider=_email_otp_unavailable, force=True)

        outcomes: list[tuple[PlusAccount, dict]] = []
        if int(workers or 1) > 1:
            from concurrent.futures import ThreadPoolExecutor, as_completed

            with ThreadPoolExecutor(max_workers=max(1, min(4, int(workers)))) as executor:
                futures = {executor.submit(_run_one, acc): acc for acc in oauth_accounts}
                for future in as_completed(futures):
                    acc = futures[future]
                    try:
                        outcomes.append((acc, future.result()))
                    except Exception as exc:
                        outcomes.append((acc, {"ok": False, "status": "failed", "message": f"{type(exc).__name__}: {str(exc)[:200]}"}))
        else:
            for acc in oauth_accounts:
                try:
                    outcomes.append((acc, _run_one(acc)))
                except Exception as exc:
                    outcomes.append((acc, {"ok": False, "status": "failed", "message": f"{type(exc).__name__}: {str(exc)[:200]}"}))

        try:
            fresh_index = index_accounts(client.list_openai_oauth_accounts())
            fresh_error = ""
        except Exception as exc:
            logger.warning("[PlusImport] 重新拉取 sub2api 账号列表失败: %s", exc)
            fresh_index = {}
            fresh_error = f"{type(exc).__name__}: {str(exc)[:200]}"

        for acc, result in outcomes:
            ok = isinstance(result, dict) and bool(result.get("ok"))
            if not ok:
                message = result.get("message") if isinstance(result, dict) else str(result)
                record_and_state(_result(acc.email, "failed", f"OAuth 登录失败: {message or '未知错误'}"))
                continue
            if fresh_error:
                record_and_state(_result(acc.email, "failed", f"OAuth 成功但重新拉取 sub2api 账号列表失败: {fresh_error}"))
                continue
            acct = fresh_index.get(acc.email)
            if acct is None:
                record_and_state(_result(acc.email, "failed", "OAuth 成功但 sub2api 账号列表里找不到该邮箱"))
                continue
            account_id = int(acct.get("id") or 0) or None
            if gid in account_group_ids(acct):
                record_and_state(_result(acc.email, "created", "OAuth 成功，已加入目标分组", account_id))
            else:
                try:
                    client.add_account_to_group(int(acct["id"]), [gid])
                    record_and_state(_result(acc.email, "created", "OAuth 成功，已创建并补绑目标分组", account_id))
                except Exception as exc:
                    record_and_state(_result(
                        acc.email, "failed",
                        f"账号已创建但补绑分组失败: {type(exc).__name__}: {str(exc)[:200]}", account_id,
                    ))

    return {
        "dry_run": False,
        "group": group,
        "total": len(accounts),
        "counts": _count_actions(results),
        "results": results,
        "state_path": str(state.path) if state.path else None,
    }
