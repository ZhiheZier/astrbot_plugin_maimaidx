import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from .. import Root, __version__
from ..libraries.maimaidx_update_notice import (
    CHANGELOG_URL, NOTICE_TEXT_LIMIT, UpdateNotifier, changelog_versions, release_notes, update_message, update_message_chunks,
)
from ..main import MaimaiDXPlugin


CHANGELOG = ('## v1.5.2\n\n### 新功能\n- 最新功能\n\n### 修复\n- 最新修复\n\n'
             '## v1.5.1\n\n### 新功能\n- 容错计算\n\n### 优化\n- 旧版优化\n\n'
             '## v1.5.0\n\n### 新功能\n- 旧功能\n')


def platform(bot, identity='qq-1'):
    return SimpleNamespace(meta=lambda: SimpleNamespace(name='aiocqhttp', id=identity), get_client=lambda: bot)


def context(*platforms, configs=None):
    return SimpleNamespace(platform_manager=SimpleNamespace(platform_insts=list(platforms), platforms_config=configs or []))


def client(groups=(100, 200)):
    return SimpleNamespace(get_group_list=AsyncMock(return_value=[{'group_id': group} for group in groups]),
                           get_login_info=AsyncMock(return_value={'user_id': 123456, 'nickname': '测试BOT'}),
                           send_group_msg=AsyncMock(), send_group_forward_msg=AsyncMock())


def delivered_message(bot):
    return ''.join(node['data']['content'][0]['data']['text']
                   for node in bot.send_group_forward_msg.await_args.kwargs['messages'])


