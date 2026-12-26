import random
import re
from re import Match
from urllib.parse import urlencode
from PIL import Image
import astrbot.api.message_components as Comp

from astrbot.api.event import AstrMessageEvent

from ..libraries.maimaidx_platform import PublicQQ, is_official, player_key
from .permissions import bot_admin
from .. import Root, log, get_botname
from ..libraries.image import image_to_base64, music_picture
from ..libraries.maimaidx_api_data import maiApi
from ..libraries.maimaidx_binding import normalize_binding_code, pending_bindings
from ..libraries.maimaidx_user import ServiceName
from ..libraries.maimaidx_error import *
from ..libraries.maimaidx_music import mai
from ..libraries.maimaidx_music_info import draw_music_info
from ..libraries.maimaidx_player_score import rating_ranking_data
from ..libraries.tool import qqhash


def extract_at_qqid(event: AstrMessageEvent):
    """
    从消息中提取 @ 的 QQ 号

    发给机器人的消息可能在消息链最前面带有机器人自身的 At。
    QQ 官方平台还可能使用 At(qq="qq_official") 或 openid 作为占位值。
    这些 At 不是要查询的玩家，必须跳过，才能继续解析后续 At 或正文参数。

    Returns:
        被 @ 的 QQ 号（纯数字字符串），没有可用 @ 时返回 None
    """
    if is_official(event):
        # Even a numeric mention on this adapter is not a verified QQ number.
        return None
    message_obj = getattr(event, 'message_obj', None)
    components = getattr(message_obj, 'message', None)
    if not components:
        return None
    get_self_id = getattr(event, 'get_self_id', None)
    self_id = str(get_self_id()).strip() if callable(get_self_id) else ''

    for component in components:
        qq_id = getattr(component, 'qq', None)
        if qq_id is None and getattr(component, 'type', None) == 'at':
            data = getattr(component, 'data', None) or {}
            qq_id = data.get('qq') if isinstance(data, dict) else None
        if not qq_id:
            continue
        qq_id = str(qq_id).strip()
        # 跳过机器人自身和平台占位 At，保留后续真正被 @ 的 QQ 用户。
        if qq_id == self_id or qq_id in {'qq_official', 'unknown_selfid', 'all'}:
            continue
        if not qq_id.isdigit():
            continue
        return qq_id

    return None

def get_plain_message_text(event: AstrMessageEvent) -> str:
    """Return user-entered plain text without At or other message segments."""
    message_obj = getattr(event, 'message_obj', None)
    components = getattr(message_obj, 'message', None)
    if components is None:
        return getattr(event, 'message_str', '').strip()

    return ''.join(
        component.text
        for component in components
        if isinstance(component, Comp.Plain)
    ).strip()


def parse_player_target(event: AstrMessageEvent, argument: str = ''):
    """Prefer a real At, then QQ number, then Diving-Fish username; default to self."""
    if target := extract_at_qqid(event):
        return target, ''
    player = re.sub(r'\[MSG_ID:[^\]]*\]', '', argument).strip()
    if not player:
        return player_key(event), ''
    if player.isascii() and player.isdigit():
        return (PublicQQ(player) if is_official(event) else int(player)), ''
    return None, player


def parse_page_player_args(argument: str):
    """A lone QQ number is a player; an explicit page may precede any player."""
    parts = argument.strip().split(maxsplit=1)
    if not parts:
        return 1, ''
    if parts[0].isascii() and parts[0].isdigit():
        if len(parts) == 1 and len(parts[0]) >= 5:
            return 1, parts[0]
        return int(parts[0]), parts[1] if len(parts) > 1 else ''
    return 1, argument.strip()


# 查分图成功返回后的提示（主题 / 数据源）
TIP_THEME_SOURCE = (
    '可使用「主题」指令更换主题，「数据源」指令更换指定查分器。'
)


