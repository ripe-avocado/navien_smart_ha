"""온도형 매트의 온도조절기 (`heatControl.unit` 이 `0.5C` · `1.0C`).

온도형은 `temperature.current` 를 함께 보내주므로 `climate` 가 맞다 — 서모스탯
카드의 현재 온도 칸이 채워진다.

단계형(`1.0L`)은 이 플랫폼을 만들지 않는다. 현재값이 오지 않아 카드 절반이 비고,
단계를 도(°)로 표시하면 사용자가 오해한다. 그쪽은 `number` 슬라이더를 쓴다.

**주의 — 온도형 매트를 직접 눌러본 적은 없다.** 집에 단계형만 있다. 사계절
모델(EMF520)의 난방·냉방 표시와 제어는 **제보로 확인됐다.**
구조는 앱 코드로 확정했으나, 특히 `enable: false` 전송은 확인하지 못했다.
"""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity_platform import (
    AddConfigEntryEntitiesCallback,
    async_get_current_platform,
)

from . import NavienSmartConfigEntry
from .boiler import BoilerDevice
from .const import (
    BOILER_CMD_DAY_CYCLE,
    BOILER_CMD_GOOUT,
    BOILER_CMD_HOTWATER_ONLY,
    BOILER_CMD_INSIDE,
    BOILER_CMD_ONDOL,
    BOILER_CMD_POWER_OFF,
    BOILER_CMD_POWER_ON,
    BOILER_CMD_TIME_CYCLE,
    BOILER_MODE_DAY_CYCLE,
    BOILER_MODE_GOOUT,
    BOILER_MODE_HOTWATER_ONLY,
    BOILER_MODE_TIME_CYCLE,
    BOILER_RESERVATION_PRESET_MODELS,
    BOILER_MODE_INSIDE,
    BOILER_MODE_OFF,
    BOILER_MODE_ONDOL,
    MODE_HEAT,
    SERVICE_SET_DAY_CYCLE,
    ZONE_NAMES,
)
from .coordinator import NavienSmartCoordinator
from .entity import BoilerEntity, NavienSmartEntity, async_track_boilers
from .models import NavienDevice
from .sensor import room_name


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NavienSmartConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_get_current_platform().async_register_entity_service(
        SERVICE_SET_DAY_CYCLE, {vol.Required("schedule"): cv.string}, _async_set_day_cycle
    )
    entities: list[NavienSmartThermostat] = []
    for device in (coordinator.data or {}).values():
        control = device.heat_control
        if control is None or not control.is_celsius:
            continue
        entities.extend(
            NavienSmartThermostat(coordinator, device, zone) for zone in device.zones
        )
    async_add_entities(entities)
    async_track_boilers(
        hass,
        entry,
        coordinator,
        lambda b: (
            []
            if not coordinator.boiler_controllable(b)
            # 각방은 방마다 온도조절기 (Hi v0.29.0 · NRM-35D v0.31.0). 보일러 전체 상태가 없다.
            else [
                BoilerRoomParamThermostat(coordinator, b, room)
                for room in range(1, b.room_count + 1)
            ]
            if b.is_room_param
            else [BoilerRoomThermostat(coordinator, b, room) for room in range(1, b.room_count + 1)]
            if b.is_hi
            else [BoilerThermostat(coordinator, b)]
        ),
        async_add_entities,
    )


async def _async_set_day_cycle(entity: ClimateEntity, call: ServiceCall) -> None:
    """24시간예약 시간표 쓰기. 매트 · 각방을 골랐으면 알아볼 수 있게 거절한다."""
    if not isinstance(entity, BoilerThermostat):
        raise HomeAssistantError("24시간예약 시간표는 NR-35D 의 난방 온도조절기에만 쓸 수 있습니다.")
    await entity.async_set_day_cycle(call.data["schedule"])


