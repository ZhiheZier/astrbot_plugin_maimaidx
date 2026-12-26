import asyncio
import json
import re
import traceback
from re import Match
from textwrap import dedent
from dataclasses import dataclass
from typing import Any, AsyncIterator, List, Optional

import aiohttp
import astrbot.api.message_components as Comp

from astrbot.api.event import AstrMessageEvent

from ..libraries.maimaidx_platform import OFFICIAL, group_key, is_official, official_target
from ..libraries.maimaidx_qq_push import QQMaterials, keyboard, plain, send_markdown
from .permissions import bot_admin
from .. import SONGS_PER_PAGE, get_botname, log, public_addr
from ..command.mai_base import convert_message_segment_to_chain, get_plain_message_text
from ..libraries.image import image_to_base64, text_to_image
from ..libraries.maimaidx_api_data import maiApi
from ..libraries.maimaidx_error import ServerError
from ..libraries.maimaidx_model import Alias, PushAliasStatus
from ..libraries.maimaidx_music import alias, delete_local_alias, mai, update_local_alias
from ..libraries.maimaidx_music_info import draw_music_info


async def convert_chain_to_onebot_format(chain: List[Any]):
    """将消息链转换为 OneBot 协议格式（字典列表）"""
    result = []
    for item in chain:
        if isinstance(item, str):
            # 字符串直接转换为文本消息
            if item.strip():
                result.append({"type": "text", "data": {"text": item}})
        elif isinstance(item, Comp.Plain):
            # Plain 组件转换为文本消息
            text = item.text if hasattr(item, 'text') else str(item)
            if text.strip():
                result.append({"type": "text", "data": {"text": text}})
        elif isinstance(item, Comp.Image):
            # Image 组件转换为图片消息
            try:
                # 使用 convert_to_base64 方法获取 base64 字符串
                base64_str = await item.convert_to_base64()
                result.append({"type": "image", "data": {"file": f"base64://{base64_str}"}})
            except Exception as e:
                log.error(f'转换图片失败: {e}')
        elif isinstance(item, Comp.At):
            # At 组件转换为 at 消息
            result.append({"type": "at", "data": {"qq": str(item.qq)}})
    return result


async def update_alias_handler(event: AstrMessageEvent, superusers: list = None):
    """更新别名库命令处理"""
    if (superusers or is_official(event)) and not bot_admin(event, superusers):
        yield event.plain_result('仅允许管理员执行此操作')
        return
    
    try:
        await mai.get_music_alias()
        log.info('手动更新别名库成功')
        yield event.plain_result('手动更新别名库成功')
    except Exception as e:
        log.error(f'手动更新别名库失败: {e}')
        log.error(traceback.format_exc())
        yield event.plain_result('手动更新别名库失败')
        

async def alias_switch_on_off_handler(event: AstrMessageEvent, superusers: list = None):
    """全局开启/关闭别名推送命令处理"""
    if not bot_admin(event, superusers):
        yield event.plain_result('仅允许管理员执行此操作')
        return
    
    try:
        message_str = get_plain_message_text(event).removeprefix('/')
        if message_str == '全局关闭别名推送':
            await alias.alias_global_change(False)
            yield event.plain_result('已全局关闭maimai别名推送')
        elif message_str == '全局开启别名推送':
            await alias.alias_global_change(True)
            yield event.plain_result('已全局开启maimai别名推送（仍按各群推送设置发送）')
        else:
            yield event.plain_result('命令格式错误')
    except Exception as e:
        log.error(f'全局开关别名推送失败: {e}')
        log.error(traceback.format_exc())
        yield event.plain_result('操作失败')