def convert_message_segment_to_chain(msg):
    """将 MessageSegment 转换为 astrbot 的 MessageChain"""
    if isinstance(msg, str):
        # 避免出现“只回复了引用/At，但正文为空”的情况
        text = msg if msg.strip() else '发生错误：返回内容为空'
        return [Comp.Plain(text)]
    
    # 如果是 MessageSegment 对象
    if hasattr(msg, 'type') and hasattr(msg, 'data'):
        if msg.type == 'image':
            # 处理图片
            file_data = msg.data.get('file', '')
            if file_data.startswith('base64://'):
                # base64 图片，需要保存到临时文件
                import base64
                import tempfile
                base64_data = file_data.replace('base64://', '')
                img_data = base64.b64decode(base64_data)
                temp_file = tempfile.NamedTemporaryFile(delete=False, suffix='.png')
                temp_file.write(img_data)
                temp_file.close()
                return [Comp.Image.fromFileSystem(temp_file.name)]
            elif file_data.startswith('http://') or file_data.startswith('https://'):
                return [Comp.Image.fromURL(file_data)]
            else:
                # 文件路径
                return [Comp.Image.fromFileSystem(file_data)]
        elif msg.type == 'text':
            return [Comp.Plain(msg.data.get('text', ''))]
    
    # 如果是列表，递归处理
    if isinstance(msg, list):
        chain = []
        for item in msg:
            chain.extend(convert_message_segment_to_chain(item))
        return chain
    
    # 默认返回文本
    return [Comp.Plain(str(msg))]


def append_theme_source_tip(chain, result):
    """图片成功返回时，在图片后追加主题 / 数据源提示。"""
    if isinstance(result, str):
        return chain
    if hasattr(result, 'type') and result.type == 'image':
        chain.append(Comp.Plain(TIP_THEME_SOURCE))
    return chain


async def update_data_handler(event: AstrMessageEvent, superusers: list = None):
    """更新maimai数据"""
    if (superusers or is_official(event)) and not bot_admin(event, superusers):
        yield event.plain_result('仅允许管理员执行此操作')
        return
    
    await mai.get_songs()
    await mai.get_music_alias()
    yield event.plain_result('maimai数据更新完成')


async def maimaidxhelp_handler(event: AstrMessageEvent):
    """maihelp"""
    from ..libraries.maimaidx_help import draw_help_image

    try:
        picture = await draw_help_image()
    except OSError as exc:
        log.warning(f'生成帮助图片失败，尝试使用备用帮助图: {exc}')
        help_image_path = Root / 'maimaidxhelp.png'
        if help_image_path.exists():
            yield event.chain_result([Comp.Image.fromFileSystem(str(help_image_path))])
        else:
            yield event.plain_result('帮助图字体或资源缺失，请联系管理员更新静态资源；完整命令见项目 README。')
        return
    yield event.chain_result(convert_message_segment_to_chain(picture))


async def legacy_help_handler(event: AstrMessageEvent):
    """保留旧版静态帮助图。"""
    help_image_path = Root / 'maimaidxhelp.png'
    if help_image_path.is_file():
        yield event.chain_result([Comp.Image.fromFileSystem(str(help_image_path))])
    else:
        yield event.plain_result('旧版帮助图缺失，请发送 /maihelp 查看完整功能说明。')


async def maimaidxrepo_handler(event: AstrMessageEvent):
    """项目地址maimaiDX"""
    yield event.plain_result('项目地址：https://github.com/ZhiheZier/astrbot_plugin_maimaidx\n求star，求宣传~')


async def mai_today_handler(event: AstrMessageEvent):
    """今日mai/今日舞萌/今日运势"""
    # 检查数据是否加载
    if not hasattr(mai, 'total_list') or not mai.total_list:
        yield event.plain_result('歌曲数据未加载，请稍后再试或联系管理员')
        return
    
    from .. import FORTUNE

    uid = player_key(event)
    # 确保 uid 是整数类型
    try:
        uid_int = int(uid[-12:], 16) if is_official(event) else int(uid or 0)
    except (ValueError, TypeError):
        uid_int = 0
    h = qqhash(uid_int)
    rp = h % 100
    wm_value = []
    for i in range(11):
        wm_value.append(h & 3)
        h >>= 2
    msg = f'\n今日人品值：{rp}\n'
    for i in range(11):
        if wm_value[i] == 3:
            msg += f'宜 {FORTUNE[i]}\n'
        elif wm_value[i] == 0:
            msg += f'忌 {FORTUNE[i]}\n'
    music = mai.total_list[h % len(mai.total_list)]
    ds = '/'.join(str(difficulty.level_value) for difficulty in music.difficulties)
    # 动态获取 BOTNAME，确保获取最新值
    from .. import get_botname
    botname = get_botname()
    msg += f'{botname} Bot提醒您：打机时不要大力拍打或滑动哦\n今日推荐歌曲：\n'
    msg += f'ID.{music.song_id} - {music.song_name}\n'
    msg += ds
    
    # 构建消息链：文本 + 图片
    chain = [Comp.Plain(msg)]
    
    # 添加图片
    music_img_path = await music_picture(music.song_id)
    if music_img_path.exists():
        chain.append(Comp.Image.fromFileSystem(str(music_img_path)))
    
    yield event.chain_result(chain)