class NavienSmartThermostat(NavienSmartEntity, ClimateEntity):
    """구역 하나의 난방 온도."""

    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )

    def __init__(
        self,
        coordinator: NavienSmartCoordinator,
        device: NavienDevice,
        zone: str,
    ) -> None:
        super().__init__(coordinator, device)
        self._zone = zone
        self._attr_unique_id = f"{device.device_id}_{zone}_thermostat"

        label = device.zone_names.get(zone) or ZONE_NAMES.get(zone, zone)
        self._attr_name = label if device.is_double else "난방"

        # 범위를 `__init__` 에 고정하지 않는다. 사계절 모델은 사용자가 앱에서
        # WARM/COOL 을 바꾸면 **범위 자체가 갈린다** (난방 28~45 / 냉방 20~35).
        # 고정해두면 냉방 설정값이 자기 최소값보다 낮아 카드가 깨진다.
        assert device.heat_control is not None  # setup 에서 걸러진다

    @property
    def _control(self) -> Any:
        """지금 적용되는 제어 서술자. 냉방이면 `coolControl`."""
        device = self.device
        return device.active_control if device is not None else None

    @property
    def hvac_modes(self) -> list[HVACMode]:
        """냉방 중에는 냉방만, 그 밖에는 난방만 보여준다.

        `season`(WARM/COOL) 은 **앱에서 고르는 모드**이고 우리가 바꾸는 방법을
        확인하지 못했다. 그래서 HA 에서 난방↔냉방 전환을 제공하지 않는다 —
        고를 수 있는 것처럼 보이면 눌렀을 때 아무 일도 안 일어난다.
        """
        device = self.device
        cooling = device is not None and device.is_cooling
        return [HVACMode.OFF, HVACMode.COOL if cooling else HVACMode.HEAT]

    @property
    def min_temp(self) -> float:
        control = self._control
        return float((control.range_min if control else None) or 20)

    @property
    def max_temp(self) -> float:
        control = self._control
        return float((control.range_max if control else None) or 45)

    @property
    def target_temperature_step(self) -> float:
        control = self._control
        return control.step if control else 0.5

    @property
    def available(self) -> bool:
        """냉방 중에도 쓴다.

        v0.9.0 까지는 냉방이면 손을 뗐다 — 값 체계를 몰랐기 때문이다. 이제
        `coolControl`(범위·간격·고온경고선)이 서버에서 오고, 설정값이 난방과 같은
        `heater.<구역>.temperature.set` 으로 오는 것을 실기기 제보로 관측했다.

        다만 `season` 이 **`SEASON_SUMMER`(2)** 일 때만 냉방으로 다룬다. 값이
        없거나 모르는 값이면 난방으로 두므로, 잘못된 범위를 쓸 일이 없다.
        """
        return super().available

    @property
    def current_temperature(self) -> float | None:
        device = self.device
        return None if device is None else device.zone_current(self._zone)

    @property
    def target_temperature(self) -> float | None:
        device = self.device
        return None if device is None else device.zone_setting(self._zone)

    @property
    def hvac_mode(self) -> HVACMode | None:
        """기기 전원과 구역 `enable` 을 함께 본다.

        기기가 꺼져 있으면 구역이 켜져 있어도 난방하지 않는다.
        """
        device = self.device
        if device is None:
            return None
        # **모르는 것을 「꺼짐」이라 하지 않는다.** `is_on` 은 `operationMode` 가
        # 없을 때 `False` 를 돌려주는데, 그것을 그대로 쓰면 상태가 아직 안 온
        # 기기를 껐다고 단정한다 — 사계절 제보에서 좌우 모두 「꺼짐」으로 보인
        # 원인이다.
        if device.operation_mode is None:
            return None
        if not device.is_on:
            return HVACMode.OFF
        enabled = device.zone_enabled(self._zone)
        running = HVACMode.COOL if device.is_cooling else HVACMode.HEAT
        return running if enabled is not False else HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction | None:
        mode = self.hvac_mode
        if mode is None:
            return None
        if mode is HVACMode.HEAT:
            return HVACAction.HEATING
        if mode is HVACMode.COOL:
            return HVACAction.COOLING
        return HVACAction.OFF

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        device = self.device
        if device is None:
            return None
        attrs: dict[str, Any] = {"zone": self._zone}
        control = device.heat_control
        if control is not None and control.safe_value is not None:
            # 고온경고 기준선. 상한이 아니다.
            attrs["high_temp_warning_temperature"] = control.safe_value
        if device.is_four_season:
            attrs["four_season"] = True
            attrs["season"] = device.season
        return attrs

    @property
    def _target_zones(self) -> tuple[str, ...]:
        """이 조작이 적용될 구역 — **언제나 이 구역 하나다.**

        v0.9.0~v0.11.0 은 냉방+좌우분리면 두 구역에 같은 값을 보냈다. 근거는 앱
        안내문이었다.

            COOL 모드 — 매트의 좌우가 같은 온도로 동작합니다

        **모델 얘기를 빠뜨린 문구였다.** 나비엔 제품 페이지는 이렇게 적는다.

            0.5℃ 분리 냉난방 기술로 좌우 원하는 온도로
            해당 기능은 **사계절형 Pro 모델에만** 적용됩니다

        즉 Pro 는 냉방에서도 좌우가 따로 가고 Air 는 같이 간다. **모델별 동작을
        코드에 박아넣은 셈이었고**, 그건 이 통합이 하지 않기로 한 것이다.
        서버가 Pro/Air 를 알려주지도 않는다.

        그래서 **누르신 구역에만 보낸다.** 기기가 좌우를 묶어 도는 모델이면
        응답으로 두 값을 같게 돌려줄 것이고, 우리는 그것을 그대로 보여준다.
        **기기가 하는 일을 앞질러 정하지 않는다.**
        """
        return (self._zone,)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get("temperature")
        device = self.device
        if device is None or temperature is None:
            return
        value = float(temperature)
        zones = self._target_zones
        heater = device.build_heater_desired(
            changes={zone: value for zone in zones},
            enables={zone: True for zone in zones},
        )
        desired: dict[str, Any] = {"heater": heater}
        # **꺼져 있으면 온도만 저장한다** (v0.21.0). 앱 홈 카드가 그렇게 보낸다 —
        # `control-temp` 에 `operationMode` 가 없다. 기기는 그 값을 들고 있다가
        # 켤 때 그 온도로 시작한다 (EQM-580 제보자 실기기 확인). 단계형도 같다.
        #
        # 켜려면 HA 규칙대로 `hvac_mode` 를 함께 준다. 상태를 아직 모르면 예전처럼
        # 켜는 쪽으로 보낸다 — 켜져 있을 때 검증된 형태다.
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode is None:
            if device.operation_mode is None or device.is_on:
                desired["operationMode"] = MODE_HEAT
        elif hvac_mode != HVACMode.OFF:
            desired["operationMode"] = MODE_HEAT
        await self.coordinator.async_send(device, desired)
        if hvac_mode == HVACMode.OFF:
            await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        device = self.device
        if device is None:
            return
        zones = self._target_zones
        if hvac_mode is not HVACMode.OFF:
            # 난방이든 냉방이든 켜는 방법은 같다. 난방·냉방을 가르는 것은 `season`
            # 이고 그건 앱에서 고른다.
            #
            # **꺼져 있던 구역은 값도 함께 올려야 한다** (이슈 #16). 예전에는
            # `enable: true` 만 보내고 온도는 27.5(=꺼짐) 그대로 다시 보내서,
            # 기기 전원만 켜지고 그 구역은 꺼진 채로 남았다.
            await self.coordinator.async_send(device, device.build_zone_on(zones))
            return
        # **`enable: false` 만으로는 안 꺼진다** (이슈 #16). 값을 `off_value` 까지
        # 내려야 기기가 받는다. 남는 구역이 없으면 싱글은 전원을 끄고 좌우 분리는
        # 막는다 — 판단은 `build_zone_off` 안에 있다.
        await self.coordinator.async_send(device, device.build_zone_off(zones))


