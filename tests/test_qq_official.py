"""Adapter contract tests with no live credentials or network traffic."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from ..command import mai_alias
from ..command.mai_base import parse_player_target
from ..command.mai_guess import _send_guess
from ..command.mai_ranking import ranking_scope
from ..command.mai_sync import _recall_credential
from ..command.permissions import can_manage_group
from ..libraries.maimaidx_account_binding import AccountBindings
from ..libraries.maimaidx_api_data import maiApi
from ..libraries.maimaidx_binding import PendingBindings
from ..libraries.maimaidx_error import UserDisabledQueryError
from ..libraries.maimaidx_model import AliasesPush, PlayInfoDev, UserInfoDev
from ..libraries.maimaidx_music import mai
from ..libraries.maimaidx_official import OfficialError
from ..libraries.maimaidx_platform import (
    OFFICIAL, group_key, official_group, official_player, player_key,
)
from ..libraries.maimaidx_sync import ScoreSync
from ..libraries.maimaidx_update_notice import UpdateNotifier
from ..libraries.maimaidx_user import ServiceName, User, userstore
from ..main import MaimaiDXPlugin
from .test_update_notice import client, context, platform


def event(name='qq_official', instance='primary', sender='openid', group='GR_01', bot='qq_official'):
    return NS(get_platform_name=lambda: name, get_platform_id=lambda: instance, get_sender_id=lambda: sender,
              get_self_id=lambda: bot, is_admin=lambda: False, message_obj=NS(group_id=group, message=[]),
              plain_result=str, chain_result=list, send=AsyncMock())


def adapter(instance, name='qq_official'):
    api = NS(post_group_message=AsyncMock())
    return NS(meta=lambda: NS(name=name, id=instance), get_client=lambda: NS(api=api)), api.post_group_message


class QQOfficialTest(unittest.IsolatedAsyncioTestCase):
    def test_scopes_survive_mentions_and_separate_instances(self):
        for name in OFFICIAL:
            first = event(name)
            mentioned = event(name, bot='mention-123')
            other = event(name, instance='other')
            self.assertEqual(PendingBindings.key(first), PendingBindings.key(mentioned))
            self.assertEqual(ScoreSync.identity(first), ScoreSync.identity(mentioned))
            self.assertEqual(ranking_scope(first), ranking_scope(mentioned))
            self.assertNotEqual(group_key(first), group_key(other))
            self.assertNotEqual(player_key(first), player_key(other))
            self.assertNotEqual(player_key(first), player_key(event(name, sender='other')))
            self.assertTrue(official_player(player_key(first)))
            self.assertTrue(official_group(group_key(first)))
            self.assertIsNone(ranking_scope(event(name, group='')))
            self.assertEqual(parse_player_target(first), (player_key(first), ''))
        legacy = event('aiocqhttp', 'napcat', '123', '456', '789')
        self.assertEqual(ScoreSync.identity(legacy), ('napcat', '789', '123'))
        self.assertEqual(ranking_scope(legacy), '789:456')
        self.assertEqual(group_key(legacy), '456')
        self.assertEqual(parse_player_target(legacy), ('123', ''))

    async def test_no_implicit_admin_or_group_disclosure(self):
        e = event()
        plugin = NS(superusers=[], _is_group_enabled=lambda gid: True)
        self.assertFalse(await can_manage_group(e))
        results = [x async for x in MaimaiDXPlugin.maimai_identity(plugin, e)]
        self.assertEqual(results, ['玩家 OpenID：openid'])
        e.message_obj.group = NS(group_owner='openid')
        self.assertTrue(await can_manage_group(e))
        e.is_admin = lambda: True
        results = [x async for x in MaimaiDXPlugin.maimai_identity(plugin, e)]
        self.assertEqual(results, ['玩家 OpenID：openid\n群 OpenID：GR_01'])

    def test_scoped_openid_preserves_original_value(self):
        for sender in ('Case_Sensitive-01', '12345', 'A' * 32):
            item = event(sender=sender, group=sender)
            self.assertEqual(player_key(item), 'qu_' + group_key(item)[3:])
            self.assertEqual(player_key(item).split('_', 2)[2], sender)
            self.assertNotEqual(player_key(item), player_key(event(instance='other', sender=sender)))
            self.assertNotEqual(player_key(item), player_key(event('aiocqhttp', sender=sender)))
        with self.assertRaises(ValueError):
            player_key(event(instance=''))

    async def test_private_ownership_cannot_be_claimed_by_another_adapter(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'owners.json'
            owner = player_key(event())
            await AccountBindings(path).bind(owner, 42)
            store = AccountBindings(path)
            self.assertEqual(await store.records(), {owner: 42})
            with self.assertRaises(OfficialError):
                await store.bind('1234', 42)
            await store.unbind(owner, 42)
            await store.bind('1234', 42)

    async def test_explicit_qq_never_uses_onebot_credentials(self):
        target, _ = parse_player_target(event(), '12345')
        user = User(qqid='12345', service=ServiceName.LXNS, access_token='local')
        with patch.dict(userstore._data, {'12345': user}):
            self.assertIsNone(userstore.get(target).access_token)
            self.assertIs(userstore.get(12345), user)
            with self.assertRaises(UserDisabledQueryError):
                maiApi._divingfish_subject(qqid=target)
        with patch.object(maiApi, '_requestmai', AsyncMock(return_value=dict(
                additional_rating=0, nickname='user', rating=0, username='test', charts=None))) as api:
            await maiApi.query_user_b50(qqid=target)
            self.assertEqual(api.await_args.kwargs['json'], {'qq': 12345, 'b50': True})

    async def test_authorized_b50_uses_records_and_omits_utage(self):
        key = player_key(event())
        records = [PlayInfoDev(song_id=i, level_label='Master', level_index=3, achievements=99,
                               title='test', level='13', type='DX', ra=i)
                   for i in [*range(1, 71), 100001]]
        profile = UserInfoDev(additional_rating=1, nickname='test', rating=12345, username='p', records=records)
        with (patch.object(maiApi, 'query_user_records', AsyncMock(return_value=profile)) as query,
              patch.object(maiApi, '_requestmai', AsyncMock()) as public,
              patch.object(mai, 'get_song', side_effect=lambda i: NS(isnew=i > 40))):
            result = await maiApi.query_user_b50(qqid=key)
            query.assert_awaited_once_with(qqid=key)
            public.assert_not_called()
            self.assertEqual([r.song_id for r in result.charts.sd], list(range(40, 5, -1)))
            self.assertEqual([r.song_id for r in result.charts.dx], list(range(70, 55, -1)))
            self.assertEqual(result.rating, 12345)
            self.assertIsNone(await maiApi.qqlogo(qqid=key))

    async def test_delayed_hints_and_recall(self):
        e = event()
        await _send_guess(e, group_key(e), 'hint')
        self.assertEqual(e.send.await_args.args[0][0].text, 'hint')
        self.assertFalse(await _recall_credential(e))
        self.assertIsNone(await _recall_credential(event(group='')))
        legacy = event('aiocqhttp', group='123')
        legacy.bot = NS(send_group_msg=AsyncMock())
        await _send_guess(legacy, '123', 'hint')
        legacy.bot.send_group_msg.assert_awaited_once_with(group_id=123, message='hint')

    async def test_mixed_delivery_correct_adapter_and_format(self):
        onebot = client(groups=(100,))
        ws, send = adapter('primary')
        webhook, other = adapter('secondary', 'qq_official_webhook')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            notice = UpdateNotifier(path / 'version.json', '1.6.0', path / 'no-log', send_delay=0)
            self.assertTrue(notice._prepare())
            self.assertTrue(await notice.send_pending(context(ws, webhook, platform(onebot)), lambda key: True))
            onebot.send_group_forward_msg.assert_awaited_once()
            send.assert_not_called()
            other.assert_not_called()

    async def test_official_only_runs_push_jobs_and_scopes_switches(self):
        import asyncio

        plugin = MaimaiDXPlugin.__new__(MaimaiDXPlugin)
        plugin.context = context(adapter('primary')[0], configs=[
            {'enable': True, 'type': 'qq_official', 'id': 'primary'},
            {'enable': False, 'type': 'aiocqhttp', 'id': 'legacy'},
        ])
        plugin.config = {'update_notice': True}
        plugin._group_settings_valid = True
        plugin.alias_push_task = plugin.update_notice_task = None
        plugin.update_notifier = NS(run=AsyncMock())
        with (patch.object(maiApi.config, 'maimaidxaliaspush', True),
              patch(f'{MaimaiDXPlugin.__module__}.sse_alias_server', new_callable=AsyncMock) as sse):
            await plugin.update_notice_on_platform()
            await asyncio.gather(plugin.alias_push_task, plugin.update_notice_task)
            sse.assert_awaited_once()
            plugin.update_notifier.run.assert_awaited_once()
        for name in OFFICIAL:
            item = event(name)
            item.message_obj.message = [mai_alias.Comp.Plain('/开启别名推送')]
            with patch.object(mai_alias.alias, 'on', AsyncMock(return_value='ok')) as enable:
                self.assertEqual([r async for r in mai_alias.alias_switch_handler(item)], ['ok'])
                enable.assert_awaited_once_with(group_key(item))
            self.assertEqual([r async for r in mai_alias.alias_switch_on_off_handler(item)], ['仅允许管理员执行此操作'])

    async def test_legacy_official_subscription_does_not_trigger_text_push(self):
        ws, send = adapter('primary')
        other, skip = adapter('secondary', 'qq_official_webhook')
        push = NS(Status=[NS(Tag='TAG', SongID=123, ApplyAlias='test')])
        songs = NS(by_id=lambda _: NS(song_name='song'))
        with (patch.object(mai, 'total_list', songs, create=True),
              patch.object(mai_alias.alias, 'push', AliasesPush(enable=[group_key(event())])),
              patch.object(maiApi.config, 'maimaidxaliaspush', True)):
            await mai_alias.push_alias(push, context(ws, other))
            send.assert_not_called()
            skip.assert_not_called()
