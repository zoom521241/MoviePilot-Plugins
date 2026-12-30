"""
115网盘订阅追更插件
结合MoviePilot订阅功能，自动搜索115网盘资源并转存缺失剧集
"""
import datetime
import time
from pathlib import Path
from threading import Lock, Thread
from typing import Optional, Any, List, Dict, Tuple

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import text

from app.core.config import settings, global_vars
from app.core.event import Event, eventmanager
from app.db import SessionFactory
from app.db.subscribe_oper import SubscribeOper
from app.db.models.site import Site
from app.log import logger
from app.plugins import _PluginBase
from app.schemas.types import EventType, MediaType, NotificationType, SystemConfigKey

from .clients import PanSouClient, P115ClientManager, NullbrClient, HDHiveOpenAPIClient, HDHiveOpenAPIError, RDHubClient
from .handlers import SearchHandler, SyncHandler, SubscribeHandler, ApiHandler
from .ui import UIConfig
from .utils import download_so_file

lock = Lock()


class P115StrgmSub(_PluginBase):
    """115网盘订阅追更插件"""

    # 插件名称
    plugin_name = "115网盘订阅追更"
    # 插件描述
    plugin_desc = "结合MoviePilot订阅功能，自动搜索115网盘资源并转存缺失的电影和剧集。"
    # 插件图标
    plugin_icon = "https://raw.githubusercontent.com/jxxghp/MoviePilot-Plugins/main/icons/cloud.png"
    # 插件版本
    plugin_version = "1.5.29"
    # 插件作者
    plugin_author = "zoom521241"
    # 作者主页
    author_url = "https://github.com/zoom521241"
    # 插件配置项ID前缀
    plugin_config_prefix = "p115strgmsub_"
    plugin_order = 20
    auth_level = 1

    # 私有变量
    _scheduler: Optional[BackgroundScheduler] = None
    _toggle_scheduler: Optional[BackgroundScheduler] = None  # 用于延迟切换/窗口切换

    # 配置属性
    _enabled: bool = False
    _onlyonce: bool = False
    _cron: str = "30 2,10,18 * * *"
    _notify: bool = False

    _cookies: str = ""
    _pansou_enabled: bool = True
    _pansou_url: str = "https://so.252035.xyz"
    _pansou_username: str = ""
    _pansou_password: str = ""
    _pansou_auth_enabled: bool = False
    _pansou_channels: str = "QukanMovie"

    _save_path: str = "/我的接收/MoviePilot/TV"
    _movie_save_path: str = "/我的接收/MoviePilot/Movie"
    _only_115: bool = True
    # 订阅过滤模式："exclude" 排除模式（处理除勾选外的全部订阅）/ "include" 指定模式（仅处理勾选的订阅）
    _subscribe_filter_mode: str = "exclude"
    _exclude_subscribes: List[int] = []
    _include_subscribes: List[int] = []
    # 搜索源优先级（按列表顺序），为空时默认 Nullbr > HDHive > PanSou
    _search_source_order: List[str] = []

    _nullbr_enabled: bool = False
    _nullbr_appid: str = ""
    _nullbr_api_key: str = ""

    # RDhub（rdhub115.cc）：按 TMDB 查询 115 分享资源
    _rdhub_enabled: bool = False
    _rdhub_url: str = "https://www.rdhub115.cc"
    _rdhub_username: str = ""
    _rdhub_password: str = ""
    _rdhub_access_token: str = ""
    _rdhub_refresh_token: str = ""
    _rdhub_max_preview: int = 8
    # RDhub 每日签到
    _rdhub_checkin_enabled: bool = False
    _rdhub_checkin_time: str = "08:30"
    _rdhub_checkin_gamble: bool = False
    # RDhub 订阅同步（独立于搜索开关，仅同步电影）
    _rdhub_sub_sync_enabled: bool = False
    # 全局：整理时排除原盘/蓝光镜像
    _exclude_disc_images: bool = True
    # 插件独立 115 选片规则（默认：4K/1080p 均可、4K 优先，排除 ISO/原盘）
    _independent_filter_enabled: bool = True
    _independent_filter_allow_4k: bool = True
    _independent_filter_allow_1080p: bool = True

    _hdhive_enabled: bool = False
    _hdhive_username: str = ""
    _hdhive_password: str = ""
    _hdhive_cookie: str = ""
    _hdhive_auto_refresh: bool = False
    _hdhive_refresh_before: int = 86400
    _hdhive_query_mode: str = "api"
    # OpenAPI 应用凭证：应用 Secret 放 X-API-Key（沿用 hdhive_api_key 配置键）
    _hdhive_api_key: str = ""
    _hdhive_client_id: str = ""
    _hdhive_redirect_uri: str = ""
    # OAuth 用户授权（授权码为一次性输入，换取 Token 后自动清空）
    _hdhive_auth_code: str = ""
    _hdhive_access_token: str = ""
    _hdhive_refresh_token: str = ""
    _hdhive_token_expires_at: float = 0
    _hdhive_auto_unlock: bool = False
    _hdhive_max_unlock_points: int = 50
    _hdhive_max_points_per_sub: int = 20

    # 是否屏蔽系统订阅（True=已屏蔽系统订阅，False=已恢复系统订阅）
    _block_system_subscribe: bool = False

    _max_transfer_per_sync: int = 50
    _batch_size: int = 20
    _skip_other_season_dirs: bool = True

    # 窗口配置：站点/延迟/窗口期
    _unblock_site_ids: List[int] = []
    _unblock_site_names: List[str] = []
    _unblock_delay_minutes: int = 5          # -1 禁用触发条件1（并视为禁用窗口）
    _system_subscribe_window_hours: float = 1.0  # 0 禁用窗口

    # 运行时对象
    _pansou_client: Optional[PanSouClient] = None
    _p115_manager: Optional[P115ClientManager] = None
    _nullbr_client: Optional[NullbrClient] = None
    _hdhive_client: Optional[Any] = None
    _rdhub_client: Optional[Any] = None
    _checkin_scheduler: Optional[BackgroundScheduler] = None

    # 处理器
    _search_handler: Optional[SearchHandler] = None
    _subscribe_handler: Optional[SubscribeHandler] = None
    _sync_handler: Optional[SyncHandler] = None
    _api_handler: Optional[ApiHandler] = None

    _MIN_INTERVAL_HOURS: int = 8

    # ------------------ 调度器 ------------------

    def _ensure_toggle_scheduler(self):
        if not self._toggle_scheduler:
            self._toggle_scheduler = BackgroundScheduler(timezone=settings.TZ)
            self._toggle_scheduler.start()

    def _cancel_toggle_jobs(self):
        if not self._toggle_scheduler:
            return
        for job_id in ["p115_unblock_job", "p115_reblock_job"]:
            try:
                self._toggle_scheduler.remove_job(job_id)
            except Exception:
                pass

    # ------------------ cron间隔校验 ------------------

    @staticmethod
    def _cron_interval_ge_min_hours(cron_expr: str, min_hours: int) -> bool:
        cron_expr = (cron_expr or "").strip()
        if not cron_expr:
            return False
        try:
            tz = pytz.timezone(settings.TZ)
            trigger = CronTrigger.from_crontab(cron_expr, timezone=tz)
        except Exception:
            return False

        now = datetime.datetime.now(tz=pytz.timezone(settings.TZ))
        fire_times: List[datetime.datetime] = []
        prev = None
        current = now
        for _ in range(12):
            nxt = trigger.get_next_fire_time(prev, current)
            if not nxt:
                break
            fire_times.append(nxt)
            prev = nxt
            current = nxt + datetime.timedelta(seconds=1)

        if len(fire_times) < 2:
            return True

        min_delta = min(fire_times[i + 1] - fire_times[i] for i in range(len(fire_times) - 1))
        return min_delta >= datetime.timedelta(hours=min_hours)

    # ------------------ 站点解析 ------------------

    def _load_site_records(self) -> List[Dict[str, Any]]:
        with SessionFactory() as db:
            rows = db.execute(text("SELECT id, name, is_active FROM site")).fetchall()
        out = []
        for r in rows:
            out.append({"id": int(r[0]), "name": str(r[1]), "is_active": bool(r[2])})
        return out

    def _resolve_site_ids(self, ids: Optional[List[int]] = None, names: Optional[List[str]] = None) -> List[int]:
        ids = ids or []
        names = names or []

        site_records = self._load_site_records()
        by_name = {s["name"]: s for s in site_records}
        by_id = {s["id"]: s for s in site_records}

        final_ids: List[int] = []
        for sid in ids:
            if sid in by_id:
                final_ids.append(sid)
            else:
                logger.warning(f"站点ID不存在：id={sid}（将跳过）")

        for nm in names:
            rec = by_name.get(nm)
            if not rec:
                logger.warning(f"站点名称不存在：name={nm}（将跳过）")
                continue
            final_ids.append(int(rec["id"]))

        seen = set()
        uniq = []
        for x in final_ids:
            if x not in seen:
                seen.add(x)
                uniq.append(x)

        mapped = []
        for x in uniq:
            rec = by_id.get(x, {})
            mapped.append(f"{rec.get('name','?')}({x})")
        logger.info(f"订阅站点解析结果：ids={uniq} | 映射={mapped}")
        return uniq

    def _ensure_115_site_id(self, db=None) -> int:
        """
        确保 115网盘 站点存在并返回 ID
        :param db: 可选的数据库会话，若未传入则创建新会话
        """
        def _do_ensure(session):
            row = session.execute(text("SELECT id FROM site WHERE name=:n LIMIT 1"), {"n": "115网盘"}).fetchone()
            if row and row[0] is not None:
                site_id = int(row[0])
                # v1.5.5：补齐 domain，避免订阅资源匹配按域名过滤时因空域名失效
                result = session.execute(
                    text("UPDATE site SET domain=:d WHERE id=:i AND (domain IS NULL OR domain='')"),
                    {"d": self._SITE_115_DOMAIN, "i": site_id}
                )
                if getattr(result, "rowcount", 0):
                    session.commit()
                    logger.info(f"已补齐站点域名：115网盘(id={site_id}) domain={self._SITE_115_DOMAIN}")
                return site_id

            # existing = Site.get(session, -1)
            row_ex = session.execute(text("SELECT id FROM site WHERE id=:i"), {"i": -1}).fetchone()
            if not row_ex:
                session.execute(
                    text(
                        "INSERT INTO site (id, name, url, domain, is_active, limit_interval, limit_count, limit_seconds, timeout) "
                        "VALUES (:id, :name, :url, :domain, :is_active, :limit_interval ,:limit_count, :limit_seconds, :timeout)"
                    ),
                    {
                        "id": -1,
                        "name": "115网盘",
                        "url": "https://115.com",
                        "domain": self._SITE_115_DOMAIN,
                        "is_active": True,
                        "limit_interval": 10000000,
                        "limit_count": 1,
                        "limit_seconds": 10000000,
                        "timeout": 1
                    }
                )
                session.commit()
                logger.info("已插入站点记录：115网盘(id=-1)")
            return -1

        if db is not None:
            return _do_ensure(db)
        else:
            with SessionFactory() as new_db:
                return _do_ensure(new_db)

    def _is_subscribe_excluded(self, subscribe_id: int) -> bool:
        """
        按订阅过滤模式判断订阅是否不归本插件处理

        - exclude 排除模式：勾选的订阅被排除，其余全部处理
        - include 指定模式：仅处理勾选的订阅，其余全部排除
        """
        if self._subscribe_filter_mode == "include":
            return subscribe_id not in set(self._include_subscribes or [])
        return subscribe_id in set(self._exclude_subscribes or [])

    def _apply_sites_to_all_subscribes(self, site_ids: List[int], reason: str):
        """ 应用站点ID到所有订阅 """
        with SessionFactory() as db:
            # 复用 SubscribeOper 实例，避免循环中重复创建
            subscribe_oper = SubscribeOper(db=db)
            subs = subscribe_oper.list() or []
            updated = 0
            excluded = 0
            for s in subs:
                if self._is_subscribe_excluded(s.id):
                    excluded += 1
                    continue
                subscribe_oper.update(s.id, {"sites": site_ids})
                updated += 1
            db.commit()
        logger.info(f"{reason}：已更新 {updated} 个订阅（跳过 {excluded} 个排除订阅）")

    # ------------------ 禁用窗口判断 ------------------

    def _window_disabled(self) -> bool:
        # 站点空 / 窗口=0 / delay=-1 => 始终保持屏蔽，不安排任何进入已恢复状态任务
        if not self._unblock_site_names:
            return True
        if float(self._system_subscribe_window_hours or 0) <= 0:
            return True
        if int(self._unblock_delay_minutes) < 0:
            return True
        return False

    def _window_enabled(self) -> bool:
        return not self._window_disabled()

    # ------------------ 系统默认订阅站点（V3 RssSites）------------------

    # MoviePilot V3 get_sub_sites() 逻辑：订阅站点与系统默认订阅站点（RssSites）
    # 交集为空时，会回退为默认站点列表。若仅把订阅 sites 设为 [-1]（115网盘），
    # 而 RssSites 是真实站点，交集为空会导致屏蔽被完全绕过（搜索与站点资源缓存
    # 订阅匹配两条路径均失效）。因此屏蔽态必须把 -1 合并进 RssSites，
    # 使交集计算返回 [-1]，同时不影响被排除订阅使用自身/默认站点。

    _SITE_115_ID: int = -1
    _SITE_115_DOMAIN: str = "115.com"

    def _get_system_config_oper(self):
        """返回插件基类提供的系统配置操作对象（V3 单例），不可用时返回 None"""
        oper = getattr(self, "systemconfig", None)
        if oper is None:
            return None
        # 必须同时提供 get/set 才可用
        if not hasattr(oper, "get") or not hasattr(oper, "set"):
            return None
        return oper

    def _get_system_default_site_ids(self) -> Optional[List[int]]:
        """
        读取系统默认订阅站点（RssSites）。
        返回 None 表示当前环境不支持读取（保持原有行为）；返回 [] 表示配置为空。
        """
        oper = self._get_system_config_oper()
        if oper is None:
            return None
        try:
            value = oper.get(SystemConfigKey.RssSites)
        except Exception as e:
            logger.warning(f"读取系统默认订阅站点失败：{e}")
            return None
        if value is None:
            return []
        if isinstance(value, str):
            value = [x.strip() for x in value.split(",") if x.strip()]
        try:
            return [int(x) for x in value]
        except (TypeError, ValueError):
            logger.warning(f"系统默认订阅站点格式异常：{value!r}")
            return None

    def _set_system_default_site_ids(self, site_ids: List[int]) -> bool:
        """写入系统默认订阅站点（RssSites），成功返回 True"""
        oper = self._get_system_config_oper()
        if oper is None:
            return False
        try:
            oper.set(SystemConfigKey.RssSites, list(site_ids))
            return True
        except Exception as e:
            logger.warning(f"写入系统默认订阅站点失败：{e}")
            return False

    def _ensure_default_sites_include_115(self):
        """
        屏蔽态自愈：把 115网盘(-1) 合并进系统默认订阅站点。

        - RssSites 为空：交集回退不会发生（get_sub_sites 直接返回订阅 sites），
          不写入，避免影响被排除订阅的默认站点语义。
        - RssSites 非空且已含 -1：无操作。
        - RssSites 非空且不含 -1：合并 -1 到首位。
        """
        current = self._get_system_default_site_ids()
        if current is None:
            return
        if not current:
            logger.debug("已屏蔽系统订阅：系统默认订阅站点为空，无需合并115网盘")
            return
        if self._SITE_115_ID in current:
            return
        new_value = [self._SITE_115_ID] + [x for x in current if x != self._SITE_115_ID]
        if self._set_system_default_site_ids(new_value):
            logger.info(
                f"已屏蔽系统订阅：系统默认订阅站点已合并115网盘（{current} -> {new_value}），"
                f"防止订阅站点交集回退绕过屏蔽"
            )

    def _try_set_default_sites_for_unblocked(self, site_ids: List[int]):
        """
        已恢复系统订阅时：把系统默认订阅站点设置为窗口站点（同时移除 -1）。

        V3 优先写 RssSites；旧版本回退到历史键名探测（原 v1.5.4 行为）。
        """
        if site_ids and self._set_system_default_site_ids(site_ids):
            logger.info(f"已恢复系统订阅：已同步系统默认订阅站点（RssSites={site_ids}）")
            return

        # 兼容旧版本 MoviePilot：尝试历史键名（与 v1.5.4 保持一致）
        try:
            from app.db.systemconfig_oper import SystemConfigOper
        except Exception:
            return

        def _build_oper(db):
            try:
                return SystemConfigOper(db)
            except Exception:
                try:
                    return SystemConfigOper(db=db)
                except Exception:
                    return None

        candidate_keys = [
            "subscribe_sites",
            "subscribe_site_ids",
            "system_subscribe_sites",
            "system_subscribe_site_ids",
            "subscribe_sites_selected",
        ]

        with SessionFactory() as db:
            oper = _build_oper(db)
            if not oper:
                return
            get_fn = getattr(oper, "get", None) or getattr(oper, "get_by_key", None)
            set_fn = getattr(oper, "set", None) or getattr(oper, "set_by_key", None)
            if not get_fn or not set_fn:
                return

            for k in candidate_keys:
                try:
                    cur = get_fn(k)
                except Exception:
                    cur = None
                if cur is None:
                    continue
                try:
                    set_fn(k, site_ids)
                    logger.info(f"已恢复系统订阅：已尝试同步默认订阅站点 key={k} value={site_ids}")
                    break
                except Exception:
                    continue

    # ------------------ 两态切换（日志统一） ------------------

    def _enter_blocked(self, reason: str):
        """
        已屏蔽系统订阅：
        - 全量订阅 sites=仅115
        - V3：把 -1 合并进系统默认订阅站点（RssSites），防止 get_sub_sites
          交集回退为默认站点导致屏蔽被绕过（v1.5.5 修复）
        - 取消所有窗口任务
        """
        self._ensure_toggle_scheduler()
        self._cancel_toggle_jobs()
        self._init_subscribe_handler()

        self._subscribe_handler.set_blocked_sites_only_115()
        self._ensure_default_sites_include_115()
        self._block_system_subscribe = True
        self.__update_config()
        logger.info(f"已屏蔽系统订阅（仅115网盘）：{reason}")

    def _enter_unblocked(self, reason: str):
        """
        已恢复系统订阅：
        - 全量订阅 sites=UI站点
        - 尽力设置系统默认订阅站点=UI站点（若存在key）
        - 从进入时刻计窗口，到期切回屏蔽
        """
        if not self._window_enabled():
            self._block_system_subscribe = True
            self.__update_config()
            self._enter_blocked(reason=f"{reason}（窗口禁用）")
            return

        self._ensure_toggle_scheduler()
        self._cancel_toggle_jobs()
        self._init_subscribe_handler()

        site_ids = self._resolve_site_ids(ids=self._unblock_site_ids, names=self._unblock_site_names)
        if not site_ids:
            self._block_system_subscribe = True
            self.__update_config()
            self._enter_blocked(reason=f"{reason}（站点解析失败）")
            return

        self._apply_sites_to_all_subscribes(site_ids, reason="已恢复系统订阅：全量同步站点")
        self._try_set_default_sites_for_unblocked(site_ids)

        self._block_system_subscribe = False
        self.__update_config()
        logger.info(f"已恢复系统订阅：站点={self._unblock_site_names} 窗口期={self._system_subscribe_window_hours}h（{reason}）")

        self._schedule_reblock_after_window()

    def _schedule_reblock_after_window(self):
        hours = float(self._system_subscribe_window_hours or 0)
        if hours <= 0:
            return

        tz = pytz.timezone(settings.TZ)
        now = datetime.datetime.now(tz=tz)
        run_date = now + datetime.timedelta(hours=hours)

        self._toggle_scheduler.add_job(
            func=lambda: self._enter_blocked(reason="窗口到期"),
            trigger="date",
            run_date=run_date,
            id="p115_reblock_job",
            replace_existing=True
        )
        logger.info(f"已安排：{run_date} 切换为已屏蔽系统订阅（仅115网盘）")

    def _schedule_unblock_after_delay(self, base_time: datetime.datetime):
        delay = int(self._unblock_delay_minutes)
        if delay < 0:
            return
        if not self._window_enabled():
            return

        self._ensure_toggle_scheduler()
        self._cancel_toggle_jobs()

        tz = pytz.timezone(settings.TZ)
        base_time = base_time.astimezone(tz)
        run_date = base_time + datetime.timedelta(minutes=delay)

        self._toggle_scheduler.add_job(
            func=lambda: self._enter_unblocked(reason="触发条件1：最后一次任务"),
            trigger="date",
            run_date=run_date,
            id="p115_unblock_job",
            replace_existing=True
        )
        logger.info(f"已安排：{run_date} 切换为已恢复系统订阅（延迟={delay}min）")

    # ------------------ 触发条件1：最后一次任务判断 ------------------

    def _is_last_run_today(self, run_start: datetime.datetime) -> bool:
        """判断当前运行是否是今天的最后一次任务"""
        try:
            tz = pytz.timezone(settings.TZ)
            run_start = run_start.astimezone(tz)
            trigger = CronTrigger.from_crontab(self._cron, timezone=tz)
            nxt = trigger.get_next_fire_time(None, run_start + datetime.timedelta(seconds=1))
            if not nxt:
                logger.debug(f"判断最后一次任务：无下次触发时间，返回 False")
                return False
            is_last = nxt.date() != run_start.date()
            logger.debug(f"判断最后一次任务：当前={run_start.strftime('%Y-%m-%d %H:%M')}, 下次={nxt.strftime('%Y-%m-%d %H:%M')}, 是否最后一次={is_last}")
            return is_last
        except Exception as e:
            logger.warning(f"判断是否当天最后一次触发失败：{e}，按 23:00 兜底")
            return run_start.hour == 23 and run_start.minute == 00

    # ------------------ 事件兜底：SubscribeAdded 保留，SubscribeModified 禁用写入 ------------------

    def _get_subscribe_id_from_event(self, event: Event) -> Optional[int]:
        if not event or not event.event_data:
            return None
        data = event.event_data or {}
        subscribe_id = data.get("subscribe_id") or data.get("id")
        if not subscribe_id and isinstance(data.get("subscribe"), dict):
            subscribe_id = data["subscribe"].get("id")
        try:
            return int(subscribe_id) if subscribe_id is not None else None
        except Exception:
            return None

    @eventmanager.register(EventType.SubscribeAdded)
    def on_subscribe_added(self, event: Event):
        """
        保留：新订阅兜底
        - 已屏蔽系统订阅时：新订阅必拉回仅115
        - 已恢复系统订阅时：新订阅同步窗口站点（保持一致）
        """
        sid = self._get_subscribe_id_from_event(event)
        if not sid:
            return
        if self._is_subscribe_excluded(sid):
            logger.info(f"新增订阅不在本插件处理范围（订阅过滤模式：{self._subscribe_filter_mode}），跳过站点同步（subscribe_id={sid}）")
            return
        try:
            self._init_subscribe_handler()

            if self._block_system_subscribe:
                if hasattr(self._subscribe_handler, "set_sites_for_subscribe_only_115"):
                    self._subscribe_handler.set_sites_for_subscribe_only_115(sid)
                else:
                    # 兜底：使用统一的 db session
                    with SessionFactory() as db:
                        site_id_115 = self._ensure_115_site_id(db)
                        SubscribeOper(db=db).update(sid, {"sites": [site_id_115]})
                        db.commit()
                logger.info(f"已屏蔽系统订阅：新增订阅已拉回仅115（subscribe_id={sid}）")
            else:
                if self._window_enabled() and hasattr(self._subscribe_handler, "set_sites_for_subscribe_by_names"):
                    self._subscribe_handler.set_sites_for_subscribe_by_names(sid, self._unblock_site_names)
                    logger.info(f"已恢复系统订阅：新增订阅已同步窗口站点（subscribe_id={sid})")

        except Exception as e:
            logger.error(f"SubscribeAdded 兜底失败：{e}")

        # RDhub 平台订阅同步（仅电影，独立开关）
        try:
            self._sync_subscribe_to_rdhub_by_id(sid)
        except Exception as e:
            logger.warning(f"RDhub 订阅同步异常（subscribe_id={sid}）：{e}")

    @eventmanager.register(EventType.SubscribeDeleted)
    def on_subscribe_deleted(self, event: Event):
        """MP 取消订阅 → 取消 RDhub 平台订阅"""
        if not self._rdhub_sub_sync_enabled:
            return
        tmdb_id = self._extract_tmdb_from_event(event)
        if not tmdb_id:
            return
        self._cancel_rdhub_subscription(tmdb_id)

    @eventmanager.register(EventType.SubscribeComplete)
    def on_subscribe_complete(self, event: Event):
        """MP 订阅完成 → 取消 RDhub 平台订阅"""
        if not self._rdhub_sub_sync_enabled:
            return
        tmdb_id = self._extract_tmdb_from_event(event)
        if tmdb_id:
            self._cancel_rdhub_subscription(tmdb_id)

    @eventmanager.register(EventType.SubscribeModified)
    def on_subscribe_modified(self, event: Event):
        """
        禁用：不再对 subscribe.modified 做拉回写入
        目的：用户手动修改订阅站点时，不再被自动拉回仅115
        """
        sid = self._get_subscribe_id_from_event(event)
        if not sid:
            return
        if self._block_system_subscribe:
            logger.info(f"已屏蔽系统订阅：检测到订阅改动，按规则不自动拉回（subscribe_id={sid}）")
        return

    # ------------------ RDhub 订阅同步 ------------------

    @staticmethod
    def _extract_tmdb_from_event(event: Event) -> Optional[str]:
        """从事件快照里尽量取出 tmdb_id（订阅已删除时 DB 查不到，只能靠快照）"""
        if not event or not event.event_data:
            return None
        data = event.event_data or {}
        info = {}
        if isinstance(data, dict):
            info = data.get("subscribe_info") or data.get("old_subscribe_info") or {}
        if not isinstance(info, dict):
            info = {}
        for key in ("tmdbid", "tmdb_id", "media_id"):
            value = info.get(key)
            if value:
                return str(value)
        return None

    def _rdhub_ready(self) -> bool:
        client = self._rdhub_client
        return bool(self._rdhub_sub_sync_enabled and client and getattr(client, "is_ready", False))

    def _sync_subscribe_to_rdhub_by_id(self, subscribe_id: int) -> None:
        """按订阅 ID 同步单条（事件入口）"""
        if not self._rdhub_ready():
            return
        try:
            subscribe = SubscribeOper().get(subscribe_id)
        except Exception as e:
            logger.debug(f"读取订阅失败（id={subscribe_id}）：{e}")
            return
        if not subscribe:
            return
        self._sync_one_subscribe_to_rdhub(subscribe)

    def _sync_one_subscribe_to_rdhub(self, subscribe) -> bool:
        """
        同步单条订阅到 RDhub（仅电影）

        :return: True 表示已同步/已存在，False 表示失败或跳过
        """
        if not self._rdhub_ready():
            return False
        if getattr(subscribe, "type", "") != "电影":
            return False
        tmdb_id = str(getattr(subscribe, "media_id", "") or "").strip()
        name = getattr(subscribe, "name", "") or ""
        if not tmdb_id:
            logger.info(f"RDhub 订阅同步跳过：{name} 缺少 TMDB ID")
            return False
        client = self._rdhub_client
        try:
            for item in client.list_subscriptions():
                if str(item.get("tmdb_id")) == tmdb_id and (item.get("media_type") or "movie") == "movie":
                    logger.info(f"RDhub 已存在该订阅，跳过：{name} (TMDB {tmdb_id})")
                    return True
            data = client.subscribe_tmdb(tmdb_id, "movie", title=name)
            message = (data or {}).get("message") or ""
            if "already" in message.lower():
                logger.info(f"RDhub 已存在该订阅：{name} (TMDB {tmdb_id})")
                return True
            logger.info(f"RDhub 订阅同步成功：{name} (TMDB {tmdb_id}) → {message or 'ok'}")
            return True
        except Exception as e:
            logger.warning(f"RDhub 订阅同步失败：{name} (TMDB {tmdb_id}) - {e}")
            return False

    def _cancel_rdhub_subscription(self, tmdb_id) -> bool:
        """取消 RDhub 订阅（按 tmdb_id 找 resource_id）"""
        if not self._rdhub_ready():
            return False
        client = self._rdhub_client
        try:
            for item in client.list_subscriptions():
                if str(item.get("tmdb_id")) != str(tmdb_id):
                    continue
                resource_id = item.get("resource_id")
                if not resource_id:
                    continue
                client.unsubscribe(resource_id)
                logger.info(f"RDhub 订阅已取消：TMDB {tmdb_id}（resource_id={resource_id}）")
                return True
            logger.info(f"RDhub 无对应订阅，无需取消：TMDB {tmdb_id}")
            return True
        except Exception as e:
            logger.warning(f"RDhub 取消订阅失败：TMDB {tmdb_id} - {e}")
            return False

    def sync_rdhub_subscriptions(self) -> dict:
        """一次性全量同步：MP 电影订阅 → RDhub（差集，已存在的跳过）"""
        if not self._rdhub_sub_sync_enabled:
            return {"success": False, "message": "订阅同步开关未开启"}
        if not self._rdhub_ready():
            return {"success": False, "message": "RDhub 客户端未就绪（检查账号密码/开关）"}
        client = self._rdhub_client
        try:
            mp_subs = [
                s for s in (SubscribeOper().list() or [])
                if getattr(s, "type", "") == "电影" and getattr(s, "state", "") in ("R", "P", None)
            ]
        except Exception as e:
            return {"success": False, "message": f"读取 MP 订阅失败：{e}"}

        try:
            site_subs = client.list_subscriptions()
        except Exception as e:
            return {"success": False, "message": f"读取 RDhub 订阅失败：{e}"}

        existing = {
            str(item.get("tmdb_id"))
            for item in site_subs
            if (item.get("media_type") or "movie") == "movie"
        }
        added, skipped, failed = 0, 0, 0
        for sub in mp_subs:
            tmdb_id = str(getattr(sub, "media_id", "") or "").strip()
            if not tmdb_id:
                skipped += 1
                continue
            if tmdb_id in existing:
                skipped += 1
                continue
            if self._sync_one_subscribe_to_rdhub(sub):
                added += 1
                existing.add(tmdb_id)
            else:
                failed += 1
        summary = f"共 {len(mp_subs)} 条电影订阅：新增 {added}，已存在 {skipped}，失败 {failed}"
        logger.info(f"RDhub 订阅同步完成：{summary}")
        return {"success": True, "message": summary, "added": added, "skipped": skipped, "failed": failed}

    # ------------------ init_plugin ------------------

    def init_plugin(self, config: dict = None):
        self.stop_service()
        self._ensure_toggle_scheduler()
        download_so_file(Path(__file__).parent / "lib")

        if config:
            self._enabled = config.get("enabled", False)

            self._cron = (config.get("cron", self._cron) or "").strip()
            if self._cron:
                ok = self._cron_interval_ge_min_hours(self._cron, self._MIN_INTERVAL_HOURS)
                if not ok:
                    logger.warning(
                        f"Cron 过于频繁（要求间隔>= {self._MIN_INTERVAL_HOURS}h）：{self._cron}，已回退默认 30 */8 * * *"
                    )
                    self._cron = "30 */8 * * *"

            self._notify = config.get("notify", False)
            self._onlyonce = config.get("onlyonce", False)
            self._cookies = config.get("cookies", "")

            self._pansou_enabled = config.get("pansou_enabled", True)
            self._pansou_url = config.get("pansou_url", "https://so.252035.xyz/")
            self._pansou_username = config.get("pansou_username", "")
            self._pansou_password = config.get("pansou_password", "")
            self._pansou_auth_enabled = config.get("pansou_auth_enabled", False)
            self._pansou_channels = config.get("pansou_channels", "QukanMovie")

            self._save_path = config.get("save_path", "/我的接收/MoviePilot/TV")
            self._movie_save_path = config.get("movie_save_path", "/我的接收/MoviePilot/Movie")
            self._only_115 = config.get("only_115", True)
            self._subscribe_filter_mode = config.get("subscribe_filter_mode", "exclude") or "exclude"
            self._exclude_subscribes = config.get("exclude_subscribes", []) or []
            self._include_subscribes = config.get("include_subscribes", []) or []
            if self._subscribe_filter_mode == "include":
                logger.info(f"订阅过滤模式：指定模式，仅处理 {len(self._include_subscribes)} 个勾选订阅")

            self._nullbr_enabled = config.get("nullbr_enabled", False)
            self._nullbr_appid = config.get("nullbr_appid", "")
            self._nullbr_api_key = config.get("nullbr_api_key", "")

            # RDhub
            self._rdhub_enabled = config.get("rdhub_enabled", False)
            self._rdhub_url = (config.get("rdhub_url", self._rdhub_url) or "https://www.rdhub115.cc").strip()
            self._rdhub_username = (config.get("rdhub_username", "") or "").strip()
            self._rdhub_password = (config.get("rdhub_password", "") or "").strip()
            self._rdhub_access_token = (config.get("rdhub_access_token", "") or "").strip()
            self._rdhub_refresh_token = (config.get("rdhub_refresh_token", "") or "").strip()
            try:
                self._rdhub_max_preview = int(config.get("rdhub_max_preview", self._rdhub_max_preview) or 8)
            except (TypeError, ValueError):
                self._rdhub_max_preview = 8
            self._exclude_disc_images = bool(config.get("exclude_disc_images", True))
            self._independent_filter_enabled = bool(config.get("independent_filter_enabled", True))
            self._independent_filter_allow_4k = bool(config.get("independent_filter_allow_4k", True))
            self._independent_filter_allow_1080p = bool(config.get("independent_filter_allow_1080p", True))
            self._rdhub_checkin_enabled = bool(config.get("rdhub_checkin_enabled", False))
            self._rdhub_checkin_time = (config.get("rdhub_checkin_time", self._rdhub_checkin_time) or "08:30").strip()
            self._rdhub_checkin_gamble = bool(config.get("rdhub_checkin_gamble", False))
            self._rdhub_sub_sync_enabled = bool(config.get("rdhub_sub_sync_enabled", False))

            self._hdhive_enabled = config.get("hdhive_enabled", False)
            self._hdhive_query_mode = config.get("hdhive_query_mode", "api")
            self._hdhive_api_key = (config.get("hdhive_api_key", "") or "").strip()
            self._hdhive_client_id = (config.get("hdhive_client_id", "") or "").strip()
            self._hdhive_redirect_uri = (config.get("hdhive_redirect_uri", "") or "").strip()
            self._hdhive_auth_code = (config.get("hdhive_auth_code", "") or "").strip()
            self._hdhive_access_token = config.get("hdhive_access_token", "")
            self._hdhive_refresh_token = config.get("hdhive_refresh_token", "")
            self._hdhive_token_expires_at = float(config.get("hdhive_token_expires_at", 0) or 0)
            self._hdhive_auto_unlock = config.get("hdhive_auto_unlock", False)
            self._hdhive_max_unlock_points = int(config.get("hdhive_max_unlock_points", 50) or 50)
            self._hdhive_max_points_per_sub = int(config.get("hdhive_max_points_per_sub", 20) or 20)
            self._hdhive_username = config.get("hdhive_username", "")
            self._hdhive_password = config.get("hdhive_password", "")
            self._hdhive_cookie = config.get("hdhive_cookie", "")
            self._hdhive_auto_refresh = config.get("hdhive_auto_refresh", False)
            self._hdhive_refresh_before = int(config.get("hdhive_refresh_before", 86400) or 86400)
            self._max_transfer_per_sync = int(config.get("max_transfer_per_sync", 50) or 50)
            self._batch_size = int(config.get("batch_size", 20) or 20)
            self._skip_other_season_dirs = config.get("skip_other_season_dirs", True)

            # 搜索源优先级（兼容逗号分隔字符串）
            raw_order = config.get("search_source_order", []) or []
            if isinstance(raw_order, str):
                self._search_source_order = [x.strip() for x in raw_order.split(",") if x.strip()]
            else:
                self._search_source_order = list(raw_order)
            if self._search_source_order:
                logger.info(f"搜索源自定义优先级：{' > '.join(self._search_source_order)}")

            # UI新增配置
            self._unblock_site_ids = config.get("unblock_site_ids", []) or []
            raw_sites = config.get("unblock_site_names", self._unblock_site_names)
            if isinstance(raw_sites, str):
                self._unblock_site_names = [x.strip() for x in raw_sites.split(",") if x.strip()]
            else:
                self._unblock_site_names = raw_sites or []

            self._unblock_delay_minutes = int(config.get("unblock_delay_minutes", self._unblock_delay_minutes))
            self._system_subscribe_window_hours = float(
                config.get("unblock_window_hours", config.get("system_subscribe_window_hours", self._system_subscribe_window_hours))
            )

            self._block_system_subscribe = bool(config.get("block_system_subscribe", False))

        # 初始化客户端/handlers
        self._init_clients()
        self._init_handlers()
        self._schedule_rdhub_checkin()

        # 配置立即生效
        if self._block_system_subscribe:
            self._enter_blocked(reason="配置应用")
        else:
            # 用户手动关闭屏蔽：应用站点并取消窗口任务（不自动回弹）
            self._cancel_toggle_jobs()
            if self._unblock_site_names:
                site_ids = self._resolve_site_ids(ids=self._unblock_site_ids, names=self._unblock_site_names)
                if site_ids:
                    self._apply_sites_to_all_subscribes(site_ids, reason="用户关闭屏蔽：全量同步站点")
                    self._try_set_default_sites_for_unblocked(site_ids)
            self.__update_config()
            logger.info("用户已关闭屏蔽系统订阅（配置应用）")

        # 立即运行一次
        if self._enabled or self._onlyonce:
            if self._onlyonce:
                self._scheduler = BackgroundScheduler(timezone=settings.TZ)
                self._scheduler.add_job(
                    func=self.sync_subscribes,
                    trigger='date',
                    run_date=datetime.datetime.now(tz=pytz.timezone(settings.TZ)) + datetime.timedelta(seconds=3)
                )
                if self._scheduler.get_jobs():
                    self._scheduler.start()

            if self._onlyonce:
                self._onlyonce = False
                self.__update_config()

    # ------------------ init clients/handlers ------------------

    def _on_rdhub_token_update(self, tokens: Dict[str, Any]):
        """RDhub Token 变更后持久化到插件配置"""
        self._rdhub_access_token = tokens.get("access_token", "") or ""
        self._rdhub_refresh_token = tokens.get("refresh_token", "") or ""
        try:
            self.__update_config()
        except Exception as e:
            logger.debug(f"RDhub Token 持久化异常：{e}")

    def _init_rdhub_client(self, proxy=None):
        """初始化 RDhub 客户端"""
        try:
            self._rdhub_client = RDHubClient(
                base_url=self._rdhub_url,
                username=self._rdhub_username,
                password=self._rdhub_password,
                access_token=self._rdhub_access_token,
                refresh_token=self._rdhub_refresh_token,
                proxy=proxy,
                on_token_update=self._on_rdhub_token_update,
                max_preview=self._rdhub_max_preview,
            )
            logger.info(f"RDhub 客户端初始化成功（{self._rdhub_url}）")
            if self._rdhub_client.is_ready:
                # 保存配置后异步自检一次登录，避免密码错误要等到第一次同步才发现
                Thread(target=self._rdhub_self_check, daemon=True).start()
        except Exception as e:
            self._rdhub_client = None
            logger.error(f"RDhub 客户端初始化失败：{e}")

    def _rdhub_self_check(self):
        """延迟 5 秒做一次账号自检（不阻塞配置保存）"""
        time.sleep(5)
        client = self._rdhub_client
        if not client:
            return
        try:
            client.check_login()
        except Exception as e:
            logger.warning(f"RDhub 账号自检异常：{e}")

    # ------------------ RDhub 每日签到 ------------------

    @staticmethod
    def _parse_checkin_time(value: str):
        """解析 HH:MM，非法值回退 08:30"""
        try:
            hour_text, minute_text = (value or "08:30").replace("：", ":").split(":", 1)
            hour = max(0, min(23, int(hour_text)))
            minute = max(0, min(59, int(minute_text)))
            return hour, minute
        except Exception:
            return 8, 30

    def _ensure_checkin_scheduler(self):
        if not self._checkin_scheduler:
            self._checkin_scheduler = BackgroundScheduler(timezone=settings.TZ)
            self._checkin_scheduler.start()

    def _schedule_rdhub_checkin(self):
        """按配置注册/更新每日签到任务"""
        try:
            self._ensure_checkin_scheduler()
            self._checkin_scheduler.remove_all_jobs()
            if not (self._rdhub_enabled and self._rdhub_checkin_enabled and self._rdhub_client):
                return
            hour, minute = self._parse_checkin_time(self._rdhub_checkin_time)
            self._checkin_scheduler.add_job(
                func=self.rdhub_checkin,
                trigger=CronTrigger(hour=hour, minute=minute, timezone=settings.TZ),
                id="rdhub_checkin",
                replace_existing=True,
            )
            logger.info(f"RDhub 每日签到已排期：{hour:02d}:{minute:02d}（{'赌狗签到' if self._rdhub_checkin_gamble else '普通签到'}）")
        except Exception as e:
            logger.error(f"RDhub 签到排期失败：{e}")

    def rdhub_checkin(self):
        """执行一次签到（已签到则跳过）"""
        client = self._rdhub_client
        if not client or not getattr(client, "is_ready", False):
            logger.warning("RDhub 签到跳过：客户端未就绪")
            return
        try:
            status = client.sign_in_status()
            if status.get("has_signed_in"):
                logger.info(
                    f"RDhub 今日已签到（类型 {status.get('sign_type') or '-'}，"
                    f"今日 {status.get('today_points') or 0} 分，累计 {status.get('total_points') or 0} 分，"
                    f"连续 {status.get('consecutive_days') or 0} 天）"
                )
                return
            result = client.sign_in(gamble=self._rdhub_checkin_gamble)
            points = result.get("points")
            title = "【115网盘订阅追更】RDhub 签到成功"
            text = (
                f"类型：{'赌狗签到' if self._rdhub_checkin_gamble else '普通签到'}\n"
                f"本次积分：{points if points is not None else '-'}\n"
                f"累计积分：{result.get('total_points', status.get('total_points', '-'))}\n"
                f"连续签到：{result.get('consecutive_days', status.get('consecutive_days', '-'))} 天"
            )
            logger.info(f"RDhub 签到成功：{' '.join(text.splitlines())}")
            if self._notify:
                self.post_message(mtype=NotificationType.Plugin, title=title, text=text)
        except Exception as e:
            logger.error(f"RDhub 签到失败：{e}")

    def _init_clients(self):
        """初始化客户端"""
        proxy = settings.PROXY
        if proxy:
            logger.info(f"使用 MoviePilot PROXY: {proxy}")

        # RDhub：搜索与订阅同步各自独立，任一开启都需要客户端
        self._rdhub_client = None
        if self._rdhub_enabled or self._rdhub_sub_sync_enabled:
            need_for = []
            if self._rdhub_enabled:
                need_for.append("搜索")
            if self._rdhub_sub_sync_enabled:
                need_for.append("订阅同步")
            if not self._rdhub_username or not self._rdhub_password:
                if not self._rdhub_access_token:
                    logger.warning(
                        f"RDhub 已开启（{'/'.join(need_for)}）但未配置账号密码（或 access_token），相关功能不可用"
                    )
                else:
                    self._init_rdhub_client(proxy)
            else:
                self._init_rdhub_client(proxy)
                logger.info(f"RDhub 客户端已就绪（用途：{'/'.join(need_for)}）")

        if self._pansou_enabled and self._pansou_url:
            self._pansou_client = PanSouClient(
                base_url=self._pansou_url,
                username=self._pansou_username,
                password=self._pansou_password,
                auth_enabled=self._pansou_auth_enabled,
                proxy=proxy
            )

        if self._nullbr_enabled:
            if not self._nullbr_appid or not self._nullbr_api_key:
                missing = []
                if not self._nullbr_appid:
                    missing.append("APP ID")
                if not self._nullbr_api_key:
                    missing.append("API Key")
                logger.warning(f"Nullbr 已启用但缺少必要配置：{', '.join(missing)}，将无法使用 Nullbr 查询功能")
                self._nullbr_client = None
            else:
                self._nullbr_client = NullbrClient(app_id=self._nullbr_appid, api_key=self._nullbr_api_key, proxy=proxy)
                logger.info("Nullbr 客户端初始化成功")

        # HDHive OpenAPI 客户端初始化（API 模式搜索/解锁共用；Playwright 模式搜索时动态创建浏览器客户端）
        self._init_hdhive_openapi_client(proxy)
        if self._hdhive_enabled:
            if self._hdhive_query_mode == "playwright" and (not self._hdhive_username or not self._hdhive_password):
                logger.warning("HDHive (Playwright 模式) 已启用但未配置用户名和密码，将无法使用 HDHive 查询功能")
            elif self._hdhive_query_mode == "api" and (not self._hdhive_client or not self._hdhive_client.is_ready):
                logger.warning("HDHive (API 模式) 已启用但未完成 OpenAPI 应用配置和用户授权，将无法使用 HDHive 查询功能")
            else:
                logger.info(f"HDHive 配置已加载（模式：{self._hdhive_query_mode}）")

        if self._cookies:
            self._p115_manager = P115ClientManager(cookies=self._cookies)

    # ------------------ HDHive OpenAPI ------------------

    def _on_hdhive_token_update(self, tokens: Dict[str, Any]):
        """Token 刷新后持久化到插件配置"""
        self._hdhive_access_token = tokens.get("access_token", "")
        self._hdhive_refresh_token = tokens.get("refresh_token", "")
        self._hdhive_token_expires_at = float(tokens.get("token_expires_at", 0) or 0)
        self.__update_config()

    def _init_hdhive_openapi_client(self, proxy=None):
        """
        初始化 HDHive OpenAPI 客户端，并处理一次性授权码换 Token

        新版接入模型：
        1. 在 HDHive 创建 OpenAPI 应用，审核通过后获得 client_id 和应用 Secret
        2. 配置 client_id、应用 Secret、回调地址后保存，从日志中复制授权链接到浏览器完成授权
        3. 将回调地址中的 code 参数填入"授权码"并保存，插件自动换取用户 Token
        """
        self._hdhive_client = None
        if not self._hdhive_api_key:
            return

        client = HDHiveOpenAPIClient(
            app_secret=self._hdhive_api_key,
            client_id=self._hdhive_client_id,
            access_token=self._hdhive_access_token,
            refresh_token=self._hdhive_refresh_token,
            token_expires_at=self._hdhive_token_expires_at,
            proxy=proxy,
            on_token_update=self._on_hdhive_token_update,
        )
        self._hdhive_client = client

        # 一次性授权码换取用户 Token
        if self._hdhive_auth_code:
            auth_code = self._hdhive_auth_code
            self._hdhive_auth_code = ""
            if not self._hdhive_redirect_uri:
                logger.error("HDHive OpenAPI: 已填写授权码但缺少回调地址（必须与发起授权时一致），无法换取 Token")
                self.__update_config()
            else:
                try:
                    data = client.exchange_code(auth_code, self._hdhive_redirect_uri)
                    scopes = data.get("scope") or " ".join(data.get("scopes") or [])
                    logger.info(f"HDHive OpenAPI: 用户授权成功，已获取 Access Token（scope: {scopes}）")
                    self.__update_config()
                except HDHiveOpenAPIError as e:
                    logger.error(f"HDHive OpenAPI: 授权码换取 Token 失败: [{e.code}] {e.message} {e.description}")
                    self.__update_config()
                except Exception as e:
                    logger.error(f"HDHive OpenAPI: 授权码换取 Token 异常: {e}")
                    self.__update_config()

        # 未完成授权时，打印授权链接引导用户操作
        if not client.is_ready:
            if self._hdhive_client_id and self._hdhive_redirect_uri:
                authorize_url = client.build_authorize_url(self._hdhive_redirect_uri)
                logger.warning(
                    f"HDHive OpenAPI: 尚未完成用户授权，请在浏览器打开以下链接完成授权，"
                    f"然后将回调地址中的 code 参数填入插件配置的「授权码」并保存：\n{authorize_url}"
                )
            else:
                logger.warning("HDHive OpenAPI: 请先在 HDHive 申请 OpenAPI 应用，并在插件中配置 Client ID、应用 Secret 和回调地址")

    def _init_subscribe_handler(self):
        self._subscribe_handler = SubscribeHandler(
            exclude_subscribes=self._exclude_subscribes,
            notify=self._notify,
            post_message_func=self.post_message,
            is_excluded_func=self._is_subscribe_excluded
        )

    def _init_handlers(self):
        self._init_subscribe_handler()

        self._search_handler = SearchHandler(
            pansou_client=self._pansou_client,
            nullbr_client=self._nullbr_client,
            hdhive_client=self._hdhive_client,
            pansou_enabled=self._pansou_enabled,
            nullbr_enabled=self._nullbr_enabled,
            hdhive_enabled=self._hdhive_enabled,
            hdhive_query_mode=self._hdhive_query_mode,
            hdhive_auto_unlock=self._hdhive_auto_unlock,
            hdhive_max_unlock_points=self._hdhive_max_unlock_points,
            hdhive_max_points_per_sub=self._hdhive_max_points_per_sub,
            hdhive_username=self._hdhive_username,
            hdhive_password=self._hdhive_password,
            hdhive_cookie=self._hdhive_cookie,
            only_115=self._only_115,
            pansou_channels=self._pansou_channels,
            search_source_order=self._search_source_order,
            rdhub_client=self._rdhub_client,
            rdhub_enabled=self._rdhub_enabled,
        )
        # 设置持久化函数，用于保存订阅的历史积分花费
        self._search_handler.set_data_funcs(self.get_data, self.save_data)

        self._sync_handler = SyncHandler(
            p115_manager=self._p115_manager,
            search_handler=self._search_handler,
            subscribe_handler=self._subscribe_handler,
            chain=self.chain,
            save_path=self._save_path,
            movie_save_path=self._movie_save_path,
            max_transfer_per_sync=self._max_transfer_per_sync,
            batch_size=self._batch_size,
            skip_other_season_dirs=self._skip_other_season_dirs,
            notify=self._notify,
            post_message_func=self.post_message,
            get_data_func=self.get_data,
            save_data_func=self.save_data,
            exclude_disc_images=self._exclude_disc_images,
            independent_filter_enabled=self._independent_filter_enabled,
            independent_filter_allow_4k=self._independent_filter_allow_4k,
            independent_filter_allow_1080p=self._independent_filter_allow_1080p,
            systemconfig=getattr(self, "systemconfig", None)
        )

        self._api_handler = ApiHandler(
            pansou_client=self._pansou_client,
            p115_manager=self._p115_manager,
            only_115=self._only_115,
            save_path=self._save_path,
            get_data_func=self.get_data,
            save_data_func=self.save_data
        )

    # ------------------ 配置写回 ------------------

    def __update_config(self):
        self.update_config({
            "enabled": self._enabled,
            "cron": self._cron,
            "notify": self._notify,
            "onlyonce": self._onlyonce,
            "only_115": self._only_115,
            "save_path": self._save_path,
            "movie_save_path": self._movie_save_path,
            "cookies": self._cookies,
            "pansou_enabled": self._pansou_enabled,
            "pansou_url": self._pansou_url,
            "pansou_username": self._pansou_username,
            "pansou_password": self._pansou_password,
            "pansou_auth_enabled": self._pansou_auth_enabled,
            "pansou_channels": self._pansou_channels,
            "nullbr_enabled": self._nullbr_enabled,
            "nullbr_appid": self._nullbr_appid,
            "nullbr_api_key": self._nullbr_api_key,
            # HDHive 配置
            "hdhive_enabled": self._hdhive_enabled,
            "hdhive_query_mode": self._hdhive_query_mode,
            "hdhive_api_key": self._hdhive_api_key,
            "hdhive_client_id": self._hdhive_client_id,
            "hdhive_redirect_uri": self._hdhive_redirect_uri,
            "hdhive_auth_code": self._hdhive_auth_code,
            "hdhive_access_token": self._hdhive_access_token,
            "hdhive_refresh_token": self._hdhive_refresh_token,
            "hdhive_token_expires_at": self._hdhive_token_expires_at,
            "hdhive_auto_unlock": self._hdhive_auto_unlock,
            "hdhive_max_unlock_points": self._hdhive_max_unlock_points,
            "hdhive_max_points_per_sub": self._hdhive_max_points_per_sub,
            "hdhive_username": self._hdhive_username,
            "hdhive_password": self._hdhive_password,
            "hdhive_cookie": self._hdhive_cookie,
            "hdhive_auto_refresh": self._hdhive_auto_refresh,
            "hdhive_refresh_before": self._hdhive_refresh_before,
            # RDhub
            "rdhub_enabled": self._rdhub_enabled,
            "rdhub_url": self._rdhub_url,
            "rdhub_username": self._rdhub_username,
            "rdhub_password": self._rdhub_password,
            "rdhub_access_token": self._rdhub_access_token,
            "rdhub_refresh_token": self._rdhub_refresh_token,
            "rdhub_max_preview": self._rdhub_max_preview,
            "rdhub_checkin_enabled": self._rdhub_checkin_enabled,
            "rdhub_checkin_time": self._rdhub_checkin_time,
            "rdhub_checkin_gamble": self._rdhub_checkin_gamble,
            "rdhub_sub_sync_enabled": self._rdhub_sub_sync_enabled,
            "exclude_disc_images": self._exclude_disc_images,
            "independent_filter_enabled": self._independent_filter_enabled,
            "independent_filter_allow_4k": self._independent_filter_allow_4k,
            "independent_filter_allow_1080p": self._independent_filter_allow_1080p,
            # 其他配置
            "search_source_order": self._search_source_order,
            "subscribe_filter_mode": self._subscribe_filter_mode,
            "exclude_subscribes": self._exclude_subscribes,
            "include_subscribes": self._include_subscribes,
            "block_system_subscribe": self._block_system_subscribe,
            "max_transfer_per_sync": self._max_transfer_per_sync,
            "batch_size": self._batch_size,
            "skip_other_season_dirs": self._skip_other_season_dirs,
            "unblock_site_ids": self._unblock_site_ids,
            "unblock_site_names": self._unblock_site_names,
            "unblock_delay_minutes": self._unblock_delay_minutes,
            "system_subscribe_window_hours": self._system_subscribe_window_hours,
            "unblock_window_hours": self._system_subscribe_window_hours,
        })

    # ------------------ stop ------------------

    def stop_service(self):
        try:
            if self._scheduler:
                self._scheduler.remove_all_jobs()
                if self._scheduler.running:
                    self._scheduler.shutdown()
                self._scheduler = None
        except Exception:
            pass

        try:
            if self._toggle_scheduler:
                self._toggle_scheduler.remove_all_jobs()
                if self._toggle_scheduler.running:
                    self._toggle_scheduler.shutdown()
                self._toggle_scheduler = None
        except Exception:
            pass

        try:
            if self._checkin_scheduler:
                self._checkin_scheduler.remove_all_jobs()
                if self._checkin_scheduler.running:
                    self._checkin_scheduler.shutdown()
                self._checkin_scheduler = None
        except Exception:
            pass

    # ======================================================================
    # 必备：get_state / get_form / get_page / get_api / get_service
    # ======================================================================

    def get_state(self) -> bool:
        return self._enabled

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        return UIConfig.get_form()

    def get_page(self) -> Optional[List[dict]]:
        history = self.get_data('history') or []
        return UIConfig.get_page(history)

    def get_api(self) -> List[Dict[str, Any]]:
        return [
            {
                "path": "/sync_subscribes",
                "endpoint": self.sync_subscribes,
                "methods": ["GET"],
                "summary": "执行同步订阅追更"
            },
            {
                "path": "/sync_rdhub_subscriptions",
                "endpoint": self.sync_rdhub_subscriptions,
                "methods": ["GET"],
                "summary": "把 MP 电影订阅同步到 RDhub"
            },
            {
                "path": "/clear_history",
                "endpoint": self.api_clear_history,
                "methods": ["POST"],
                "summary": "清空历史记录"
            }
        ]
    
    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """定义远程控制命令"""
        return [{
            "cmd": "/p115_sub_action",
            "event": EventType.PluginAction,
            "desc": "115网盘订阅追更",
            "category": "订阅",
            "data": {
                "action": "p115_sub_action"
            }
        }]


    def get_service(self) -> List[Dict[str, Any]]:
        if not self._enabled:
            return []

        services = []

        if self._cron and self._cron_interval_ge_min_hours(self._cron, self._MIN_INTERVAL_HOURS):
            try:
                services.append({
                    "id": "P115StrgmSub",
                    "name": "115网盘订阅追更服务",
                    "trigger": CronTrigger.from_crontab(self._cron),
                    "func": self.sync_subscribes,
                    "kwargs": {}
                })
            except Exception as e:
                logger.warning(f"Cron 表达式无效：{self._cron}，将回退 interval=8h。错误：{e}")
                services.append({
                    "id": "P115StrgmSub",
                    "name": "115网盘订阅追更服务",
                    "trigger": "interval",
                    "func": self.sync_subscribes,
                    "kwargs": {"hours": 8}
                })
        else:
            services.append({
                "id": "P115StrgmSub",
                "name": "115网盘订阅追更服务",
                "trigger": "interval",
                "func": self.sync_subscribes,
                "kwargs": {"hours": 8}
            })

        return services

    # ======================================================================
    # 必备：_do_sync（返回 bool）
    # ======================================================================

    def _do_sync(self) -> bool:
        # 至少启用一个搜索源
        if not self._pansou_enabled and not self._nullbr_enabled and not self._hdhive_enabled:
            logger.error("搜索源均未启用（PanSou/Nullbr/HDHive），无法执行")
            if self._notify:
                self.post_message(
                    mtype=NotificationType.Plugin,
                    title="【115网盘订阅追更】配置错误",
                    text="PanSou、Nullbr、HDHive 均未启用，请至少启用一个搜索源。"
                )
            return False

        # 115 客户端检查
        if not self._p115_manager:
            logger.error("115 客户端未初始化，请检查插件中的 115 Cookie 配置")
            if self._notify:
                self.post_message(
                    mtype=NotificationType.Manual,
                    title="【115网盘订阅追更】缺少 Cookie",
                    text="未读取到 115 Cookie，请在插件设置中填写后重试。"
                )
            return False

        if not self._p115_manager.check_login():
            reason = self._p115_manager.unavailable_reason
            if reason:
                # 依赖未就绪属于启动阶段的一次性问题，装好后下一轮会自动恢复，
                # 不应提示用户去更新 Cookie
                logger.warning(f"115 客户端暂不可用，本轮跳过（{reason}）")
                if self._notify:
                    self.post_message(
                        mtype=NotificationType.Plugin,
                        title="【115网盘订阅追更】依赖未就绪",
                        text=f"115 客户端暂不可用：{reason}\n本轮已跳过，依赖安装完成后下一轮会自动恢复，无需修改 Cookie。"
                    )
                return False
            logger.error("115 登录失败，Cookie 可能已过期")
            if self._notify:
                self.post_message(
                    mtype=NotificationType.Manual,
                    title="【115网盘订阅追更】登录失败",
                    text="115 Cookie 可能已过期，请更新后重试。"
                )
            return False

        logger.info("开始执行 115 网盘订阅同步...")
        if self._notify:
            self.post_message(
                mtype=NotificationType.Plugin,
                title="【115网盘订阅追更】开始执行",
                text="正在扫描订阅列表并同步缺失内容..."
            )

        # reset api counters
        try:
            self._p115_manager.reset_api_call_count()
        except Exception:
            pass
        try:
            if self._pansou_client:
                self._pansou_client.reset_api_call_count()
        except Exception:
            pass
        try:
            if self._nullbr_client:
                self._nullbr_client.reset_api_call_count()
        except Exception:
            pass
        try:
            if self._search_handler:
                self._search_handler.reset_task_spent_points()
        except Exception:
            pass

        # 获取订阅
        with SessionFactory() as db:
            subscribes = SubscribeOper(db=db).list("N,R")

        if not subscribes:
            logger.info("无订阅数据")
            if self._notify:
                self.post_message(
                    mtype=NotificationType.Plugin,
                    title="【115网盘订阅追更】执行完成",
                    text="当前无订阅数据。"
                )
            return True

        tv_subscribes = [s for s in subscribes if s.type == MediaType.TV.value]
        movie_subscribes = [s for s in subscribes if s.type == MediaType.MOVIE.value]

        if not tv_subscribes and not movie_subscribes:
            logger.info("无电影/剧集订阅")
            return True

        history: List[dict] = self.get_data('history') or []
        transfer_details: List[Dict[str, Any]] = []
        transferred_count = 0

        exclude_ids = set(self._exclude_subscribes or [])
        skipped_count = 0

        # 处理电影
        for subscribe in movie_subscribes:
            if global_vars.is_system_stopped:
                break
            if self._is_subscribe_excluded(subscribe.id):
                skipped_count += 1
                continue
            transferred_count = self._sync_handler.process_movie_subscribe(
                subscribe=subscribe,
                history=history,
                transfer_details=transfer_details,
                transferred_count=transferred_count
            )

        # 处理剧集
        for subscribe in tv_subscribes:
            if global_vars.is_system_stopped:
                break
            if self._is_subscribe_excluded(subscribe.id):
                skipped_count += 1
                continue
            transferred_count = self._sync_handler.process_tv_subscribe(
                subscribe=subscribe,
                history=history,
                transfer_details=transfer_details,
                transferred_count=transferred_count,
                exclude_ids=exclude_ids
            )

        if skipped_count:
            mode_label = "指定模式" if self._subscribe_filter_mode == "include" else "排除模式"
            logger.info(f"订阅过滤（{mode_label}）：本次跳过 {skipped_count} 个不在处理范围的订阅")

        self.save_data('history', history)

        logger.info(f"115 网盘订阅同步完成，共转存 {transferred_count} 个文件")

        if self._notify:
            if transferred_count > 0:
                self._sync_handler.send_transfer_notification(transfer_details, transferred_count)
            else:
                self.post_message(
                    mtype=NotificationType.Plugin,
                    title="【115网盘订阅追更】执行完成",
                    text="本次同步未发现需要转存的新资源。"
                )

        return True

    # ------------------ API包装（用于 get_api） ------------------

    def api_clear_history(self, apikey: str) -> dict:
        return self._api_handler.clear_history(apikey)

    # ------------------ 同步入口（触发条件1） ------------------

    def sync_subscribes(self):
        with lock:
            tz = pytz.timezone(settings.TZ)
            run_start = datetime.datetime.now(tz=tz)

            # v1.5.5：屏蔽态自愈——若默认订阅站点被外部改动导致 -1 丢失，重新合并
            try:
                if self._block_system_subscribe:
                    self._ensure_default_sites_include_115()
            except Exception as e:
                logger.warning(f"屏蔽态默认站点自愈失败：{e}")

            success = False
            try:
                success = self._do_sync()
            except Exception as e:
                logger.error(f"同步任务异常：{e}")
                success = False
            finally:
                # 仅在用户开启了���蔽系统订阅时，才执行自动窗口切换逻辑
                if success and self._block_system_subscribe and self._is_last_run_today(run_start):
                    if int(self._unblock_delay_minutes) < 0 or (not self._window_enabled()):
                        self._enter_blocked(reason="触发条件1")
                    else:
                        self._schedule_unblock_after_delay(datetime.datetime.now(tz=pytz.timezone(settings.TZ)))

    # ------------------ 业务 API（保留） ------------------

    def api_search(self, keyword: str, apikey: str) -> dict:
        return self._api_handler.search(keyword, apikey)

    def api_transfer(self, share_url: str, save_path: str, apikey: str) -> dict:
        return self._api_handler.transfer(share_url, save_path, apikey)

    def api_list_directories(self, path: str = "/", apikey: str = "") -> dict:
        return self._api_handler.list_directories(path, apikey)

    @eventmanager.register(EventType.PluginAction)
    def remote_sync(self, event: Event):
        if not event:
            return
        event_data = event.event_data
        if not event_data or event_data.get("action") != "p115_sub_action":
            return

        logger.info("收到命令，开始执行追更任务")
        self.post_message(
            mtype=NotificationType.Plugin,
            channel=event_data.get("channel"),
            title="【115网盘订阅追更】开始执行",
            text="已收到远程命令，正在执行追更任务...",
            userid=event_data.get("user")
        )

        self.sync_subscribes()

        self.post_message(
            mtype=NotificationType.Plugin,
            channel=event_data.get("channel"),
            title="【115网盘订阅追更】执行完成",
            text="远程触发的追更任务已完成。",
            userid=event_data.get("user")
        )