# -- 보일러 (제어를 켠 NR-6x · 실험 설정을 켠 NR-35D · NR-40D) -------------------

# 프리셋 이름 → (기능 Use 이름, operationMode)
_BOILER_PRESETS = (
    ("실내난방", "inside", BOILER_MODE_INSIDE),
    ("온돌난방", "ondol", BOILER_MODE_ONDOL),
    ("외출", "goout", BOILER_MODE_GOOUT),
    # NR-35D · NR-40D 만 (v0.28.2, #35). NR-6x 는 운전 모드 4 가 외출 · 온수전용을 함께
    # 뜻해 갈래가 달라 열지 않는다 (`_presets_for`).
    ("온수전용", "hotWater", BOILER_MODE_HOTWATER_ONLY),
    # NR-35D 만 (v0.30.0 베타, #37). 저장된 예약 값 그대로 그 모드로 바꾼다 — 시간표는 앱에서.
    ("반복예약", "timeCycleReservation", BOILER_MODE_TIME_CYCLE),
    ("24시간예약", "dayCycleReservation", BOILER_MODE_DAY_CYCLE),
)


# 속성 이름 → 상태 키. NR-35D 만 (v0.31.0, #37)
_RESERVATION_ATTRS = (
    ("day_cycle_reservation", "dayCycleReservationSetting"),
    ("time_cycle_reservation_hour", "timeCycleReservationSettingHour"),
    ("time_cycle_reservation_minute", "timeCycleReservationSettingMinute"),
)


