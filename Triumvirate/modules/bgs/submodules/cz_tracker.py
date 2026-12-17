import functools
import time
import tkinter as tk
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from enum import auto, Enum
from tkinter import ttk
from typing import Any, Literal

from Triumvirate.core.context import GameState, PluginContext
from Triumvirate.core.shortcuts import _translate
from Triumvirate.lib.journal import JournalEntry
from Triumvirate.lib.module import Module
from Triumvirate.lib.ui_utils import AutohidingFrame
from Triumvirate.modules.bgs.submodules.base import BGSSubmodule
from Triumvirate.modules.legacy import URL_GOOGLE


def mainthread(func):
    @functools.wraps(func)
    def wrapper(*args):
        from tkinter import _default_root  # pyright: ignore[reportAttributeAccessIssue]
        _default_root.after(0, func, *args)
    return wrapper


MINIMUM_SPACE_KILLS = 5
MINIMUM_ONFOOT_KILLS = 20


INTENSITY_TRANSLATIONS = {
    "High": _translate("High intensity"),
    "Medium": _translate("Medium intensity"),
    "Low": _translate("Low intensity"),
    "_unknown": _translate("??? intensity")
}


@dataclass
class Conflict:
    cmdr: str
    conflict_type: Literal['Space', 'OnFoot']
    system: str
    intensity: Literal['Low', 'Medium', 'High'] | None = None
    kills: int = 0
    bonds: int = 0
    timestamp_started: datetime | None = None
    timestamp_finished: datetime | None = None
    ally_faction: str | None = None
    enemy_faction: str | None = None
    winner_faction: str | None = None
    on_foot_body: str | None = None
    on_foot_settlement: str | None = None
    on_foot_deaths: int | None = None


class DisplayTimer:
    """
    Таймер/секундомер без накопления дрейфа, обновляющий `tk.StringVar`.
    Не потокобезопасен! Все методы должны вызываться только из главного потока. Дружно передаём привет tkinter.

    :param master: Виджет, к которому будет обращаться таймер для вызова `.after()`.
    :param stringvar: `tk.StringVar`, значение которой будет обновлять таймер.
    :param initial_value: Начальное значение таймера (в секундах).
    :param decreasing: Определяет поведение таймера/секундомера; по умолчанию `True`, т.е. класс действует как первый.
        При `decreasing==False` значение счётчика будет увеличиваться бесконечно до вызова `stop`, а `callback` никогда не будет
        вызван, даже если задан. При `decreasing==True` `initial_value` обязан быть больше 0.
    :param pattern: Строка, которая будет передана в `stringvar`. Обязана иметь плейсхолдер `{var}` для подстановки значения таймера.
    :param format_to_mmss: Определяет, будет ли значение таймера форматировано в минуты и секунды (`01:15`) (по-умолчанию)
        или же отображаться как чистое число секунд (`75`).
    :param callback: Функция, которая будет вызвана при достижении таймера нуля (при `decreasing==True`).

    :raises ValueError: Если вы попытаетесь создать нисходящий таймер (`decreasing==True`) с начальным значением меньше или равным нулю
        (`initial_value<=0`).
    :raises ValueError: Если `pattern` не будет содержать плейсхолдера `{val}`.
    """

    def __init__(
        self,
        master: tk.Misc,
        stringvar: tk.StringVar,
        initial_value: int,
        decreasing: bool = True,
        pattern: str = r"{val}",
        format_to_mmss: bool = True,
        callback: Callable | None = None,
    ):
        if decreasing and initial_value <= 0:
            raise ValueError("initial value must be > 0 for a decreasing timer")
        if r"{val}" not in pattern:
            raise ValueError(r"pattern must contain '{val}' placeholder")
        self._master = master
        self._var = stringvar
        self._initial_value_ms = initial_value * 1000
        self._decreasing = decreasing
        self._pattern = pattern
        self._format = format_to_mmss
        self._callback = callback
        self._started = False
        self._finished = False
        # инициализируется после запуска
        self._started_at_ms: int | None = None

    def start(self):
        """
        Запускает таймер.
        """
        if not self._started:
            self._started = True
            self._started_at_ms = self._monotonic_ms()
            self._master.after(0, self._tick)

    def stop(self):
        """
        Досрочно прерывает выполнение таймера. callback не вызывается.
        """
        self._finished = True

    @staticmethod
    def _monotonic_ms():
        return time.monotonic_ns() // 1_000_000

    def _tick(self):
        if self._finished:
            return

        elapsed_ms = self._monotonic_ms() - self._started_at_ms  # pyright: ignore[reportOperatorIssue]
        if self._decreasing:
            value = max(0, round((self._initial_value_ms - elapsed_ms) / 1000))
        else:
            value = round((self._initial_value_ms + elapsed_ms) / 1000)

        if self._format:
            minutes, seconds = divmod(value, 60)
            value = f"{minutes:02d}:{seconds:02d}"
        else:
            value = str(value)
        self._var.set(self._pattern.format(val=value))

        if self._decreasing and elapsed_ms >= self._initial_value_ms:
            self._finished = True
            if self._callback:
                self._callback()
            return

        next_tick = 1000 - elapsed_ms % 1000
        if next_tick <= 100:
            next_tick += 1000
        if self._decreasing:
            remaining_ms = self._initial_value_ms - elapsed_ms
            self._master.after(min(next_tick, remaining_ms), self._tick)
        else:
            self._master.after(next_tick, self._tick)


