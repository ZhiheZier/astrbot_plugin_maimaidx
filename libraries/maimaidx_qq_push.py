"""QQ Open Platform group messages and Markdown image storage."""

import asyncio
import base64
import hashlib
import re
from io import BytesIO
from urllib.parse import quote

import aiohttp
from PIL import Image
from yarl import URL

from astrbot.api import logger

from .maimaidx_platform import OPENID, official_target


class QQError(Exception):
    def __init__(self, code):
        self.code = str(code)
        super().__init__(self.code)


async def _request(api, method, path, **kwargs):
    # botpy discards QQ's numeric error code on HTTP 400. Keep it to distinguish
    # missing group permission from exhausted media quota and transient errors.
    from botpy.http import Route

    http = api._http
    await http.check_session()
    route = Route(method, path, is_sandbox=http.is_sandbox)
    async with http._session.request(
        method, route.url, headers=http._headers, allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=15), **kwargs,
    ) as response:
        result = await response.json(content_type=None) if response.status != 204 else {}
        if method == 'DELETE' and response.status == 200 and result is None:
            return {}
        if not isinstance(result, dict):
            raise QQError(response.status)
        code = result.get('code') or result.get('err_code') or 0
        if response.status not in (200, 201, 204) or str(code) != '0':
            raise QQError(code or response.status)
        return result


async def recall_group_message(event):
    """Recall only the incoming QQ group message, never a quoted message."""
    message = event.message_obj
    group = message.group_id
    message_id = getattr(message, 'message_id', None)
    if not isinstance(group, str) or not OPENID.fullmatch(group):
        return False
    if not isinstance(message_id, str) or not message_id.strip() or message_id in ('.', '..'):
        return False
    # AstrBot also uses group_id for guild channels, which have no group_openid.
    raw = getattr(message, 'raw_message', None)
    if raw is not None:
        if isinstance(raw, dict):
            source = raw.get('group_openid'), raw.get('id')
        else:
            source = getattr(raw, 'group_openid', None), getattr(raw, 'id', None)
        if source != (group, message_id):
            return False
    path = f'/v2/groups/{group}/messages/{quote(message_id, safe="")}'
    try:
        await asyncio.wait_for(_request(event.bot.api, 'DELETE', path), timeout=5)
    except QQError as exc:
        # Already recalled by another member or by this bot.
        return exc.code in ('40064009', '40064010')
    return True


def _png(segment):
    if getattr(segment, 'type', None) != 'image':
        return None
    source = segment.data.get('file', '')
    if not source.startswith('base64://'):
        return None
    data = base64.b64decode(source[9:], validate=True)
    if len(data) > 10 * 1024 * 1024:
        return None
    with Image.open(BytesIO(data)) as image:
        if image.format != 'PNG':
            return None
        return data, image.size


async def _put_image(url, data):
    address = URL(url, encoded=True)
    if (address.scheme != 'https' or address.user is not None or address.port != 443
            or not (address.host or '').endswith(('.myqcloud.com', '.tencentcos.cn', '.qq.com'))):
        raise ValueError('Unexpected image upload destination')
    # Never send the bot's Authorization header to object storage.
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
        async with session.put(address, data=data, headers={'Content-Type': 'image/png'},
                               allow_redirects=False) as response:
            if not 200 <= response.status < 300:
                raise QQError(response.status)
            return response.headers.get('ETag', '').strip('"').lower()


class QQMaterials:
    """One instance per adapter. Only evict files in this plugin's namespace."""

    def __init__(self):
        self._lock = asyncio.Lock()

    async def _oldest(self, api):
        params = {'limit': 50}
        rows = []
        cursors = set()
        while True:
            page = await _request(api, 'GET', '/v2/media-images', params=params)
            rows.extend(page.get('images') or [])
            cursor = page.get('next_cursor')
            if not cursor:
                break
            if cursor in cursors:
                raise ValueError('Duplicate material cursor')
            cursors.add(cursor)
            params = {'limit': 50, 'cursor': cursor}
        if len(rows) != int(page['total']):
            raise ValueError('Incomplete material list')
        candidates = [row for row in rows
                      if re.fullmatch(r'maimaidx-[0-9a-f]{32}\.png', row.get('file_name', ''))
                      and re.fullmatch(r'[A-Za-z0-9_=-]+', row.get('image_id', ''))
                      and int(row.get('created_at', 0)) > 0]
        return min(candidates, key=lambda item: int(item['created_at']), default=None)

    async def _upload(self, api, data, info):
        task = await _request(api, 'POST', '/v2/media-images/prepare', json=info)
        etag = await _put_image(task['presigned_url'], data)
        if etag != info['md5']:
            raise ValueError('Image upload checksum mismatch')
        result = await _request(api, 'POST', '/v2/media-images/complete',
                                json={'upload_id': task['upload_id'], 'md5': etag})
        ref = result['url']
        if not re.fullmatch(r'qqbot-media://image/v1/[^()\s]+', ref):
            raise ValueError('Invalid QQ material reference')
        return ref

    async def markdown(self, api, segment):
        png = await asyncio.to_thread(_png, segment)
        if not png:
            return ''
        data, (width, height) = png
        digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
        info = {'file_name': f'maimaidx-{digest}.png', 'file_size': len(data),
                'content_type': 'image/png', 'md5': digest,
                'sha1': hashlib.sha1(data, usedforsecurity=False).hexdigest()}
        async with self._lock:
            try:
                ref = await self._upload(api, data, info)
            except QQError as exc:
                if exc.code != '40035007':
                    raise
                oldest = await self._oldest(api)
                if not oldest:
                    raise
                await _request(api, 'DELETE', f"/v2/media-images/{oldest['image_id']}/delete")
                ref = await self._upload(api, data, info)
        return f'![maimai #{width}px #{height}px]({ref})'


def keyboard(*actions):
    buttons = []
    for key, label, target in actions:
        action = {'type': 0 if target.startswith('https://') else 2,
                  'permission': {'type': 2}, 'data': target, 'unsupport_tips': '请更新 QQ 客户端'}
        if action['type'] == 2:
            action['enter'] = True
        buttons.append({'id': key, 'render_data': {'label': label, 'visited_label': label, 'style': 1},
                        'action': action})
    return {'content': {'rows': [{'buttons': buttons}]}}


def plain(value):
    # User-submitted aliases must not inject Markdown images, commands or mentions.
    return re.sub(r'([\\\x60*_{}\[\]()<>#+!|~])', r'\\\1', ' '.join(str(value).split()))


async def send_markdown(platform, group, content, buttons):
    target = official_target(platform.meta().id, group)
    if not target:
        raise ValueError('Group belongs to a different QQ adapter')
    api = platform.get_client().api
    payload = {'msg_type': 2, 'markdown': {'content': content}, 'keyboard': buttons}
    try:
        result = await _request(api, 'POST', f'/v2/groups/{target}/messages', json=payload)
    except QQError as exc:
        if exc.code == '40034105':
            logger.info('QQ 官方机器人已跳过未开启「机器人主动在群聊内发言」的群。')
            return False
        raise
    if not result.get('id'):
        raise ValueError('QQ did not confirm the broadcast')
    return True
