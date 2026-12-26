from astrbot.api.event import filter, AstrMessageEvent
from astrbot.core.star.filter.event_message_type import EventMessageType
from astrbot.api.star import Context, Star, register, StarTools
from astrbot.api import logger
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import asyncio
import re
import traceback
import json
from pathlib import Path
from contextlib import AsyncExitStack

from .libraries.maimaidx_platform import group_key, is_official, player_key, push_enabled
from . import Root, log, loga, plate_to_dx_version, platecn, _BOTNAME, __version__, init_static_dir
from .libraries.maimai_best_50 import ScoreBaseImage
from .libraries.maimaidx_api_data import maiApi
from .libraries.maimaidx_music import mai
from .command.mai_alias import sse_alias_server
from .command.mai_base import get_plain_message_text
from .command.permissions import bot_admin
from .libraries.maimaidx_resources import requires_resources
from .libraries.maimaidx_activity import ActivityLog, usage_logged
import sys

@register("astrbot_plugin_maimaidx", "ZhiheZier", "maimaiDX插件", __version__)
class MaimaiDXPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        from .libraries.maimaidx_plugin_config import load_plugin_config

        self._raw_plugin_config = config if config is not None else {}
        self.config = load_plugin_config(self._raw_plugin_config)
        from .libraries.maimaidx_nearcade import NearcadeClient

        self.nearcade = NearcadeClient(self.config)
        if self.nearcade.upload_enabled and not str(self.config.get('nearcade_api_token', '') or '').strip():
            logger.warning('已开启 nearcade 人数上传，但尚未配置 API Token；本地排卡仍正常可用')
        self.scheduler = AsyncIOScheduler()
        self.scheduler.start()
        self.alias_push_task = None
        self.update_notice_task = None
        self._group_settings_valid = False
        from .libraries.maimaidx_binding import pending_bindings

        pending_bindings.clear()
        
        # 将 static 读取路径指向持久化目录（重装不丢失资源）
        plugin_data_root = StarTools.get_data_dir("astrbot_plugin_maimaidx")
        init_static_dir(plugin_data_root)
        self.activity = ActivityLog(plugin_data_root / 'activity_log.json')
        from .libraries.maimaidx_resource_manager import ResourceManager

        self.resources = ResourceManager(plugin_data_root, self._reload_resources, self._rebuild_resource_tables,
                                         self._prepare_resource_install, on_phase=self.activity.resource_phase)
        if callable(getattr(context, 'register_web_api', None)):
            try:
                from .libraries.maimaidx_resource_web import ResourceWeb
                from .libraries.maimaidx_management import MaimaiManagement

                self.management = MaimaiManagement(self)
                self.resource_web = ResourceWeb(context, self.resources, self.management)
            except ImportError:
                log.warning('当前 AstrBot 不支持资源管理视图接口，请升级 AstrBot 或按 README 手动安装资源。')
        from .libraries.maimaidx_music import alias

        alias.reload()
        from .libraries.maimaidx_user import userstore

        userstore.reload()
        
        # 获取包模块引用（之后所有路径通过 pkg 动态获取）
        pkg_name = __name__.rsplit('.', 1)[0]
        pkg = sys.modules[pkg_name]
        self.pkg = pkg
        
        # 群组/排卡持久化文件（在持久化根目录下）
        self.data_file = plugin_data_root / "disabled_groups.json"
        self.arcade_switch_file = plugin_data_root / "enabled_arcade_groups.json"
        from .libraries.maimaidx_ranking import SongRankingStore

        self.song_ranking_store = SongRankingStore(plugin_data_root / 'song_ranking.json')
        from .libraries.maimaidx_sync import ScoreSync

        self.score_sync = ScoreSync(plugin_data_root, self.config)
        maiApi.config.official_sync_enabled = bool(self.config.get('official_sync_enabled', False))
        from .libraries.maimaidx_update_notice import UpdateNotifier

        self.update_notifier = UpdateNotifier(
            plugin_data_root / 'version.json', __version__, Root / 'CHANGELOG.md',
            official_groups=lambda: self.enabled_groups,
        )
        # 从旧位置（static/data）迁移到根目录
        for fname in ("disabled_groups.json", "enabled_arcade_groups.json"):
            old = pkg.data_dir / fname
            new = plugin_data_root / fname
            if old.exists() and not new.exists():
                old.rename(new)
                log.info(f'已将 {fname} 迁移至 {new}')
        
        # 群组启用状态（存储禁用的群组ID）
        self.disabled_groups = set()  # 禁用插件的群组ID集合
        self.enabled_groups = set()  # 明确开启舞萌功能的群组，供白名单模式使用
        self.arcade_enabled_groups = set()  # 启用排卡功能的群组ID集合（默认关闭）
        
        # 从插件配置中读取 bot 名称并设置到 __init__.py
        bot_name = self.config.get("bot_name", "Bot")
        enable_reply = bool(self.config.get("enable_reply", True))
        if pkg_name in sys.modules:
            setattr(pkg, '_BOTNAME', bot_name)
            setattr(pkg, 'BOTNAME', bot_name)
            setattr(pkg, '_ENABLE_REPLY', enable_reply)
            log.info(f'已设置 bot 名称: {bot_name}')
            log.info(f'引用回复（Reply）: {"开启" if enable_reply else "关闭"}')

        # 注入水鱼凭据并立即生效（不落盘）
        for _key in ('df_client_id', 'df_client_secret'):
            _val = str(self.config.get(_key, '') or '').strip()
            setattr(maiApi.config, _key, _val or None)

        # 注入布尔类配置（全部来自 AstrBot 插件配置，不再使用 static 的 config.json）
        maiApi.config.maimaidxproberproxy = bool(self.config.get('maimaidxproberproxy', False))
        maiApi.config.maimaidxaliasproxy = bool(self.config.get('maimaidxaliasproxy', False))
        maiApi.config.maimaidxaliaspush = bool(self.config.get('maimaidxaliaspush', True))
        maiApi.config.maimaidxaliaswhitelist = bool(self.config.get('maimaidxaliaswhitelist', False))
        maiApi.config.saveinmem = bool(self.config.get('saveinmem', True))
        maiApi.config.assets_online = bool(self.config.get('assets_online', True))

        # 注入落雪（lxns）相关配置
        for _key in ('lxns_dev_token', 'lx_client_id', 'lx_client_secret', 'lx_redirect_uri'):
            _val = str(self.config.get(_key, '') or '').strip()
            if _val:
                setattr(maiApi.config, _key, _val)
        if maiApi.config.lxns_dev_token:
            log.info('已配置落雪开发者 Token')
        if maiApi.config.lx_client_id and maiApi.config.lx_client_secret:
            log.info('已配置落雪 OAuth 应用')
            redirect_uri = str(maiApi.config.lx_redirect_uri or '')
            if redirect_uri.startswith('https://maimai.lxns.net/oauth/authorize?'):
                log.warning(
                    'lx_redirect_uri 填写了完整的落雪授权链接，插件将自动提取其中的回调地址；'
                    '建议将该配置改为 urn:ietf:wg:oauth:2.0:oob'
                )
        if maiApi.divingfish_oauth_configured:
            log.info('已配置水鱼 OAuth 应用')
        else:
            if maiApi.config.df_client_id or maiApi.config.df_client_secret:
                log.warning(
                    '水鱼 OAuth 配置不完整，需要同时填写 df_client_id 与 df_client_secret'
                )
            log.warning('水鱼未配置 OAuth 应用，仅公开 B50 查询可用；请配置 df_client_id 与 df_client_secret。')
        
        # 从 astrbot 配置文件中获取管理员ID列表
        # 根据文档：https://docs.astrbot.app/dev/star/plugin.html
        # 使用 context.get_config() 获取配置，字段名为 admins_id
        bot_config = context.get_config()
        admins = bot_config.get("admins_id", [])
        # 确保所有ID都是字符串格式
        self.superusers = [str(admin) for admin in admins] if admins else []
        
        if self.superusers:
            log.info(f'从 astrbot 配置中获取到管理员ID列表: {self.superusers}')
        else:
            log.warning('未找到任何管理员ID，某些需要管理员权限的命令可能无法使用')

    async def initialize(self):
        """插件初始化，加载数据并设置定时任务"""
        try:
            activity = getattr(self, 'activity', None)
            if activity is not None:
                await activity.load()
            # 加载禁用群组列表
            self._load_disabled_groups()
            self._load_arcade_enabled_groups()
            
            # 设置配置
            self._setup_configuration()
            
            await self.resources.refresh()
            # Data networking and optional image files must not block the resource page.
            try:
                await self._load_maimai_data()
            except Exception:
                log.warning('曲库暂未就绪，资源管理页仍可使用，可稍后更新数据。')
            
            # 加载机厅数据
            await self._load_arcade_data()
            
            # 加载图片到内存（如果配置了）
            await self._reload_resources()
            
            # 执行初始检查
            self._perform_initial_checks()
            
            # 设置定时任务
            self._setup_schedulers()
            
            log.info('maimaiDX插件初始化完成')
            log.info('命令注册完成，等待用户输入...')
            self._start_update_notice()
        except Exception as e:
            log.error(f'插件初始化失败: {e}')
            log.error(traceback.format_exc())
            log.warning('初始化失败，但继续加载插件，部分功能可能不可用')

    async def terminate(self):
        """停止插件创建的后台任务。"""
        resources = getattr(self, 'resources', None)
        if resources is not None:
            await resources.shutdown()
        management = getattr(self, 'management', None)
        if management is not None:
            await management.extra.shutdown()
        if self.update_notice_task and not self.update_notice_task.done():
            self.update_notice_task.cancel()
            try:
                await self.update_notice_task
            except asyncio.CancelledError:
                pass
        if self.alias_push_task and not self.alias_push_task.done():
            self.alias_push_task.cancel()
            try:
                await self.alias_push_task
            except asyncio.CancelledError:
                pass
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        activity = getattr(self, 'activity', None)
        if activity is not None:
            await activity.shutdown()

    def _start_update_notice(self):
        if not self.config.get('update_notice', True) or not self._group_settings_valid:
            return
        if not push_enabled(self.context):
            return
        if self.update_notice_task is None or self.update_notice_task.done():
            self.update_notice_task = asyncio.create_task(
                self.update_notifier.run(self.context, self._is_update_notice_group_enabled),
            )

    @filter.on_astrbot_loaded()
    async def update_notice_on_startup(self):
        self._start_update_notice()

    @filter.on_platform_loaded()
    async def update_notice_on_platform(self):
        self._start_update_notice()
        self._start_alias_push()

    def _load_disabled_groups(self):
        """加载禁用群组列表"""
        try:
            if self.data_file.exists():
                with open(self.data_file, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                settings = {}
                for key in ('disabled_groups', 'enabled_groups'):
                    groups = data.get(key, [])
                    if not isinstance(groups, list):
                        raise ValueError(f'{key} 必须为列表')
                    if any(not isinstance(group, (str, int)) or isinstance(group, bool)
                           for group in groups if group is not None):
                        raise ValueError(f'{key} 内必须为群号')
                    settings[key] = {str(group) for group in groups if group is not None}
                self.disabled_groups = settings['disabled_groups']
                self.enabled_groups = settings['enabled_groups']
                log.info(f'已加载禁用群组列表，共 {len(self.disabled_groups)} 个群组')
            else:
                log.info('禁用群组列表文件不存在，创建新文件')
                self._save_disabled_groups()
            self._group_settings_valid = True
        except Exception as e:
            log.error(f'加载禁用群组列表失败: {e}')
            self.disabled_groups = set()
            self.enabled_groups = set()
            self._group_settings_valid = False
    
    def _save_disabled_groups(self):
        """保存禁用群组列表"""
        try:
            data = {'disabled_groups': sorted(self.disabled_groups),
                    'enabled_groups': sorted(getattr(self, 'enabled_groups', set()))}
            with open(self.data_file, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            log.info('禁用群组列表已保存')
        except Exception as e:
            log.error(f'保存禁用群组列表失败: {e}')
    
    def _is_group_enabled(self, group_id: str) -> bool:
        """检查群组是否启用插件"""
        group_id = str(group_id)
        if group_id in self.disabled_groups:
            return False
        if getattr(self, 'config', {}).get('maimaidxwhitelist', False):
            return group_id in getattr(self, 'enabled_groups', set())
        return True

    def _is_update_notice_group_enabled(self, group_id: str) -> bool:
        """检查群组是否明确开启舞萌功能并可接收更新通知。"""
        group_id = str(group_id)
        return (
            group_id in getattr(self, 'enabled_groups', set())
            and group_id not in self.disabled_groups
        )

    def _load_arcade_enabled_groups(self):
        """加载已开启排卡功能的群组；文件不存在时默认全部关闭。"""
        try:
            if not self.arcade_switch_file.exists():
                self._save_arcade_enabled_groups()
                return
            with open(self.arcade_switch_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
            self.arcade_enabled_groups = {
                str(group_id)
                for group_id in data.get('enabled_groups', [])
                if group_id is not None
            }
            loga.info(
                f'已加载排卡启用群组列表，共 '
                f'{len(self.arcade_enabled_groups)} 个群组'
            )
        except Exception as e:
            loga.error(f'加载排卡启用群组列表失败: {e}')
            self.arcade_enabled_groups = set()

    def _save_arcade_enabled_groups(self):
        """保存已开启排卡功能的群组。"""
        try:
            with open(self.arcade_switch_file, 'w', encoding='utf-8') as f:
                json.dump(
                    {'enabled_groups': sorted(self.arcade_enabled_groups)},
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
        except Exception as e:
            loga.error(f'保存排卡启用群组列表失败: {e}')

    def _is_arcade_enabled(self, group_id: str) -> bool:
        """检查指定群组是否启用排卡功能。"""
        return str(group_id) in self.arcade_enabled_groups
    
    def _setup_configuration(self):
        """处理配置相关的初始化"""
        if maiApi.config.maimaidxproberproxy:
            log.info('正在使用代理服务器访问水鱼查分器')
        if maiApi.config.maimaidxaliasproxy:
            log.info('正在使用代理服务器访问别名服务器')
        maiApi.load_token_proxy()
        
        self._start_alias_push()

    def _start_alias_push(self):
        if not maiApi.config.maimaidxaliaspush or not push_enabled(self.context):
            return
        if not self.alias_push_task or self.alias_push_task.done():
            self.alias_push_task = asyncio.create_task(
                sse_alias_server(self.context, getattr(self, 'resources', None), self)
            )

    async def _load_maimai_data(self):
        """负责加载所有maimai相关数据（歌曲、别名等）"""
        try:
            log.info('正在获取maimai所有曲目信息')
            await mai.get_songs()
            log.info(f'歌曲数据获取完成，数量: {len(mai.total_list) if hasattr(mai, "total_list") and mai.total_list else 0}')
            
            log.info('正在获取maimai牌子数据')
            await mai.get_plate_json()
            log.info('牌子数据获取完成')
            
            log.info('正在获取maimai所有曲目别名信息')
            await mai.get_music_alias()
            log.info(f'别名数据获取完成，数量: {len(mai.total_alias_list) if hasattr(mai, "total_alias_list") and mai.total_alias_list else 0}')
            
            log.info('正在初始化猜歌数据')
            mai.guess()
            log.info('猜歌数据初始化完成')
            
            log.info('maimai数据获取完成')
        except Exception as e:
            log.error(f'加载maimai数据失败: {e}')
            log.error(traceback.format_exc())
            raise

    async def _load_arcade_data(self):
        """加载机厅数据"""
        try:
            from .libraries.maimaidx_arcade import arcade
            loga.info('正在获取maimai所有机厅信息')
            await arcade.getArcade()
            loga.info('maimai机厅数据获取完成')
        except ImportError:
            loga.warning('机厅功能未迁移，跳过机厅数据初始化')
        except Exception as e:
            loga.error(f'机厅数据初始化失败: {e}')

    def _load_images_to_memory(self):
        """如果配置了，将图片加载到内存中"""
        if hasattr(self, 'resources') and not self.resources.ready:
            log.warning('绘图资源尚未就绪，请在插件详情的「舞萌管理 → 资源」页安装资源包。')
            return
        if maiApi.config.saveinmem:
            ScoreBaseImage._load_image()
            log.info('已将图片保存在内存中')

    async def _prepare_resource_install(self):
        await asyncio.to_thread(self._release_resource_images)

    @staticmethod
    def _release_resource_images():
        closed = set()

        def close(image):
            if image is not None and id(image) not in closed:
                image.close()
                closed.add(id(image))

        for name in ('_diff', '_rise'):
            for image in getattr(ScoreBaseImage, name):
                close(image)
            setattr(ScoreBaseImage, name, [])
        for image in ScoreBaseImage._themed_images.values():
            close(image)
        ScoreBaseImage._themed_images.clear()
        for name in ('title_bg', 'title_lengthen_bg', 'design_bg', 'aurora_bg', 'shines_bg',
                     'pattern_bg', 'rainbow_bg', 'rainbow_bottom_bg'):
            image = getattr(ScoreBaseImage, name)
            close(image)
            setattr(ScoreBaseImage, name, None)

    async def _reload_resources(self):
        await self.resources.refresh()
        await self._prepare_resource_install()
        try:
            await asyncio.to_thread(self._load_images_to_memory)
        except (OSError, ValueError):
            self.resources.inventory['ready'] = False
            log.warning('部分绘图资源无法加载，请在资源管理页检查或重新安装资源。')

    async def _rebuild_resource_tables(self):
        if not getattr(mai, 'total_list', None):
            raise ValueError('music catalogue not ready')
        from .libraries.maimaidx_update_table import update_plate_table, update_rating_table

        async def generate():
            for update in (update_rating_table, update_plate_table):
                result = await update()
                if isinstance(result, str) and ('失败' in result or '错误' in result):
                    raise ValueError('table generation failed')
        await asyncio.to_thread(lambda: asyncio.run(generate()))

    def _perform_initial_checks(self):
        """执行对目录和数据的初始检查"""
        # 检查定数表文件夹
        if not self.pkg.ratingdir.exists() or not any(self.pkg.ratingdir.iterdir()):
            log.warning(
                '注意！注意！检测到定数表文件夹为空！'
                '可能导致「定数表」「完成表」指令无法使用，'
                '请及时私聊BOT使用指令「更新定数表」进行生成。'
            )
        
        # 检查完成表文件夹
        if not self.pkg.platedir.exists():
            log.warning(
                '注意！注意！未检测到完成表文件夹 plate_table，'
                '请及时私聊BOT使用指令「更新完成表」进行生成。'
            )
        else:
            plate_list = [name for name in list(plate_to_dx_version.keys())[1:]]
            platedir_list = [f.name.split('.')[0] for f in self.pkg.platedir.iterdir()]
            cn_list = [name for name in list(platecn.keys())]
            notin = set(plate_list) - set(platedir_list) - set(cn_list)
            if notin:
                anyname = '，'.join(notin)
                log.warning(
                    f'注意！注意！未检测到牌子文件夹中的牌子：{anyname}，'
                    '可能导致这些牌子的「完成表」指令无法使用，'
                    '请及时私聊BOT使用指令「更新完成表」进行生成。'
                )
        
        # 检查数据是否加载成功
        try:
            if hasattr(mai, 'total_list') and mai.total_list:
                log.info(f'歌曲数据数量: {len(mai.total_list)}')
            else:
                log.error('歌曲数据未加载！')
            if hasattr(mai, 'total_alias_list') and mai.total_alias_list:
                log.info(f'别名数据数量: {len(mai.total_alias_list)}')
            else:
                log.warning('别名数据未加载')
        except Exception as e:
            log.warning(f'检查数据状态时出错: {e}')
            log.error(traceback.format_exc())

    def _setup_schedulers(self):
        """专门用于设置所有 apscheduler 定时任务"""
        # 设置定时任务：每天凌晨4点更新数据
        self.scheduler.add_job(
            self._daily_update,
            trigger=CronTrigger(hour=4),
            name="maimai_daily_update",
            misfire_grace_time=300
        )
        
        # 添加机厅数据每日更新定时任务（每天凌晨3点）
        try:
            from .libraries.maimaidx_arcade import arcade
            self.scheduler.add_job(
                self._arcade_daily_update,
                trigger=CronTrigger(hour=3),
                name="arcade_daily_update",
                misfire_grace_time=300
            )
        except ImportError:
            # 机厅功能未迁移，跳过定时任务设置
            pass

    async def _daily_update(self):
        """定时任务：每日完整更新曲库、别名、牌子及猜歌数据。"""
        try:
            await mai.update()
            log.info('maimaiDX数据更新完毕')
        except Exception as e:
            log.error(f'定时更新数据失败: {e}')
    
    async def _arcade_daily_update(self):
        """每天凌晨3点刷新机厅资料并清零本地人数，不上传云端。"""
        from .libraries.maimaidx_arcade import arcade
        try:
            await arcade.getArcade()
            loga.info('maimai机厅数据更新完成')
        except Exception as e:
            loga.error(f'机厅数据更新失败: {e}')

        stores = [('本地机厅', getattr(arcade, 'total', None))]
        nearcade = getattr(self, 'nearcade', None)
        if nearcade and nearcade.uses_cloud_catalog:
            try:
                stores.append(('nearcade本地缓存', nearcade.catalog))
            except Exception as e:
                loga.error(f'nearcade本地缓存读取失败，未清零: {e}')
        for name, records in stores:
            if records is None:
                continue
            try:
                async with AsyncExitStack() as stack:
                    if nearcade:
                        for shop_id in sorted({record.id for record in records}):
                            await stack.enter_async_context(nearcade.lock_for(shop_id))
                    if await records.reset_local_attendance():
                        loga.info(f'{name}人数每日清零完成')
                    else:
                        loga.error(f'{name}人数清零保存失败，已恢复原人数')
            except Exception as e:
                loga.error(f'{name}人数每日清零失败: {e}')

    # 注册命令处理函数
    # 群组开关命令（管理员专用）
    @filter.regex(r'^/?(开启|关闭)舞萌功能$')
    @usage_logged
    async def toggle_maimai_feature(self, event: AstrMessageEvent):
        """开启/关闭舞萌功能（管理员专用）"""
        # 检查是否为管理员
        if not bot_admin(event, self.superusers):
            yield event.plain_result('仅允许管理员执行此操作')
            return
        
        # 检查是否在群聊中
        group_id = group_key(event)
        if not group_id:
            yield event.plain_result('此命令仅在群聊中可用')
            return
        
        gid = str(group_id)
        message_str = get_plain_message_text(event).strip().removeprefix('/')
        
        if message_str == '开启舞萌功能':
            was_enabled = self._is_group_enabled(gid)
            self.enabled_groups.add(gid)
            self.disabled_groups.discard(gid)
            self._save_disabled_groups()
            if not was_enabled:
                yield event.plain_result(f'已开启本群的舞萌功能')
            else:
                yield event.plain_result('本群舞萌功能已经是开启状态')
        elif message_str == '关闭舞萌功能':
            was_enabled = self._is_group_enabled(gid)
            self.enabled_groups.discard(gid)
            self.disabled_groups.add(gid)
            self._save_disabled_groups()
            if was_enabled:
                yield event.plain_result(f'已关闭本群的舞萌功能')
            else:
                yield event.plain_result('本群舞萌功能已经是关闭状态')
    
    # 基础命令
    @filter.command("更新maimai数据")
    @usage_logged
    async def update_data(self, event: AstrMessageEvent):
        """更新maimai数据"""
        from .command.mai_base import update_data_handler
        async for result in update_data_handler(event, self.superusers):
            yield result

    @filter.regex(r'^/?(?i:帮助maimaidx|helpmaimaidx)$')
    @usage_logged
    @requires_resources
    async def maimaidxhelp(self, event: AstrMessageEvent):
        """帮助maimaiDX"""
        # 检查群组是否启用
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        
        from .command.mai_base import legacy_help_handler
        async for result in legacy_help_handler(event):
            yield result

    @filter.regex(r'^/?查看[ \t]*(?i:openid)$')
    @usage_logged
    async def maimai_identity(self, event: AstrMessageEvent):
        """QQ 官方机器人管理标识"""
        if not is_official(event):
            return
        group = group_key(event)
        admin = bot_admin(event, self.superusers)
        if group and not admin and not self._is_group_enabled(group):
            return
        message = f'玩家 OpenID：{event.get_sender_id()}'
        if group and admin:
            message += f'\n群 OpenID：{event.message_obj.group_id}'
        yield event.plain_result(message)

    @filter.regex(r'^/?(?i:maihelp)$')
    @usage_logged
    @requires_resources
    async def maihelp(self, event: AstrMessageEvent):
        """代码生成的完整帮助图"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import maimaidxhelp_handler
        async for result in maimaidxhelp_handler(event):
            yield result

    @filter.regex(r'^/?(项目地址maimaiDX|项目地址maimaidx)$')
    @usage_logged
    async def maimaidxrepo(self, event: AstrMessageEvent):
        """项目地址"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import maimaidxrepo_handler
        async for result in maimaidxrepo_handler(event):
            yield result

    @filter.regex(r'^/?(今日mai|今日舞萌|今日运势)$')
    @usage_logged
    @requires_resources
    async def mai_today(self, event: AstrMessageEvent):
        """今日运势"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import mai_today_handler
        async for result in mai_today_handler(event):
            yield result

    @filter.regex(r'.*mai.*什么(.+)?')
    @usage_logged
    @requires_resources
    async def mai_what(self, event: AstrMessageEvent):
        """mai什么"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import mai_what_handler
        async for result in mai_what_handler(event):
            yield result

    @filter.regex(r'^/?[来随给]个((?:dx|sd|标准))?([绿黄红紫白]?)([0-9]+\+?)$')
    @usage_logged
    @requires_resources
    async def random_song(self, event: AstrMessageEvent):
        """随机歌曲"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import random_song_handler
        async for result in random_song_handler(event):
            yield result

    @filter.regex(r'^/?(查看排名|查看排行)$')
    @usage_logged
    @requires_resources
    async def rating_ranking(self, event: AstrMessageEvent):
        """查看排名"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import rating_ranking_handler
        async for result in rating_ranking_handler(event):
            yield result

    @filter.regex(r'^/?(我的排名)$')
    @usage_logged
    async def my_rating_ranking(self, event: AstrMessageEvent):
        """我的排名"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import my_rating_ranking_handler
        async for result in my_rating_ranking_handler(event):
            yield result

    @filter.regex(r'^/?(?:加入排行榜|退出排行榜)$')
    @usage_logged
    async def ranking_membership(self, event: AstrMessageEvent):
        """加入或退出当前群的单曲排行榜。"""
        group_id = group_key(event)
        if (group_id and not self._is_group_enabled(str(group_id))
                and get_plain_message_text(event).removeprefix('/').strip() != '退出排行榜'):
            return
        from .command.mai_ranking import ranking_membership_handler
        async for result in ranking_membership_handler(event, self.song_ranking_store):
            yield result

    @filter.regex(r'^/?(?i:wmrk).*$')
    @usage_logged
    @requires_resources
    async def song_ranking(self, event: AstrMessageEvent):
        """wmrk 歌曲 [难度]。"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_ranking import song_ranking_handler
        async for result in song_ranking_handler(event, self.song_ranking_store):
            yield result

    # 数据源 / 主题 / 查分器绑定命令
    @filter.regex(r'^/?数据源(\s+.*)?$')
    @usage_logged
    async def data_source(self, event: AstrMessageEvent):
        """数据源 切换查分器"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import source_handler
        async for result in source_handler(event):
            yield result

    @filter.regex(r'^/?(?i:主题|theme)(\s+.*)?$')
    @usage_logged
    async def theme(self, event: AstrMessageEvent):
        """主题 切换成绩图主题"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import theme_handler
        async for result in theme_handler(event):
            yield result

    @filter.regex(r'^/?(绑定落雪|绑定lx|绑定lxns|lxbind)$')
    @usage_logged
    async def bind_lxns(self, event: AstrMessageEvent):
        """绑定落雪 引导 OAuth 授权"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import bind_lxns_handler
        async for result in bind_lxns_handler(event):
            yield result

    @filter.regex(r'^/?(绑定水鱼|绑定df|dfbind)$')
    @usage_logged
    async def bind_divingfish(self, event: AstrMessageEvent):
        """绑定水鱼 引导确认码回填授权"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import bind_divingfish_handler
        async for result in bind_divingfish_handler(event):
            yield result

    @filter.regex(r'^/?(?i:水鱼授权码|落雪授权码|授权码|code)\s+.+$')
    @usage_logged
    async def auth_code(self, event: AstrMessageEvent):
        """授权码 按待绑定查分器完成 OAuth 绑定"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_base import authcode_handler
        async for result in authcode_handler(event):
            yield result

    # 成绩查询命令
    @filter.regex(r'^/?(?:同步成绩|更新成绩|导|更新(?i:b50)|更新乐曲数据)(?:\s+.*)?$|^/?(?:重传成绩|取消成绩更新|删除PC数据)$')
    @usage_logged
    async def sync_official_scores(self, event: AstrMessageEvent):
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_sync import sync_command_handler
        async for result in sync_command_handler(event, self.score_sync):
            yield result

    @filter.event_message_type(EventMessageType.ALL)
    @usage_logged
    async def official_score_input(self, event: AstrMessageEvent):
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        if not self.score_sync.waiting(event):
            return
        text = get_plain_message_text(event)
        from .libraries.maimaidx_sync_input import SYNC_COMMAND, credential_images, credential_text
        if SYNC_COMMAND.fullmatch(text):
            return
        if not (text.startswith('SGWCMAID') or credential_text(text) or credential_images(event)):
            return
        from .command.mai_sync import sync_input_handler
        async for result in sync_input_handler(event, self.score_sync, text, require_pending=True):
            yield result

    @filter.regex(r'^/?(?i:pc50)$')
    @usage_logged
    @requires_resources
    async def pc50(self, event: AstrMessageEvent):
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_sync import pc_handler
        async for result in pc_handler(event, self.score_sync):
            yield result

    @filter.regex(r'^/?(b50|B50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def best50(self, event: AstrMessageEvent):
        """b50/B50 命令"""
        # 检查群组是否启用
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        
        from .command.mai_score import best50_handler
        async for result in best50_handler(event):
            yield result

    @filter.regex(r'^/?(?i:全曲b50|allb50|ab50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def all_songs_best50(self, event: AstrMessageEvent):
        """全曲b50/allb50/ab50：不分新旧曲查询 Rating 最高的 50 项。"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import best50_handler
        async for result in best50_handler(event, all_songs=True):
            yield result

    @filter.regex(r'^/?(?:含金量分析|含金量)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def gold_analysis(self, event: AstrMessageEvent):
        """含金量分析：分析当前 B50 的拟合定数与官方定数差值"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import gold_analysis_handler
        async for result in gold_analysis_handler(event):
            yield result

    @filter.regex(r'^/?(?:水分分析|含水量分析|含水量)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def water_analysis(self, event: AstrMessageEvent):
        """水分分析：分析当前 B50 的官方定数与拟合定数差值"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import water_analysis_handler
        async for result in water_analysis_handler(event):
            yield result

    @filter.regex(r'^/?(?i:ap50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def ap50(self, event: AstrMessageEvent):
        """ap50 命令（全 AP 成绩）"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import best50_handler
        async for result in best50_handler(event, all_perfect=True):
            yield result

    @filter.regex(r'^/?([一二三四五])星(?i:b50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def dx_star_best50(self, event: AstrMessageEvent):
        """一星b50～五星b50：查询 DX SCORE 至少对应星级的 Best 50"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        star_map = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5}
        match = re.match(
            r'^/?([一二三四五])星(?i:b50)', get_plain_message_text(event)
        )
        if not match:
            return
        from .command.mai_score import best50_handler
        async for result in best50_handler(
            event, min_dx_star=star_map[match.group(1)]
        ):
            yield result

    @filter.regex(r'^/?(?i:拟合b50|f50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def fitted_best50(self, event: AstrMessageEvent):
        """拟合b50/f50：按谱面拟合定数重算 Rating 后生成 Best 50"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import best50_handler
        async for result in best50_handler(event, fitted=True):
            yield result

    @filter.regex(r'^/?(?i:ap\+50|理论b50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def ap_plus50(self, event: AstrMessageEvent):
        """ap+50/理论b50：查询玩家实际 AP+ Best 50"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import best50_handler
        async for result in best50_handler(event, all_perfect_plus=True):
            yield result

    @filter.regex(r'^/?(?i:越级b50|越级50|a50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def under_s_best50(self, event: AstrMessageEvent):
        """越级50/a50：查询达成率低于 97% 的 Best 50"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import best50_handler
        async for result in best50_handler(event, achievement_mode='under_s'):
            yield result

    @filter.regex(r'^/?(?i:寸b50|寸50|c50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def near_best50(self, event: AstrMessageEvent):
        """寸50/c50：查询略低于 SSS 或 SSS+ 的 Best 50"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import best50_handler
        async for result in best50_handler(event, achievement_mode='near'):
            yield result

    @filter.regex(r'^/?(?i:锁血b50|锁血50|s50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def lock_best50(self, event: AstrMessageEvent):
        """锁血50/s50：查询略高于 SSS 或 SSS+ 的 Best 50"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import best50_handler
        async for result in best50_handler(event, achievement_mode='lock'):
            yield result

    @filter.regex(r'^/?([白紫红黄绿])谱(?i:b50)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def difficulty_best50(self, event: AstrMessageEvent):
        """白/紫/红/黄/绿谱 b50：按谱面难度筛选 Best 50"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        match = re.match(
            r'^/?([白紫红黄绿])谱(?i:b50)',
            get_plain_message_text(event),
        )
        if not match:
            return
        difficulty_map = {'绿': 0, '黄': 1, '红': 2, '紫': 3, '白': 4}
        from .command.mai_score import best50_handler
        async for result in best50_handler(
            event,
            difficulty_index=difficulty_map[match.group(1)],
        ):
            yield result

    @filter.regex(r'^/?(minfo|Minfo|MINFO|info|Info|INFO)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def minfo(self, event: AstrMessageEvent):
        """minfo/info 命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import minfo_handler
        async for result in minfo_handler(event):
            yield result

    @filter.regex(r'^/?(ginfo|Ginfo|GINFO)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def ginfo(self, event: AstrMessageEvent):
        """ginfo 命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import ginfo_handler
        async for result in ginfo_handler(event):
            yield result

    @filter.regex(r'^/?容错计算\s*(.*)$')
    @usage_logged
    @requires_resources
    async def tolerance(self, event: AstrMessageEvent):
        """查询指定谱面各判定的达成率损失表。"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_tolerance import tolerance_handler
        async for result in tolerance_handler(event):
            yield result

    @filter.regex(r'^/?分数线\s*(.*)$')
    @usage_logged
    @requires_resources
    async def score(self, event: AstrMessageEvent):
        """分数线命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import score_handler
        async for result in score_handler(event):
            yield result

    @filter.regex(r'^/?([0-9]*\.?[0-9]+)的([0-9]*\.?[0-9]+)是多少分$')
    @usage_logged
    @requires_resources
    async def calculate_score(self, event: AstrMessageEvent):
        """计算分数命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_score import mai_score_calculate_handler
        async for result in mai_score_calculate_handler(event):
            yield result

    # 搜索命令
    @filter.regex(r'^/?(查歌|search)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def search_music(self, event: AstrMessageEvent):
        """查歌/search 命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_search import search_music_handler
        async for result in search_music_handler(event):
            yield result

    @filter.regex(r'^/?(定数查歌|search base)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def search_base(self, event: AstrMessageEvent):
        """定数查歌命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_search import search_base_handler
        async for result in search_base_handler(event):
            yield result

    @filter.regex(r'^/?(bpm查歌|search bpm)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def search_bpm(self, event: AstrMessageEvent):
        """bpm查歌命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_search import search_bpm_handler
        async for result in search_bpm_handler(event):
            yield result

    @filter.regex(r'^/?(曲师查歌|search artist)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def search_artist(self, event: AstrMessageEvent):
        """曲师查歌命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_search import search_artist_handler
        async for result in search_artist_handler(event):
            yield result

    @filter.regex(r'^/?(谱师查歌|search charter)\s*(.*)$')
    @usage_logged
    @requires_resources
    async def search_charter(self, event: AstrMessageEvent):
        """谱师查歌命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_search import search_charter_handler
        async for result in search_charter_handler(event):
            yield result

    @filter.regex(r'^/?(.+?)(是什么歌|是啥歌)$')
    @usage_logged
    @requires_resources
    async def search_alias_song(self, event: AstrMessageEvent):
        """是什么歌/是啥歌命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_search import search_alias_song_handler
        async for result in search_alias_song_handler(event):
            yield result

    @filter.regex(r'^/?id\s?([0-9]+)$')
    @usage_logged
    @requires_resources
    async def query_chart(self, event: AstrMessageEvent):
        """id 命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_search import query_chart_handler
        async for result in query_chart_handler(event):
            yield result

    # 猜歌命令
    @filter.regex(r'^/?猜歌$')
    @usage_logged
    @requires_resources
    async def guess_music(self, event: AstrMessageEvent):
        """猜歌命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_guess import guess_music_handler
        async for result in guess_music_handler(event, getattr(self, 'resources', None)):
            yield result

    @filter.regex(r'^/?猜曲绘$')
    @usage_logged
    @requires_resources
    async def guess_pic(self, event: AstrMessageEvent):
        """猜曲绘命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_guess import guess_pic_handler
        async for result in guess_pic_handler(event, getattr(self, 'resources', None)):
            yield result

    @filter.regex(r'^/?重置猜歌$')
    @usage_logged
    async def reset_guess(self, event: AstrMessageEvent):
        """重置猜歌命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_guess import reset_guess_handler
        async for result in reset_guess_handler(event, self.superusers):
            yield result

    @filter.regex(r'^/?(开启|关闭)mai猜歌$')
    @usage_logged
    async def guess_on_off(self, event: AstrMessageEvent):
        """开启/关闭mai猜歌命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_guess import guess_on_off_handler
        async for result in guess_on_off_handler(event, self.superusers):
            yield result

    @filter.event_message_type(EventMessageType.GROUP_MESSAGE)
    @usage_logged
    async def guess_music_solve(self, event: AstrMessageEvent):
        """猜歌答案监听（监听所有群消息）"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_guess import guess_music_solve_handler
        async for result in guess_music_solve_handler(event, getattr(self, 'resources', None)):
            yield result

    # 定数表/完成表命令
    @filter.command("更新定数表")
    @usage_logged
    @requires_resources
    async def update_table(self, event: AstrMessageEvent):
        """更新定数表命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import update_table_handler
        async for result in update_table_handler(event, self.superusers):
            yield result

    @filter.command("更新完成表")
    @usage_logged
    @requires_resources
    async def update_plate(self, event: AstrMessageEvent):
        """更新完成表命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import update_plate_handler
        async for result in update_plate_handler(event, self.superusers):
            yield result

    @filter.regex(r'^/?(?!更新)(.+?)定数表$')
    @usage_logged
    @requires_resources
    async def rating_table(self, event: AstrMessageEvent):
        """定数表命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import rating_table_handler
        async for result in rating_table_handler(event):
            yield result

    @filter.regex(r'^/?(?!更新)(.+?)完成表(?:\s*[12])?(?:\s+.+)?\s*$')
    @usage_logged
    @requires_resources
    async def table_pfm(self, event: AstrMessageEvent):
        """完成表命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import table_pfm_handler
        async for result in table_pfm_handler(event):
            yield result

    @filter.regex(r'^/?牌子条件$')
    @usage_logged
    @requires_resources
    async def plate_condition(self, event: AstrMessageEvent):
        """牌子条件 说明图"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import plate_condition_handler
        async for result in plate_condition_handler(event):
            yield result

    @filter.regex(r'^/?我要在?([0-9]+\+?)?[上加\+]([0-9]+)?分\s?(.+)?$')
    @usage_logged
    @requires_resources
    async def rise_score(self, event: AstrMessageEvent):
        """我要在x+上x分命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import rise_score_handler
        async for result in rise_score_handler(event):
            yield result

    @filter.regex(r'^/?([真超檄橙暁晓桃櫻樱紫菫堇白雪輝辉舞霸熊華华爽煌星宙祭祝双宴镜鏡彩丸廻])([極极将舞神者]舞?)进度.*$')
    @usage_logged
    @requires_resources
    async def plate_process(self, event: AstrMessageEvent):
        """牌子进度命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import plate_process_handler
        async for result in plate_process_handler(event):
            yield result

    @filter.regex(r'^/?([0-9]+\+?)\s?([abcdsfxp\+]+)\s?([\u4e00-\u9fa5]+)?进度\s?([0-9]+)?\s?(.+)?$')
    @usage_logged
    @requires_resources
    async def level_process(self, event: AstrMessageEvent):
        """等级进度命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import level_process_handler
        async for result in level_process_handler(event):
            yield result

    @filter.regex(r'^/?([0-9]+\.?[0-9]?\+?)分数列表\s?([0-9]+)?\s?(.+)?$')
    @usage_logged
    @requires_resources
    async def level_achievement_list(self, event: AstrMessageEvent):
        """分数列表命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_table import level_achievement_list_handler
        async for result in level_achievement_list_handler(event):
            yield result

    # 别名相关命令
    @filter.command("更新别名库")
    @usage_logged
    async def update_alias(self, event: AstrMessageEvent):
        """更新别名库命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import update_alias_handler
        async for result in update_alias_handler(event, self.superusers):
            yield result

    @filter.regex(r'^/?(全局开启别名推送|全局关闭别名推送)$')
    @usage_logged
    async def alias_switch_on_off(self, event: AstrMessageEvent):
        """全局开启/关闭别名推送命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import alias_switch_on_off_handler
        async for result in alias_switch_on_off_handler(event, self.superusers):
            yield result

    @filter.regex(r'^/?(添加本地别名|添加本地别称)\s+(.+)$')
    @usage_logged
    async def alias_local_apply(self, event: AstrMessageEvent):
        """添加本地别名命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import alias_local_apply_handler
        async for result in alias_local_apply_handler(event):
            yield result

    @filter.regex(r'^/?(删除本地别名|删除本地别称)\s+(.+)$')
    @usage_logged
    async def alias_local_delete(self, event: AstrMessageEvent):
        """删除本地别名命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import alias_local_delete_handler
        async for result in alias_local_delete_handler(event):
            yield result

    @filter.regex(r'^/?(添加别名|增加别名|增添别名|添加别称)\s+(.+)$')
    @usage_logged
    async def alias_apply(self, event: AstrMessageEvent):
        """添加别名命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import alias_apply_handler
        async for result in alias_apply_handler(event):
            yield result

    @filter.regex(r'^/?(同意别名|同意别称)\s+(.+)$')
    @usage_logged
    async def alias_agree(self, event: AstrMessageEvent):
        """同意别名命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import alias_agree_handler
        async for result in alias_agree_handler(event):
            yield result

    @filter.regex(r'^/?(当前投票|当前别名投票|当前别称投票)\s*([0-9]+)?$')
    @usage_logged
    @requires_resources
    async def alias_status(self, event: AstrMessageEvent):
        """当前投票命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import alias_status_handler
        async for result in alias_status_handler(event):
            yield result

    @filter.regex(r'^/?(开启|关闭)(别名推送|别称推送)$')
    @usage_logged
    async def alias_switch(self, event: AstrMessageEvent):
        """别名推送开关命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import alias_switch_handler
        async for result in alias_switch_handler(event):
            yield result

    @filter.regex(r'^/?(id)?\s?(.+)\s?有什么别[名称]$')
    @usage_logged
    async def alias_song(self, event: AstrMessageEvent):
        """有什么别名命令"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_alias import alias_song_handler
        async for result in alias_song_handler(event):
            yield result

    # 机厅相关命令
    @filter.event_message_type(EventMessageType.ALL)
    @usage_logged
    async def nearby_arcades(self, event: AstrMessageEvent):
        """开启位置查询后，直接响应 QQ 位置卡。"""
        if event.get_platform_name() != 'aiocqhttp' or not self.nearcade.location_enabled:
            return
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_nearcade import nearby_arcades_handler

        async for result in nearby_arcades_handler(event, self.nearcade):
            yield result

    @filter.regex(r'^/?(开启|关闭)(?:机厅)?排卡$')
    @usage_logged
    async def toggle_arcade(self, event: AstrMessageEvent):
        """按群开启/关闭机厅排卡功能。"""
        group_id = group_key(event)
        if not group_id:
            yield event.plain_result('开启/关闭排卡功能仅在群聊中可用')
            return

        from .command.mai_arcade import is_admin

        if not bot_admin(event, self.superusers) and not await is_admin(event):
            yield event.plain_result('仅允许群管理员或管理员开关排卡功能')
            return

        gid = str(group_id)
        action = get_plain_message_text(event).lstrip('/')
        if action.startswith('关闭'):
            if gid not in self.arcade_enabled_groups:
                yield event.plain_result('本群排卡功能已经是关闭状态')
                return
            self.arcade_enabled_groups.remove(gid)
            self._save_arcade_enabled_groups()
            yield event.plain_result('已关闭本群排卡功能')
            return

        if gid in self.arcade_enabled_groups:
            yield event.plain_result('本群排卡功能已经是开启状态')
            return
        self.arcade_enabled_groups.add(gid)
        self._save_arcade_enabled_groups()
        yield event.plain_result('已开启本群排卡功能')

    @filter.regex(r'^/?排卡帮助$')
    @usage_logged
    async def dx_arcade_help(self, event: AstrMessageEvent):
        """排卡帮助"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import dx_arcade_help_handler
        async for result in dx_arcade_help_handler(event, getattr(self, 'resources', None)):
            yield result

    def _arcade_catalog_options(self):
        nearcade = getattr(self, 'nearcade', None)
        return {'nearcade': nearcade} if nearcade and nearcade.uses_cloud_catalog else {}

    @filter.regex(r'^/?(添加机厅|新增机厅)\s+(.+)$')
    @usage_logged
    async def add_arcade(self, event: AstrMessageEvent):
        """添加机厅"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import add_arcade_handler
        async for result in add_arcade_handler(event, self.superusers, **self._arcade_catalog_options()):
            yield result

    @filter.regex(r'^/?(删除机厅|移除机厅)\s+(.+)$')
    @usage_logged
    async def delete_arcade(self, event: AstrMessageEvent):
        """删除机厅"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import delete_arcade_handler
        async for result in delete_arcade_handler(event, self.superusers, **self._arcade_catalog_options()):
            yield result

    @filter.regex(r'^/?(添加机厅别名|删除机厅别名)\s+(.+)$')
    @usage_logged
    async def arcade_alias(self, event: AstrMessageEvent):
        """添加/删除机厅别名"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import arcade_alias_handler
        async for result in arcade_alias_handler(event, **self._arcade_catalog_options()):
            yield result

    @filter.regex(r'^/?(添加群机厅别名|删除群机厅别名)\s+(.+)$')
    @usage_logged
    async def group_arcade_alias(self, event: AstrMessageEvent):
        """添加/删除仅在当前群生效的机厅别名。"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import group_arcade_alias_handler

        async for result in group_arcade_alias_handler(event, self.superusers, **self._arcade_catalog_options()):
            yield result

    @filter.regex(r'^/?(修改机厅|编辑机厅)\s+(.+)$')
    @usage_logged
    async def modify_arcade(self, event: AstrMessageEvent):
        """修改机厅"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import modify_arcade_handler
        async for result in modify_arcade_handler(event, self.superusers, **self._arcade_catalog_options()):
            yield result

    @filter.regex(r'^/?(订阅机厅|取消订阅机厅|取消订阅)\s(.+)$')
    @usage_logged
    async def subscribe_arcade(self, event: AstrMessageEvent):
        """订阅/取消订阅机厅"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import subscribe_arcade_handler
        async for result in subscribe_arcade_handler(event, self.superusers, **self._arcade_catalog_options()):
            yield result

    @filter.regex(r'^/?(查看订阅|查看订阅机厅)$')
    @usage_logged
    async def check_subscribe(self, event: AstrMessageEvent):
        """查看订阅"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import check_subscribe_handler
        async for result in check_subscribe_handler(event, **self._arcade_catalog_options()):
            yield result

    @filter.regex(r'^/?(查找机厅|查询机厅|机厅查找|机厅查询|搜素机厅|机厅搜素)\s+(.+)$')
    @usage_logged
    async def search_arcade(self, event: AstrMessageEvent):
        """查找机厅"""
        group_id = group_key(event)
        if group_id and not self._is_group_enabled(str(group_id)):
            return
        from .command.mai_arcade import search_arcade_handler
        options = self._arcade_catalog_options()
        if getattr(self, 'resources', None) is not None:
            options['resources'] = self.resources
        async for result in search_arcade_handler(event, **options):
            yield result

    @filter.regex(r'^(?!\s*/?\s*(?:设置|设定|＝|=|增加|添加|加|＋|\+|减少|降低|减|－|-)\s*(?:-?[0-9]+|＋|\+|－|-)\s*(?:人|卡)?\s*$)/?(?:(.+?)?\s?(设置|设定|＝|=|增加|添加|加|＋|\+|减少|降低|减|－|-)\s?(-?[0-9]+|＋|\+|－|-)(人|卡)?|.+?\s*[0-9]+\s*(?:人|卡)?)$')
    @usage_logged
    async def arcade_person(self, event: AstrMessageEvent):
        """操作排卡人数"""
        group_id = group_key(event)
        if not group_id:
            return
        if (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import arcade_person_handler
        async for result in arcade_person_handler(event, self.nearcade):
            yield result

    @filter.regex(r'^/?(机厅几人|jtj)$')
    @usage_logged
    async def arcade_query_multiple(self, event: AstrMessageEvent):
        """机厅几人"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import arcade_query_multiple_handler
        async for result in arcade_query_multiple_handler(event, self.nearcade):
            yield result

    @filter.regex(r'^(?!/?(?:机厅(?:几人|几|jr|j)|jtj)$)/?(.+?)(有多少人|有几人|有几卡|多少人|多少卡|几人|几卡|有几|几|jr|j)$')
    @usage_logged
    async def arcade_query_person(self, event: AstrMessageEvent):
        """有多少人/有几人/有几卡"""
        group_id = group_key(event)
        if group_id and (
            not self._is_group_enabled(str(group_id))
            or not self._is_arcade_enabled(str(group_id))
        ):
            return
        from .command.mai_arcade import arcade_query_person_handler
        async for result in arcade_query_person_handler(event, self.nearcade):
            yield result
