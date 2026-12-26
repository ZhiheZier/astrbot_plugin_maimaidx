"""Persistent, per-group release announcements for OneBot and QQ Open Platform."""

import asyncio
import json
import os
import re
import tempfile
from pathlib import Path

from astrbot.api import logger
from packaging.version import InvalidVersion, Version

from .maimaidx_platform import OFFICIAL, PUSH_PLATFORMS, official_target
from .maimaidx_qq_push import keyboard, plain, send_markdown


CHANGELOG_URL = 'https://github.com/ZhiheZier/astrbot_plugin_maimaidx/blob/master/CHANGELOG.md'
NOTICE_TEXT_LIMIT = 1500


def release_notes(changelog: str, previous: str | None, current: str) -> str:
    lower, upper = Version(previous) if previous is not None else None, Version(current)
    sections = []
    selected = False
    category = None
    category_started = False
    version_started = False
    version_label = ''
    for line in changelog.splitlines():
        if match := re.fullmatch(r'##\s+v?(\S+)\s*', line):
            try:
                release = Version(match[1])
                selected = release == upper if lower is None else lower < release <= upper
            except InvalidVersion:
                selected = False
            category = '更新内容'
            category_started = False
            version_started = False
            version_label = f'【v{match[1].removeprefix("v")}】'
        elif selected:
            if heading := re.fullmatch(r'###\s+(.+?)\s*', line):
                title = heading[1].strip('`* \t')
                category = None if title == '其他' else title
                category_started = False
            elif category is not None and line.strip():
                if not version_started:
                    if sections:
                        sections.append('')
                    sections.append(version_label)
                    version_started = True
                if not category_started:
                    sections.extend(('', f'━━ {category} ━━', ''))
                    category_started = True
                if heading := re.fullmatch(r'#{4,6}\s+(.+?)\s*', line):
                    sections.extend(('', f'━━ {heading[1].replace("`", "")} ━━', ''))
                else:
                    sections.append(line.replace('`', ''))
    body = '\n'.join(sections) or (
        '本次未列出可广播的更新内容，详情请查看完整更新日志。' if changelog.strip()
        else '本次更新详情请查看完整更新日志。'
    )
    return body


def changelog_versions(changelog: str, current: str) -> list[str]:
    upper = Version(current)
    releases = {upper: str(upper)}
    for line in changelog.splitlines():
        if match := re.fullmatch(r'##\s+v?(\S+)\s*', line):
            try:
                version = Version(match[1])
            except InvalidVersion:
                continue
            if version <= upper:
                releases.setdefault(version, str(version))
    return [releases[version] for version in sorted(releases, reverse=True)]


def update_message(changelog: str, previous: str | None, current: str) -> str:
    body = release_notes(changelog, previous, current)
    header = (f'舞萌DX插件当前版本：v{current}\n\n' if previous is None
              else f'舞萌DX插件已更新：v{previous} → v{current}\n\n')
    footer = (
        f'\n\n完整更新日志：{CHANGELOG_URL}\n\n功能使用说明请通过 /maihelp 查看。'
        '\n功能建议或问题反馈，请发送邮件至 contact@zhihezier.com，或提交 Issue：'
        'https://github.com/ZhiheZier/astrbot_plugin_maimaidx/issues'
    )
    return header + body + footer


def update_message_chunks(message: str) -> list[str]:
    chunks = []
    current = ''
    for line in message.splitlines(keepends=True):
        if current and (line.startswith(('【v', f'完整更新日志：{CHANGELOG_URL}'))
                        or len(current) + len(line) > NOTICE_TEXT_LIMIT):
            chunks.append(current)
            current = ''
        while len(line) > NOTICE_TEXT_LIMIT:
            chunks.append(line[:NOTICE_TEXT_LIMIT])
            line = line[NOTICE_TEXT_LIMIT:]
        current += line
    if current:
        chunks.append(current)
    return chunks


async def send_official_notice(platform, group, message):
    body = message.split(f'\n\n完整更新日志：{CHANGELOG_URL}', 1)[0]
    title, _, notes = body.partition('\n\n')
    parts = [f'## {plain(title)}']
    for line in notes.splitlines():
        if not line.strip():
            continue
        text = plain(line)
        if sum(len(part) + 1 for part in parts) + len(text) > 1200:
            parts.append('更多内容请查看完整日志。')
            break
        parts.append(text)
    parts.append('功能说明：/maihelp  ·  建议与反馈：contact@zhihezier.com')
    buttons = keyboard(('mai_log', '完整日志', CHANGELOG_URL), ('mai_help', '功能帮助', '/maihelp'))
    return await send_markdown(platform, group, '\r'.join(parts), buttons)