class BoilerThermostat(BoilerEntity, ClimateEntity):
    """보일러 난방. 명령은 앱 코드로 확인했고, **NR-6x 두 대에서 실기기로 확인했다**
    (#20 NR-67D: 온돌 온도 · 전원 / #26 NR-60DS: 실내 · 온돌 · 외출 · 전원, 각 1~2초 안에 반영).

    온도를 바꾸면 그 난방 방식(실내/온돌)의 설정값이 바뀐다 — 앱의 슬라이더와
    같은 명령이다 (`inside-heat` · `ondol-heat`). 외출 중에 온도를 바꾸면 그
    난방으로 돌아간다(앱과 같은 명령이라 그렇게 될 것으로 본다 — 확인 전).
    전원을 다시 켜면 꺼지기 전 모드로 돌아온다 (#26: 외출 → 끔 → 켬 → 외출).
    """

    _attr_name = "난방"
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]

    def __init__(self, coordinator: NavienSmartCoordinator, boiler: BoilerDevice) -> None:
        super().__init__(coordinator, boiler)
        self._attr_unique_id = f"{boiler.device_id}_boiler_thermostat"
        self._presets = [
            name
            for name, use, mode in _BOILER_PRESETS
            if boiler.supports(use)
            and not (mode == BOILER_MODE_HOTWATER_ONLY and boiler.is_mgpp)
            and not (
                mode in (BOILER_MODE_TIME_CYCLE, BOILER_MODE_DAY_CYCLE)
                and boiler.model_code not in BOILER_RESERVATION_PRESET_MODELS
            )
        ]
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if self._presets:
            features |= ClimateEntityFeature.PRESET_MODE
            self._attr_preset_modes = list(self._presets)
        self._attr_supported_features = features

    def _kind(self, boiler: BoilerDevice) -> str | None:
        """온도를 맞추는 대상 — 지금 모드가 실내면 실내, 온돌이면 온돌.

        그 밖의 모드(외출·예약 등)면 온돌을 먼저 본다. #14 · #20 의 NR-67D 처럼
        실내난방이 없는 기기가 있기 때문이다.
        """
        mode = boiler.operation_mode
        if mode == BOILER_MODE_INSIDE and boiler.supports("inside"):
            return "inside"
        if mode == BOILER_MODE_ONDOL and boiler.supports("ondol"):
            return "ondol"
        if boiler.supports("ondol"):
            return "ondol"
        return "inside" if boiler.supports("inside") else None

    @property
    def hvac_mode(self) -> HVACMode | None:
        boiler = self.boiler
        on = None if boiler is None else boiler.is_on
        if on is None:
            return None
        return HVACMode.HEAT if on else HVACMode.OFF

    @property
    def hvac_action(self) -> HVACAction | None:
        boiler = self.boiler
        if boiler is None or boiler.is_on is None:
            return None
        if not boiler.is_on:
            return HVACAction.OFF
        # **불이 붙었을 때만 「난방 중」** (v0.25.0, `operationBusy`). 모드가 온돌이어도
        # 설정 온도에 닿아 쉬는 동안은 「대기」다. 값이 없으면 예전처럼 모드로 본다.
        burning = boiler.burning
        if burning is not None:
            return HVACAction.HEATING if burning else HVACAction.IDLE
        if boiler.operation_mode in (BOILER_MODE_INSIDE, BOILER_MODE_ONDOL):
            return HVACAction.HEATING
        return HVACAction.IDLE

    @property
    def preset_mode(self) -> str | None:
        boiler = self.boiler
        mode = None if boiler is None else boiler.operation_mode
        name = next((n for n, _, m in _BOILER_PRESETS if m == mode), None)
        return name if name in self._presets else None

    @property
    def current_temperature(self) -> float | None:
        boiler = self.boiler
        return None if boiler is None else boiler.value("insideTemperature")

    @property
    def target_temperature(self) -> float | None:
        boiler = self.boiler
        kind = None if boiler is None else self._kind(boiler)
        return None if kind is None else boiler.value(f"{kind}TemperatureSetting")

    @property
    def target_temperature_step(self) -> float:
        boiler = self.boiler
        kind = None if boiler is None else self._kind(boiler)
        return 1.0 if kind is None else boiler.step_for(kind)

    @property
    def min_temp(self) -> float:
        boiler = self.boiler
        kind = None if boiler is None else self._kind(boiler)
        found = None if kind is None else boiler.temperature_range(kind)
        return found[0] if found else 10.0

    @property
    def max_temp(self) -> float:
        boiler = self.boiler
        kind = None if boiler is None else self._kind(boiler)
        found = None if kind is None else boiler.temperature_range(kind)
        return found[1] if found else 85.0

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        boiler = self.boiler
        if boiler is None:
            return None
        attrs = {"operation_mode": boiler.mode_name(boiler.operation_mode), "beta": True}
        if boiler.model_code in BOILER_RESERVATION_PRESET_MODELS:
            # 조절기에 저장된 예약 값, 받은 그대로 (v0.31.0, #37)
            for name, key in _RESERVATION_ATTRS:
                if (value := boiler.status.get(key)) is not None:
                    attrs[name] = value
        return attrs

    def _require(self) -> BoilerDevice:
        boiler = self.boiler
        if boiler is None or not boiler.status:
            raise HomeAssistantError("보일러 상태를 아직 받지 못했습니다.")
        return boiler

    async def async_set_temperature(self, **kwargs: Any) -> None:
        boiler = self._require()
        temperature = kwargs.get("temperature")
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode == HVACMode.OFF:
            await self.async_set_hvac_mode(HVACMode.OFF)
            return
        if temperature is None:
            return
        if not boiler.is_on:
            # 꺼진 보일러에 난방 명령을 보내면 켜질 수 있다 — 묻지 않고 켜지 않는다.
            if hvac_mode != HVACMode.HEAT:
                raise HomeAssistantError("보일러가 꺼져 있습니다. 먼저 켜 주세요.")
            await self.async_set_hvac_mode(HVACMode.HEAT)
        kind = self._kind(boiler)
        if kind is None:
            raise HomeAssistantError("이 보일러는 실내·온돌 온도 설정을 지원하지 않습니다.")
        command = BOILER_CMD_INSIDE if kind == "inside" else BOILER_CMD_ONDOL
        await self.coordinator.async_boiler_control(
            boiler, command, [boiler.encode_for(kind, float(temperature))]
        )

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        boiler = self._require()
        command = BOILER_CMD_POWER_OFF if hvac_mode == HVACMode.OFF else BOILER_CMD_POWER_ON
        await self.coordinator.async_boiler_control(boiler, command, [])

    async def async_set_day_cycle(self, schedule: str) -> None:
        """시간표를 바꾼다. 앱과 같은 명령이라 **24시간예약 모드로도 바뀐다** (v0.32.0, #37)."""
        boiler = self._require()
        if "24시간예약" not in self._presets:
            raise HomeAssistantError("이 보일러에는 24시간예약 시간표를 쓸 수 없습니다.")
        if not re.fullmatch("[01]{24}", schedule):
            raise HomeAssistantError(
                "시간표는 0시부터 23시까지 0 과 1 로 된 24자리여야 합니다. YAML 에서는 따옴표로 감싸 주세요."
            )
        if not boiler.is_on:
            raise HomeAssistantError("보일러가 꺼져 있습니다. 먼저 켜 주세요.")
        await self.coordinator.async_boiler_control(boiler, BOILER_CMD_DAY_CYCLE, [schedule])

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        boiler = self._require()
        if preset_mode not in self._presets:
            raise HomeAssistantError(f"지원하지 않는 모드입니다: {preset_mode}")
        if preset_mode == "외출":
            await self.coordinator.async_boiler_control(boiler, BOILER_CMD_GOOUT, [])
            return
        if preset_mode == "온수전용":
            # 앱처럼 지금 온수 설정값을 싣는다. NR-35D 계열은 배율이 없어 받은 값 그대로다
            # — Use 2 면 소수, 아니면 정수 (단 보일러는 단 값).
            raw = boiler.status.get("hotWaterTemperatureSetting")
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise HomeAssistantError("온수 설정값을 아직 받지 못했습니다.")
            param = float(raw) if boiler.step_for("hotWaterTemperatureSetting") == 0.5 else int(raw)
            await self.coordinator.async_boiler_control(boiler, BOILER_CMD_HOTWATER_ONLY, [param])
            return
        if preset_mode == "반복예약":
            hour = boiler.status.get("timeCycleReservationSettingHour")
            minute = boiler.status.get("timeCycleReservationSettingMinute")
            if not all(isinstance(v, int) and not isinstance(v, bool) for v in (hour, minute)):
                raise HomeAssistantError("반복예약 설정값을 아직 받지 못했습니다.")
            await self.coordinator.async_boiler_control(boiler, BOILER_CMD_TIME_CYCLE, [hour, minute])
            return
        if preset_mode == "24시간예약":
            table = boiler.status.get("dayCycleReservationSetting")
            if not (isinstance(table, str) and len(table) == 24):
                raise HomeAssistantError("24시간예약 시간표를 아직 받지 못했습니다.")
            await self.coordinator.async_boiler_control(boiler, BOILER_CMD_DAY_CYCLE, [table])
            return
        # 모드를 바꿀 때는 그 모드의 **지금 설정값**을 싣는다. 기종마다 싣는 모양이
        # 달라(NR-6x ×2 소수 · NR-40D ℃ 정수) ℃ 로 읽어 다시 바꾼다.
        kind, command = (
            ("inside", BOILER_CMD_INSIDE)
            if preset_mode == "실내난방"
            else ("ondol", BOILER_CMD_ONDOL)
        )
        current = boiler.value(f"{kind}TemperatureSetting")
        if current is None:
            raise HomeAssistantError("그 모드의 설정 온도를 아직 받지 못했습니다.")
        await self.coordinator.async_boiler_control(
            boiler, command, [boiler.encode_for(kind, current)]
        )


