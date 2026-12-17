# -*- coding: utf-8 -*-
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core import codex_oauth
from config import sub2api as sub2api_cfg
from core.plus_pool_import import (
    PlusAccount,
    parse_plus_accounts,
    resolve_group,
    run_plus_pool_import,
)

# 32 位 base32（避免 pyotp 的 80-bit 短密钥告警）
SECRET = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
SECRET2 = "KRSXG5CTMVRXEZLUKN2XAZLSKNSWG4TFOQ"


def _account(email="new@example.com", password="pw-123", secret=SECRET, line_no=1):
    return PlusAccount(email=email, password=password, totp_secret=secret, line_no=line_no)


class PlusPoolParserTests(unittest.TestCase):
    def test_simple_dash_format(self):
        accounts, errors = parse_plus_accounts("a@example.com----pw123----" + SECRET)
        self.assertEqual(errors, [])
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0].email, "a@example.com")
        self.assertEqual(accounts[0].password, "pw123")
        self.assertEqual(accounts[0].totp_secret, SECRET)

    def test_2fa_prefix_and_full_export_line(self):
        text = "\n".join([
            "b@example.com----pw456----2FA:" + SECRET,
            "c@example.com---remail---pw789---https://2fa.run/----2FA:" + SECRET2,
        ])
        accounts, errors = parse_plus_accounts(text)
        self.assertEqual(errors, [])
        self.assertEqual([a.email for a in accounts], ["b@example.com", "c@example.com"])
        self.assertEqual(accounts[1].password, "pw789")
        self.assertEqual(accounts[1].totp_secret, SECRET2)

    def test_tsv_and_json_formats(self):
        accounts, errors = parse_plus_accounts("d@example.com\tpw000\t" + SECRET)
        self.assertEqual(errors, [])
        self.assertEqual(accounts[0].password, "pw000")

        payload = json.dumps([{"email": "e@example.com", "password": "pw1", "totp_secret": SECRET}])
        accounts, errors = parse_plus_accounts(payload)
        self.assertEqual(errors, [])
        self.assertEqual(accounts[0].email, "e@example.com")

        payload = json.dumps({"accounts": [{"email": "f@example.com", "password": "pw2", "totp": SECRET2}]})
        accounts, errors = parse_plus_accounts(payload)
        self.assertEqual(errors, [])
        self.assertEqual(accounts[0].totp_secret, SECRET2)

    def test_comments_blank_and_duplicate_email(self):
        text = "\n".join([
            "# 注释",
            "",
            "A@Example.com----pw1----" + SECRET,
            "a@example.com----pw2----" + SECRET,
        ])
        accounts, errors = parse_plus_accounts(text)
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0].email, "a@example.com")
        self.assertTrue(any("重复邮箱" in e["reason"] for e in errors))

    def test_invalid_line_does_not_leak_password(self):
        accounts, errors = parse_plus_accounts("not-an-account-secret-password-zzz")
        self.assertEqual(accounts, [])
        self.assertEqual(len(errors), 1)
        self.assertNotIn("secret-password-zzz", errors[0]["reason"])

        accounts, errors = parse_plus_accounts("x@example.com----pw-secret-value----not-base32!!")
        self.assertEqual(accounts, [])
        self.assertNotIn("pw-secret-value", errors[0]["reason"])

    def test_normalize_totp_secret(self):
        from core.plus_pool_import import normalize_totp_secret

        self.assertEqual(normalize_totp_secret("2fa: jbsw-y3dp ehpk3pxp"), "JBSWY3DPEHPK3PXP")


class ResolveGroupTests(unittest.TestCase):
    GROUPS = [
        {"id": 2, "name": "GPT PLUS号池", "platform": "openai"},
        {"id": 3, "name": "workbuddy", "platform": "openai"},
        {"id": 10, "name": "谷歌反重力", "platform": "antigravity"},
    ]

    def test_exact_name_and_numeric_id(self):
        self.assertEqual(resolve_group(self.GROUPS, "GPT PLUS号池")["id"], 2)
        self.assertEqual(resolve_group(self.GROUPS, "2")["id"], 2)

    def test_substring_unique(self):
        self.assertEqual(resolve_group(self.GROUPS, "plus")["id"], 2)

    def test_missing_or_wrong_platform_raises(self):
        from core.plus_pool_import import PlusPoolImportError

        with self.assertRaises(PlusPoolImportError):
            resolve_group(self.GROUPS, "不存在")
        with self.assertRaises(PlusPoolImportError):
            resolve_group(self.GROUPS, "10")


