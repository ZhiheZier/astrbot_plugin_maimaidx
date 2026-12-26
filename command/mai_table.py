import re
from re import Match

import astrbot.api.message_components as Comp

from astrbot.api.event import AstrMessageEvent

from .. import CB_SYNC_MAP, comboRank, combo_rank, levelList, log, platecn, scoreRank, syncRank, is_reply_enabled
from ..command.mai_base import (
    convert_message_segment_to_chain,
    get_plain_message_text,
    parse_page_player_args,
    parse_player_target,
)
from ..libraries.maimaidx_music_info import (
    draw_plate_table,
    draw_rating,
    draw_rating_table,
)
from ..libraries.maimaidx_player_score import (
    level_achievement_list_data,
    level_process_data,
    player_plate_data,
    rise_score_data,
)
from ..libraries.maimaidx_update_table import update_plate_table, update_rating_table
from ..libraries.maimaidx_platform import is_official
from .permissions import bot_admin


PLATE_TABLE_PATTERN = re.compile(
    r'^([真超檄橙暁晓桃櫻樱紫菫堇白雪輝辉熊華华爽煌舞霸宙星祭祝双宴镜鏡彩丸廻])'
    r'([極极将舞神者]舞?)$'
)
TABLE_REQUEST_PATTERN = re.compile(r'^/?(.+?)完成表\s*([12])?$')
PLATE_PROGRESS_PATTERN = re.compile(
    r'^/?([真超檄橙暁晓桃櫻樱紫菫堇白雪輝辉舞霸熊華华爽煌星宙祭祝双宴镜鏡彩丸廻])'
    r'([極极将舞神者]舞?)进度(.*)$'
)


def parse_table_request(message: str):
    """拆分完成表命令主体和位于命令末尾的可选页码。"""
    match = TABLE_REQUEST_PATTERN.fullmatch(message.strip())
    if not match:
        return None
    args, page = match.groups()
    return args.strip(), int(page) if page else None


def parse_plate_table_args(args: str, page=None):
    """解析版本牌完成表参数，页码仅用于舞系和霸者。"""
    match = PLATE_TABLE_PATTERN.fullmatch(args)
    if not match:
        return None
    version, plan = match.groups()
    version = platecn.get(version, version)
    if version not in ['舞', '霸'] and page is not None:
        return None
    return version, plan, page or 1


def parse_table_player_request(message: str):
    match = re.fullmatch(r'/?(.+?)完成表\s*([12])?(?:\s+(.+))?', message.strip())
    if not match:
        return None
    args, page, player = match.groups()
    return args.strip(), int(page) if page else None, player or ''


def parse_plate_progress_request(message: str):
    """解析牌子进度指令，兼容“进度”和“进度表”后缀。"""
    match = PLATE_PROGRESS_PATTERN.fullmatch(message.strip())
    if not match:
        return None
    version, plan, trailing = match.groups()
    if trailing == '表':
        username = ''
    elif trailing.startswith('表') and len(trailing) > 1 and trailing[1].isspace():
        username = trailing[1:].strip()
    else:
        username = trailing.strip()
    return version, plan, username


async def update_table_handler(event: AstrMessageEvent, superusers: list = None):
    """更新定数表命令处理"""
    if (superusers or is_official(event)) and not bot_admin(event, superusers):
        yield event.plain_result('仅允许管理员执行此操作')
        return
    
    result = await update_rating_table()
    chain = convert_message_segment_to_chain(result)
    yield event.chain_result(chain)


async def update_plate_handler(event: AstrMessageEvent, superusers: list = None):
    """更新完成表命令处理"""
    if (superusers or is_official(event)) and not bot_admin(event, superusers):
        yield event.plain_result('仅允许管理员执行此操作')
        return
    
    result = await update_plate_table()
    chain = convert_message_segment_to_chain(result)
    yield event.chain_result(chain)


async def rating_table_handler(event: AstrMessageEvent):
    """定数表命令处理"""
    from .. import ratingdir
    
    message_str = get_plain_message_text(event)
    # 移除后缀
    args = message_str.replace('定数表', '').strip()
    
    if args in levelList[:6]:
        yield event.plain_result('只支持查询lv7-15的定数表')
        return
    elif args in levelList[6:]:
        path = ratingdir / f'{args}.png'
        pic = draw_rating(args, path)
        chain = convert_message_segment_to_chain(pic)
        if is_reply_enabled():
            chain.insert(0, Comp.Reply(id=event.message_obj.message_id))
        yield event.chain_result(chain)
    else:
        yield event.plain_result('无法识别的定数')


async def table_pfm_handler(event: AstrMessageEvent):
    """完成表命令处理"""
    message_str = get_plain_message_text(event)
    request = parse_table_player_request(message_str)
    if request is None:
        yield event.plain_result('无法识别的表格')
        return
    args, page, player = request
    qqid, username = parse_player_target(event, player)
    
    rating = re.fullmatch(r'([0-9]+\+?)\s*(app|fcp|fsdp|fsd|(?:ap|fc|fs|fdx|s{1,3})\+?)?', args, re.IGNORECASE)
    plate = parse_plate_table_args(args, page)
    
    if rating:
        if page is not None:
            yield event.plain_result('只有「舞」系和「霸者」完成表支持分页')
            return
        ra = rating.group(1)
        target = (rating.group(2) or '').lower()
        target = {'app': 'ap+', 'fcp': 'fc+', 'fsd': 'fdx', 'fsdp': 'fdx+'}.get(target, target)
        plan = CB_SYNC_MAP.get(target)
        if args in levelList[:5]:
            yield event.plain_result('只支持查询lv6-15的完成表')
            return
        elif ra in levelList[5:]:
            pic = await draw_rating_table(qqid, ra, bool(plan), username=username or None, plan=plan)
            chain = convert_message_segment_to_chain(pic)
            if is_reply_enabled():
                chain.insert(0, Comp.Reply(id=event.message_obj.message_id))
            yield event.chain_result(chain)
            return
        else:
            yield event.plain_result('无法识别的表格')
            return
    elif plate:
        ver, plan, page = plate
        if f'{ver}{plan}' == '真将':
            yield event.plain_result('真系没有真将哦')
            return
        pic = await draw_plate_table(qqid, ver, plan, page, username=username or None)
        chain = convert_message_segment_to_chain(pic)
        if is_reply_enabled():
            chain.insert(0, Comp.Reply(id=event.message_obj.message_id))
        yield event.chain_result(chain)
        return
    else:
        yield event.plain_result('无法识别的表格')