class BoilerRoomThermostat(BoilerEntity, ClimateEntity):
    """각방 Hi 의 방 하나 (v0.29.0 실험, #34).

    앱과 같은 명령에 **방 고르기 값**(`roomUseSetting`, 1번 방 `10000000`)을 싣는다
    (`SmartTokControlFragment` — 전원 · 실내난방 · 외출이 모두 `hiDevicePosition` 을 싣는다).
    값은 NR-6x 처럼 ℃×2 소수다. 실기기 확인 전이라 실험 설정을 켜야 생긴다.
    """

    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = [HVACMode.OFF, HVACMode.HEAT]

    def __init__(self, coordinator: NavienSmartCoordinator, boiler: BoilerDevice, room: int) -> None:
        super().__init__(coordinator, boiler)
        self._room = room
        self._bits = BoilerDevice.room_bits(room)
        self._attr_name = f"{room_name(boiler, room)} 난방"
        self._attr_unique_id = f"{boiler.device_id}_room{room}_thermostat"
        self._presets = [name for name, use in (("실내난방", "inside"), ("외출", "goout")) if boiler.supports(use)]
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if self._presets:
            features |= ClimateEntityFeature.PRESET_MODE
            self._attr_preset_modes = list(self._presets)
        self._attr_supported_features = features
        found = boiler.temperature_range("inside")
        self._attr_min_temp, self._attr_max_temp = found or (10.0, 40.0)
        self._attr_target_temperature_step = boiler.step_for("inside")

    def _mode(self) -> int | None:
        boiler = self.boiler
        return None if boiler is None else boiler.room_mode(self._room)

    @property
    def available(self) -> bool:
        boiler = self.boiler
        return super().available and boiler is not None and self._room in boiler.rooms

    @property
    def current_temperature(self) -> float | None:
        boiler = self.boiler
        return None if boiler is None else boiler.room_value(self._room, "insideTemperature")

    @property
    def target_temperature(self) -> float | None:
        boiler = self.boiler
        if boiler is None or self._mode() != BOILER_MODE_INSIDE:
            return None  # 외출 · 꺼짐이면 앱도 온도를 안 보인다
        return boiler.room_value(self._room, "insideTemperatureSetting")

    @property
    def hvac_mode(self) -> HVACMode | None:
        mode = self._mode()
        if mode is None:
            return None
        return HVACMode.OFF if mode == BOILER_MODE_OFF else HVACMode.HEAT

    @property
    def hvac_action(self) -> HVACAction | None:
        mode = self._mode()
        if mode is None:
            return None
        if mode == BOILER_MODE_OFF:
            return HVACAction.OFF
        return HVACAction.HEATING if mode == BOILER_MODE_INSIDE else HVACAction.IDLE

    @property
    def preset_mode(self) -> str | None:
        mode = self._mode()
        name = {BOILER_MODE_INSIDE: "실내난방", BOILER_MODE_GOOUT: "외출"}.get(mode)
        return name if name in self._presets else None

    async def _send(self, command: tuple[str, int], param: list[Any]) -> None:
        boiler = self.boiler
        if boiler is None or self._room not in boiler.rooms:
            raise HomeAssistantError("이 방의 상태를 아직 받지 못했습니다.")
        await self.coordinator.async_boiler_control(boiler, command, param, room=self._bits)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get("temperature")
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode == HVACMode.OFF:
            await self.async_set_hvac_mode(HVACMode.OFF)
            return
        if temperature is None:
            return
        boiler = self.boiler
        if boiler is None:
            return
        # 실내난방 명령에 온도를 실으면 그 방이 실내난방으로 그 온도가 된다 (앱 슬라이더와 같다)
        await self._send(BOILER_CMD_INSIDE, [boiler.encode_for("inside", float(temperature))])

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        command = BOILER_CMD_POWER_OFF if hvac_mode == HVACMode.OFF else BOILER_CMD_POWER_ON
        await self._send(command, [])

    async def async_turn_on(self) -> None:
        await self.async_set_hvac_mode(HVACMode.HEAT)

    async def async_turn_off(self) -> None:
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        if preset_mode not in self._presets:
            raise HomeAssistantError(f"지원하지 않는 모드입니다: {preset_mode}")
        if preset_mode == "외출":
            await self._send(BOILER_CMD_GOOUT, [])
            return
        boiler = self.boiler
        current = None if boiler is None else boiler.room_value(self._room, "insideTemperatureSetting")
        if current is None:
            raise HomeAssistantError("이 방의 설정 온도를 아직 받지 못했습니다.")
        await self._send(BOILER_CMD_INSIDE, [boiler.encode_for("inside", current)])