class UpdateNotifier:
    def __init__(self, path: Path, version: str, changelog: Path, *, send_delay: float = 2,
                 official_groups=tuple):
        self.path = path
        self.version = str(Version(version))
        self.changelog = changelog
        self.send_delay = send_delay
        self.official_groups = official_groups
        self.state = None
        self._lock = asyncio.Lock()

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=self.path.parent,
                                             prefix='version-', suffix='.tmp', delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(self.state, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _prepare(self) -> bool:
        if not self.path.exists():
            self.state = {'version': self.version, 'pending': {
                'version': self.version, 'delivered': [], 'initial': True,
            }}
            self._save()
            logger.info(f'已建立舞萌更新通知版本记录 v{self.version}，准备首次广播')
            return True
        state = json.loads(self.path.read_text(encoding='utf-8'))
        if not isinstance(state, dict) or not isinstance(state.get('version'), str):
            raise ValueError('version.json 缺少有效的 version 字段')
        recorded = Version(state['version'])
        current = Version(self.version)
        if current < recorded:
            return False
        pending = state.get('pending')
        if pending is not None:
            if not isinstance(pending, dict) or not isinstance(pending.get('version'), str):
                raise ValueError('version.json 的 pending 字段格式无效')
            if Version(pending['version']) > Version(self.version):
                return False
            delivered = pending.get('delivered', [])
            if not isinstance(delivered, list) or not all(isinstance(key, str) for key in delivered):
                raise ValueError('version.json 的 delivered 字段格式无效')
            skipped = pending.get('skipped', [])
            if not isinstance(skipped, list) or not all(isinstance(key, str) for key in skipped):
                raise ValueError('version.json 的 skipped 字段格式无效')
            if not isinstance(pending.get('initial', False), bool):
                raise ValueError('version.json 的 initial 字段格式无效')
            attempts = pending.get('attempts', 0)
            if (not isinstance(attempts, int) or isinstance(attempts, bool)
                    or not 0 <= attempts <= 2):
                raise ValueError('version.json 的 attempts 字段格式无效')
        if current == recorded and (pending is None or Version(pending['version']) != current):
            return False
        if pending is None or Version(pending['version']) != Version(self.version):
            pending = {'version': self.version, 'delivered': []}
        self.state = {'version': str(recorded), 'pending': pending}
        self._save()
        return True

    async def send_pending(self, context, is_group_enabled) -> bool:
        """Return true only after all currently available adapters were enumerated and sent."""
        async with self._lock:
            pending = self.state['pending']
            if pending is None:
                return True
            manager = context.platform_manager
            platforms = [platform for platform in manager.platform_insts
                         if platform.meta().name in PUSH_PLATFORMS]
            if not platforms:
                return False
            try:
                changelog = await asyncio.to_thread(self.changelog.read_text, encoding='utf-8')
            except OSError:
                changelog = ''
            previous = None if pending.get('initial', False) else self.state['version']
            message = update_message(changelog, previous, self.version)
            delivered = set(pending.get('delivered', []))
            expected = {str(config['id']) for config in getattr(manager, 'platforms_config', [])
                        if config.get('enable') and config.get('type') in PUSH_PLATFORMS}
            loaded = {str(platform.meta().id) for platform in platforms}
            complete = not (expected - loaded)
            for platform in sorted(platforms, key=lambda p: p.meta().name in OFFICIAL):
                if platform.meta().name in OFFICIAL:
                    for group in sorted(self.official_groups()):
                        if not official_target(platform.meta().id, group) or not is_group_enabled(group):
                            continue
                        key = f'{platform.meta().id}:{group}'
                        if key in delivered or key in pending.get('skipped', []):
                            continue
                        try:
                            sent = await send_official_notice(platform, group, message)
                        except Exception as exc:
                            logger.warning(f'QQ 官方机器人更新通知发送失败：{type(exc).__name__}')
                            complete = False
                            continue
                        if sent:
                            delivered.add(key)
                            pending['delivered'] = sorted(delivered)
                        else:
                            pending.setdefault('skipped', []).append(key)
                        await asyncio.to_thread(self._save)
                        await asyncio.sleep(self.send_delay)
                    continue
                try:
                    client = platform.get_client()
                    groups = await asyncio.wait_for(client.get_group_list(), timeout=30)
                    if not isinstance(groups, list):
                        raise ValueError('群列表不是列表')
                    group_ids = sorted({str(group['group_id']) for group in groups}, key=int)
                    login_info = await asyncio.wait_for(client.get_login_info(), timeout=30)
                    bot_id = str(int(login_info['user_id']))
                    forward_nodes = [
                        {'type': 'node', 'data': {
                            'user_id': bot_id,
                            'nickname': login_info.get('nickname') or '舞萌DX更新通知',
                            'content': [{'type': 'text', 'data': {'text': chunk.strip('\r\n')}}],
                        }}
                        for chunk in update_message_chunks(message)
                    ]
                except Exception as exc:
                    logger.warning(f'舞萌更新通知等待平台 {platform.meta().id} 就绪: {exc}')
                    complete = False
                    continue
                for group_id in group_ids:
                    key = f'{platform.meta().id}:{group_id}'
                    if key in delivered or not is_group_enabled(group_id):
                        continue
                    try:
                        # Explicit text segments cannot interpret changelog content as CQ codes.
                        await asyncio.wait_for(client.send_group_forward_msg(
                            group_id=int(group_id), messages=forward_nodes,
                        ), timeout=30)
                    except Exception as exc:
                        logger.warning(f'舞萌更新通知发送到群 {group_id} 失败: {exc}')
                        complete = False
                        continue
                    delivered.add(key)
                    pending['delivered'] = sorted(delivered)
                    await asyncio.to_thread(self._save)
                    await asyncio.sleep(self.send_delay)
            if complete:
                self.state = {'version': self.version, 'pending': None}
                await asyncio.to_thread(self._save)
                logger.info(f'舞萌 v{self.version} 更新通知发送完成')
            return complete

    async def run(self, context, is_group_enabled):
        try:
            if not await asyncio.to_thread(self._prepare):
                return
            pending = self.state['pending']
            attempts = pending.get('attempts', 0)
            while attempts < 2:
                attempts += 1
                pending['attempts'] = attempts
                await asyncio.to_thread(self._save)
                if await self.send_pending(context, is_group_enabled):
                    return
                if attempts < 2:
                    logger.warning('舞萌更新通知未完成，将在 60 秒后重试一次')
                    await asyncio.sleep(60)
            async with self._lock:
                if self.state['pending'] is not None:
                    self.state = {'version': self.version, 'pending': None}
                    await asyncio.to_thread(self._save)
            logger.warning('舞萌更新通知重试一次后仍未完成，已停止继续重试')
        except Exception as exc:
            logger.error(f'舞萌更新通知已停止，保留版本记录以便排查: {exc}')
