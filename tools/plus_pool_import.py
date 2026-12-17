#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把购买的 GPT Plus 账号批量加入 sub2api「GPT PLUS号池」分组。

用法：
    # 先看计划（只读，不登录）
    python tools/plus_pool_import.py --file plus_accounts.txt --dry-run

    # 正式执行
    python tools/plus_pool_import.py --file plus_accounts.txt --group "GPT PLUS号池"

输入文件每行一个账号，支持：
    email----password----totp_secret
    email----password----2FA:totp_secret
    email---<email_api>---password---https://2fa.run/----2FA:<secret>
    email<TAB>password<TAB>totp_secret
以及 JSON 数组 / {"accounts": [...]}。

前置配置（.env）：
    SUB2API_API_BASE / SUB2API_API_KEY
    CODEX_AUTH_URL_SOURCE=sub2
    SMS_PROVIDER / SMS_API_KEY / SMS_COUNTRY / SMS_SERVICE
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

_DRIVER_CHOICES = ["protocol", "roxy", "cloak", "browser_use", "skyvern", "same_as_registration"]


def _read_account_text(path: Path) -> str:
    """读取账号文件：兼容 Windows 记事本的 UTF-8（带 BOM）/ UTF-16 / GBK。"""
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("gb18030")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    if not verbose:
        logging.getLogger("core").setLevel(logging.WARNING)


def _on_result(result: dict) -> None:
    action = str(result.get("action") or "")
    email = str(result.get("email") or "-")
    message = str(result.get("message") or "")
    print(f"[{action}] {email} {message}".rstrip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把购买的 GPT Plus 账号批量加入 sub2api「GPT PLUS号池」分组",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--file", required=True, help="账号文件路径")
    parser.add_argument("--group", default="GPT PLUS号池", help="目标 sub2api 分组名或数字 id")
    parser.add_argument("--dry-run", action="store_true", help="只读计划，不登录、不修改 sub2api")
    parser.add_argument("--limit", type=int, default=0, help="只处理前 N 条有效账号（0=不限）")
    parser.add_argument("--workers", type=int, default=1, help="并发登录数（1-4，默认 1）")
    parser.add_argument("--state-file", default="", help="状态文件路径（默认 cache/plus_pool_import/state.json）")
    parser.add_argument("--driver", choices=_DRIVER_CHOICES, default=None, help="临时覆盖 CODEX_OAUTH_DRIVER")
    parser.add_argument("--verbose", action="store_true", help="显示 DEBUG 日志")
    args = parser.parse_args(argv)

    _setup_logging(args.verbose)

    from core.plus_pool_import import (
        DEFAULT_STATE_PATH,
        parse_plus_accounts,
        run_plus_pool_import,
    )

    path = Path(args.file).expanduser()
    if not path.is_file():
        print(f"[错误] 账号文件不存在: {path}", file=sys.stderr)
        return 2
    try:
        text = _read_account_text(path)
    except OSError as exc:
        print(f"[错误] 读取账号文件失败: {exc}", file=sys.stderr)
        return 2
    except UnicodeDecodeError:
        print("[错误] 账号文件编码无法识别，请另存为 UTF-8", file=sys.stderr)
        return 2

    accounts, errors = parse_plus_accounts(text)
    if args.limit and args.limit > 0:
        accounts = accounts[: args.limit]
    print(f"[输入] 有效账号 {len(accounts)} 个，无效/重复行 {len(errors)} 条")
    if not accounts and not errors:
        print("[错误] 账号文件为空", file=sys.stderr)
        return 2

    if args.driver:
        from config import codex as codex_cfg

        codex_cfg.CODEX_OAUTH_DRIVER = args.driver

    state_path = None
    if not args.dry_run:
        state_path = Path(args.state_file).expanduser() if args.state_file else DEFAULT_STATE_PATH
        if not state_path.is_absolute():
            state_path = _PROJECT_ROOT / state_path

    try:
        summary = run_plus_pool_import(
            accounts,
            group_arg=args.group,
            dry_run=args.dry_run,
            workers=args.workers,
            state_path=state_path,
            parse_errors=errors,
            on_result=_on_result,
        )
    except Exception as exc:
        print(f"[错误] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    group = summary.get("group") or {}
    print(f"[分组] {group.get('name')} (id={group.get('id')}, platform={group.get('platform')})")
    counts = summary.get("counts") or {}
    print("[汇总] " + " ".join(f"{key}={value}" for key, value in sorted(counts.items())))
    if summary.get("state_path"):
        print(f"[状态] {summary['state_path']}")

    failed = int(counts.get("failed", 0)) + int(counts.get("invalid", 0))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