class BoilerRoomParamThermostat(BoilerRoomThermostat):
    """NRM-35D 의 방 하나 (v0.31.0 실험, #40). **설정 온도와 외출/실내난방만** 바꾼다.

    전원은 열지 않았다 — 1번 방(거실)이 온수를 함께 맡아, 끄면 무엇이 멈추는지 모른다.
    꺼진 방에 난방 명령을 보내면 켜질 수 있으므로 꺼진 방에는 아무것도 보내지 않는다.
    """

    _attr_hvac_modes = [HVACMode.HEAT]

    def __init__(self, coordinator: NavienSmartCoordinator, boiler: BoilerDevice, room: int) -> None:
        super().__init__(coordinator, boiler, room)
        features = ClimateEntityFeature.TARGET_TEMPERATURE
        if self._presets:
            features |= ClimateEntityFeature.PRESET_MODE
        self._attr_supported_features = features

    async def _send(self, command: tuple[str, int], param: list[Any]) -> None:
        if self._mode() in (None, BOILER_MODE_OFF):
            raise HomeAssistantError("이 방은 꺼져 있습니다. 앱이나 조절기에서 먼저 켜 주세요.")
        await super()._send(command, param)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        if kwargs.get(ATTR_HVAC_MODE) == HVACMode.OFF:
            await self.async_set_hvac_mode(HVACMode.OFF)
        if self._mode() != BOILER_MODE_INSIDE:
            raise HomeAssistantError("이 방이 실내난방일 때만 온도를 바꿀 수 있습니다.")
        await super().async_set_temperature(**kwargs)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.HEAT and self.hvac_mode == HVACMode.HEAT:
            return  # 이미 켜져 있다
        raise HomeAssistantError("이 보일러의 방 전원은 아직 HA 에서 바꿀 수 없습니다.")