class _UIState(Enum):
    HIDDEN = auto()
    ACTIVE = auto()
    CHOOSING_WINNER = auto()
    ENDED = auto()


class ConflictInfoFrame(tk.Frame):
    # Каюсь: эта хрень была сделана нейронкой, точнее, переписана с моего старого кода.
    # Сил бодаться с tkinter у меня к тому моменту уже не осталось, поэтому так.

    def __init__(
        self,
        parent: tk.Widget,
        row: int,
        ally_callback: Callable[[Conflict], Any],
        enemy_callback: Callable[[Conflict], Any],
    ):
        super().__init__(parent)
        self.grid_columnconfigure(0, weight=1)
        self.row = row
        self._ally_chosen_callback = ally_callback
        self._enemy_chosen_callback = enemy_callback

        self._state = _UIState.HIDDEN
        self._conflict: Conflict | None = None
        self._winner_choice_pending = False

        self._elapsed_timer: DisplayTimer | None = None
        self._close_timer: DisplayTimer | None = None

        # шапка: статус и таймер
        self._status_label = tk.Label(self)
        self._time_var = tk.StringVar()
        self._time_label = tk.Label(self, textvariable=self._time_var)
        self._status_label.grid(row=0, column=0, sticky="NWSE")
        self._time_label.grid(row=1, column=0, sticky="NWSE")

        # верхняя таблица с информацией
        self.info_frame = tk.Frame(self)
        self.info_frame.grid_columnconfigure(0, weight=1)
        self.info_frame.grid_columnconfigure(1, weight=1)
        self.info_frame.grid(row=2, column=0, sticky="NWSE")

        self._location_label = tk.Label(self.info_frame)
        self._intensity_label = tk.Label(self.info_frame)
        self._location_label.grid(row=0, column=0, sticky="W", padx=(0, 10))
        self._intensity_label.grid(row=0, column=1, sticky="E", padx=(10, 0))

        # эти показываются только для пеших конфликтов
        self._settlement_label = tk.Label(self.info_frame)
        self._deaths_label = tk.Label(self.info_frame)

        self._kills_label = tk.Label(self.info_frame)
        self._bonds_label = tk.Label(self.info_frame)
        self._kills_label.grid(row=2, column=0, sticky="W", padx=(0, 10))
        self._bonds_label.grid(row=2, column=1, sticky="E", padx=(10, 0))

        # фрейм с предупреждениями
        self.hints_frame = AutohidingFrame(self, grid_options={"row": 3, "column": 0, "sticky": "NWSE"})
        self.hints_frame.grid_columnconfigure(0, weight=1)
        self._factions_unknown_label = tk.Label(self.hints_frame, text=_translate("<FACTIONS_UNKNOWN_LABEL_TEXT>"))
        self._intensity_unknown_label = tk.Label(self.hints_frame, text=_translate("<INTENSITY_UNKNOWN_LABEL_TEXT>"))
        self._winner_unknown_label = tk.Label(self.hints_frame, text=_translate("<WINNER_UNKNOWN_LABEL_TEXT>"))

        # фрейм фракций
        self.factions_frame = tk.Frame(self)
        self.factions_frame.grid_columnconfigure(0, weight=1, uniform="trmv_cztr_factions")
        self.factions_frame.grid_columnconfigure(1, weight=1, uniform="trmv_cztr_factions")

        self._ally_frame = tk.Frame(self.factions_frame, relief=tk.GROOVE, bd=2, padx=8, pady=4)
        self._ally_frame.grid_columnconfigure(0, weight=1)
        self._ally_frame.grid_rowconfigure(1, weight=1)
        self._ally_frame.grid(row=0, column=0, sticky="NWSE")

        self._enemy_frame = tk.Frame(self.factions_frame, relief=tk.GROOVE, bd=2, padx=8, pady=4)
        self._enemy_frame.grid_columnconfigure(0, weight=1)
        self._enemy_frame.grid_rowconfigure(1, weight=1)
        self._enemy_frame.grid(row=0, column=1, sticky="NWSE")

        self._ally_winner_label = tk.Label(self._ally_frame, text=_translate("WINNER"), fg="green")
        self._ally_faction_label = tk.Label(self._ally_frame, fg="green")
        self._ally_choose_btn = ttk.Button(
            self._ally_frame, text=_translate("Choose"), command=lambda: self._on_choose_winner(is_ally=True)
        )
        self._ally_faction_label.grid(row=1, column=0, sticky="NWSE")

        self._enemy_winner_label = tk.Label(self._enemy_frame, text=_translate("WINNER"), fg="red")
        self._enemy_faction_label = tk.Label(self._enemy_frame, fg="red")
        self._enemy_choose_btn = ttk.Button(
            self._enemy_frame, text=_translate("Choose"), command=lambda: self._on_choose_winner(is_ally=False)
        )
        self._enemy_faction_label.grid(row=1, column=0, sticky="NWSE")

        # кнопка скрытия фрейма после завершения конфликта
        self._close_btn_var = tk.StringVar()
        self.close_button = ttk.Button(self, textvariable=self._close_btn_var, command=self._on_close_clicked)


    @mainthread
    def set_state_conflict_started(self, conflict: Conflict):
        self._stop_timers()
        self._state = _UIState.ACTIVE
        self._conflict = conflict
        self._winner_choice_pending = False

        self._time_var.set("00:00")
        self._elapsed_timer = DisplayTimer(
            master=self,
            stringvar=self._time_var,
            initial_value=0,
            decreasing=False,
            pattern="{val}",
            format_to_mmss=True,
        )
        self._elapsed_timer.start()
        self._render()

    @mainthread
    def update_conflict_data(self, conflict: Conflict):
        if self._state not in (_UIState.ACTIVE, _UIState.CHOOSING_WINNER):
            return
        self._conflict = conflict
        self._render()

    @mainthread
    def set_state_winner_unknown(self, conflict: Conflict):
        if self._state != _UIState.ACTIVE:
            return
        self._stop_elapsed_timer()
        self._state = _UIState.CHOOSING_WINNER
        self._conflict = conflict
        self._winner_choice_pending = False
        self._render()

    @mainthread
    def set_state_conflict_ended(self, conflict: Conflict):
        if self._state not in (_UIState.ACTIVE, _UIState.CHOOSING_WINNER):
            return
        self._stop_timers()
        self._state = _UIState.ENDED
        self._conflict = conflict
        self._winner_choice_pending = False

        self._close_timer = DisplayTimer(
            master=self,
            stringvar=self._close_btn_var,
            initial_value=59,
            decreasing=True,
            pattern=_translate("Close ({val})"),
            format_to_mmss=False,
            callback=self._on_close_clicked,
        )
        self._close_timer.start()
        self._render()


    def _on_close_clicked(self):
        if self._state != _UIState.ENDED:
            return
        self._stop_timers()
        self._state = _UIState.HIDDEN
        self._conflict = None
        self._render()

    def _on_choose_winner(self, is_ally: bool):
        if self._state != _UIState.CHOOSING_WINNER or self._conflict is None or self._winner_choice_pending:
            return
        self._winner_choice_pending = True
        self._render()
        callback = self._ally_chosen_callback if is_ally else self._enemy_chosen_callback
        callback(self._conflict)

    def _render(self):
        if self._state == _UIState.HIDDEN or self._conflict is None:
            self._set_visible(self, False)
            return

        c = self._conflict
        is_on_foot = c.conflict_type == "OnFoot"
        has_factions = bool(c.ally_faction and c.enemy_faction)

        # 1. Обновление текстов
        if self._state == _UIState.ACTIVE:
            status_text = _translate("IN CONFLICT")
        elif self._state == _UIState.ENDED and not c.winner_faction:
            status_text = _translate("Conflict left early")
        else:
            status_text = _translate("Conflict ended")
        self._set_text(self._status_label, status_text)

        location = (c.on_foot_body if is_on_foot else c.system) or ""
        self._set_text(self._location_label, location)
        self._set_text(self._intensity_label, INTENSITY_TRANSLATIONS[c.intensity or "_unknown"])

        if is_on_foot:
            self._set_text(self._settlement_label, c.on_foot_settlement or "")
            self._set_text(self._deaths_label, _translate("{n} deaths").format(n=c.on_foot_deaths or 0))

        self._set_text(self._kills_label, _translate("{n} kills").format(n=c.kills))
        self._set_text(self._bonds_label, _translate("{n}cr").format(n=f"{c.bonds:,}"))

        if has_factions:
            self._set_text(self._ally_faction_label, c.ally_faction or "")
            self._set_text(self._enemy_faction_label, c.enemy_faction or "")

        # 2. Обновление видимости и состояний виджетов
        self._set_visible(self._settlement_label, is_on_foot, row=1, column=0, sticky="W", padx=(0, 10))
        self._set_visible(self._deaths_label, is_on_foot, row=1, column=1, sticky="E", padx=(10, 0))

        self._set_visible(self._factions_unknown_label, not has_factions, row=0, column=0, sticky="W")
        self._set_visible(self._intensity_unknown_label, c.intensity is None, row=1, column=0, sticky="W")
        self._set_visible(
            self._winner_unknown_label,
            self._state == _UIState.CHOOSING_WINNER,
            row=2, column=0, sticky="W",
        )

        self._set_visible(self.factions_frame, has_factions, row=4, column=0, sticky="NWSE")

        show_winner = self._state == _UIState.ENDED and bool(c.winner_faction)
        self._set_visible(
            self._ally_winner_label,
            show_winner and c.winner_faction == c.ally_faction,
            row=0, column=0, sticky="NWSE",
        )
        self._set_visible(
            self._enemy_winner_label,
            show_winner and c.winner_faction == c.enemy_faction,
            row=0, column=0, sticky="NWSE",
        )

        show_choose = self._state == _UIState.CHOOSING_WINNER
        btn_state = "disabled" if self._winner_choice_pending else "normal"
        self._ally_choose_btn.configure(state=btn_state)
        self._enemy_choose_btn.configure(state=btn_state)
        self._set_visible(self._ally_choose_btn, show_choose, row=2, column=0, sticky="NWSE")
        self._set_visible(self._enemy_choose_btn, show_choose, row=2, column=0, sticky="NWSE")

        self._set_visible(self.close_button, self._state == _UIState.ENDED, row=5, column=0, sticky="NWSE")
        self._set_visible(self, True, row=self.row, column=0, sticky="NWSE")

    def _stop_elapsed_timer(self):
        if self._elapsed_timer:
            self._elapsed_timer.stop()
            self._elapsed_timer = None

    def _stop_timers(self):
        self._stop_elapsed_timer()
        if self._close_timer:
            self._close_timer.stop()
            self._close_timer = None

    @staticmethod
    def _set_text(label: tk.Label, text: str):
        if label.cget("text") != text:
            label.configure(text=text)

    @staticmethod
    def _set_visible(widget: tk.Widget, visible: bool, **grid_opts):
        is_mapped = bool(widget.winfo_manager())
        if visible and not is_mapped:
            widget.grid(**grid_opts)
        elif not visible and is_mapped:
            widget.grid_remove()