class Sub2CallbackGroupIdsTests(unittest.TestCase):
    CALLBACK = "http://localhost:1455/auth/callback?code=abc&state=xyz"

    def _capture(self):
        captured = {}

        def fake(method, path, body=None):
            captured["method"] = method
            captured["path"] = path
            captured["body"] = body
            return {"code": 0, "data": {"id": 99}}

        return captured, fake

    def test_default_payload_has_no_group_ids(self):
        captured, fake = self._capture()
        with patch.object(codex_oauth, "_sub2_codex_request_json", fake), \
                patch.object(sub2api_cfg, "SUB2_CODEX_CALLBACK_PAYLOAD_MODE", "create_from_oauth"):
            codex_oauth._submit_sub2_callback(self.CALLBACK, session_id="s1")
        self.assertNotIn("group_ids", captured["body"])

    def test_scope_adds_group_ids(self):
        captured, fake = self._capture()
        with patch.object(codex_oauth, "_sub2_codex_request_json", fake), \
                patch.object(sub2api_cfg, "SUB2_CODEX_CALLBACK_PAYLOAD_MODE", "create_from_oauth"):
            with codex_oauth.sub2_group_scope([2]):
                codex_oauth._submit_sub2_callback(self.CALLBACK, session_id="s1")
        self.assertEqual(captured["body"]["group_ids"], [2])
        self.assertIsNone(codex_oauth._SUB2_GROUP_IDS.get())

    def test_explicit_group_ids_override_scope(self):
        captured, fake = self._capture()
        with patch.object(codex_oauth, "_sub2_codex_request_json", fake), \
                patch.object(sub2api_cfg, "SUB2_CODEX_CALLBACK_PAYLOAD_MODE", "create_from_oauth"):
            with codex_oauth.sub2_group_scope([2]):
                codex_oauth._submit_sub2_callback(self.CALLBACK, session_id="s1", group_ids=[7])
        self.assertEqual(captured["body"]["group_ids"], [7])

    def test_legacy_mode_has_no_group_ids(self):
        captured, fake = self._capture()
        with patch.object(codex_oauth, "_sub2_codex_request_json", fake), \
                patch.object(sub2api_cfg, "SUB2_CODEX_CALLBACK_PAYLOAD_MODE", "callback_url"):
            with codex_oauth.sub2_group_scope([2]):
                codex_oauth._submit_sub2_callback(self.CALLBACK, session_id="s1")
        self.assertEqual(captured["body"], {"callback_url": self.CALLBACK})


