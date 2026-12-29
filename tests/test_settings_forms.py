"""Сохранение настроек из частичной формы и одновременно открытых вкладок."""
import asyncio
import re
from unittest.mock import AsyncMock

import test_storage_regressions as fixtures
import test_web_more_admin as web
from starlette.datastructures import FormData
from test_web_more_jobs import req

from app import core, main

storage = fixtures.storage
client = web.client


def original_fields(client, url="/settings"):
    page = client.get(url)
    assert page.status_code == 200
    return dict(re.findall(r'name="(h__\w+)" value="([0-9a-f]+)"', page.text))


def save(**data):
    request = req()
    form = FormData((k, v) for k, raw in data.items() for v in (raw if isinstance(raw, list) else [raw]))
    request.form = AsyncMock(return_value=form)
    assert web.redirect(asyncio.run(main.settings_save(request))) == "/settings?saved=1"


def test_partial_form_does_not_clear_auth_or_passes(storage):
    before = core.load_settings()
    assert before["auth_required"] and before["passes"]
    save(smtp_host="mail.local")
    after = core.load_settings()
    assert after == dict(before, smtp_host="mail.local")


def test_unchanged_fields_do_not_undo_changes_from_other_tab(client):
    web.configure(typo_quotes=True, passes=["layout", "text"], retention_days=30, mode="rules")
    fields = original_fields(client)
    assert "h__smtp_password" not in fields
    old = {k: fields["h__" + k] for k in ("typo_quotes", "passes", "retention_days", "mode")}
    web.configure(typo_quotes=False, passes=["codes"], retention_days=60, mode="auto")
    save(typo_quotes="on", passes=["text", "layout"], retention_days="30", mode="rules",
         **{"h__" + k: v for k, v in old.items()})
    st = core.load_settings()
    assert not st["typo_quotes"] and st["passes"] == ["codes"]
    assert st["retention_days"] == 60 and st["mode"] == "auto"


def test_can_explicitly_clear_checkboxes_and_save_profile(client):
    web.configure(typo_quotes=True, passes=["codes"], check_tables=True, mode="auto")
    fields = original_fields(client)
    save(h__typo_quotes=fields["h__typo_quotes"], h__passes=fields["h__passes"])
    assert not core.load_settings()["typo_quotes"] and core.load_settings()["passes"] == []
    fields = original_fields(client, "/settings?applied=typo_only")
    save(profile="typo_only", mode="rules", passes=["text", "layout"],
         **{"h__" + k: fields["h__" + k] for k in ("profile", "mode", "passes", "check_tables")})
    st = core.load_settings()
    assert st["profile"] == "typo_only" and st["mode"] == "rules"
    assert st["passes"] == ["text", "layout"] and not st["check_tables"]
