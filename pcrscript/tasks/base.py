from abc import ABCMeta, abstractmethod
import copy
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, NotRequired, Optional, TypeAlias, TypedDict
import numpy as np
from numpy.typing import NDArray
from ..run_session import clock as time
from ..run_session import emit
from ..constants import SERVER_TIMEZONE
if TYPE_CHECKING:
    from pcrscript import Robot

TaskOptions: TypeAlias = dict[str, Any]
TaskReport: TypeAlias = dict[str, Any]
TaskConfig: TypeAlias = dict[str, Any]
PreparedTask: TypeAlias = tuple[tuple[Any, ...], dict[str, Any], TaskReport | None]
Point: TypeAlias = tuple[int, int]
Region: TypeAlias = tuple[int, int, int, int]
Screenshot: TypeAlias = NDArray[np.uint8]


class TaskExecutionRecord(TypedDict):
    task: str
    status: str
    report: NotRequired[Any]  # Legacy task methods may return values other than reports.
    error: NotRequired[str]
    duration_seconds: NotRequired[float]

# Party-source gates are not configurable. Every task may field a guide party
# whose build fields the guide leaves undeclared (judged by the battle), a
# party that a guide carries into the next phase, and member variants; an
# event first clear may start without recovery on the stamina it holds. Old
# config keys with these names are ignored. Event first clears still never
# fall back to the account's saved team when no guide party exists.
FIXED_SOURCE_POLICY = dict(
    allow_local_trials=True, allow_phase_continuation_trials=True,
    allow_limited_phase_continuation_trials=True, allow_party_variants=True,
    require_source_settings=False, first_clear_without_recovery=True)


class BaseTask(metaclass=ABCMeta):
    """Recognition-independent task contract, configuration and runtime context."""

    config_section: ClassVar[str | None] = None
    config_attribute: ClassVar[str | None] = None
    requires_home: ClassVar[bool] = False
    name: ClassVar[str]

    def task_options(self) -> TaskOptions:
        """One configuration path for daily dispatch and standalone commands."""
        config = getattr(self.robot, 'task_config', {})
        legacy = getattr(self.robot, self.config_attribute, {}) if self.config_attribute else {}
        options = copy.deepcopy(config.get(self.config_section, legacy) if self.config_section else legacy)
        if isinstance(options, dict):
            options.update(FIXED_SOURCE_POLICY)
        output = getattr(self.robot, '_task_output', None)
        if output is not None:
            options['output'] = str(output)
        return options

    @classmethod
    def prepare(cls, config: TaskConfig, *args: Any, **kwargs: Any) -> PreparedTask:
        """Read-only preflight may return a report before connecting a device."""
        return args, kwargs, None

    def __init__(self, robot: 'Robot') -> None:
        self.robot = robot
        self.driver = robot.driver

    def __call__(self, *args: Any, **kwds: Any) -> Any:
        return self.run(*args, **kwds)

    def report_progress(self, label: str, current: int | None = None,
                        total: int | None = None) -> None:
        """Publish a business milestone without depending on image actions.

        Unknown-length OCR work reports a label with an indeterminate bar.
        Counts describe a bounded batch, not a claim that the game is complete.
        """
        if not label or not isinstance(label, str):
            raise ValueError('进度说明不能为空')
        if (current is None) != (total is None):
            raise ValueError('进度计数与总数必须同时提供')
        if total is not None and (not isinstance(total, int) or isinstance(total, bool)
                                  or not isinstance(current, int) or isinstance(current, bool)
                                  or total < 1 or not 0 <= current <= total):
            raise ValueError('进度必须满足 0 ≤ 当前数 ≤ 正整数总数')
        data = {'label': label, 'unit': 'task'}
        if total is not None:
            data.update(current=current, total=total)
        emit('progress', scope='action', **data)

    @abstractmethod
    def run(self, *args: Any, **kwargs: Any) -> Any:
        pass


@dataclass
class Event:
    startTimestamp: float
    endTimestamp: float
    name: str
    extras: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        start = datetime.fromtimestamp(self.startTimestamp, SERVER_TIMEZONE)
        end = datetime.fromtimestamp(self.endTimestamp, SERVER_TIMEZONE)
        label = self.name + ('（长期配置）' if self.extras.get('schedule_only') else '')
        return f"{label}:{start:%Y/%m/%d %H:%M:%S} - {end:%Y/%m/%d %H:%M:%S}"


@dataclass
class EventNews:
    freeGacha: Optional[Event] = None  # 免费扭蛋
    tower: Optional[Event] = None  # 露娜塔
    dropItemNormal: Optional[Event] = None  # 普通关卡掉落活动
    dropItemHard: Optional[Event] = None # 困难关卡掉落活动
    hatsune: Optional[Event] = None  # 剧情活动
    clanBattle: Optional[Event] = None  # 公会战
    secretDungeon: Optional[Event] = None # 特别地下城
    revival: Optional[Event] = None # 单独查询复刻，避免与同期新活动互相覆盖
    abyssSubjugation: Optional[Event] = None  # 深渊讨伐战，区别于常驻深域
    battleStadium: Optional[Event] = None  # 斗技场：包含结束后的报酬领取期
    collaborationRaid: Optional[Event] = None  # 联动讨伐：mre_schedule
    source: dict[str, Any] = field(default_factory=dict)  # 静态前置信息的版本、来源和缓存状态


class TimeLimitTask(BaseTask):
    '''
    时限任务
    '''

    @staticmethod
    @abstractmethod
    def valid(event_news: EventNews, args: list[Any] | None = None) -> tuple[type[BaseTask], list[Any] | None] | None:
        pass

    @staticmethod
    def event_valid(event: Event | None) -> bool:
        if not event:
            return False
        return event.startTimestamp <= time.time() <= event.endTimestamp

    @staticmethod
    def event_first_day(event: Event | None) -> bool:
        if not event:
            return False
        current_time = time.time()
        if event.startTimestamp <= current_time <= event.endTimestamp:
            return (
                datetime.fromtimestamp(current_time, SERVER_TIMEZONE).date()
                == datetime.fromtimestamp(event.startTimestamp, SERVER_TIMEZONE).date()
            )
        return False

    @staticmethod
    def event_last_day(event: Event | None) -> bool:
        if not event:
            return False
        return 0 < event.endTimestamp - time.time() < 86400
