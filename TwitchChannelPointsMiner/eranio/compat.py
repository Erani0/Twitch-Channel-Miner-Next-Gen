import logging
import os
import sys
from pathlib import Path

from TwitchChannelPointsMiner.classes.Chat import ChatPresence
from TwitchChannelPointsMiner.classes.Settings import FollowersOrder, Priority, Settings
from TwitchChannelPointsMiner.eranio import (
    analytics_hooks,
    analytics_store,
    android,
    badge_news,
    claims_route,
    cleanup,
    config_file,
    drops,
    export,
    follows,
    guest,
    health,
    pubsub_scope,
    quests,
    settings_page,
    startcheck,
    streak,
    streak_history,
    streak_guard,
    thread_census,
    transport_switch,
    watchdog,
)
from TwitchChannelPointsMiner.eranio.streak_cache import migrate_old_cache
from TwitchChannelPointsMiner.eranio.git_config import dedupe_git_safe_directories
from TwitchChannelPointsMiner.TwitchChannelPointsMiner import (
    TwitchChannelPointsMiner as BaseMiner,
)

logger = logging.getLogger(__name__)

MIN_OFFLINE_FOR_NEW_STREAK = 1800
CATEGORY_CHAT_ARG_INDEX = 5


def without_discovered_chat(args, kwargs):
    if len(args) > CATEGORY_CHAT_ARG_INDEX:
        if args[CATEGORY_CHAT_ARG_INDEX] is None:
            args = (
                args[:CATEGORY_CHAT_ARG_INDEX]
                + (ChatPresence.NEVER,)
                + args[CATEGORY_CHAT_ARG_INDEX + 1 :]
            )
    elif kwargs.get("category_chat") is None:
        kwargs["category_chat"] = ChatPresence.NEVER
    return args, kwargs


STREAK_LENGTH_PRIORITIES = (
    Priority.STREAK_LENGTH_ASCENDING,
    Priority.STREAK_LENGTH_DESCENDING,
)


def normalize_priority(priority):
    if priority is None:
        return None
    entries = list(priority) if isinstance(priority, (list, tuple)) else [priority]
    normalized = []
    for entry in entries:
        mapped = Priority.STREAK if entry in STREAK_LENGTH_PRIORITIES else entry
        if mapped == Priority.STREAK and Priority.STREAK in normalized:
            continue
        normalized.append(mapped)
    return normalized


def normalize_watch_streak_max_parallel(value):
    if value is None:
        return None
    return max(1, int(value))


def normalize_watch_streak_min_offline_seconds(value):
    if value is None:
        return MIN_OFFLINE_FOR_NEW_STREAK
    return max(0, int(value))