async def alias_local_apply_handler(event: AstrMessageEvent):
    """添加本地别名命令处理"""
    # 检查数据是否加载
    if not hasattr(mai, 'total_list') or not mai.total_list:
        yield event.plain_result('歌曲数据未加载，请稍后再试或联系管理员')
        return
    
    message_str = get_plain_message_text(event)
    # 移除命令前缀
    for prefix in ['添加本地别名', '添加本地别称']:
        if message_str.startswith(prefix):
            args_str = message_str[len(prefix):].strip()
            break
    else:
        args_str = message_str
    
    args: List[str] = args_str.split()
    if len(args) != 2:
        yield event.plain_result('参数错误，格式：添加本地别名 <歌曲ID> <别名>')
        return
    
    song_id, alias_name = args
    if not mai.total_list.by_id(song_id):
        yield event.plain_result(f'未找到ID为「{song_id}」的曲目')
        return
    
    server_exist = await maiApi.get_songs_alias(song_id)
    if isinstance(server_exist, Alias) and alias_name.lower() in server_exist.Alias:
        yield event.plain_result(f'该曲目的别名「{alias_name}」已存在别名服务器')
        return
    
    if not hasattr(mai, 'total_alias_list') or not mai.total_alias_list:
        yield event.plain_result('别名数据未加载，请稍后再试或联系管理员')
        return
    
    local_exist = mai.total_alias_list.by_id(song_id)
    if local_exist and alias_name.lower() in local_exist[0].Alias:
        yield event.plain_result('本地别名库已存在该别名')
        return
    
    issave = await update_local_alias(song_id, alias_name)
    if not issave:
        msg = '添加本地别名失败'
    else:
        msg = f'已成功为ID「{song_id}」添加别名「{alias_name}」到本地别名库'
    yield event.plain_result(msg)


async def alias_local_delete_handler(event: AstrMessageEvent):
    """删除本地别名命令处理"""
    # 检查数据是否加载
    if not hasattr(mai, 'total_list') or not mai.total_list:
        yield event.plain_result('歌曲数据未加载，请稍后再试或联系管理员')
        return

    message_str = get_plain_message_text(event)
    # 移除命令前缀
    for prefix in ['删除本地别名', '删除本地别称', '移除本地别名', '移除本地别称']:
        if message_str.startswith(prefix):
            args_str = message_str[len(prefix):].strip()
            break
    else:
        args_str = message_str

    args: List[str] = args_str.split()
    if len(args) != 2:
        yield event.plain_result('参数错误，格式：删除本地别名 <歌曲ID> <别名>')
        return

    song_id, alias_name = args

    if not mai.total_list.by_id(song_id):
        yield event.plain_result(f'未找到ID为「{song_id}」的曲目')
        return

    if not hasattr(mai, 'total_alias_list') or not mai.total_alias_list:
        yield event.plain_result('别名数据未加载，请稍后再试')
        return

    local_exist = mai.total_alias_list.by_id(song_id)
    if not local_exist or alias_name.lower() not in local_exist[0].Alias:
        yield event.plain_result('本地别名库不存在该别名')
        return

    issave = await delete_local_alias(song_id, alias_name)
    if not issave:
        msg = '删除本地别名失败'
    else:
        msg = f'已成功为ID「{song_id}」删除别名「{alias_name}」从本地别名库'
    yield event.plain_result(msg)


async def alias_apply_handler(event: AstrMessageEvent):
    """添加别名命令处理"""
    if is_official(event):
        yield event.plain_result(f'官方机器人无法提供数字 QQ 号，请在别名站提交申请：{public_addr}')
        return
    # 检查数据是否加载
    if not hasattr(mai, 'total_list') or not mai.total_list:
        yield event.plain_result('歌曲数据未加载，请稍后再试或联系管理员')
        return
    
    try:
        message_str = get_plain_message_text(event)
        # 移除命令前缀
        for prefix in ['添加别名', '增加别名', '增添别名', '添加别称']:
            if message_str.startswith(prefix):
                args_str = message_str[len(prefix):].strip()
                break
        else:
            args_str = message_str
        
        args: List[str] = args_str.split()
        if len(args) < 2:
            yield event.plain_result('参数错误，格式：添加别名 <歌曲ID> <别名>')
            return
        
        song_id = args[0]
        if not song_id.isdigit():
            yield event.plain_result('请输入正确的ID')
            return
        
        alias_name = ' '.join(args[1:])
        if not mai.total_list.by_id(song_id):
            yield event.plain_result(f'未找到ID为「{song_id}」的曲目')
            return
        
        isexist = await maiApi.get_songs_alias(song_id)
        if isinstance(isexist, Alias) and alias_name.lower() in isexist.Alias:
            yield event.plain_result(f'该曲目的别名「{alias_name}」已存在别名服务器')
            return
            
        group_id = event.message_obj.group_id or 0
        msg = await maiApi.post_alias(song_id, alias_name, event.get_sender_id(), int(group_id) if group_id else 0)
        yield event.plain_result(msg)
    except (ServerError, ValueError) as e:
        log.error(traceback.format_exc())
        yield event.plain_result(str(e))