class CredentialOverrideTests(unittest.TestCase):
    def _fake_db_account(self, email):
        return {
            "email": email,
            "extra_json": json.dumps({"registration_password": "db-pw"}),
            "totp_secret": "DBSECRET",
        }

    def test_scope_overrides_and_restores(self):
        with patch.object(codex_oauth.db, "get_account_by_email", side_effect=self._fake_db_account):
            self.assertEqual(codex_oauth._account_registration_password("x@example.com"), "db-pw")
            with codex_oauth.account_credentials_scope("x@example.com", "bought-pw", "BOUGHT"):
                self.assertEqual(codex_oauth._account_registration_password("x@example.com"), "bought-pw")
                self.assertEqual(codex_oauth._account_totp_secret("x@example.com"), "BOUGHT")
            self.assertEqual(codex_oauth._account_registration_password("x@example.com"), "db-pw")
            self.assertEqual(codex_oauth._account_totp_secret("x@example.com"), "DBSECRET")

    def test_overrides_are_per_email_and_thread_safe(self):
        results = {}

        def worker(email, password):
            with codex_oauth.account_credentials_scope(email, password, ""):
                results[email] = codex_oauth._account_registration_password(email)

        threads = [
            threading.Thread(target=worker, args=("a@example.com", "pa")),
            threading.Thread(target=worker, args=("b@example.com", "pb")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results, {"a@example.com": "pa", "b@example.com": "pb"})


class FakeClient:
    def __init__(self, groups=None, accounts=None):
        self.groups = groups if groups is not None else [
            {"id": 2, "name": "GPT PLUS号池", "platform": "openai"},
        ]
        self.accounts = list(accounts or [])
        self.added = []

    def list_groups(self):
        return self.groups

    def list_openai_oauth_accounts(self):
        return self.accounts

    def add_account_to_group(self, account_id, group_ids):
        self.added.append((account_id, tuple(group_ids)))
        for acct in self.accounts:
            if int(acct.get("id") or 0) == int(account_id):
                acct["group_ids"] = sorted(set(acct.get("group_ids") or []) | set(group_ids))
        return {"code": 0}


class RunImportTests(unittest.TestCase):
    def test_dry_run_does_not_login_or_write_state(self):
        client = FakeClient(accounts=[
            {"id": 10, "name": "old@example.com", "group_ids": [2],
             "credentials": {"email": "old@example.com"}},
        ])
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            summary = run_plus_pool_import(
                [_account("new@example.com"), _account("old@example.com")],
                dry_run=True,
                state_path=state_path,
                client=client,
                run_oauth=lambda *a, **k: self.fail("dry-run 不应调用 run_oauth"),
            )
            self.assertTrue(summary["dry_run"])
            self.assertEqual(summary["counts"].get("would_create"), 1)
            self.assertEqual(summary["counts"].get("skipped"), 1)
            self.assertFalse(state_path.exists())

    def test_needs_group_adds_existing_account(self):
        client = FakeClient(accounts=[
            {"id": 10, "name": "old@example.com", "group_ids": [6],
             "credentials": {"email": "old@example.com"}},
        ])
        summary = run_plus_pool_import(
            [_account("old@example.com")], client=client,
            run_oauth=lambda *a, **k: self.fail("已在 sub2 的账号不应重跑 OAuth"),
        )
        self.assertEqual(summary["counts"].get("grouped"), 1)
        self.assertEqual(client.added, [(10, (2,))])
        self.assertEqual(client.accounts[0]["group_ids"], [2, 6])

    def test_oauth_success_sets_scope_and_records_state_without_secrets(self):
        client = FakeClient(accounts=[])
        seen = {}

        def fake_oauth(email, otp_provider=None, force=False):
            seen["email"] = email
            seen["password"] = codex_oauth._account_registration_password(email)
            seen["totp"] = codex_oauth._account_totp_secret(email)
            seen["group_ids"] = codex_oauth._SUB2_GROUP_IDS.get()
            # 模拟 sub2api create-from-oauth 创建成功
            client.accounts.append({"id": 77, "name": email, "group_ids": [2],
                                    "credentials": {"email": email}})
            return {"ok": True, "status": "success", "email": email}

        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            summary = run_plus_pool_import(
                [_account("new@example.com", "very-secret-pw", SECRET)],
                client=client, run_oauth=fake_oauth, state_path=state_path,
            )
            self.assertEqual(summary["counts"].get("created"), 1)
            self.assertEqual(seen["password"], "very-secret-pw")
            self.assertEqual(seen["totp"], SECRET)
            self.assertEqual(seen["group_ids"], (2,))
            text = state_path.read_text(encoding="utf-8")
            self.assertIn("new@example.com", text)
            self.assertNotIn("very-secret-pw", text)
            self.assertNotIn(SECRET, text)
            self.assertEqual(json.loads(text)["accounts"]["new@example.com"]["status"], "success")

    def test_oauth_failure_records_failed(self):
        client = FakeClient(accounts=[])
        summary = run_plus_pool_import(
            [_account()], client=client,
            run_oauth=lambda email, **kw: {"ok": False, "status": "failed", "message": "boom"},
        )
        self.assertEqual(summary["counts"].get("failed"), 1)
        self.assertIn("boom", summary["results"][0]["message"])

    def test_parse_errors_counted_as_invalid(self):
        client = FakeClient(accounts=[])
        summary = run_plus_pool_import(
            [], client=client, parse_errors=[{"line": 3, "reason": "无法识别账号行格式"}],
        )
        self.assertEqual(summary["counts"].get("invalid"), 1)


if __name__ == "__main__":
    unittest.main()


class AccountFileEncodingTests(unittest.TestCase):
    def test_reads_utf16_gbk_and_utf8_bom(self):
        from tools.plus_pool_import import _read_account_text

        text = "a@example.com----pw----" + SECRET + "\n"
        with tempfile.TemporaryDirectory() as td:
            p16 = Path(td) / "utf16.txt"
            p16.write_bytes(text.encode("utf-16"))
            self.assertEqual(_read_account_text(p16), text)

            pgbk = Path(td) / "gbk.txt"
            pgbk.write_bytes(text.encode("gb18030"))
            self.assertEqual(_read_account_text(pgbk), text)

            pbom = Path(td) / "bom.txt"
            pbom.write_bytes(text.encode("utf-8-sig"))
            self.assertEqual(_read_account_text(pbom), text)