async def mai_what_handler(event: AstrMessageEvent):
    """mai什么"""
    # 检查数据是否加载
    if not hasattr(mai, 'total_list') or not mai.total_list:
        yield event.plain_result('歌曲数据未加载，请稍后再试或联系管理员')
        return
    
    message_str = get_plain_message_text(event)
    match = re.search(r'.*mai.*什么(.+)?', message_str, re.IGNORECASE)
    
    music = mai.total_list.random()
    user = None
    if match and match.group(1):
        point = match.group(1)
        if '推分' in point or '上分' in point or '加分' in point:
            from ..libraries.maimaidx_lxns import LxnsError
            try:
                if is_official(event):
                    from ..libraries.maimaidx_source import get_player_b50_userinfo
                    user = await get_player_b50_userinfo(qqid=player_key(event))
                else:
                    user = await maiApi.query_user_b50(qqid=player_key(event))
                r = random.randint(0, 1)
                _ra = 0
                ignore = []
                if r == 0:
                    if sd := user.charts.sd:
                        ignore = [m.song_id for m in sd if m.achievements < 100.5]
                        _ra = sd[-1].ra
                else:
                    if dx := user.charts.dx:
                        ignore = [m.song_id for m in dx if m.achievements < 100.5]
                        _ra = dx[-1].ra
                if _ra != 0:
                    ds = round(_ra / 22.4, 1)
                    musiclist = mai.total_list.filter(ds=(ds, ds + 1))
                    for _m in musiclist:
                        if _m.song_id in ignore:
                            musiclist.remove(_m)
                    music = musiclist.random()
            except (UserNotFoundError, UserDisabledQueryError, TokenNotFoundError, LxnsError):
                pass
    
    result = await draw_music_info(music, player_key(event), user)
    # 将 MessageSegment 转换为 MessageChain
    chain = convert_message_segment_to_chain(result)
    yield event.chain_result(chain)


async def random_song_handler(event: AstrMessageEvent):
    """随机歌曲"""
    # 检查数据是否加载
    if not hasattr(mai, 'total_list') or not mai.total_list:
        yield event.plain_result('歌曲数据未加载，请稍后再试或联系管理员')
        return
    
    message_str = get_plain_message_text(event)
    match = re.match(r'^[来随给]个((?:dx|sd|标准))?([绿黄红紫白]?)([0-9]+\+?)$', message_str)
    
    try:
        if not match:
            yield event.plain_result('随机命令错误，请检查语法')
            return
            
        diff = match.group(1)
        if diff == 'dx':
            tp = ['DX']
        elif diff == 'sd' or diff == '标准':
            tp = ['SD']
        else:
            tp = ['SD', 'DX']
        level = match.group(3)
        if match.group(2) == '':
            music_data = mai.total_list.filter(level=level, type=tp)
        else:
            music_data = mai.total_list.filter(level=level, diff=['绿黄红紫白'.index(match.group(2))], type=tp)
        if len(music_data) == 0:
            msg = '没有这样的乐曲哦。'
            yield event.plain_result(msg)
        else:
            result = await draw_music_info(music_data.random(), player_key(event))
            # 将 MessageSegment 转换为 MessageChain
            chain = convert_message_segment_to_chain(result)
            yield event.chain_result(chain)
    except Exception as e:
        log.error(f'随机命令错误: {e}')
        yield event.plain_result('随机命令错误，请检查语法')


