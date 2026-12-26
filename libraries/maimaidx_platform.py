"""QQ adapter boundaries. Keep the original numeric OneBot keys unchanged."""

import hashlib
import re


OFFICIAL = frozenset({'qq_official', 'qq_official_webhook'})
PUSH_PLATFORMS = OFFICIAL | {'aiocqhttp'}
OPENID = re.compile(r'[a-zA-Z0-9_-]{1,128}')
_SCOPED = rf'[0-9a-f]{{16}}_{OPENID.pattern}'
# Old hashes remain recognizable in history, but are never assigned to new users.
_USER = re.compile(rf'qu_(?:{_SCOPED}|[0-9a-f]{{32}})')
_GROUP = re.compile(rf'qg_{_SCOPED}')


class PublicQQ(int):
    """An explicit numeric lookup from QQ Open Platform, never an OAuth owner."""


def is_official(event):
    return getattr(event, 'get_platform_name', lambda: '')() in OFFICIAL


def official_player(value):
    return isinstance(value, str) and bool(_USER.fullmatch(value))


def official_group(value):
    return isinstance(value, str) and bool(_GROUP.fullmatch(value))


def namespace(platform_id):
    if not platform_id:
        raise ValueError('QQ 官方机器人缺少平台实例 ID')
    return hashlib.sha256(str(platform_id).encode()).hexdigest()[:16]


def scoped_openid(platform_id, value, *, group=False):
    if not isinstance(value, str) or not OPENID.fullmatch(value):
        raise ValueError('QQ 官方 OpenID 无效')
    prefix = 'qg' if group else 'qu'
    return f'{prefix}_{namespace(platform_id)}_{value}'


def official_bot_key(platform_id):
    return 'qb_' + namespace(platform_id)


def official_sender_name(event):
    """Use only the sender's own display fields, never a mention or an openid."""
    sender = str(event.get_sender_id() or '')
    if not sender:
        return ''
    candidates = [getattr(event, 'get_sender_name', lambda: '')()]
    # botpy's GroupMessage._User can discard everything except member_openid.
    raw = getattr(event.message_obj, 'raw_message', None)
    data = raw if isinstance(raw, dict) else getattr(raw, 'raw_data', None)
    author = data.get('author') if isinstance(data, dict) else None
    if isinstance(author, dict) and author.get('member_openid') == sender:
        candidates.extend(author.get(key) for key in ('username', 'nickname'))
    for value in candidates:
        if not isinstance(value, str):
            continue
        name = value.strip()
        if (name and name.isprintable() and name not in (sender, 'N/A', '未命名玩家')
                and not official_player(name) and not re.fullmatch(r'[0-9A-Fa-f]{32}', name)):
            return name
    return ''


def player_key(event):
    sender = event.get_sender_id()
    if not is_official(event):
        return sender
    return scoped_openid(event.get_platform_id(), sender)


def identity(event):
    # QQ official self_id can change between mentioned and unmentioned messages.
    platform = getattr(event, 'get_platform_id', lambda: '')()
    bot = 'qq_official' if is_official(event) else getattr(event, 'get_self_id', lambda: '')()
    return str(platform), str(bot), str(player_key(event))


def group_key(event):
    group = event.message_obj.group_id
    if not group or not is_official(event):
        return group
    return scoped_openid(event.get_platform_id(), group, group=True)


def subscription_id(key):
    return key if official_group(key) else int(key)


def official_target(platform_id, key):
    """Resolve a stored group only for the adapter that received its openid."""
    prefix = f'qg_{namespace(platform_id)}_'
    if official_group(key) and key.startswith(prefix):
        return key[len(prefix):]
    return None


def push_enabled(context):
    """An enabled adapter can still be connecting during plugin initialization."""
    manager = context.platform_manager
    return any(p.meta().name in PUSH_PLATFORMS for p in manager.platform_insts) or any(
        config.get('enable') and config.get('type') in PUSH_PLATFORMS
        for config in getattr(manager, 'platforms_config', ())
    )