async def plate_condition_handler(event: AstrMessageEvent):
    """牌子条件 指令：发送牌子完成条件说明图"""
    from .. import maimaidir

    path = maimaidir / 'table_condition.jpg'
    if not path.exists():
        yield event.plain_result('未找到「牌子条件」说明图（table_condition.jpg），请更新静态资源')
        return
    chain = [Comp.Image.fromFileSystem(str(path))]
    if is_reply_enabled():
        chain.insert(0, Comp.Reply(id=event.message_obj.message_id))
    yield event.chain_result(chain)


async def rise_score_handler(event: AstrMessageEvent):
    """我要在x+上x分命令处理"""
    message_str = get_plain_message_text(event).removeprefix('/')
    
    # 匹配正则表达式
    match = re.match(r'^我要在?([0-9]+\+?)?[上加\+]([0-9]+)?分\s?(.+)?', message_str)
    username = None
    score = 0
    
    if not match:
        rating = None
        score = None
    else:
        rating = match.group(1)
        if match.group(2):
            score = int(match.group(2))
    
    if rating and rating not in levelList:
        yield event.plain_result('无此等级')
        return
    
    if match and match.group(3):
        username = match.group(3).strip()
    qqid, username = parse_player_target(event, username or '')
        
    data = await rise_score_data(qqid, username, rating, score)
    chain = convert_message_segment_to_chain(data)
    if is_reply_enabled():
        chain.insert(0, Comp.Reply(id=event.message_obj.message_id))
    yield event.chain_result(chain)
    

async def plate_process_handler(event: AstrMessageEvent):
    """牌子进度命令处理"""
    message_str = get_plain_message_text(event)
    
    request = parse_plate_progress_request(message_str)
    if request is None:
        return  # 不匹配则不处理
    ver, plan, username = request
    
    if f'{ver}{plan}' == '真将':
        yield event.plain_result('真系没有真将哦')
        return
    
    qqid, username = parse_player_target(event, username)

    data = await player_plate_data(qqid, username, ver, plan)
    chain = convert_message_segment_to_chain(data)
    if is_reply_enabled():
        chain.insert(0, Comp.Reply(id=event.message_obj.message_id))
    yield event.chain_result(chain)


async def level_process_handler(event: AstrMessageEvent):
    """等级进度命令处理"""
    message_str = get_plain_message_text(event).removeprefix('/')
    
    # 匹配正则表达式
    match = re.fullmatch(r'([0-9]+\+?)\s?([abcdsfxp\+]+)\s?([\u4e00-\u9fa5]+)?进度(.*)', message_str)
    if not match:
        return  # 不匹配则不处理
    
    level = match.group(1)
    plan = match.group(2)
    category = match.group(3)
    page, player = parse_page_player_args(match.group(4))
    
    if level not in levelList:
        yield event.plain_result('无此等级')
        return
    
    if plan.lower() not in scoreRank + comboRank + syncRank:
        yield event.plain_result('无此评价等级')
        return
    
    if levelList.index(level) < 11 or (plan.lower() in scoreRank and scoreRank.index(plan.lower()) < 8):
        yield event.plain_result('兄啊，有点志向好不好')
        return
    
    if category:
        if category in ['已完成', '未完成', '未开始', '未游玩']:
            _c = {
                '已完成': 'completed',
                '未完成': 'unfinished',
                '未开始': 'notstarted',
                '未游玩': 'notstarted'
            }
            category = _c[category]
        else:
            yield event.plain_result(f'无法指定查询「{category}」')
            return
    else:
        category = 'default'
    
    qqid, username = parse_player_target(event, player)

    data = await level_process_data(qqid, username, level, plan, category, int(page) if page else 1)
    chain = convert_message_segment_to_chain(data)
    if is_reply_enabled():
        chain.insert(0, Comp.Reply(id=event.message_obj.message_id))
    yield event.chain_result(chain)
    
    
async def level_achievement_list_handler(event: AstrMessageEvent):
    """分数列表命令处理"""
    message_str = get_plain_message_text(event).removeprefix('/')
    
    # 匹配正则表达式
    match = re.fullmatch(r'([0-9]+\.?[0-9]?\+?)分数列表(.*)', message_str)
    if not match:
        return  # 不匹配则不处理
    
    rating = match.group(1)
    page, player = parse_page_player_args(match.group(2))
    
    try:
        if '.' in rating:
            rating = round(float(rating), 1)
        elif rating not in levelList:
            yield event.plain_result('无此等级')
            return
    except ValueError:
        if rating not in levelList:
            yield event.plain_result('无此等级')
            return

    qqid, username = parse_player_target(event, player)

    data = await level_achievement_list_data(qqid, username, rating, int(page) if page else 1)
    chain = convert_message_segment_to_chain(data)
    if is_reply_enabled():
        chain.insert(0, Comp.Reply(id=event.message_obj.message_id))
    yield event.chain_result(chain)