async def rating_ranking_handler(event: AstrMessageEvent):
    """查看排名/查看排行"""
    message_str = get_plain_message_text(event)
    # 移除命令前缀
    args = message_str.replace('查看排名', '').replace('查看排行', '').strip()
    
    page = 1
    name = ''
    if args.isdigit():
        page = int(args)
    else:
        name = args.lower()
    
    pic = await rating_ranking_data(name, page)
    # 将 MessageSegment 转换为 MessageChain
    chain = convert_message_segment_to_chain(pic)
    yield event.chain_result(chain)


async def my_rating_ranking_handler(event: AstrMessageEvent):
    """我的排名"""
    try:
        user = await maiApi.query_user_b50(qqid=player_key(event))
        rank_data = await maiApi.rating_ranking()
        for num, rank in enumerate(rank_data):
            if rank.username == user.username:
                result = f'您的Rating为「{rank.ra}」，排名第「{num + 1}」名'
                yield event.plain_result(result)
                return
    except (UserNotFoundError, UserNotExistsError, UserDisabledQueryError, TokenNotFoundError) as e:
        yield event.plain_result(str(e))


# ============================ 数据源 / 主题 / 落雪绑定 ============================
LXNS_ERROR = 'BOT 管理员尚未配置落雪查分器相关信息'
DIVINGFISH_OAUTH_ERROR = 'BOT 管理员尚未配置水鱼 OAuth 应用'

# 数据源中文别名 -> 索引
_SOURCE_ALIAS = {
    '水鱼': '0', 'diving-fish': '0', 'divingfish': '0', 'df': '0',
    '落雪': '1', 'lxns': '1', 'lxns-network': '1', 'lx': '1',
}


def _lxns_configured() -> bool:
    """落雪是否可用（配置了开发者 Token 或 OAuth 应用）"""
    cfg = maiApi.config
    return bool(cfg.lxns_dev_token) or bool(
        cfg.lx_client_id and cfg.lx_client_secret
    )


def _authorize_url() -> str:
    from ..libraries.maimaidx_lxns import oauth_redirect_uri

    cfg = maiApi.config
    params = {
        'response_type': 'code',
        'client_id': cfg.lx_client_id,
        'redirect_uri': oauth_redirect_uri(),
        'scope': 'read_player write_player' if cfg.official_sync_enabled else 'read_player',
    }
    return f'https://maimai.lxns.net/oauth/authorize?{urlencode(params)}'


async def source_handler(event: AstrMessageEvent):
    """数据源 切换查分器"""
    from ..libraries.maimaidx_user import ServiceName, userstore

    args = get_plain_message_text(event).replace('数据源', '', 1).strip().lower()
    if not args:
        try:
            current = userstore.get(player_key(event)).service.label
        except TypeError:
            current = ServiceName.DIVINGFISH.label
        yield event.plain_result(
            f'当前数据源：「{current}」\n'
            f'可使用「数据源 序号」进行切换：\n{ServiceName.get_help()}'
        )
        return

    index = _SOURCE_ALIAS.get(args, args)
    source_ = ServiceName.get_by_index(index)
    if source_ is None:
        yield event.plain_result(f'未找到该数据源：\n{ServiceName.get_help()}')
        return

    qqid = player_key(event)
    if source_ == ServiceName.LXNS and not _lxns_configured():
        await userstore.update(qqid, service=ServiceName.DIVINGFISH)
        yield event.plain_result(
            LXNS_ERROR + '。为防止无法查询成绩，已强制将数据源切换为水鱼查分器。'
        )
        return

    await userstore.update(qqid, service=source_)
    tip = ''
    if source_ == ServiceName.LXNS and is_official(event):
        tip = '\n请使用「绑定落雪」完成授权。'
    elif source_ == ServiceName.LXNS:
        tip = (
            '\n※ 若未进行 OAuth 授权，请确保已在落雪查分器绑定 QQ 号，'
            '并在「隐私设置」中允许第三方读取成绩。'
        )
    yield event.plain_result(f'数据源已切换为：「{source_.label}」{tip}')


