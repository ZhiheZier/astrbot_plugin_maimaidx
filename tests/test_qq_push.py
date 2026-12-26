"""QQ push transport, quota and adapter isolation without external requests."""

import base64
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from PIL import Image

from .. import MessageSegment
from ..command import mai_alias
from ..libraries import maimaidx_qq_push as qq
from ..libraries.maimaidx_model import AliasesPush
from ..libraries.maimaidx_update_notice import UpdateNotifier
from .test_qq_official import adapter, event, group_key
from .test_update_notice import client, context, platform


def image():
    data = BytesIO()
    Image.new('RGB', (120, 130)).save(data, 'PNG')
    return MessageSegment.image('base64://' + base64.b64encode(data.getvalue()).decode())


def row(key, at):
    return {'image_id': key, 'created_at': at, 'file_name': 'maimaidx-' + 'a' * 32 + '.png'}


class MaterialTest(unittest.IsolatedAsyncioTestCase):
    async def test_upload_keeps_sent_images_and_checks_etag(self):
        async def put(url, data):
            return request.await_args.kwargs['json']['md5']

        with (patch.object(qq, '_request', AsyncMock(side_effect=[
                {'upload_id': 'ok', 'presigned_url': 'mock'}, {'url': 'qqbot-media://image/v1/test'},
              ])) as request, patch.object(qq, '_put_image', put)):
            result = await qq.QQMaterials().markdown(None, image())
            self.assertEqual(result, '![maimai #120px #130px](qqbot-media://image/v1/test)')
            self.assertEqual([c.args[1] for c in request.await_args_list], ['POST', 'POST'])

    async def test_only_quota_evicts_oldest_own_material_across_pages(self):
        store = qq.QQMaterials()
        rows = [row('recent', 200), dict(row('other', 5), file_name='other.png')]
        with (patch.object(store, '_upload', AsyncMock(side_effect=[
                qq.QQError(40035007), 'qqbot-media://image/v1/success',
              ])) as upload,
              patch.object(qq, '_request', AsyncMock(side_effect=[
                  {'images': rows, 'next_cursor': 'next', 'total': 3},
                  {'images': [row('old', 60)], 'total': 3}, {},
              ])) as req):
            await store.markdown(None, image())
            self.assertEqual(upload.await_count, 2)
            self.assertEqual(req.await_count, 3)
            self.assertEqual(req.await_args.args[1:], ('DELETE', '/v2/media-images/old/delete'))

    async def test_never_delete_foreign_material_or_evict_on_transient_failure(self):
        for code in [40035007, 50035007]:
            with (patch.object(qq.QQMaterials, '_upload', AsyncMock(side_effect=qq.QQError(code))),
                  patch.object(qq, '_request', AsyncMock(return_value={
                      'images': [dict(row('other', 10), file_name='other.png')], 'total': 1,
                  })) as req):
                with self.assertRaises(qq.QQError):
                    await qq.QQMaterials().markdown(None, image())
                self.assertEqual(req.await_count, int(code == 40035007))
                self.assertTrue(all(c.args[1] == 'GET' for c in req.await_args_list))


class OfficialDeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_alias_mixed_broadcast_shares_drawing_and_reuses_material(self):
        ws, _ = adapter('primary')
        legacy = client(groups=(100,))
        onebot = platform(legacy)
        ctx = context(onebot, ws)
        ctx.get_platform = lambda _: onebot
        groups = {group_key(event(group=gid)) for gid in ('A', 'B', 'off', 'disabled')}
        plugin = NS(_group_settings_valid=True, _is_group_enabled=lambda g: not g.endswith('disabled'),
                    enabled_groups=groups)
        state = AliasesPush(disable=[group_key(event(group='off'))])
        push = NS(Status=[NS(Tag='TAG', SongID=123, ApplyAlias='test', AgreeVotes=2, Votes=3)])
        songs = NS(by_id=lambda _: NS(song_name='song'))
        with (patch.object(mai_alias.mai, 'total_list', songs, create=True),
              patch.object(mai_alias.alias, 'push', state),
              patch.object(mai_alias.maiApi.config, 'maimaidxaliaspush', True),
              patch.object(mai_alias.maiApi.config, 'maimaidxaliaswhitelist', False),
              patch.object(mai_alias.asyncio, 'sleep', AsyncMock()),
              patch.object(mai_alias, 'draw_music_info', AsyncMock(return_value=image())) as draw,
              patch.object(mai_alias, 'convert_message_segment_to_chain', return_value=['chart']),
              patch.object(qq.QQMaterials, '_upload', AsyncMock(return_value='qqbot-media://image/v1/test')) as upload,
              patch.object(qq, '_request', AsyncMock(return_value={'id': 'sent'})) as req):
            await mai_alias.push_alias(push, ctx, official=mai_alias.OfficialAliasPush(plugin))
            draw.assert_awaited_once()
            upload.assert_awaited_once()
            legacy.send_group_forward_msg.assert_awaited_once()
            self.assertEqual(legacy.send_group_forward_msg.await_args.kwargs['group_id'], 100)
            self.assertEqual([c.args[2] for c in req.await_args_list],
                             ['/v2/groups/A/messages', '/v2/groups/B/messages'])
            for call in req.await_args_list:
                payload = call.kwargs['json']
                self.assertIn('qqbot-media://image/v1/test', payload['markdown']['content'])
                buttons = payload['keyboard']['content']['rows'][0]['buttons']
                self.assertEqual([b['action']['type'] for b in buttons], [0, 2])

    async def test_mixed_platforms_permission_denied_and_transient_retry(self):
        onebot = client(groups=(100,))
        ctx = context(adapter('primary')[0], platform(onebot), adapter('second', 'qq_official_webhook')[0])
        groups = {'100', group_key(event(group='A_B')), group_key(event(instance='second', group='C')),
                  group_key(event(instance='not-running')), group_key(event(group='disabled'))}
        with tempfile.TemporaryDirectory() as directory, patch.object(qq, '_request', AsyncMock(
                side_effect=[qq.QQError(40034105), qq.QQError(500), {'id': 'ok'}])) as request:
            path = Path(directory)
            notice = UpdateNotifier(path / 'version.json', '1.6.0', path / 'no-log',
                                    send_delay=0, official_groups=lambda: groups)
            self.assertTrue(notice._prepare())
            enabled = lambda key: not key.endswith('disabled')
            self.assertFalse(await notice.send_pending(ctx, enabled))
            self.assertTrue(await notice.send_pending(ctx, enabled))
            onebot.send_group_forward_msg.assert_awaited_once()
            self.assertEqual([c.args[2] for c in request.await_args_list], [
                '/v2/groups/A_B/messages', '/v2/groups/C/messages', '/v2/groups/C/messages'])
            payload = request.await_args.kwargs['json']
            self.assertEqual(payload['msg_type'], 2)
            self.assertNotIn('msg_id', payload)
            self.assertIn('keyboard', payload)

    async def test_alias_scoping_fallback_and_permission_cooldown(self):
        ws, _ = adapter('primary')
        other, _ = adapter('other', 'qq_official_webhook')
        first = group_key(event())
        second = group_key(event(group='B'))
        plugin = NS(_group_settings_valid=True, _is_group_enabled=lambda g: True,
                    enabled_groups={first, second, '123'})
        job = mai_alias.OfficialAliasPush(plugin)
        push = NS(Status=[NS(Tag='ABCD', SongID=10, ApplyAlias='test](url)', AgreeVotes=1, Votes=5)])
        songs = NS(by_id=lambda _: NS(song_name='song'))
        with (patch.object(mai_alias.mai, 'total_list', songs, create=True),
              patch.object(mai_alias.alias, 'push', AliasesPush(enable=[first])),
              patch.object(mai_alias.maiApi.config, 'maimaidxaliaspush', True),
              patch.object(mai_alias.maiApi.config, 'maimaidxaliaswhitelist', True),
              patch.object(mai_alias.asyncio, 'sleep', AsyncMock()),
              patch.object(mai_alias, 'draw_music_info', AsyncMock(return_value=image())),
              patch.object(qq.QQMaterials, 'markdown', AsyncMock(side_effect=qq.QQError(40035007))),
              patch.object(qq, '_request', AsyncMock(side_effect=qq.QQError(40034105))) as req):
            for _ in range(2):
                await mai_alias.push_alias(push, context(ws, other), official=job)
            req.assert_awaited_once()
            self.assertEqual(req.await_args.args[2], '/v2/groups/GR_01/messages')
            payload = req.await_args.kwargs['json']
            self.assertNotIn('](url)', payload['markdown']['content'])
            self.assertIn('ABCD', payload['markdown']['content'])
            self.assertIn(first, job.no_permission)