class CZTracker(Module, BGSSubmodule):
    @property
    def localized_name(self) -> str:
        return _translate("Combat zone tracker")

    def __init__(self, ui_row: int):
        self.__gui = ConflictInfoFrame(
            parent=self.core.ui_frame,
            row=ui_row,
            ally_callback=self.__ally_winner_button_callback,
            enemy_callback=self.__enemy_winner_button_callback,
        )
        self.conflict: Conflict | None = None
        self.gamemode: Literal['Open', 'Group', 'Solo'] = 'Open'  # если наверняка не знаем, будем предполагать небезопасный вариант
        self._on_foot_died: bool | None = None


    def on_journal_entry(self, entry: JournalEntry):
        if GameState.gamemode != 'MainGame':
            return
        raw = entry.data
        event = raw["event"]
        match event:
            case "LoadGame": self.gamemode = raw["GameMode"]
            case "SupercruiseDestinationDrop": self.on_supercruise_drop(raw)
            case "ApproachSettlement": self.on_settlement_approached(raw)
            case "DropshipDeploy": self.on_dropship_deploy(raw)
            case "FactionKillBond": self.on_kill(raw)
            case "StartJump": self.end_conflict(raw)
            case "BookDropship" | "BookTaxi": self.on_book_dropship(raw)
            case "Music": self.on_music_event(raw)
            case "Shutdown" | "Died" | "SelfDestruct": self.end_conflict(raw, early=True)


    def on_dashboard_entry(self, cmdr: str | None, is_beta: bool, entry: dict):
        if GameState.gamemode != 'MainGame':
            return
        if self.conflict is None or self.conflict.conflict_type != "OnFoot":
            return
        if GameState.health == 0.0 and not self._on_foot_died:  # флаг нужен, чтобы только один раз смерть засчитать
            self._on_foot_died = True
            self.conflict.on_foot_deaths += 1  # pyright: ignore[reportOperatorIssue]
            PluginContext.logger.debug(f"Detected in-conflict death ({self.conflict.on_foot_deaths} total).")
            self.__gui.update_conflict_data(self.conflict)


    def on_supercruise_drop(self, entry: dict):
        signal: str = entry["Type"]
        if "$Warzone_PointRace" not in signal:
            return
        # "$Warzone_PointRace_High:#index=1;"
        intensity: str = signal.removeprefix("$Warzone_PointRace_").split(":")[0]
        if intensity == "Med":
            intensity = "Medium"
        self.conflict = Conflict(
            cmdr=GameState.cmdr,  # pyright: ignore[reportArgumentType]
            conflict_type='Space',
            system=GameState.system,  # pyright: ignore[reportArgumentType]
            intensity=intensity,  # pyright: ignore[reportArgumentType]
            timestamp_started=datetime.fromisoformat(entry["timestamp"])
        )
        PluginContext.logger.debug(f"Entered space conflict: system: {self.conflict.system}, intensity {self.conflict.intensity}.")
        self.__gui.set_state_conflict_started(self.conflict)


    def on_settlement_approached(self, entry: dict):
        if self.conflict is not None:
            return
        if not (
            entry["StationFaction"].get("FactionState", "") in ("War", "CivilWar")
            and "dock" not in entry["StationServices"]
        ):
            return
        self.conflict = Conflict(
            cmdr=GameState.cmdr,  # pyright: ignore[reportArgumentType]
            conflict_type='OnFoot',
            system=GameState.system,  # pyright: ignore[reportArgumentType]
            on_foot_body=entry["BodyName"],
            on_foot_settlement=entry["Name"],
            on_foot_deaths=0
        )
        self._on_foot_died = False
        PluginContext.logger.debug(
            f"Entered on-foot conflict: body {self.conflict.on_foot_body}, settlement {self.conflict.on_foot_settlement}."
        )


    def on_dropship_deploy(self, entry: dict):
        if self.conflict is None:
            return
        self._on_foot_died = False
        if self.conflict.timestamp_started is None:
            self.conflict.timestamp_started = datetime.fromisoformat(entry["timestamp"])
            PluginContext.logger.debug("Conflict started.")
            self.__gui.set_state_conflict_started(self.conflict)


    def on_kill(self, entry: dict):
        if self.conflict is None:
            return
        self.conflict.ally_faction = entry["AwardingFaction"]
        self.conflict.enemy_faction = entry["VictimFaction"]
        reward = entry["Reward"]
        self.conflict.bonds += reward
        self.conflict.kills += 1
        PluginContext.logger.debug(
            f"Conflict kill: awarding {self.conflict.ally_faction}, victim {self.conflict.enemy_faction}. "
            f"Bonds: {self.conflict.bonds} (+{reward})."
        )
        if self.conflict.conflict_type == "OnFoot" and not self.conflict.intensity:
            if 1896 <= reward < 4172:
                self.conflict.intensity = "Low"
            elif 11858 <= reward <= 33762:
                self.conflict.intensity = "Medium"
            elif 39642 <= reward <= 87362:
                self.conflict.intensity = "High"
            PluginContext.logger.debug(f"Intensity set to {self.conflict.intensity}.")
        self.__gui.update_conflict_data(self.conflict)


    def on_book_dropship(self, entry: dict):
        if self.conflict is None:
            return
        if entry.get("Retreat") is True:
            if GameState.health == 0.0:
                PluginContext.logger.debug("Detected retreat after death, conflict left prematurely.")
                self.end_conflict(entry, early=True)
            else:
                PluginContext.logger.debug("Detected retreat, conflict ended.")
                self.end_conflict(entry)


    def on_music_event(self, entry: dict):
        if self.conflict is None or entry["MusicTrack"] != "MainMenu":
            return
        # в космических это досрочный выход
        # в пеших - возможный релог после завершения
        if self.conflict.conflict_type == "Space":
            PluginContext.logger.debug("Detected exiting to main menu, conflict ended prematurely.")
            self.end_conflict(entry, early=True)
        else:
            PluginContext.logger.debug("Detected exiting to main menu, assuming relog. Conflict ended.")
            self.end_conflict(entry, early=False)


    def end_conflict(self, entry: dict, early: bool = False):
        self._on_foot_died = None
        if self.conflict is None:
            return
        if early:
            self.__gui.set_state_conflict_ended(self.conflict)
            self.conflict = None
            return
        if self.conflict.timestamp_started is None:
            PluginContext.logger.error("timestamp_finished was None on conflict end!")
            PluginContext.notifier.display(_translate("Conflict results couldn't be processed due to an internal error."))
            self.__gui.set_state_conflict_ended(self.conflict)
            self.conflict = None
            return

        self.conflict.timestamp_finished = datetime.fromisoformat(entry["timestamp"])
        lasted_for = (self.conflict.timestamp_finished - self.conflict.timestamp_started).seconds
        PluginContext.logger.debug(f"Conflict lasted for {lasted_for} seconds.")

        kills_needed = MINIMUM_SPACE_KILLS if self.conflict.conflict_type == 'Space' else MINIMUM_ONFOOT_KILLS
        if self.conflict.kills < kills_needed:
            # недостаточно убийств - досрочный выход
            PluginContext.logger.debug(f"Not enough kills ({self.conflict.kills}/{kills_needed}). Assuming premature leaving.")
            self.__gui.set_state_conflict_ended(self.conflict)
            self.conflict = None
            return

        if self.gamemode == 'Open':
            PluginContext.logger.debug(
                "Game mode is Open or unknown. Can't be sure the ally faction won. Asking the user for confirmation."
            )
            self.__gui.set_state_winner_unknown(self.conflict)
        else:
            PluginContext.logger.debug(f"Game mode is {self.gamemode}, assuming that the ally faction won.")
            self.conflict.winner_faction = self.conflict.ally_faction
            self.__gui.set_state_conflict_ended(self.conflict)
            self._send_conflict_info(self.conflict)
        self.conflict = None


    def _send_conflict_info(self, conflict: Conflict):
        match conflict.intensity:
            case "Low":     weight = 0.25
            case "Medium":  weight = 0.5
            case "High":    weight = 1
            case _:         weight = 0.25
        url = f'{URL_GOOGLE}/1FAIpQLSepTjgu1U8NZXskFbtdCPLuAomLqmkMAYCqk1x0JQG9Btgb9A/formResponse'
        params = {
            "entry.1673815657": conflict.timestamp_started,
            "entry.1896400912": conflict.timestamp_finished,
            "entry.1178049789": conflict.cmdr,
            "entry.721869491": conflict.system,
            # "entry.1671504189": conflict.conflict_type,
            "entry.461250117": conflict.on_foot_settlement,
            "entry.428944810": conflict.intensity,
            "entry.1396326275": str(weight).replace('.', ','),
            "entry.1674382418": conflict.ally_faction,
            "entry.1383403456": conflict.winner_faction,
            "usp": "pp_url"
        }

        # TODO: убрать после перехода на сервер. Фикс для совместимости со старыми данными таблицы
        conflict_type = 'Foot' if conflict.conflict_type == 'OnFoot' else conflict.conflict_type
        params["entry.1671504189"] = conflict_type

        self.send_bgs_report(url, params, conflict.system)


    def __ally_winner_button_callback(self, conflict: Conflict):
        PluginContext.logger.debug("User stated that the ally faction won.")
        conflict.winner_faction = conflict.ally_faction
        self.__gui.set_state_conflict_ended(conflict)
        self._send_conflict_info(conflict)


    def __enemy_winner_button_callback(self, conflict: Conflict):
        PluginContext.logger.debug("User stated that the enemy faction won.")
        conflict.winner_faction = conflict.enemy_faction
        self.__gui.set_state_conflict_ended(conflict)
        self._send_conflict_info(conflict)