async def alias_agree_handler(event: AstrMessageEvent):
    """同意别名命令处理"""
    if is_official(event):
        yield event.plain_result(f'官方机器人无法提供数字 QQ 号，请在别名站投票：{public_addr}')
        return
    try:
        message_str = get_plain_message_text(event)
        # 移除命令前缀
        for prefix in ['同意别名', '同意别称']:
            if message_str.startswith(prefix):
                tag = message_str[len(prefix):].strip().upper()
                break
        else:
            tag = message_str.strip().upper()
        
        if not tag:
            yield event.plain_result('参数错误，格式：同意别名 <Tag>')
            return
        
        status = await maiApi.post_agree_user(tag, event.get_sender_id())
        yield event.plain_result(status)
    except ValueError as e:
        yield event.plain_result(str(e))


async def alias_status_handler(event: AstrMessageEvent):
    """当前投票命令处理"""
    try:
        message_str = get_plain_message_text(event)
        # 移除命令前缀
        for prefix in ['当前投票', '当前别名投票', '当前别称投票']:
            if message_str.startswith(prefix):
                args = message_str[len(prefix):].strip()
                break
        else:
            args = ''
        
        status = await maiApi.get_alias_status()
        if not status:
            yield event.plain_result('未查询到正在进行的别名投票')
            return
        
        page = max(min(int(args), len(status) // SONGS_PER_PAGE + 1), 1) if args and args.isdigit() else 1
        result = []
        for num, _s in enumerate(status):
            if (page - 1) * SONGS_PER_PAGE <= num < page * SONGS_PER_PAGE:
                apply_alias = _s.ApplyAlias
                if len(_s.ApplyAlias) > 15:
                    apply_alias = _s.ApplyAlias[:15] + '...'
                result.append(
                    dedent(f'''\
                        - {_s.Tag}：
                        - ID：{_s.SongID}
                        - 别名：{apply_alias}
                        - 票数：{_s.AgreeVotes}/{_s.Votes}
                    ''').strip()
                )
        result.append(f'第「{page}」页，共「{len(status) // SONGS_PER_PAGE + 1}」页')
        img = text_to_image('\n'.join(result))
        img_base64 = image_to_base64(img)
        import tempfile
        import base64
        if img_base64.startswith('base64://'):
            img_base64 = img_base64[9:]
        img_data = base64.b64decode(img_base64)
        with tempfile.NamedTemporaryFile(delete=False, suffix='.png') as temp_file:
            temp_file.write(img_data)
            temp_file_path = temp_file.name
        chain = [Comp.Image.fromFileSystem(temp_file_path)]
        yield event.chain_result(chain)
    except (ServerError, ValueError) as e:
        log.error(traceback.format_exc())
        yield event.plain_result(str(e))


async def alias_song_handler(event: AstrMessageEvent):
    """有什么别名命令处理"""
    # 检查数据是否加载
    if not hasattr(mai, 'total_alias_list') or not mai.total_alias_list:
        yield event.plain_result('别名数据未加载，请稍后再试或联系管理员')
        return
    
    message_str = get_plain_message_text(event)
    # 匹配正则表达式
    match = re.match(r'^(id)?\s?(.+)\s?有什么别[名称]$', message_str, re.IGNORECASE)
    if not match:
        return  # 不匹配则不处理
    
    findid = bool(match.group(1))
    name = match.group(2).strip()
    aliases = None
    
    if findid and name.isdigit():
        alias_id = mai.total_alias_list.by_id(name)
        if not alias_id:
            yield event.plain_result('未找到此歌曲\n可以使用「添加别名」指令给该乐曲添加别名')
            return
        else:
            aliases = alias_id
    else:
        aliases = mai.total_alias_list.by_alias(name)
        if not aliases:
            if name.isdigit():
                alias_id = mai.total_alias_list.by_id(name)
                if not alias_id:
                    yield event.plain_result('未找到此歌曲\n可以使用「添加别名」指令给该乐曲添加别名')
                    return
                else:
                    aliases = alias_id
            else:
                yield event.plain_result('未找到此歌曲\n可以使用「添加别名」指令给该乐曲添加别名')
                return
    
    if len(aliases) != 1:
        msg = []
        for songs in aliases:
            alias_list = '\n'.join(songs.Alias)
            msg.append(f'ID：{songs.SongID}\n{alias_list}')
        yield event.plain_result(f'找到{len(aliases)}个相同别名的曲目：\n' + '\n======\n'.join(msg))
        return
    
    if len(aliases[0].Alias) == 1:
        yield event.plain_result('该曲目没有别名')
        return

    msg = f'该曲目有以下别名：\nID：{aliases[0].SongID}\n'
    msg += '\n'.join(aliases[0].Alias)
    yield event.plain_result(msg)


async def alias_switch_handler(event: AstrMessageEvent):
    """别名推送开关命令处理"""
    group_id = group_key(event)
    if not group_id:
        yield event.plain_result('别名推送开关功能仅在群聊中可用')
        return
    
    message_str = get_plain_message_text(event).removeprefix('/')
    # 移除后缀
    for suffix in ['别名推送', '别称推送']:
        if message_str.endswith(suffix):
            args = message_str[:-len(suffix)].strip().lower()
            break
    else:
        args = message_str.strip().lower()
    
    if args == '开启':
        msg = await alias.on(str(group_id))
    elif args == '关闭':
        msg = await alias.off(str(group_id))
    else:
        yield event.plain_result('命令格式错误，请使用「开启别名推送」或「关闭别名推送」')
        return
    
    yield event.plain_result(msg)


@dataclass
class SSEMessage:
    event: str = 'message'
    data: str = ''
    event_id: Optional[str] = None
    retry: Optional[int] = None


async def iter_sse(lines: AsyncIterator[bytes]) -> AsyncIterator[SSEMessage]:
    """Parse an SSE byte stream into complete events."""
    event = 'message'
    data: List[str] = []
    event_id = None
    retry = None

    async for raw_line in lines:
        line = raw_line.decode('utf-8').rstrip('\r\n')
        if not line:
            if data:
                yield SSEMessage(event, '\n'.join(data), event_id, retry)
            event, data, event_id, retry = 'message', [], None, None
            continue
        if line.startswith(':'):
            continue

        field, separator, value = line.partition(':')
        if separator and value.startswith(' '):
            value = value[1:]
        if field == 'event':
            event = value
        elif field == 'data':
            data.append(value)
        elif field == 'id' and '\0' not in value:
            event_id = value
        elif field == 'retry' and value.isdecimal():
            retry = int(value)

    if data:
        yield SSEMessage(event, '\n'.join(data), event_id, retry)


def parse_alias_push(data: dict) -> Optional[PushAliasStatus]:
    """Parse an actionable alias application event."""
    if not isinstance(data, dict) or data.get('type') != 'Apply':
        return None
    return PushAliasStatus.model_validate(data)


class OfficialAliasPush:
    def __init__(self, plugin):
        self.plugin = plugin
        self.materials = {}
        self.no_permission = {}

    async def chart(self, platform, segment):
        instance = platform.meta().id
        if instance not in self.materials:
            self.materials[instance] = QQMaterials()
        return await self.materials[instance].markdown(platform.get_client().api, segment)

    def allowed(self, group):
        return (
            self.plugin._group_settings_valid and self.plugin._is_group_enabled(group)
            and alias.push.global_enabled and maiApi.config.maimaidxaliaspush
            and group not in alias.push.disable
            and (group in alias.push.enable or (
                not maiApi.config.maimaidxaliaswhitelist and group in self.plugin.enabled_groups
            ))
            and self.no_permission.get(group, 0) <= asyncio.get_running_loop().time()
        )

    async def send(self, push, platform, picture):
        instance = platform.meta().id
        candidates = self.plugin.enabled_groups.union(alias.push.enable)
        groups = sorted(g for g in candidates if official_target(instance, g) and self.allowed(g))
        buttons = keyboard(('mai_vote', '前往投票', public_addr),
                           ('mai_stop', '关闭别名推送', '/关闭别名推送'))
        for status in push.Status:
            if not any(self.allowed(g) for g in groups):
                return
            music = mai.total_list.by_id(str(status.SongID))
            if music is None:
                continue
            text = (f'## 舞萌 DX · 新别名申请\r{plain(music.song_name)}（ID {status.SongID}）'
                    f'\r别名：{plain(status.ApplyAlias)}\rTag：{plain(status.Tag)}'
                    f'　票数：{status.AgreeVotes or 0}/{status.Votes}')
            try:
                segment = await picture(status.SongID, music)
                image = await self.chart(platform, segment)
                if image:
                    text += '\r' + image
            except Exception as exc:
                log.warning(f'QQ 别名谱面图不可用，改发文字与按钮：{type(exc).__name__}')
            for group in groups:
                if not self.allowed(group):
                    continue
                try:
                    if not await send_markdown(platform, group, text, buttons):
                        self.no_permission[group] = asyncio.get_running_loop().time() + 3600
                except Exception as exc:
                    log.warning(f'QQ 官方机器人别名推送失败：{type(exc).__name__}')
                await asyncio.sleep(2)


async def push_alias(push: PushAliasStatus, context=None, resources=None, official=None):
    if not alias.push.global_enabled:
        return
    from ..libraries.maimaidx_resources import background_music_info

    # Share each rendered chart across adapters during this SSE batch only.
    images = {}
    lock = asyncio.Lock()

    async def picture(song_id, music):
        async with lock:
            if song_id not in images:
                images[song_id] = await background_music_info(music, draw_music_info, resources)
            return images[song_id]

    platforms = getattr(getattr(context, 'platform_manager', None), 'platform_insts', ())
    jobs = [_push_onebot(push, context, picture)]
    if official and maiApi.config.maimaidxaliaspush:
        jobs.extend(official.send(push, p, picture) for p in platforms if p.meta().name in OFFICIAL)
    for result in await asyncio.gather(*jobs, return_exceptions=True):
        if isinstance(result, Exception):
            log.warning(f'别名推送平台处理失败：{type(result).__name__}')


async def _push_onebot(push, context, picture):
    """
    推送别名通知
    context: astrbot 的 Context 对象，用于获取 bot client
    """
    if not alias.push.global_enabled:
        return

    if not context:
        log.warning('push_alias: context 未提供，无法发送别名推送消息')
        return
    
    platforms = getattr(getattr(context, 'platform_manager', None), 'platform_insts', ())
    if platforms and not any(p.meta().name == 'aiocqhttp' for p in platforms):
        return
    # 获取 bot client
    bot_client = None
    try:
        from astrbot.api.event import filter
        platform = context.get_platform(filter.PlatformAdapterType.AIOCQHTTP)
        if platform:
            bot_client = platform.get_client()
    except Exception as e:
        log.error(f'获取 bot client 失败: {e}')
        log.error(traceback.format_exc())
        return
    
    if not bot_client:
        log.warning('无法获取 bot_client，跳过别名推送')
        return
    
    if not maiApi.config.maimaidxaliaspush:
        await mai.get_music_alias()
        return
    
    # 获取群组列表
    try:
        group_list = await bot_client.get_group_list()
        # 去重，避免重复推送别名
        group_ids = list({g['group_id'] for g in group_list})
    except Exception as e:
        log.error(f'获取群组列表失败: {e}')
        return
    
    alias_nodes = []
    for status in push.Status:
        song_id = str(status.SongID)
        music = mai.total_list.by_id(song_id)
        if music is None:
            log.warning(f'别名推送中的曲目不存在: {song_id}')
            continue
        text_msg = dedent(f'''\
            {status.Tag}：
            ID：{song_id}
            标题：{music.song_name}
            别名：{status.ApplyAlias}
        ''').strip()
        pic = await picture(status.SongID, music)
        chain = convert_message_segment_to_chain(pic)
        chain.insert(0, text_msg + '\n')
        alias_nodes.append(await convert_chain_to_onebot_format(chain))
    
    if not alias_nodes:
        return

    intro = (
        '检测到新的别名申请，可使用「同意别名 <Tag>」指令进行投票，'
        f'点击下方链接查看详情：「{public_addr}」\n'
        '如果不需要接收推送消息，请使用「关闭别名推送」指令关闭推送'
    )
    forward_nodes = await _forward_nodes(bot_client, intro, alias_nodes)
    for gid in group_ids:
        if not alias.push.global_enabled:
            break
        gid_str = str(gid)
        if maiApi.config.maimaidxaliaswhitelist:
            if gid_str not in alias.push.enable:
                continue
        elif gid_str in alias.push.disable:
            continue
        try:
            await bot_client.send_group_forward_msg(
                group_id=gid,
                messages=forward_nodes,
            )
            await asyncio.sleep(5)
        except Exception as e:
            log.warning(f'发送别名推送消息到群 {gid} 失败: {e}')
            continue


async def _forward_nodes(client, intro, contents):
    try:
        login = await client.get_login_info()
        bot_id = str(login.get('user_id', 0))
    except Exception as exc:
        log.warning(f'获取机器人账号信息失败，将使用默认转发节点账号: {exc}')
        bot_id = '0'
    name = get_botname()
    header = [{'type': 'text', 'data': {'text': intro}}]
    return [{'type': 'node', 'data': {'user_id': bot_id, 'nickname': name, 'content': content}}
            for content in [header, *contents]]


def _official_sender(plugin):
    if not hasattr(plugin, '_official_alias_sender'):
        plugin._official_alias_sender = OfficialAliasPush(plugin)
    return plugin._official_alias_sender


async def send_alias_test(plugin, platform, group, music, check_target):
    """Explicit single-recipient test. Never submit an application or call the broadcast loop."""
    from ..libraries.maimaidx_resources import background_music_info

    title = '【测试】舞萌 DX 别名推送'
    detail = f'{music.song_name}（ID {music.song_id}）'
    note = '示例别名：舞萌测试。本消息不产生真实申请，无需投票。'
    official = platform.meta().name in OFFICIAL
    try:
        segment = await background_music_info(music, draw_music_info, getattr(plugin, 'resources', None))
        if official:
            image = await _official_sender(plugin).chart(platform, segment)
        else:
            image = segment.data.get('file', '') if getattr(segment, 'type', None) == 'image' else ''
    except Exception as exc:
        log.warning(f'别名推送测试无法使用谱面图：{type(exc).__name__}')
        image = ''
    if official:
        content = f'## {title}\r{plain(detail)}\r{note}'
        if image:
            content += '\r' + image
        buttons = keyboard(('mai_site', '别名站', public_addr), ('mai_help', '功能帮助', '/maihelp'))
        check_target()
        if not await send_markdown(platform, group, content, buttons):
            return 'denied'
    else:
        client = platform.get_client()
        parts = [{'type': 'text', 'data': {'text': detail + '\n' + note}}]
        if image:
            parts.append({'type': 'image', 'data': {'file': image}})
        nodes = await _forward_nodes(client, title, [parts])
        check_target()
        await client.send_group_forward_msg(group_id=int(group), messages=nodes)
    return 'image' if image else 'text'


async def sse_alias_server(context=None, resources=None, plugin=None):
    """Listen for batched alias applications over server-sent events."""
    official = _official_sender(plugin) if plugin is not None else None
    if maiApi.config.maimaidxaliasproxy:
        api = 'https://www.yuzuchan.cn/api/v2/events'
    else:
        api = 'https://www.yuzuchan.moe/api/v2/events'

    reconnect_delay = 3.0
    last_event_id = None
    timeout = aiohttp.ClientTimeout(total=None, connect=30, sock_read=None)
    log.info('正在连接别名推送 SSE 服务器')
    async with aiohttp.ClientSession(timeout=timeout, trust_env=True) as session:
        while True:
            try:
                headers = {'Accept': 'text/event-stream'}
                if last_event_id is not None:
                    headers['Last-Event-ID'] = last_event_id
                async with session.get(api, headers=headers) as response:
                    response.raise_for_status()
                    content_type = response.headers.get('content-type', '')
                    if content_type.partition(';')[0].strip().lower() != 'text/event-stream':
                        raise aiohttp.ClientResponseError(
                            response.request_info,
                            response.history,
                            status=response.status,
                            message=f'服务器返回了非 SSE 响应: {content_type or "unknown"}',
                            headers=response.headers,
                        )
                    log.info('别名推送 SSE 服务器连接成功')
                    async for message in iter_sse(response.content):
                        if message.event_id is not None:
                            last_event_id = message.event_id or None
                        if message.retry is not None:
                            reconnect_delay = min(max(message.retry / 1000, 0.1), 60.0)
                        if message.event != 'alias':
                            continue
                        try:
                            push = parse_alias_push(json.loads(message.data))
                            if push is not None:
                                await push_alias(push, context, resources, official)
                        except Exception as e:
                            log.warning(f'处理别名推送数据失败: {e}')
                            log.debug(traceback.format_exc())
                log.warning(f'别名推送服务器已断开，将在 {reconnect_delay:g} 秒后重连')
            except aiohttp.ClientError as e:
                log.warning(
                    f'别名推送服务器连接异常: {e}，将在 {reconnect_delay:g} 秒后重连'
                )
            except Exception as e:
                log.error(
                    f'别名推送服务器连接失败: {e}，将在 {reconnect_delay:g} 秒后重试'
                )
            await asyncio.sleep(reconnect_delay)