class UpdateMessageTest(unittest.TestCase):
    def test_release_notes_are_version_scoped_and_have_no_surrounding_prompts(self):
        notes = release_notes(CHANGELOG, None, '1.5.1')
        self.assertIn('【v1.5.1】', notes)
        self.assertIn('容错计算', notes)
        for excluded in ('最新功能', '旧功能', '舞萌DX插件当前版本', '完整更新日志：', '/maihelp', 'contact@'):
            self.assertNotIn(excluded, notes)
        full = update_message(CHANGELOG, None, '1.5.1')
        self.assertIn(notes, full)
        self.assertIn('舞萌DX插件当前版本：v1.5.1', full)
        self.assertIn('/maihelp', full)

    def test_changelog_versions_are_sorted_deduplicated_and_exclude_future_releases(self):
        content = '## 未发布\n## v9.0.0\n## v1.5.0\n## v1.5.2\n## 1.5.2\n## v1.5.1\n'
        self.assertEqual(changelog_versions(content, '1.5.2'), ['1.5.2', '1.5.1', '1.5.0'])
        self.assertEqual(changelog_versions('', '1.5.8'), ['1.5.8'])

    def test_unreleased_changes_are_not_broadcast(self):
        changelog = '## 未发布\n\n### 新功能\n- 未发布机台别名\n\n' + CHANGELOG
        message = update_message(changelog, '1.5.1', '1.5.2')
        self.assertNotIn('未发布机台别名', message)
        self.assertIn('最新功能', message)

    def test_all_categories_except_other_are_included_and_emphasized(self):
        changelog = ('## v1.5.1\n\n### 新功能\n\n- 新功能内容\n\n'
                     '### 优化\n\n- 优化内容\n\n### 修复\n- 修复内容\n\n### 其他\n\n- 其他内容\n')
        message = update_message(changelog, None, '1.5.1')
        self.assertIn('\n\n━━ 新功能 ━━\n\n- 新功能内容', message)
        for title in ('优化', '修复'):
            self.assertIn(f'\n\n━━ {title} ━━\n\n- {title}内容', message)
        self.assertNotIn('━━ 其他 ━━', message)
        self.assertNotIn('- 其他内容', message)
        self.assertEqual(message.count('【v1.5.1】'), 1)
        self.assertNotIn('###', message)

    def test_fix_only_and_optimization_only_releases_are_announced(self):
        for section, expected in (('### 修复\n- 修复内容', '修复内容'),
                                  ('### 新功能\n\n### 优化\n- 优化内容', '优化内容'),
                                  ('- 无分类内容', '无分类内容')):
            with self.subTest(section=section):
                message = update_message(f'## v1.5.1\n{section}\n', '1.5.0', '1.5.1')
                self.assertIn(f'- {expected}', message)
                self.assertNotIn('━━ 新功能 ━━', message)
                self.assertNotIn('本次未列出', message)

    def test_category_selection_resets_between_releases_and_keeps_subheadings(self):
        changelog = ('## v1.5.3\n### 新功能\n- 未来功能\n'
                     '## v1.5.2\n### 新功能\n#### 查询\n- 查询内容\n### 其他\n- 不广播内容\n'
                     '## v1.5.1\n### 修复\n- 修复内容\n'
                     '## v1.5.0\n### 新功能\n- 历史功能\n')
        message = update_message(changelog, '1.5.0', '1.5.2')
        self.assertIn('━━ 查询 ━━', message)
        self.assertIn('- 查询内容', message)
        self.assertIn('━━ 修复 ━━\n\n- 修复内容', message)
        self.assertIn('【v1.5.1】', message)
        for excluded in ('未来功能', '不广播内容', '历史功能'):
            self.assertNotIn(excluded, message)

    def test_other_subheadings_are_skipped_and_later_categories_are_kept(self):
        changelog = ('## v1.5.1\n### 其他\n- 版本号调整\n#### 内部说明\n- 内部内容\n'
                     '### 说明\n- 用户说明\n### 优化\n- 优化内容\n')
        message = update_message(changelog, None, '1.5.1')
        self.assertIn('━━ 说明 ━━\n\n- 用户说明', message)
        self.assertIn('━━ 优化 ━━\n\n- 优化内容', message)
        for excluded in ('版本号调整', '内部说明', '内部内容'):
            self.assertNotIn(excluded, message)

    def test_only_other_or_empty_categories_use_safe_fallback(self):
        for section in ('### 其他\n- 内部内容', '### **其他**\n- 内部内容', '### 新功能\n\n### 修复\n'):
            message = update_message(f'## v1.5.1\n{section}', '1.5.0', '1.5.1')
            self.assertIn('本次未列出可广播的更新内容', message)
            self.assertNotIn('内部内容', message)
            self.assertNotIn('━━', message)

    def test_full_changelog_link_uses_master_branch(self):
        expected = 'https://github.com/ZhiheZier/astrbot_plugin_maimaidx/blob/master/CHANGELOG.md'
        self.assertEqual(CHANGELOG_URL, expected)
        self.assertIn(f'完整更新日志：{expected}', update_message(CHANGELOG, None, '1.5.1'))

    def test_only_updated_versions_are_included(self):
        message = update_message(CHANGELOG, '1.5.0', '1.5.2')
        self.assertIn('最新功能', message)
        self.assertIn('容错计算', message)
        self.assertIn('最新修复', message)
        self.assertIn('旧版优化', message)
        self.assertNotIn('旧功能', message)
        self.assertNotIn('最新功能', update_message(CHANGELOG, '1.5.0', '1.5.1'))
        self.assertIn('\n\n【v1.5.1】', message)

    def test_long_changelog_is_complete_and_has_help_and_full_log(self):
        text = '## v1.5.1\n### 新功能\n' + '- 更新功能内容\n' * 600
        message = update_message(text, '1.5.0', '1.5.1')
        self.assertGreater(len(message), NOTICE_TEXT_LIMIT)
        self.assertEqual(message.count('- 更新功能内容'), 600)
        self.assertIn('maihelp', message)
        self.assertIn('完整更新日志', message)
        self.assertNotIn('更多内容见', message)
        self.assertIn('\n\n功能使用说明请通过 /maihelp 查看。\n功能建议或问题反馈', message)
        self.assertIn('contact@zhihezier.com', message)
        self.assertTrue(message.endswith('https://github.com/ZhiheZier/astrbot_plugin_maimaidx/issues'))

    def test_forward_chunks_preserve_all_text_and_version_boundaries(self):
        message = update_message(CHANGELOG, '1.5.0', '1.5.2')
        chunks = update_message_chunks(message)
        self.assertEqual(''.join(chunks), message)
        self.assertTrue(any(chunk.startswith('【v1.5.2】') for chunk in chunks))
        self.assertTrue(any(chunk.startswith('【v1.5.1】') for chunk in chunks))
        self.assertTrue(all(0 < len(chunk) <= NOTICE_TEXT_LIMIT for chunk in chunks))

    def test_forward_chunks_handle_long_lines_and_threshold_boundaries(self):
        for text in ('x' * NOTICE_TEXT_LIMIT, 'x' * (NOTICE_TEXT_LIMIT + 1),
                     '前言\n' + '长' * (NOTICE_TEXT_LIMIT * 3) + '\n结尾',
                     '多行内容\n' * 1000):
            with self.subTest(length=len(text)):
                chunks = update_message_chunks(text)
                self.assertEqual(''.join(chunks), text)
                self.assertTrue(all(0 < len(chunk) <= NOTICE_TEXT_LIMIT for chunk in chunks))

    def test_short_single_version_notice_has_intro_and_release_nodes(self):
        message = update_message(CHANGELOG, '1.5.0', '1.5.1')
        chunks = update_message_chunks(message)
        self.assertEqual(len(chunks), 3)
        self.assertTrue(chunks[0].startswith('舞萌DX插件已更新：'))
        self.assertTrue(chunks[1].startswith('【v1.5.1】'))
        self.assertIn('容错计算', chunks[1])
        self.assertNotIn('完整更新日志：', chunks[1])
        self.assertTrue(chunks[-1].startswith(f'完整更新日志：{CHANGELOG_URL}'))
        self.assertIn('/maihelp', chunks[-1])
        self.assertTrue(chunks[-1].endswith('https://github.com/ZhiheZier/astrbot_plugin_maimaidx/issues'))
        self.assertEqual(''.join(chunks), message)

    def test_footer_is_a_separate_last_node_for_all_notice_types(self):
        long_changelog = CHANGELOG.replace('- 最新功能', '- 最新功能\n' * 600)
        for changelog, previous, current in (
            (CHANGELOG, None, '1.5.1'),
            (CHANGELOG, '1.5.0', '1.5.2'),
            (long_changelog, '1.5.0', '1.5.2'),
            ('', '1.5.0', '1.5.1'),
            ('## v1.5.1\n### 其他\n- 内部内容', None, '1.5.1'),
        ):
            with self.subTest(previous=previous, current=current, length=len(changelog)):
                message = update_message(changelog, previous, current)
                chunks = update_message_chunks(message)
                footer = chunks[-1]
                self.assertTrue(footer.startswith(f'完整更新日志：{CHANGELOG_URL}'))
                self.assertIn('/maihelp', footer)
                self.assertIn('contact@zhihezier.com', footer)
                self.assertTrue(footer.endswith('https://github.com/ZhiheZier/astrbot_plugin_maimaidx/issues'))
                self.assertLessEqual(len(footer), NOTICE_TEXT_LIMIT)
                for chunk in chunks[:-1]:
                    self.assertNotIn(f'完整更新日志：{CHANGELOG_URL}', chunk)
                    self.assertNotIn('/maihelp', chunk)
                    self.assertNotIn('contact@zhihezier.com', chunk)
                self.assertEqual(''.join(chunks), message)

    def test_feedback_is_last_line_for_initial_upgrade_and_missing_changelog(self):
        footer = ('功能建议或问题反馈，请发送邮件至 contact@zhihezier.com，或提交 Issue：'
                  'https://github.com/ZhiheZier/astrbot_plugin_maimaidx/issues')
        for changelog, previous in ((CHANGELOG, None), (CHANGELOG, '1.5.0'), ('', None)):
            with self.subTest(previous=previous, changelog=bool(changelog)):
                message = update_message(changelog, previous, '1.5.1')
                self.assertEqual(message.splitlines()[-1], footer)
                self.assertIn('\n\n功能使用说明请通过 /maihelp 查看。\n', message)

    def test_initial_message_contains_only_current_release(self):
        message = update_message(CHANGELOG, None, '1.5.1')
        self.assertIn('当前版本：v1.5.1', message)
        self.assertIn('容错计算', message)
        self.assertNotIn('旧功能', message)
        self.assertNotIn('最新功能', message)

    def test_missing_changelog_has_safe_fallback(self):
        self.assertIn('本次更新详情', update_message('', '1.5.0', '1.5.1'))


class UpdateNotifierTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.path = self.root / 'version.json'
        self.changelog = self.root / 'CHANGELOG.md'
        self.changelog.write_text(CHANGELOG, encoding='utf-8')

    def notifier(self, version='1.5.1'):
        return UpdateNotifier(self.path, version, self.changelog, send_delay=0)

    def seed(self, version='1.5.0', pending=None):
        self.path.write_text(json.dumps({'version': version, 'pending': pending}), encoding='utf-8')

    def state(self):
        return json.loads(self.path.read_text(encoding='utf-8'))

    async def test_first_load_records_version_and_broadcasts_current_release(self):
        bot = client()
        await self.notifier().run(context(platform(bot)), lambda group: True)
        self.assertEqual(self.state(), {'version': '1.5.1', 'pending': None})
        self.assertEqual(bot.send_group_forward_msg.await_count, 2)
        bot.send_group_msg.assert_not_awaited()
        bot.get_login_info.assert_awaited_once()
        message = delivered_message(bot)
        self.assertIn('当前版本：v1.5.1', message)
        self.assertIn('容错计算', message)
        self.assertNotIn('旧功能', message)
        await self.notifier().run(context(platform(bot)), lambda group: True)
        self.assertEqual(bot.send_group_forward_msg.await_count, 2)

    async def test_long_cross_version_notice_uses_complete_forward_nodes(self):
        changelog = CHANGELOG.replace('- 最新功能', '- 最新功能\n' * 300)
        self.changelog.write_text(changelog, encoding='utf-8')
        self.seed()
        notice = self.notifier('1.5.2')
        notice._prepare()
        bot = client()
        self.assertTrue(await notice.send_pending(context(platform(bot)), lambda group: True))
        bot.send_group_msg.assert_not_awaited()
        bot.get_login_info.assert_awaited_once()
        self.assertEqual(bot.send_group_forward_msg.await_count, 2)
        nodes = bot.send_group_forward_msg.await_args.kwargs['messages']
        texts = []
        for node in nodes:
            self.assertEqual(node['type'], 'node')
            self.assertEqual(node['data']['user_id'], '123456')
            self.assertEqual(node['data']['nickname'], '测试BOT')
            content = node['data']['content']
            self.assertEqual(len(content), 1)
            self.assertEqual(content[0]['type'], 'text')
            texts.append(content[0]['data']['text'])
        self.assertTrue(all(0 < len(text) <= NOTICE_TEXT_LIMIT for text in texts))
        expected = update_message_chunks(update_message(changelog, '1.5.0', '1.5.2'))
        self.assertEqual(texts, [chunk.strip('\r\n') for chunk in expected])
        self.assertEqual(self.state(), {'version': '1.5.2', 'pending': None})

    async def test_sent_nodes_have_no_outer_blank_lines_and_keep_internal_spacing(self):
        long_changelog = CHANGELOG.replace('- 最新功能', '- 最新功能\n' * 600)
        for changelog, previous, version in (
            (CHANGELOG, None, '1.5.1'),
            (CHANGELOG, '1.5.0', '1.5.1'),
            (CHANGELOG, '1.5.0', '1.5.2'),
            (long_changelog, '1.5.0', '1.5.2'),
            ('', '1.5.0', '1.5.1'),
        ):
            with self.subTest(previous=previous, version=version, length=len(changelog)):
                self.path.unlink(missing_ok=True)
                if previous is not None:
                    self.seed(previous)
                self.changelog.write_text(changelog, encoding='utf-8')
                bot = client((100,))
                await self.notifier(version).run(context(platform(bot)), lambda group: True)
                nodes = bot.send_group_forward_msg.await_args.kwargs['messages']
                texts = [node['data']['content'][0]['data']['text'] for node in nodes]
                for text in texts:
                    self.assertTrue(text.strip())
                    self.assertEqual(text, text.strip('\r\n'))
                if changelog:
                    self.assertTrue(any('\n\n━━' in text for text in texts))
                self.assertIn('\n\n功能使用说明请通过 /maihelp 查看。', texts[-1])

    async def test_all_lengths_use_forward_messages(self):
        for length in (1, NOTICE_TEXT_LIMIT, NOTICE_TEXT_LIMIT + 1):
            with self.subTest(length=length):
                self.seed()
                notice = self.notifier()
                notice._prepare()
                bot = client((100,))
                with patch('data.plugins.astrbot_plugin_maimaidx.libraries.maimaidx_update_notice.update_message',
                           return_value='x' * length):
                    self.assertTrue(await notice.send_pending(context(platform(bot)), lambda group: True))
                bot.send_group_msg.assert_not_awaited()
                bot.send_group_forward_msg.assert_awaited_once()
                self.assertEqual(delivered_message(bot), 'x' * length)

    async def test_forward_failure_retries_only_failed_groups_after_restart(self):
        self.changelog.write_text('## v1.5.1\n### 修复\n' + '- 修复\n' * 600, encoding='utf-8')
        self.seed()
        notice = self.notifier()
        notice._prepare()
        bot = client()
        bot.send_group_forward_msg.side_effect = [None, RuntimeError('offline')]
        self.assertFalse(await notice.send_pending(context(platform(bot)), lambda group: True))
        self.assertEqual(self.state()['version'], '1.5.0')
        self.assertEqual(self.state()['pending']['delivered'], ['qq-1:100'])
        resumed = self.notifier()
        resumed._prepare()
        bot.send_group_forward_msg.reset_mock(side_effect=True)
        self.assertTrue(await resumed.send_pending(context(platform(bot)), lambda group: True))
        bot.send_group_forward_msg.assert_awaited_once()
        self.assertEqual(bot.send_group_forward_msg.await_args.kwargs['group_id'], 200)
        bot.send_group_msg.assert_not_awaited()
        self.assertIsNone(self.state()['pending'])

    async def test_login_failure_does_not_mark_long_notice_delivered(self):
        self.changelog.write_text('## v1.5.1\n### 修复\n' + '- 修复\n' * 600, encoding='utf-8')
        self.seed()
        notice = self.notifier()
        notice._prepare()
        bot = client((100,))
        bot.get_login_info.side_effect = RuntimeError('offline')
        self.assertFalse(await notice.send_pending(context(platform(bot)), lambda group: True))
        self.assertEqual(self.state()['pending']['delivered'], [])
        bot.send_group_msg.assert_not_awaited()
        bot.send_group_forward_msg.assert_not_awaited()
        bot.get_login_info.side_effect = None
        self.assertTrue(await notice.send_pending(context(platform(bot)), lambda group: True))
        bot.send_group_forward_msg.assert_awaited_once()

    async def test_first_broadcast_resumes_failed_groups_after_restart(self):
        notice = self.notifier()
        self.assertTrue(notice._prepare())
        bot = client()
        bot.send_group_forward_msg.side_effect = [None, RuntimeError('offline')]
        self.assertFalse(await notice.send_pending(context(platform(bot)), lambda group: True))
        self.assertTrue(self.state()['pending']['initial'])
        self.assertEqual(self.state()['pending']['delivered'], ['qq-1:100'])
        resumed = self.notifier()
        self.assertTrue(resumed._prepare())
        bot.send_group_forward_msg.reset_mock(side_effect=True)
        self.assertTrue(await resumed.send_pending(context(platform(bot)), lambda group: True))
        bot.send_group_forward_msg.assert_awaited_once()
        self.assertEqual(bot.send_group_forward_msg.await_args.kwargs['group_id'], 200)
        self.assertIn('当前版本：', delivered_message(bot))
        self.assertIsNone(self.state()['pending'])

    async def test_broadcast_only_targets_explicitly_enabled_groups(self):
        plugin = MaimaiDXPlugin.__new__(MaimaiDXPlugin)
        plugin.config = {'maimaidxwhitelist': False}
        plugin.enabled_groups = {'100', '200'}
        plugin.disabled_groups = {'200'}
        bot = client((100, 200, 300))
        await self.notifier().run(
            context(platform(bot)), plugin._is_update_notice_group_enabled,
        )
        bot.send_group_forward_msg.assert_awaited_once()
        self.assertEqual(bot.send_group_forward_msg.await_args.kwargs['group_id'], 100)

    async def test_equal_version_and_downgrade_never_broadcast_or_overwrite(self):
        self.seed('1.5.2')
        for version in ('1.5.2', '1.5.1'):
            bot = client()
            await self.notifier(version).run(context(platform(bot)), lambda group: True)
            bot.get_group_list.assert_not_awaited()
            self.assertEqual(self.state()['version'], '1.5.2')

    async def test_semantic_version_comparison(self):
        self.seed('1.9.0')
        notice = self.notifier('1.10.0')
        self.assertTrue(notice._prepare())
        self.assertEqual(self.state()['pending']['version'], '1.10.0')

    async def test_upgrade_excludes_disabled_groups_and_deduplicates_groups(self):
        self.seed()
        notice = self.notifier()
        self.assertTrue(notice._prepare())
        bot = client((100, 200, 100))
        self.assertTrue(await notice.send_pending(context(platform(bot)), lambda group: group != '200'))
        self.assertEqual(bot.send_group_forward_msg.await_count, 1)
        arguments = bot.send_group_forward_msg.await_args.kwargs
        self.assertEqual(arguments['group_id'], 100)
        self.assertEqual(arguments['messages'][0]['type'], 'node')
        self.assertIn('容错计算', delivered_message(bot))
        self.assertEqual(self.state()['version'], '1.5.1')

    async def test_restart_retries_only_failed_groups(self):
        self.seed()
        notice = self.notifier()
        notice._prepare()
        bot = client()
        bot.send_group_forward_msg.side_effect = [None, RuntimeError('offline')]
        self.assertFalse(await notice.send_pending(context(platform(bot)), lambda group: True))
        self.assertEqual(self.state()['version'], '1.5.0')
        self.assertEqual(self.state()['pending']['delivered'], ['qq-1:100'])
        resumed = self.notifier()
        self.assertTrue(resumed._prepare())
        bot.send_group_forward_msg.reset_mock(side_effect=True)
        self.assertTrue(await resumed.send_pending(context(platform(bot)), lambda group: True))
        bot.send_group_forward_msg.assert_awaited_once()
        self.assertEqual(bot.send_group_forward_msg.await_args.kwargs['group_id'], 200)
        self.assertIsNone(self.state()['pending'])

    async def test_platform_is_not_ready_then_recovers(self):
        self.seed()
        notice = self.notifier()
        notice._prepare()
        self.assertFalse(await notice.send_pending(context(), lambda group: True))
        bot = client((100,))
        bot.get_group_list.side_effect = RuntimeError('not connected')
        self.assertFalse(await notice.send_pending(context(platform(bot)), lambda group: True))
        self.assertEqual(self.state()['version'], '1.5.0')
        bot.get_group_list.side_effect = None
        self.assertTrue(await notice.send_pending(context(platform(bot)), lambda group: True))

    async def test_all_configured_adapters_must_load_before_completing(self):
        self.seed()
        notice = self.notifier()
        notice._prepare()
        bot1, bot2 = client((100,)), client((100,))
        configs = [{'id': name, 'type': 'aiocqhttp', 'enable': True} for name in ('qq-1', 'qq-2')]
        ctx = context(platform(bot1), configs=configs)
        self.assertFalse(await notice.send_pending(ctx, lambda group: True))
        ctx.platform_manager.platform_insts.append(platform(bot2, 'qq-2'))
        self.assertTrue(await notice.send_pending(ctx, lambda group: True))
        self.assertEqual(bot1.send_group_forward_msg.await_count, 1)
        self.assertEqual(bot2.send_group_forward_msg.await_count, 1)

    async def test_closed_group_is_rechecked_during_delivery(self):
        self.seed()
        notice = self.notifier()
        notice._prepare()
        disabled = set()
        bot = client()

        async def sent(**kwargs):
            disabled.add('200')

        bot.send_group_forward_msg.side_effect = sent
        self.assertTrue(await notice.send_pending(context(platform(bot)), lambda group: group not in disabled))
        self.assertEqual(bot.send_group_forward_msg.await_count, 1)

    async def test_concurrent_delivery_does_not_duplicate(self):
        self.seed()
        notice = self.notifier()
        notice._prepare()
        bot = client((100,))
        ctx = context(platform(bot))
        self.assertEqual(await asyncio.gather(*(notice.send_pending(ctx, lambda group: True) for _ in range(2))), [True, True])
        self.assertEqual(bot.send_group_forward_msg.await_count, 1)

    async def test_malformed_record_is_preserved_and_does_not_broadcast(self):
        for data in ('bad json', '[]', '{"version":"invalid"}',
                     '{"version":"1.5.0","pending":{"version":"1.5.1","delivered":true}}'):
            self.path.write_text(data, encoding='utf-8')
            bot = client()
            with patch('astrbot.api.logger.error'):
                await self.notifier().run(context(platform(bot)), lambda group: True)
            self.assertEqual(self.path.read_text(encoding='utf-8'), data)
            bot.send_group_msg.assert_not_awaited()
            bot.send_group_forward_msg.assert_not_awaited()

    async def test_downgrade_during_pending_higher_release_keeps_checkpoint(self):
        pending = {'version': '1.5.2', 'delivered': ['qq-1:100']}
        self.seed(pending=pending)
        self.assertFalse(self.notifier('1.5.1')._prepare())
        self.assertEqual(self.state()['pending'], pending)

    async def test_retry_loop_and_cancellation_are_managed(self):
        self.seed()
        notice = self.notifier()
        with (patch.object(notice, 'send_pending', AsyncMock(side_effect=[False, True])) as send,
              patch('data.plugins.astrbot_plugin_maimaidx.libraries.maimaidx_update_notice.asyncio.sleep', AsyncMock()) as sleep):
            await notice.run(context(), lambda group: True)
            self.assertEqual(send.await_count, 2)
            sleep.assert_awaited_once_with(60)
        self.seed()
        cancelled = self.notifier()
        with patch.object(cancelled, 'send_pending', AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await cancelled.run(context(), lambda group: True)

    async def test_retry_stops_after_one_retry_and_persists_completion(self):
        self.seed()
        notice = self.notifier()
        with (patch.object(notice, 'send_pending', AsyncMock(return_value=False)) as send,
              patch('data.plugins.astrbot_plugin_maimaidx.libraries.maimaidx_update_notice.asyncio.sleep', AsyncMock()) as sleep):
            await notice.run(context(), lambda group: True)
        self.assertEqual(send.await_count, 2)
        sleep.assert_awaited_once_with(60)
        self.assertEqual(self.state(), {'version': '1.5.1', 'pending': None})

    async def test_retry_limit_survives_restart(self):
        pending = {'version': '1.5.1', 'delivered': [], 'attempts': 1}
        self.seed(pending=pending)
        notice = self.notifier()
        with (patch.object(notice, 'send_pending', AsyncMock(return_value=False)) as send,
              patch('data.plugins.astrbot_plugin_maimaidx.libraries.maimaidx_update_notice.asyncio.sleep', AsyncMock()) as sleep):
            await notice.run(context(), lambda group: True)
        send.assert_awaited_once()
        sleep.assert_not_awaited()
        self.assertEqual(self.state(), {'version': '1.5.1', 'pending': None})


class UpdateLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_scheduler_dependency_is_declared_and_keeps_v3_api(self):
        from packaging.requirements import Requirement

        dependencies = [Requirement(line) for line in (Root / 'requirements.txt').read_text(encoding='utf-8').splitlines()
                        if line.strip() and not line.startswith('#')]
        scheduler = next(requirement for requirement in dependencies if requirement.name.lower() == 'apscheduler')
        self.assertIn('3.10', scheduler.specifier)
        self.assertNotIn('4.0', scheduler.specifier)

    async def test_hooks_share_single_task_and_terminate_cancels_it(self):
        started = asyncio.Event()

        async def run(*args):
            started.set()
            await asyncio.Event().wait()

        plugin = MaimaiDXPlugin.__new__(MaimaiDXPlugin)
        plugin.config = {}
        plugin._group_settings_valid = True
        plugin.update_notice_task = None
        plugin.update_notifier = SimpleNamespace(run=AsyncMock(side_effect=run))
        plugin.context = context(platform(client()))
        plugin.enabled_groups = {'100', '200'}
        plugin.disabled_groups = set()
        plugin.alias_push_task = None
        plugin.scheduler = SimpleNamespace(running=False)
        await plugin.update_notice_on_startup()
        await started.wait()
        task = plugin.update_notice_task
        with patch.object(plugin, '_start_alias_push'):
            await plugin.update_notice_on_platform()
        self.assertIs(plugin.update_notice_task, task)
        self.assertEqual(plugin.update_notifier.run.call_count, 1)
        group_filter = plugin.update_notifier.run.call_args.args[1]
        self.assertTrue(group_filter('100'))
        self.assertFalse(group_filter('300'))
        await plugin.terminate()
        self.assertTrue(task.cancelled())

    async def test_disabled_option_or_invalid_group_settings_never_start_task(self):
        for config, valid in (({'update_notice': False}, True), ({}, False)):
            plugin = MaimaiDXPlugin.__new__(MaimaiDXPlugin)
            plugin.config = config
            plugin._group_settings_valid = valid
            plugin.update_notice_task = None
            plugin._start_update_notice()
            self.assertIsNone(plugin.update_notice_task)

    async def test_disabled_groups_normalize_ids_and_invalid_data_blocks_broadcast(self):
        with tempfile.TemporaryDirectory() as directory:
            plugin = MaimaiDXPlugin.__new__(MaimaiDXPlugin)
            plugin.data_file = Path(directory) / 'disabled_groups.json'
            plugin.data_file.write_text('{"disabled_groups":[200,"300"]}', encoding='utf-8')
            plugin._load_disabled_groups()
            self.assertFalse(plugin._is_group_enabled('200'))
            self.assertFalse(plugin._is_group_enabled('300'))
            self.assertTrue(plugin._group_settings_valid)
            plugin.data_file.write_text('[]', encoding='utf-8')
            plugin._load_disabled_groups()
            self.assertFalse(plugin._group_settings_valid)

    async def test_release_version_matches_metadata(self):
        import yaml

        metadata = yaml.safe_load((Root / 'metadata.yaml').read_text(encoding='utf-8'))
        self.assertEqual(metadata['version'].removeprefix('v'), __version__)
        releases = [line for line in (Root / 'CHANGELOG.md').read_text(encoding='utf-8').splitlines()
                    if line.startswith('## v')]
        self.assertEqual(releases[0], f'## v{__version__}')