async def theme_handler(event: AstrMessageEvent):
    """主题 切换成绩图主题"""
    from ..libraries.maimaidx_user import Theme, userstore

    args = get_plain_message_text(event)
    for p in ('主题', 'theme'):
        if args.lower().startswith(p):
            args = args[len(p):].strip()
            break
    if not args:
        try:
            current = userstore.get(player_key(event)).theme.value
        except TypeError:
            current = Theme.PRISM_PLUS.value
        yield event.plain_result(
            f'当前主题：「{current}」\n可使用「主题 序号」进行切换：\n{Theme.get_help()}'
        )
        return

    theme_ = Theme.get_by_index(args)
    if theme_ is None:
        yield event.plain_result(f'未找到该主题：\n{Theme.get_help()}')
        return
    await userstore.update(player_key(event), theme=theme_)
    yield event.plain_result(f'主题已切换为：「{theme_.value}」')


def _binding_prompt(label: str, url: str, expires_in: int, note: str) -> str:
    duration = f'{expires_in // 60} 分钟' if expires_in % 60 == 0 else f'{expires_in} 秒'
    return (
        '请点击以下链接进行授权，\n'
        f'允许「{get_botname()} BOT」访问你的{label}查分器数据：\n'
        '=======================\n'
        f'{url}\n'
        '=======================\n'
        '授权后你会得到一个格式为「XXXX-XXXX-XXXX」的授权码，\n'
        f'请在 {duration}内发送「{label}授权码 XXXX-XXXX-XXXX」完成绑定。\n'
        '仅使用自己授权页面显示的授权码。\n'
        '=======================\n'
        f'注意：{note}'
    )


async def bind_lxns_handler(event: AstrMessageEvent):
    """绑定落雪/lxbind 引导 OAuth 授权"""
    cfg = maiApi.config
    if not cfg.lx_client_id or not cfg.lx_client_secret:
        if is_official(event):
            yield event.plain_result('请联系管理员配置落雪 OAuth 应用，官方机器人无法按 QQ 号自动识别账号。')
            return
        yield event.plain_result(
            LXNS_ERROR + '，无法进行 OAuth 绑定授权。\n'
            '（如管理员已配置开发者 Token，你只需在落雪绑定 QQ 号后使用「数据源 落雪」即可）'
        )
        return
    pending_bindings.start(
        pending_bindings.key(event), ServiceName.LXNS, cfg.lx_client_id,
    )
    msg = _binding_prompt('落雪', _authorize_url(), 600,
                          '请在落雪查分器「账号设置 -> 隐私设置」中\n'
                          '开启允许读取成绩，否则 BOT 无法查询你的成绩。')
    yield event.plain_result(msg)


async def bind_divingfish_handler(event: AstrMessageEvent):
    """绑定水鱼/dfbind：发起需要回填授权码的绑定。"""
    from ..libraries.maimaidx_error import DivingFishOAuthError

    if not maiApi.divingfish_oauth_configured:
        yield event.plain_result(
            DIVINGFISH_OAUTH_ERROR + '，请联系 BOT 管理员完成配置。'
        )
        return

    qqid = player_key(event)
    try:
        binding = await maiApi.start_divingfish_binding(qqid)
        verification_uri = binding.get(
            'verification_uri', 'https://auth.diving-fish.com/device'
        )
        verification_uri_complete = binding.get(
            'verification_uri_complete', verification_uri
        )
        expires_in = max(int(binding.get('expires_in', 600)), 1)
        pending_bindings.start(
            pending_bindings.key(event), ServiceName.DIVINGFISH,
            maiApi.config.df_client_id, ttl=expires_in,
        )
        yield event.plain_result(_binding_prompt(
            '水鱼', verification_uri_complete, expires_in,
            f'绑定身份：{maiApi.mask_qq(qqid)}，请确认授权页中的绑定身份无误。\n'
            '请由发起绑定的当前账号提交授权码，不要使用他人发来的码。',
        ))
    except DivingFishOAuthError as e:
        yield event.plain_result(str(e))


