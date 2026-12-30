"""
同步处理模块
负责核心的同步逻辑：处理电影订阅、处理电视剧订阅
"""
import datetime
from typing import List, Dict, Any, Set, Optional, Callable

from app.core.config import global_vars
from app.core.metainfo import MetaInfo
from app.chain.download import DownloadChain
from app.db import SessionFactory
from app.db.subscribe_oper import SubscribeOper
from app.db.downloadhistory_oper import DownloadHistoryOper
from app.log import logger
from app.schemas import MediaInfo
from app.schemas.types import MediaType, NotificationType
from app.utils.string import StringUtils

from ..utils import FileMatcher, Independent115Filter, SubscribeFilter, name_rank, mp_filter
from .search import SearchHandler
from .subscribe import SubscribeHandler


def resolve_no_exists_season_info(no_exists: Optional[Dict[Any, Dict[int, Any]]],
                                  tmdb_id: Any = None,
                                  douban_id: Any = None) -> Dict[int, Any]:
    """
    从 get_no_exists_info 返回的字典中定位当前媒体的季集信息。

    V3 的 no_exists 键为来源前缀格式（如 "tmdb:95350"），旧版为裸 tmdb/douban id。
    依次尝试裸 id、字符串 id、来源前缀键；若字典只有一个键则直接取用兜底，
    避免键格式再次变化导致整季被误判为"没有缺失"。
    """
    if not no_exists:
        return {}
    candidate_keys = []
    if tmdb_id:
        candidate_keys += [tmdb_id, str(tmdb_id), f"tmdb:{tmdb_id}"]
    if douban_id:
        candidate_keys += [douban_id, str(douban_id), f"douban:{douban_id}"]
    for k in candidate_keys:
        if k in no_exists:
            return no_exists[k] or {}
    if len(no_exists) == 1:
        return next(iter(no_exists.values())) or {}
    return {}