class TwitchChannelPointsMiner(BaseMiner):
    def __init__(
        self,
        username: str,
        password: str = None,
        claim_drops_startup: bool = False,
        enable_analytics: bool = False,
        disable_ssl_cert_verification: bool = False,
        disable_at_in_nickname: bool = False,
        watch_only_drops: bool = False,
        stop_watch_when_drops_completed: bool = False,
        auto_discover_drops: bool = False,
        priority=None,
        logger_settings=None,
        streamer_settings=None,
        watch_streak_max_parallel: int | None = None,
        watch_streak_min_offline_seconds: int = MIN_OFFLINE_FOR_NEW_STREAK,
        watch_streak_medium_from: int = streak.MEDIUM_FROM_DEFAULT,
        watch_streak_high_from: int = streak.HIGH_FROM_DEFAULT,
        use_hermes: bool = True,
        **v3_options,
    ):
        try:
            dedupe_git_safe_directories()
        except Exception:
            pass

        block = config_file.runtime_eranio_options()
        auto_discover_drops = block.get("auto_discover_drops", auto_discover_drops)
        watch_only_drops = block.get("watch_only_drops", watch_only_drops)
        stop_watch_when_drops_completed = block.get(
            "stop_watch_when_drops_completed", stop_watch_when_drops_completed
        )
        watch_streak_max_parallel = block.get(
            "watch_streak_max_parallel", watch_streak_max_parallel
        )
        watch_streak_min_offline_seconds = block.get(
            "watch_streak_min_offline_seconds", watch_streak_min_offline_seconds
        )
        watch_streak_medium_from = block.get(
            "watch_streak_medium_from", watch_streak_medium_from
        )
        watch_streak_high_from = block.get(
            "watch_streak_high_from", watch_streak_high_from
        )
        use_hermes = block.get("use_hermes", use_hermes)
        priority = block.get("priority", priority)
        if not isinstance(username, str) or username.strip() in (
            "",
            startcheck.PLACEHOLDER_USERNAME,
        ):
            username, failure = startcheck.resolve_username(username)
            if failure is not None:
                raise RuntimeError(failure)
        self.config_password = None
        self.watch_only_drops = bool(watch_only_drops)
        self.stop_watch_when_drops_completed = bool(stop_watch_when_drops_completed)
        self.auto_discover_drops = bool(auto_discover_drops)
        self.watch_streak_max_parallel = normalize_watch_streak_max_parallel(
            watch_streak_max_parallel
        )
        self.watch_streak_min_offline_seconds = (
            normalize_watch_streak_min_offline_seconds(watch_streak_min_offline_seconds)
        )
        self.watch_streak_medium_from = max(1, int(watch_streak_medium_from))
        self.watch_streak_high_from = max(
            self.watch_streak_medium_from, int(watch_streak_high_from)
        )
        self.use_hermes = bool(use_hermes)
        self.requested_priority = (
            list(priority) if isinstance(priority, (list, tuple)) else priority
        )

        options = dict(v3_options)
        options.setdefault("update_check", False)
        if logger_settings is not None:
            options["logger_settings"] = logger_settings
        if streamer_settings is not None:
            options["streamer_settings"] = streamer_settings
        normalized_priority = normalize_priority(priority)
        if normalized_priority is not None:
            options["priority"] = normalized_priority
        from TwitchChannelPointsMiner.eranio import quiet

        quiet.install()
        analytics_hooks.install()
        try:
            watchdog.install()
        except Exception:
            logger.debug("Wächter-Anbindung fehlgeschlagen", exc_info=True)
        with analytics_hooks.migration_replaced(BaseMiner):
            super().__init__(
                username,
                claim_drops_startup=claim_drops_startup,
                enable_analytics=enable_analytics,
                disable_ssl_cert_verification=disable_ssl_cert_verification,
                disable_at_in_nickname=disable_at_in_nickname,
                **options,
            )

        android.configure(username, options.get("android_login") is True)
        if use_hermes:
            logger.info("The classic event connection (PubSub) is used.")
        state_dir = os.path.join(Path().absolute(), "logs")
        _, known_length = migrate_old_cache(
            self.watch_streak_cache,
            os.path.join(state_dir, f"watch_streak_cache.{self.username.lower()}.json"),
            self.watch_streak_min_offline_seconds,
        )
        try:
            cleanup.start_hook()
        except Exception:
            logger.debug("cleanup failed", exc_info=True)
        export.configure(self.username)
        streak.configure(
            max_parallel=self.watch_streak_max_parallel,
            min_gap_seconds=self.watch_streak_min_offline_seconds,
            medium_from=self.watch_streak_medium_from,
            high_from=self.watch_streak_high_from,
            requested_priority=self._as_list(priority),
            cache=self.watch_streak_cache,
            missed_path=os.path.join(
                state_dir,
                ".state",
                f"eranio_streak_missed.{self.username.lower()}.json",
            ),
            known_length=known_length,
        )
        streak.STATE.background = True
        guard_path = os.path.join(
            state_dir,
            ".state",
            f"eranio_guard.{self.username.lower()}.json",
        )
        streak_guard.adopt_legacy_state(
            guard_path,
            os.path.join(
                state_dir,
                ".state",
                f"eranio_rescue.{self.username.lower()}.json",
            ),
        )
        streak_guard.configure(guard_path)
        badge_news.configure(
            os.path.join(
                state_dir,
                ".state",
                f"eranio_badges_seen.{self.username.lower()}.json",
            )
        )
        transport_switch.configure(
            os.path.join(
                state_dir,
                ".state",
                f"eranio_transport.{self.username.lower()}.json",
            )
        )
        claims_route.configure(
            os.path.join(
                state_dir,
                ".state",
                f"eranio_claims.{self.username.lower()}.json",
            )
        )

    @staticmethod
    def _as_list(priority):
        if priority is None:
            return []
        return list(priority) if isinstance(priority, (list, tuple)) else [priority]

    def analytics(
        self,
        host: str = "127.0.0.1",
        port: int = 5000,
        refresh: int = 5,
        days_ago: int = 7,
        password: str = None,
        log_poll_interval: int = 5,
        config_password: str = None,
        trust_proxy_auth: bool = False,
        allowed_hosts: list = None,
        history_retention_days: int = 730,
        history_import_analytics: bool = True,
    ):
        host, port, config_password = config_file.dashboard_overrides(
            host, port, config_password
        )
        if startcheck.running_in_panel() and not os.environ.get("ERANIO_LEGACY_RUN"):
            problem = startcheck.password_problem(
                startcheck.effective_password(config_password)
            )
            if problem is not None:
                print(problem, file=sys.stderr, flush=True)
                raise SystemExit(1)
        if not Settings.enable_analytics:
            return super().analytics(
                host=host,
                port=port,
                refresh=refresh,
                days_ago=days_ago,
                password=None,
                log_poll_interval=log_poll_interval,
                trust_proxy_auth=trust_proxy_auth,
                allowed_hosts=allowed_hosts,
                history_retention_days=history_retention_days,
                history_import_analytics=history_import_analytics,
            )
        from TwitchChannelPointsMiner.classes.AnalyticsServer import AnalyticsServer

        try:
            from TwitchChannelPointsMiner.history import start_history

            start_history(
                retention_days=history_retention_days,
                import_analytics=history_import_analytics,
            )
        except Exception:
            logging.getLogger(__name__).warning(
                "Unable to start the optional History tab", exc_info=True
            )

        http_server = AnalyticsServer(
            host="127.0.0.1",
            port=port,
            refresh=refresh,
            days_ago=min(days_ago, 365 * 15),
            username=self.username,
            password=None,
            log_poll_interval=log_poll_interval,
            logs_file=self.logs_file,
            trust_proxy_auth=trust_proxy_auth,
            allowed_hosts=allowed_hosts,
            on_restart=lambda: self.twitch.restart_requested.set(),
        )
        http_server.host = host
        http_server.daemon = True
        http_server.name = "Analytics Thread"
        if isinstance(config_password, str) and config_password:
            self.config_password = config_password
            settings_page.install(
                http_server.app, http_server, config_password, self.settings_info
            )
            guest.configure(config_password)
            guest.install(http_server.app)
        health.install(http_server.app)
        http_server.start()

    def settings_info(self):
        return {
            "username": self.username,
            "auto_discover_drops": self.auto_discover_drops,
        }

    def mine(
        self,
        streamers: list = None,
        blacklist: list = None,
        followers: bool = False,
        followers_order: FollowersOrder = FollowersOrder.ASC,
        *args,
        watch_only_drops: bool = None,
        stop_watch_when_drops_completed: bool = None,
        **kwargs,
    ):
        kwargs.setdefault("watch_event_transport", "spade")
        if self.auto_discover_drops:
            if args:
                shared = list(args[0] or [])
                args = (shared,) + tuple(args[1:])
            else:
                shared = list(kwargs.get("categories") or [])
                kwargs["categories"] = shared
            drops.configure(categories=shared)
            quests.configure(self)
            drops.STATE.settings = drops.STATE.file.read_settings()
            if (drops.STATE.settings.get("options") or {}).get("followed_only"):
                kwargs["wildcard_categories"] = False
                logger.info(
                    "Drops: nur gefolgte Kanäle, fremde Kanäle nur für %s",
                    ", ".join(drops.STATE.settings["options"].get("always_games") or [])
                    or "nichts",
                )
            kwargs.setdefault("wildcard_categories", True)
            kwargs.setdefault("drop_pick_stickiness_minutes", 0)
        else:
            drops.STATE.reset()
            quests.STATE.reset()
        args, kwargs = without_discovered_chat(args, kwargs)
        if watch_only_drops is not None:
            self.watch_only_drops = bool(watch_only_drops)
        if stop_watch_when_drops_completed is not None:
            self.stop_watch_when_drops_completed = bool(stop_watch_when_drops_completed)
        android.offer()
        export.STATE.follow_order = followers_order
        follows.start(self)
        thread_census.start()
        pubsub_scope.start(self)
        health.start(self)
        streak_history.start(self)
        streak_guard.start(self)
        watchdog.start(self)
        export.start(self)
        try:
            return super().mine(
                list(streamers) if streamers is not None else [],
                list(blacklist) if blacklist is not None else [],
                followers,
                followers_order,
                *args,
                **kwargs,
            )
        finally:
            export.finish(self)
            watchdog.finish()
            analytics_store.shutdown()