async def authcode_handler(event: AstrMessageEvent):
    """按显式查分器或待绑定会话路由，绝不跨服务尝试兑换。"""
    from ..libraries.maimaidx_user import userstore

    match = re.fullmatch(
        r'/?(?:(水鱼|落雪)授权码|授权码|code)\s+(.+)',
        get_plain_message_text(event), re.IGNORECASE,
    )
    if not match:
        yield event.plain_result('授权码格式错误，请发送「水鱼授权码 …」或「落雪授权码 …」')
        return
    provider_name, raw_code = match.groups()
    key = pending_bindings.key(event)
    sessions = pending_bindings.active(key)
    if provider_name:
        provider = ServiceName.DIVINGFISH if provider_name == '水鱼' else ServiceName.LXNS
    elif len(sessions) == 1:
        provider = next(iter(sessions))
    elif len(sessions) > 1:
        yield event.plain_result('你同时发起了水鱼和落雪绑定，请明确发送「水鱼授权码 …」或「落雪授权码 …」')
        return
    else:
        yield event.plain_result('没有待完成的授权，或授权已超时，请先发送「绑定水鱼」或「绑定落雪」')
        return

    session = sessions.get(provider)
    label = '水鱼' if provider == ServiceName.DIVINGFISH else '落雪'
    if session is None:
        yield event.plain_result(f'没有待完成的{label}授权，或授权已超时，请先发送「绑定{label}」')
        return
    code = normalize_binding_code(raw_code, provider)
    if code is None:
        yield event.plain_result(f'{label}授权码格式错误，请复制网页中的一次性授权码，发送「{label}授权码 XXXX-XXXX-XXXX」')
        return

    async with session.lock:
        if pending_bindings.active(key).get(provider) is not session:
            yield event.plain_result(f'{label}授权已完成、已超时或已重新发起，请重新发送「绑定{label}」')
            return
        cfg = maiApi.config
        client_id = cfg.df_client_id if provider == ServiceName.DIVINGFISH else cfg.lx_client_id
        if client_id != session.client_id:
            pending_bindings.consume(key, provider, session)
            yield event.plain_result(f'{label}应用配置已变更，请重新发送「绑定{label}」')
            return

        if provider == ServiceName.LXNS:
            async for result in _complete_lxns_binding(event, code, key, session):
                yield result
            return

        try:
            await maiApi.redeem_divingfish_binding(player_key(event), code)
            pending_bindings.consume(key, provider, session)
            await userstore.update(player_key(event), service=ServiceName.DIVINGFISH)
            yield event.plain_result('授权完成！已绑定水鱼账号，数据源已切换为水鱼。')
        except DivingFishOAuthBindingExpiredError as exc:
            pending_bindings.consume(key, provider, session)
            yield event.plain_result(str(exc))
        except DivingFishOAuthError as exc:
            yield event.plain_result(str(exc))
        except Exception as exc:
            log.error(f'水鱼授权处理失败: {type(exc).__name__}')
            yield event.plain_result('水鱼授权处理失败，请稍后重试；如提示授权码已使用，请重新发送「绑定水鱼」')


async def _complete_lxns_binding(event: AstrMessageEvent, code: str, key, session):
    from ..libraries.maimaidx_lxns import LxnsAPI, LxnsError
    from ..libraries.maimaidx_user import ServiceName, userstore

    cfg = maiApi.config
    if not cfg.lx_client_id or not cfg.lx_client_secret:
        yield event.plain_result(LXNS_ERROR + '，无法完成 OAuth 绑定。')
        return

    qqid = player_key(event)
    try:
        api = LxnsAPI(qqid=qqid)
        token = await api.oauth_fetch_token(code)
        pending_bindings.consume(key, ServiceName.LXNS, session)
        api.access_token = token.access_token
        api.refresh_token = token.refresh_token
        player = await api.player_personal()
        await userstore.update(
            qqid,
            access_token=token.access_token,
            refresh_token=token.refresh_token,
            friend_code=player.friend_code,
            service=ServiceName.LXNS,
        )
        yield event.plain_result(
            f'授权完成！已绑定落雪账号「{player.name}」，数据源已切换为落雪。'
        )
    except LxnsError as e:
        yield event.plain_result(f'授权失败：{e}')
    except Exception as e:
        log.error(f'落雪授权失败: {type(e).__name__}')
        yield event.plain_result('落雪授权处理失败，请重新发送「绑定落雪」获取新的授权码后重试。')