class SyncHandler:
    """同步处理器"""

    def __init__(
        self,
        p115_manager,
        search_handler: SearchHandler,
        subscribe_handler: SubscribeHandler,
        chain,
        save_path: str,
        movie_save_path: str,
        max_transfer_per_sync: int = 50,
        batch_size: int = 20,
        skip_other_season_dirs: bool = True,
        notify: bool = False,
        post_message_func: Callable = None,
        get_data_func: Callable = None,
        save_data_func: Callable = None,
        exclude_disc_images: bool = True,
        independent_filter_enabled: bool = True,
        independent_filter_allow_4k: bool = True,
        independent_filter_allow_1080p: bool = True,
        systemconfig: Any = None
    ):
        """
        初始化同步处理器

        :param p115_manager: 115 客户端管理器
        :param search_handler: 搜索处理器
        :param subscribe_handler: 订阅处理器
        :param chain: MediaChain 实例
        :param save_path: 电视剧转存目录
        :param movie_save_path: 电影转存目录
        :param max_transfer_per_sync: 单次同步最大转存数量
        :param batch_size: 批量转存每批文件数
        :param skip_other_season_dirs: 跳过其他季目录
        :param notify: 是否发送通知
        :param post_message_func: 发送消息的函数
        :param get_data_func: 获取数据的函数
        :param save_data_func: 保存数据的函数
        :param exclude_disc_images: 是否在整理时排除原盘/蓝光镜像
        :param independent_filter_enabled: 是否启用插件独立 115 选片规则（不依赖 MP 过滤规则组）
        :param independent_filter_allow_4k: 独立规则是否允许 4K（2160p）
        :param independent_filter_allow_1080p: 独立规则是否允许 1080p
        :param systemconfig: 插件基类的系统配置对象（读取过滤规则组用）
        """
        self._p115_manager = p115_manager
        self._search_handler = search_handler
        self._subscribe_handler = subscribe_handler
        self._chain = chain
        self._save_path = save_path
        self._movie_save_path = movie_save_path
        self._max_transfer_per_sync = max_transfer_per_sync
        self._batch_size = batch_size
        self._skip_other_season_dirs = skip_other_season_dirs
        self._notify = notify
        self._post_message = post_message_func
        self._get_data = get_data_func
        self._save_data = save_data_func
        self._exclude_disc_images = exclude_disc_images
        self._independent_filter_enabled = independent_filter_enabled
        self._independent_filter_allow_4k = independent_filter_allow_4k
        self._independent_filter_allow_1080p = independent_filter_allow_1080p
        self._system_config = systemconfig

    def _build_subscribe_filter(self, subscribe, is_best_version: bool, mediainfo):
        """
        创建选片过滤器：默认使用插件独立的 115 选片规则；关闭后回到跟随 MoviePilot 规则组。
        """
        if self._independent_filter_enabled:
            return Independent115Filter(
                allow_4k=self._independent_filter_allow_4k,
                allow_1080p=self._independent_filter_allow_1080p,
            )
        return SubscribeFilter(
            quality=subscribe.quality,
            resolution=subscribe.resolution,
            effect=subscribe.effect,
            strict=not is_best_version,
            mediainfo=mediainfo,
            mp_params=mp_filter.build_filter_params(subscribe),
            rule_groups=mp_filter.resolve_rule_groups(subscribe, is_best_version, self._system_config),
        )

    def _describe_subscribe_filter(self, subscribe_filter, subscribe, is_best_version: bool) -> str:
        """
        生成选片口径的日志文案。
        """
        if getattr(subscribe_filter, "independent", False):
            return subscribe_filter.describe()
        return mp_filter.describe(subscribe, is_best_version, self._system_config)

    def _drop_disc_images(self, share_files: List[Dict]) -> List[Dict]:
        """
        剔除原盘 / 蓝光镜像文件（REMUX、BDMV、ISO、m2ts 等）

        这类资源体积巨大且不符合整理入库要求，按「原盘不要」的统一口径过滤。
        """
        if not self._exclude_disc_images or not share_files:
            return share_files
        kept: List[Dict] = []
        dropped = 0
        for item in share_files:
            name = item.get("name") or ""
            path = item.get("path") or ""
            if name_rank.is_disc_image(name, path):
                dropped += 1
                continue
            kept.append(item)
        if dropped:
            logger.info(f"已排除 {dropped} 个原盘/镜像文件（{len(kept)} 个保留）")
        return kept

    def _skip_oversize_share(self, share_status, share_url: str) -> bool:
        """
        分享体积过大时跳过

        115 上有很多「171T UHD 原盘合集」这类整包分享，里面确实含目标影片，
        但逐层遍历会耗尽时间并长期占用同步锁，因此超过阈值直接放弃。
        """
        limit = getattr(self._p115_manager, "MAX_SHARE_SIZE", 500 * 1024 ** 3)
        size = int(getattr(share_status, "share_size", 0) or 0)
        if size and size > limit:
            logger.warning(
                f"分享体积 {size / 1024 ** 3:.1f}GB 超过上限 {limit / 1024 ** 3:.0f}GB，"
                f"判定为整包合集，跳过：{share_url}"
            )
            return True
        return False

    @staticmethod
    def _mark_current_priority(subscribe, is_best_version: bool, subscribe_filter) -> None:
        """
        把本次入库资源在规则组中的优先级写回订阅

        MP 判断电影洗版是否完成只看 subscribe.current_priority == 100，
        而这个值原本由 MP 的下载链写入；插件走的是 115 转存，必须自己补上，
        否则洗版订阅永远「继续洗版」。

        这里按「规则组任意梯队命中即毕业」的口径统一记 100：
        梯队顺序仍由规则组决定（选片时优先级高的分数更高），只是不再要求必须命中第一层。
        """
        if not is_best_version:
            return
        pri_order = getattr(subscribe_filter, "last_pri_order", None)
        if pri_order is None:
            logger.info("洗版优先级：本次没有拿到规则组层级，跳过写入")
            return
        try:
            from app.db.subscribe_oper import SubscribeOper

            pri_order = max(0, min(100, int(pri_order)))
            tier = 100 - pri_order + 1
            # 如实记录 MP 给出的规则组优先级，是否毕业完全交给 MP 自己的判定
            SubscribeOper().update(subscribe.id, {"current_priority": pri_order})
            try:
                subscribe.current_priority = pri_order
            except Exception:
                pass
            logger.info(f"洗版优先级已写入：规则组第 {tier} 层（current_priority={pri_order}）")
        except Exception as e:
            logger.warning(f"写入洗版优先级失败：{e}")

    def process_movie_subscribe(
        self,
        subscribe,
        history: List[dict],
        transfer_details: List[Dict[str, Any]],
        transferred_count: int
    ) -> int:
        """
        处理单个电影订阅

        :param subscribe: 订阅对象
        :param history: 历史记录列表
        :param transfer_details: 转存详情列表
        :param transferred_count: 当前已转存数量
        :return: 更新后的转存数量
        """
        try:
            logger.info(f"处理电影订阅：{subscribe.name} ({subscribe.year})")

            # 加载该订阅的历史积分花费（优先使用 source-native identity 作为唯一标识）
            media_source = getattr(subscribe, "media_source", None)
            media_id = getattr(subscribe, "media_id", None)
            if media_source and media_id:
                sub_key = f"{media_source}_{media_id}_movie"
            else:
                sub_key = f"{subscribe.name}_movie"
            if hasattr(self._search_handler, 'reset_sub_spent_points'):
                self._search_handler.reset_sub_spent_points(sub_key)

            # 检查历史记录是否已成功转存
            movie_history_score = -1  # -1 表示未转存过
            movie_perfect_match = False
            for h in history:
                if (h.get("title") == subscribe.name
                        and h.get("type") == "电影"
                        and h.get("status") == "成功"):
                    score = h.get("filter_score", 0)
                    perfect = h.get("perfect_match", False)
                    if score > movie_history_score:
                        movie_history_score = score
                        movie_perfect_match = perfect

            # best_version=1 表示开启洗版（非严格模式）
            is_best_version = bool(subscribe.best_version)

            if movie_history_score >= 0:
                if not is_best_version or movie_perfect_match:
                    logger.info(f"电影 {subscribe.name} 已在历史记录中(洗版:{is_best_version}, 完美匹配:{movie_perfect_match})，跳过")
                    return transferred_count
                else:
                    logger.info(f"电影 {subscribe.name} 洗版中，历史分数 {movie_history_score}，尝试寻找更优资源")

            # 生成元数据
            meta = MetaInfo(subscribe.name)
            meta.year = subscribe.year
            meta.type = MediaType.MOVIE

            # 识别媒体信息
            mediainfo: MediaInfo = self._chain.recognize_media(
                meta=meta,
                mtype=MediaType.MOVIE,
                media_source=media_source,
                media_id=media_id,
                cache=True
            )
            if not mediainfo:
                logger.warn(f"无法识别媒体信息：{subscribe.name}")
                return transferred_count

            # 搜索网盘资源
            p115_results = self._search_handler.search_resources(
                mediainfo=mediainfo,
                media_type=MediaType.MOVIE
            )

            if not p115_results:
                logger.info(f"未找到电影 {mediainfo.title} 的 115 网盘资源")
                return transferred_count

            logger.info(f"找到 {len(p115_results)} 个 115 网盘资源")

            # 创建订阅过滤条件
            subscribe_filter = self._build_subscribe_filter(subscribe, is_best_version, mediainfo)
            if subscribe_filter.has_filters():
                mode_text = "洗版模式" if is_best_version else "订阅模式"
                logger.info(
                    f"{mediainfo.title} 过滤口径："
                    + self._describe_subscribe_filter(subscribe_filter, subscribe, is_best_version)
                )
                if getattr(subscribe_filter, "independent", False):
                    logger.info(f"电影 {subscribe.name} 过滤条件({mode_text}) - 使用插件独立 115 选片规则")
                else:
                    logger.info(f"电影 {subscribe.name} 过滤条件({mode_text}) - 质量: {subscribe.quality}, 分辨率: {subscribe.resolution}, 特效: {subscribe.effect}")

            # 遍历搜索结果，尝试找到并转存电影
            movie_transferred = False
            for resource in p115_results:
                if movie_transferred:
                    break

                share_url = resource.get("url", "")
                resource_title = resource.get("title", "")

                # 检查是否是刚搜索出尚未真正解锁的延期解锁 HDHive 资源
                if resource.get("need_unlock") and not share_url:
                    slug = resource.get("slug")
                    if slug:
                        logger.info(f"遇到需要解锁的收费资源 {resource_title} (slug: {slug})，尝试消耗积分解锁...")
                        unlocked_url = self._search_handler.unlock_hdhive_resource(slug, resource.get("unlock_points", 0))
                        if not unlocked_url:
                            logger.error(f"未能解锁收费资源: {resource_title}")
                            continue
                        share_url = unlocked_url
                        # 更新当前字典以便历史存入或下次能沿用这个 url
                        resource["url"] = share_url
                        resource["need_unlock"] = False

                if not share_url:
                    continue

                logger.info(f"检查分享：{resource_title} - {share_url}")

                try:
                    # 先检查分享链接是否有效
                    share_status = self._p115_manager.check_share_status(share_url)
                    if not share_status.is_valid:
                        logger.warning(f"分享链接无效：{share_url}，原因：{share_status.status_text}")
                        continue
                    if self._skip_oversize_share(share_status, share_url):
                        continue

                    share_files = self._p115_manager.list_share_files(share_url)
                    share_files = self._drop_disc_images(share_files)
                    if not share_files:
                        logger.info(f"分享链接无内容：{share_url}")
                        continue

                    # 匹配电影文件（传入订阅年份，避免同名片/续集被当成目标影片）
                    matched_file = FileMatcher.match_movie_file(
                        share_files, mediainfo.title,
                        subscribe_filter=subscribe_filter,
                        year=mediainfo.year,
                        source_title=resource_title
                    )

                    if matched_file:
                        file_name = matched_file.get('name', '')
                        logger.info(f"找到匹配文件：{file_name}")

                        # 计算当前文件的过滤分数和是否完美匹配
                        _, current_score = subscribe_filter.match(file_name) if subscribe_filter.has_filters() else (True, 0)
                        is_perfect = subscribe_filter.is_perfect_match(file_name) if subscribe_filter.has_filters() else True

                        # 洗版模式下检查是否需要升级资源
                        if is_best_version and movie_history_score >= 0:
                            if current_score <= movie_history_score:
                                logger.info(f"电影 {mediainfo.title} 已有分数 {movie_history_score}，当前 {current_score}，跳过")
                                continue
                            else:
                                logger.info(f"电影 {mediainfo.title} 洗版：旧分数 {movie_history_score} -> 新分数 {current_score}")

                        # 构建转存路径
                        save_dir = f"{self._movie_save_path}/{mediainfo.title} ({mediainfo.year})" if mediainfo.year else f"{self._movie_save_path}/{mediainfo.title}"
                        logger.info(f"转存目标路径: {save_dir}")

                        # 执行转存
                        success = self._p115_manager.transfer_file(
                            share_url=share_url,
                            file_id=matched_file.get("id"),
                            save_path=save_dir
                        )

                        # 记录历史
                        history_item = {
                            "title": mediainfo.title,
                            "year": mediainfo.year,
                            "type": "电影",
                            "status": "成功" if success else "失败",
                            "share_url": share_url,
                            "file_name": file_name,
                            "filter_score": current_score,
                            "perfect_match": is_perfect,
                            "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        }
                        history.append(history_item)

                        if success:
                            transferred_count += 1
                            movie_transferred = True
                            movie_history_score = current_score
                            score_info = f"(分数:{current_score}, 完美匹配:{is_perfect})" if subscribe_filter.has_filters() else ""
                            logger.info(f"成功转存电影：{mediainfo.title} {score_info}")

                            # 收集转存详情用于通知
                            transfer_details.append({
                                "type": "电影",
                                "title": mediainfo.title,
                                "year": mediainfo.year,
                                "image": mediainfo.get_poster_image(),
                                "file_name": file_name
                            })

                            # 添加下载历史记录
                            try:
                                DownloadHistoryOper().add(
                                    path=save_dir,
                                    type=mediainfo.type.value,
                                    title=mediainfo.title,
                                    year=mediainfo.year,
                                    tmdbid=mediainfo.tmdb_id,
                                    imdbid=mediainfo.imdb_id,
                                    tvdbid=mediainfo.tvdb_id,
                                    doubanid=mediainfo.douban_id,
                                    image=mediainfo.get_poster_image(),
                                    downloader="115网盘",
                                    download_hash=matched_file.get("id"),
                                    torrent_name=resource_title,
                                    torrent_description=file_name,
                                    torrent_site="115网盘",
                                    username="P115StrgmSub",
                                    date=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    note={"source": f"Subscribe|{subscribe.name}", "share_url": share_url}
                                )
                                logger.debug(f"已记录电影 {mediainfo.title} 下载历史")
                            except Exception as e:
                                logger.warning(f"记录下载历史失败：{e}")

                            # 先写回洗版优先级，再让 MP 判定是否完成
                            self._mark_current_priority(subscribe, is_best_version, subscribe_filter)

                            # 电影转存成功后完成订阅
                            self._subscribe_handler.check_and_finish_subscribe(
                                subscribe=subscribe,
                                mediainfo=mediainfo,
                                success_episodes=[1]
                            )
                            # 订阅完成，清除该订阅的历史积分记录
                            if hasattr(self._search_handler, 'clear_sub_points'):
                                self._search_handler.clear_sub_points(sub_key)
                        else:
                            logger.error(f"转存失败：{mediainfo.title}")

                except Exception as e:
                    logger.error(f"处理分享链接出错：{share_url}, 错误：{str(e)}")
                    continue

        except Exception as e:
            logger.error(f"处理电影订阅 {subscribe.name} 出错：{str(e)}")

        return transferred_count

    def process_tv_subscribe(
        self,
        subscribe,
        history: List[dict],
        transfer_details: List[Dict[str, Any]],
        transferred_count: int,
        exclude_ids: Set[int]
    ) -> int:
        """
        处理单个电视剧订阅

        :param subscribe: 订阅对象
        :param history: 历史记录列表
        :param transfer_details: 转存详情列表
        :param transferred_count: 当前已转存数量
        :param exclude_ids: 排除的订阅ID集合
        :return: 更新后的转存数量
        """
        try:
            logger.info(f"订阅信息：{subscribe.name}，开始集数：{subscribe.start_episode}, 总集数：{subscribe.total_episode}, 缺失集数：{subscribe.lack_episode}")
            logger.info(f"处理订阅：{subscribe.name} (S{subscribe.season or 1})")

            # 加载该订阅的历史积分花费（优先使用 source-native identity + 季数作为唯一标识）
            media_source = getattr(subscribe, "media_source", None)
            media_id = getattr(subscribe, "media_id", None)
            if media_source and media_id:
                sub_key = f"{media_source}_{media_id}_S{subscribe.season or 1}"
            else:
                sub_key = f"{subscribe.name}_S{subscribe.season or 1}"
            if hasattr(self._search_handler, 'reset_sub_spent_points'):
                self._search_handler.reset_sub_spent_points(sub_key)

            # v1.5.8：lack_episode 可能是未对账的陈旧值（删除剧集/重置订阅后 MoviePilot 不会回写），
            # 因此不再据此直接跳过，改为继续查询媒体库真实缺失情况，并在下面顺带校准该字段。
            if subscribe.lack_episode == 0:
                logger.info(
                    f"{subscribe.name} S{subscribe.season or 1} 订阅记录显示已完整(lack_episode=0)，"
                    f"仍继续核对媒体库（该字段可能未与影视库对账）"
                )

            # 生成元数据
            meta = MetaInfo(subscribe.name)
            meta.year = subscribe.year
            meta.begin_season = subscribe.season or 1
            meta.type = MediaType.TV

            # 识别媒体信息
            mediainfo: MediaInfo = self._chain.recognize_media(
                meta=meta,
                mtype=MediaType.TV,
                media_source=media_source,
                media_id=media_id,
                cache=True
            )

            if not mediainfo:
                logger.warn(f"无法识别媒体信息：{subscribe.name}")
                return transferred_count

            # 构造总集数信息
            totals = {}
            if subscribe.season and subscribe.total_episode:
                totals = {subscribe.season: subscribe.total_episode}

            # 获取缺失剧集
            downloadchain = DownloadChain()
            exist_flag, no_exists = downloadchain.get_no_exists_info(
                meta=meta,
                mediainfo=mediainfo,
                totals=totals
            )

            if exist_flag:
                logger.info(f"{mediainfo.title_year} S{meta.begin_season} 媒体库中已完整存在")
                # 媒体库已完整，调用完成订阅逻辑
                total_ep = subscribe.total_episode or 0
                start_ep = subscribe.start_episode or 1
                if total_ep > 0:
                    all_episodes = list(range(start_ep, total_ep + 1))
                    self._subscribe_handler.check_and_finish_subscribe(
                        subscribe=subscribe,
                        mediainfo=mediainfo,
                        success_episodes=all_episodes,
                        library_lack=0
                    )
                elif subscribe.lack_episode != 0:
                    SubscribeOper().update(subscribe.id, {"lack_episode": 0})
                # 订阅已完整，清除历史积分记录
                if hasattr(self._search_handler, 'clear_sub_points'):
                    self._search_handler.clear_sub_points(sub_key)
                return transferred_count

            # 获取缺失的集数列表
            season = meta.begin_season or 1
            missing_episodes = []

            # v1.5.7：V3 的 no_exists 键已改为来源前缀格式（如 "tmdb:95350"），
            # 裸 tmdb/douban id 直接 .get() 会落空导致整季被误判为"没有缺失"
            season_info = resolve_no_exists_season_info(
                no_exists,
                tmdb_id=mediainfo.tmdb_id,
                douban_id=mediainfo.douban_id,
            )

            if season_info:
                not_exist_info = season_info.get(season)
                if not_exist_info:
                    missing_episodes = not_exist_info.episodes or []
                    if not missing_episodes and not_exist_info.total_episode:
                        start_ep = not_exist_info.start_episode or 1
                        missing_episodes = list(range(start_ep, not_exist_info.total_episode + 1))

            # v1.5.8：以媒体库真实缺失集数校准订阅进度（删除剧集/重置订阅后也能自动纠正显示）
            # 仅在确实取到媒体库缺失数据时才校准，避免键匹配失败等情况把未知状态写成 0
            library_lack = None
            if season_info:
                library_lack = len(missing_episodes) if missing_episodes else 0
                self._subscribe_handler.sync_lack_episode_with_library(
                    subscribe=subscribe,
                    library_lack=library_lack,
                    season=season
                )

            if not missing_episodes:
                logger.info(f"{mediainfo.title_year} S{season} 没有缺失剧集信息")
                return transferred_count

            # 过滤掉小于开始集数的剧集
            if subscribe.start_episode:
                original_count = len(missing_episodes)
                missing_episodes = [ep for ep in missing_episodes if ep >= subscribe.start_episode]
                if len(missing_episodes) < original_count:
                    logger.info(f"根据订阅设置，过滤掉小于 {subscribe.start_episode} 的剧集")

            # best_version=1 表示开启洗版
            is_best_version = bool(subscribe.best_version)

            # 从历史记录中排除已成功转存的集数
            transferred_episodes = set()
            episode_history_scores: Dict[int, int] = {}
            for h in history:
                if (h.get("title") == mediainfo.title
                        and h.get("season") == season
                        and h.get("status") == "成功"):
                    ep = h.get("episode")
                    score = h.get("filter_score", 0)
                    perfect = h.get("perfect_match", False)

                    if not is_best_version:
                        transferred_episodes.add(ep)
                    else:
                        if perfect:
                            transferred_episodes.add(ep)
                        else:
                            if ep not in episode_history_scores or score > episode_history_scores[ep]:
                                episode_history_scores[ep] = score

            # 构建转存路径（标题 + 年份，格式如 "权力的游戏 (2011)"）
            show_folder = f"{mediainfo.title} ({mediainfo.year})" if mediainfo.year else mediainfo.title
            save_dir = f"{self._save_path}/{show_folder}/Season {season}"

            # 检查网盘目录中已存在的剧集
            existing_episodes_in_cloud = FileMatcher.check_existing_episodes(
                self._p115_manager, mediainfo, season, save_dir
            )

            # 合并已存在的集数
            all_existing = transferred_episodes | existing_episodes_in_cloud

            # 洗版模式下，需要升级的集数不应该被排除
            if is_best_version and episode_history_scores:
                episodes_to_upgrade = set(episode_history_scores.keys())
                all_existing = all_existing - episodes_to_upgrade
                if episodes_to_upgrade:
                    logger.info(f"{mediainfo.title_year} S{season} 洗版模式：{len(episodes_to_upgrade)} 集待升级")

            if all_existing:
                missing_episodes = [ep for ep in missing_episodes if ep not in all_existing]
                logger.info(
                    f"{mediainfo.title_year} S{season} 跳过已存在的 {len(all_existing)} 集 "
                    f"(历史记录:{len(transferred_episodes)}, 网盘:{len(existing_episodes_in_cloud)})"
                )

            if not missing_episodes:
                logger.info(f"{mediainfo.title_year} S{season} 所有缺失剧集已存在于网盘")
                # 网盘中已存在所有缺失集数，更新订阅状态
                if existing_episodes_in_cloud:
                    self._subscribe_handler.check_and_finish_subscribe(
                        subscribe=subscribe,
                        mediainfo=mediainfo,
                        success_episodes=list(existing_episodes_in_cloud),
                        library_lack=library_lack
                    )
                    # 缺失集数已全部补齐，清除历史积分记录
                    if hasattr(self._search_handler, 'clear_sub_points'):
                        self._search_handler.clear_sub_points(sub_key)
                return transferred_count

            # 过滤掉尚未播出的剧集，避免浪费搜索和解锁资源
            if mediainfo.tmdb_id:
                try:
                    from app.chain.tmdb import TmdbChain
                    tmdb_episodes = TmdbChain().tmdb_episodes(
                        tmdbid=mediainfo.tmdb_id, season=season
                    )
                    if tmdb_episodes:
                        today = datetime.date.today().isoformat()
                        aired_episodes = set()
                        for ep in tmdb_episodes:
                            if ep.air_date and ep.air_date <= today and ep.episode_number:
                                aired_episodes.add(ep.episode_number)
                        if aired_episodes:
                            not_aired = [ep for ep in missing_episodes if ep not in aired_episodes]
                            if not_aired:
                                missing_episodes = [ep for ep in missing_episodes if ep in aired_episodes]
                                logger.info(
                                    f"{mediainfo.title_year} S{season} 跳过 {len(not_aired)} 集未播出剧集：{not_aired}"
                                )
                                if not missing_episodes:
                                    logger.info(f"{mediainfo.title_year} S{season} 所有缺失剧集均未播出，跳过")
                                    return transferred_count
                        else:
                            logger.info(f"{mediainfo.title_year} S{season} TMDB剧集播出日期数据为空，跳过播出过滤")
                    else:
                        logger.info(f"{mediainfo.title_year} S{season} TMDB未返回剧集信息，跳过播出过滤")
                except Exception as e:
                    logger.warning(f"{mediainfo.title_year} S{season} 查询TMDB剧集播出日期失败：{e}，将继续处理所有缺失剧集")

            logger.info(f"{mediainfo.title_year} S{season} 待转存剧集：{missing_episodes}")

            # 创建订阅过滤条件
            subscribe_filter = self._build_subscribe_filter(subscribe, is_best_version, mediainfo)
            if subscribe_filter.has_filters():
                mode_text = "洗版模式" if is_best_version else "订阅模式"
                logger.info(
                    f"{mediainfo.title} 过滤口径："
                    + self._describe_subscribe_filter(subscribe_filter, subscribe, is_best_version)
                )
                if getattr(subscribe_filter, "independent", False):
                    logger.info(f"{mediainfo.title} S{season} 过滤条件({mode_text}) - 使用插件独立 115 选片规则")
                else:
                    logger.info(f"{mediainfo.title} S{season} 过滤条件({mode_text}) - 质量: {subscribe.quality}, 分辨率: {subscribe.resolution}, 特效: {subscribe.effect}")

            # 成功转存的集数列表
            success_episodes = []

            # 智能回退搜索：按源迭代
            enabled_sources = self._search_handler.get_enabled_sources()

            if not enabled_sources:
                logger.warning(f"没有可用的搜索源，跳过 {mediainfo.title} S{season} 的搜索")
                return transferred_count

            for source_index, source in enumerate(enabled_sources):
                if not missing_episodes:
                    logger.info(f"{mediainfo.title_year} S{season} 所有缺失剧集已转存完成，不再查询后续源")
                    break

                if transferred_count >= self._max_transfer_per_sync:
                    logger.info(f"已达单次同步上限 {self._max_transfer_per_sync}，剩余 {len(missing_episodes)} 集将在下次同步处理")
                    break

                logger.info(f"[{source.upper()}] 开始搜索 {mediainfo.title} S{season}（当前缺失: {len(missing_episodes)} 集）")

                # 搜索当前源
                p115_results = self._search_handler.search_single_source(
                    source=source,
                    mediainfo=mediainfo,
                    media_type=MediaType.TV,
                    season=season
                )

                if not p115_results:
                    remaining_sources = enabled_sources[source_index + 1:]
                    if remaining_sources:
                        logger.info(f"[{source.upper()}] 未找到资源，将尝试下一个源: {remaining_sources[0].upper()}")
                    else:
                        logger.info(f"[{source.upper()}] 未找到资源，已无更多可用源")
                    continue

                logger.info(f"[{source.upper()}] 找到 {len(p115_results)} 个 115 网盘资源")

                # 遍历搜索结果
                for resource in p115_results:
                    if transferred_count >= self._max_transfer_per_sync:
                        logger.info(f"已达单次同步上限 {self._max_transfer_per_sync}，剩余 {len(missing_episodes)} 集将在下次同步处理")
                        break

                    share_url = resource.get("url", "")
                    resource_title = resource.get("title", "")

                    # 检查是否是刚搜索出尚未真正解锁的延期解锁 HDHive 资源
                    if resource.get("need_unlock") and not share_url:
                        slug = resource.get("slug")
                        if slug:
                            logger.info(f"遇到需要解锁的收费资源 {resource_title} (slug: {slug})，尝试消耗积分解锁...")
                            unlocked_url = self._search_handler.unlock_hdhive_resource(slug, resource.get("unlock_points", 0))
                            if not unlocked_url:
                                logger.error(f"未能解锁收费资源: {resource_title}")
                                continue
                            share_url = unlocked_url
                            # 更新当前字典以便存入历史或记录这个 url
                            resource["url"] = share_url
                            resource["need_unlock"] = False

                    if not share_url:
                        continue

                    logger.info(f"检查分享：{resource_title} - {share_url}")

                    try:
                        # 检查分享链接是否有效
                        share_status = self._p115_manager.check_share_status(share_url)
                        if not share_status.is_valid:
                            logger.warning(f"分享链接无效：{share_url}，原因：{share_status.status_text}")
                            continue
                        if self._skip_oversize_share(share_status, share_url):
                            continue

                        # 列出分享内容
                        share_files = self._p115_manager.list_share_files(
                            share_url,
                            target_season=(season if self._skip_other_season_dirs else None)
                        )
                        share_files = self._drop_disc_images(share_files)
                        if not share_files:
                            logger.info(f"分享链接无内容：{share_url}")
                            continue

                        logger.info(f"分享包含 {len(share_files)} 个文件/目录")

                        # 收集该分享中所有匹配的文件
                        matched_items = []

                        for episode in missing_episodes[:]:
                            matched_file = FileMatcher.match_episode_file(
                                share_files,
                                mediainfo.title,
                                season,
                                episode,
                                subscribe_filter=subscribe_filter
                            )

                            if matched_file:
                                file_name = matched_file.get('name', '')
                                logger.info(f"找到匹配文件：{file_name} -> E{episode:02d}")

                                _, current_score = subscribe_filter.match(file_name) if subscribe_filter.has_filters() else (True, 0)
                                is_perfect = subscribe_filter.is_perfect_match(file_name) if subscribe_filter.has_filters() else True

                                is_upgrade = False
                                if is_best_version and episode in episode_history_scores:
                                    old_score = episode_history_scores[episode]
                                    if current_score <= old_score:
                                        logger.info(f"E{episode:02d} 已有分数 {old_score}，当前 {current_score}，跳过")
                                        continue
                                    else:
                                        logger.info(f"E{episode:02d} 洗版：旧分数 {old_score} -> 新分数 {current_score}")
                                        is_upgrade = True

                                matched_items.append({
                                    "file": matched_file,
                                    "episode": episode,
                                    "score": current_score,
                                    "is_perfect": is_perfect,
                                    "is_upgrade": is_upgrade
                                })

                        if not matched_items:
                            logger.info(f"该分享未匹配到 S{season} 的任何缺失剧集，可能是季数不匹配或文件名无法识别")
                            continue

                        # 检查转存配额限制
                        remaining_quota = self._max_transfer_per_sync - transferred_count
                        if len(matched_items) > remaining_quota:
                            logger.info(f"匹配 {len(matched_items)} 集，但受配额限制仅转存 {remaining_quota} 集")
                            matched_items = matched_items[:remaining_quota]

                        # 批量转存
                        file_ids = [item["file"]["id"] for item in matched_items]
                        logger.info(f"准备批量转存 {len(file_ids)} 个文件到: {save_dir}")

                        success_ids, failed_ids = self._p115_manager.transfer_files_batch(
                            share_url=share_url,
                            file_ids=file_ids,
                            save_path=save_dir,
                            batch_size=self._batch_size
                        )

                        success_id_set = set(success_ids)
                        batch_success_episodes = []

                        # 处理结果
                        for item in matched_items:
                            file_id = item["file"]["id"]
                            episode = item["episode"]
                            file_name = item["file"]["name"]
                            current_score = item["score"]
                            is_perfect = item["is_perfect"]
                            is_upgrade = item["is_upgrade"]
                            success = file_id in success_id_set

                            history_item = {
                                "title": mediainfo.title,
                                "season": season,
                                "episode": episode,
                                "type": "电视剧",
                                "status": "成功" if success else "失败",
                                "share_url": share_url,
                                "file_name": file_name,
                                "filter_score": current_score,
                                "perfect_match": is_perfect,
                                "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            }
                            history.append(history_item)

                            if success:
                                transferred_count += 1
                                episode_history_scores[episode] = current_score

                                if episode in missing_episodes:
                                    missing_episodes.remove(episode)

                                if not is_upgrade:
                                    success_episodes.append(episode)

                                score_info = f"(分数:{current_score}, 完美匹配:{is_perfect})" if subscribe_filter.has_filters() else ""
                                upgrade_info = " [洗版升级]" if is_upgrade else ""
                                logger.info(f"成功转存：{mediainfo.title} S{season:02d}E{episode:02d} {score_info}{upgrade_info}")

                                # 收集转存详情
                                existing_detail = next(
                                    (d for d in transfer_details
                                     if d.get("title") == mediainfo.title and d.get("season") == season),
                                    None
                                )
                                if existing_detail:
                                    existing_detail["episodes"].append(episode)
                                else:
                                    transfer_details.append({
                                        "type": "电视剧",
                                        "title": mediainfo.title,
                                        "year": mediainfo.year,
                                        "season": season,
                                        "episodes": [episode],
                                        "image": mediainfo.get_poster_image()
                                    })

                                batch_success_episodes.append(episode)
                            else:
                                logger.error(f"转存失败：{mediainfo.title} S{season:02d}E{episode:02d}")

                        # 记录下载历史
                        if batch_success_episodes:
                            try:
                                episodes_str = StringUtils.format_ep(batch_success_episodes)
                                DownloadHistoryOper().add(
                                    path=save_dir,
                                    type=mediainfo.type.value,
                                    title=mediainfo.title,
                                    year=mediainfo.year,
                                    tmdbid=mediainfo.tmdb_id,
                                    imdbid=mediainfo.imdb_id,
                                    tvdbid=mediainfo.tvdb_id,
                                    doubanid=mediainfo.douban_id,
                                    seasons=f"S{season:02d}",
                                    episodes=episodes_str,
                                    image=mediainfo.get_poster_image(),
                                    downloader="115网盘",
                                    download_hash=share_url,
                                    torrent_name=resource_title,
                                    torrent_site="115网盘",
                                    username="P115StrgmSub",
                                    date=datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                    note={"source": f"Subscribe|{subscribe.name}", "share_url": share_url}
                                )
                                logger.debug(f"已记录 {mediainfo.title} S{season:02d} {episodes_str} 下载历史")
                            except Exception as e:
                                logger.warning(f"记录下载历史失败：{e}")

                        if not missing_episodes:
                            break

                    except Exception as e:
                        logger.error(f"处理分享链接出错：{share_url}, 错误：{str(e)}")
                        continue

                # 当前源处理完成
                if missing_episodes:
                    remaining_sources = enabled_sources[source_index + 1:]
                    if remaining_sources:
                        logger.info(f"[{source.upper()}] 处理完成，仍有 {len(missing_episodes)} 集缺失，继续查询下一个源: {remaining_sources[0].upper()}")
                    else:
                        logger.info(f"[{source.upper()}] 处理完成，仍有 {len(missing_episodes)} 集缺失，已无更多可用源")

            # 更新订阅状态
            # 将网盘已存在的集数和本次成功转存的集数合并
            all_success_episodes = list(set(success_episodes) | existing_episodes_in_cloud)
            if all_success_episodes:
                self._subscribe_handler.check_and_finish_subscribe(
                    subscribe=subscribe,
                    mediainfo=mediainfo,
                    success_episodes=all_success_episodes,
                    library_lack=library_lack
                )
                # 如果订阅已完成（缺失集数归零），清除该订阅的历史积分记录
                total_ep = subscribe.total_episode or 0
                start_ep = subscribe.start_episode or 1
                if total_ep > 0:
                    expected = set(range(start_ep, total_ep + 1))
                    downloaded = set(subscribe.note or []).union(set(all_success_episodes))
                    if not (expected - downloaded):
                        if hasattr(self._search_handler, 'clear_sub_points'):
                            self._search_handler.clear_sub_points(sub_key)

        except Exception as e:
            logger.error(f"处理订阅 {subscribe.name} 出错：{str(e)}")

        return transferred_count

    def send_transfer_notification(self, transfer_details: List[Dict[str, Any]], total_count: int):
        """
        发送转存完成通知

        :param transfer_details: 转存详情列表
        :param total_count: 转存总数
        """
        if not transfer_details or not self._post_message:
            return

        text_lines = []
        first_image = None

        for detail in transfer_details:
            if detail.get("type") == "电影":
                title = detail.get("title", "未知")
                year = detail.get("year", "")
                text_lines.append(f"{title} ({year})")
                if not first_image and detail.get("image"):
                    first_image = detail.get("image")
            else:
                title = detail.get("title", "未知")
                season = detail.get("season", 1)
                episodes = detail.get("episodes", [])
                episodes.sort()
                if len(episodes) <= 5:
                    ep_str = ", ".join([f"E{e:02d}" for e in episodes])
                else:
                    ep_str = f"E{episodes[0]:02d}-E{episodes[-1]:02d} 共{len(episodes)}集"
                text_lines.append(f"{title} S{season:02d} {ep_str}")
                if not first_image and detail.get("image"):
                    first_image = detail.get("image")

        if len(text_lines) > 10:
            text_lines = text_lines[:10]
            text_lines.append(f"... 等共 {len(transfer_details)} 项")

        self._post_message(
            mtype=NotificationType.Plugin,
            title=f"【115网盘订阅追更】转存完成",
            text=f"本次共转存 {total_count} 个文件\n\n" + "\n".join(text_lines)
        )
