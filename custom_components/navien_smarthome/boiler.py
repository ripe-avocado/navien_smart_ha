"""보일러 상태 (v0.22.0 베타).

보일러는 매트·에어원과 체계가 다르다. 기기목록에는 상태가 없고, MQTT 로 오는
두 가지 응답에서 모든 것을 읽는다.

- `response.feature` — 무엇을 지원하는지와 온도 범위 (`status/start` 응답)
- `response.status`  — 지금 상태. 요청 응답으로도, 보일러가 스스로 보내는
  방송으로도 온다 (#20: 실내조절기 조작이 수 초 안에 방송됨)

**값 체계는 modelCode 로 갈린다** (실기기 응답으로 확인).

| modelCode | 기기 | 온도 값 | status |
| --- | --- | --- | --- |
| `20` | NR-6x | ℃×2 (80 = 40℃) | dict |
| `002` `003` | NR-35D · NR-40D | ℃ 그대로 | dict |
| `011` | NRM-35D 각방 | ℃ 그대로(0.5칸 소수) | 방마다 하나씩 든 list |
| `120` | NRM-65D 각방 Hi | ℃×2 | dict, 방은 `status.rooms` list |
| `001` | NR-30D 도트 | ℃ 그대로 | dict, 모드 번호가 다르다 |

NR-6x 의 ×2 는 `actualInsideTemperature`(×10)와 대조해 확인했다 (#20: 45 ↔ 225).
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .const import (
    BOILER_DOT_MODELS,
    BOILER_DOT_MODES,
    BOILER_HEAT_INTENSITY_MODELS,
    BOILER_HEAT_INTENSITY_NAMES,
    BOILER_HI_MODELS,
    BOILER_MGPP_MODELS,
    BOILER_MODE_NAMES,
    BOILER_MODE_OFF,
    BOILER_ROOM_PARAM_MODELS,
)

# 각방. 상태가 방 목록으로 온다 (`GetStatusDataNRM35`, Hi 는 `status.rooms`).
MULTI_ROOM_MODELS = BOILER_ROOM_PARAM_MODELS | BOILER_HI_MODELS

# 도트는 기능 목록에 `{이름}Use` 가 없다. 제보자가 실기기로 동작을 확인한 것만 지원으로 본다 (#38).
DOT_SUPPORTED = frozenset({"inside", "ondol", "goout", "hotWater", "hotWaterTemperatureSetting"})
# `{이름}Use` 의 이름 → 도트가 보내는 간격 키 (`{접두}TemperatureIncrementUnitType`)
DOT_INCREMENT = {"inside": "inside", "ondol": "ondol", "hotWaterTemperatureSetting": "hotWater"}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


@dataclass
class BoilerDevice:
    """보일러 한 대. 기기목록 원본과 MQTT 로 받은 기능·상태를 함께 든다."""

    raw: dict[str, Any]
    feature: dict[str, Any] = field(default_factory=dict)
    status: dict[str, Any] = field(default_factory=dict)
    # 각방만. `ordering`(1부터) → 그 방의 상태
    rooms: dict[int, dict[str, Any]] = field(default_factory=dict)
    last_message_at: float | None = None

    # -- 기기목록에서 ------------------------------------------------------

    @property
    def device_id(self) -> str:
        return str(self.raw["deviceId"])

    @property
    def model_code(self) -> str:
        return str(self.raw.get("modelCode") or "")

    @property
    def model_name(self) -> str:
        return str(self.raw.get("modelName") or "보일러")

    @property
    def nickname(self) -> str:
        """별칭. 보일러는 `{"mainItem": "나비엔보일러"}` 처럼 **묶음으로** 온다 (v0.28.2, #34).

        통째로 글자로 바꿔 기기 이름이 `{'mainItem': …}` 로 보였다.
        """
        properties = self.raw.get("Properties") or {}
        name = properties.get("nickName")
        if isinstance(name, dict):
            name = name.get("mainItem")
        return str(name or self.model_name)

    @property
    def available(self) -> bool:
        return self.raw.get("connected") != 0

    # -- 값 체계 -----------------------------------------------------------

    @property
    def is_mgpp(self) -> bool:
        return self.model_code in BOILER_MGPP_MODELS

    @property
    def is_multi_room(self) -> bool:
        return self.model_code in MULTI_ROOM_MODELS

    @property
    def is_hi(self) -> bool:
        return self.model_code in BOILER_HI_MODELS

    @property
    def is_room_param(self) -> bool:
        """NRM-35D — 방을 `param` 첫 칸으로 고른다. 방별 온도 · 외출만 연다 (v0.31.0)."""
        return self.model_code in BOILER_ROOM_PARAM_MODELS

    @property
    def is_dot(self) -> bool:
        return self.model_code in BOILER_DOT_MODELS

    @property
    def scale(self) -> float:
        return 2.0 if self.is_mgpp or self.is_hi else 1.0

    def celsius(self, value: Any) -> float | None:
        number = _number(value)
        return None if number is None else number / self.scale

    def encode(self, celsius: float) -> float:
        """보낼 값. NR-6x 는 ℃×2 를 **소수로** 보낸다 — 앱이 `boxFloat` 로 싣는다
        (`DeviceControlViewFragment$onChangeSeekbarListener`). 40℃ → `80.0`.
        """
        return float(round(celsius * self.scale))

    def encode_for(self, use: str, celsius: float) -> float | int:
        """기능(`{use}Use`)에 맞춰 보낼 값.

        NR-6x 는 `encode` 와 같다. NR-35D · NR-40D 는 같은 슬라이더 코드의 다른 갈래다 —
        `{use}Use` 가 2 면 0.5℃ 칸이라 ℃ 를 **소수**로(`boxFloat(value / 2)`), 그 밖이면
        ℃ 를 **정수**로(`boxInt(value)`) 싣는다. NR-40D 는 Use 3 이라 정수다 (26℃ → `26`).
        """
        if self.is_mgpp or self.is_hi:
            return self.encode(celsius)  # 각방 Hi 도 ℃×2 소수 (앱: "20" · "120" 같은 갈래)
        if self.step_for(use) == 0.5:
            return round(celsius * 2) / 2
        return int(round(celsius))

    def step_for(self, use: str) -> float:
        """설정 간격. **기종이 아니라 `{use}Use` 로 가른다** — 2 면 0.5℃, 그 밖이면 1℃ (v0.28.1).

        앱이 그렇게 한다: `ondolUse` 가 2 면 온돌 값을 소수로, 아니면 정수로 다룬다
        (`SmartTokControlFragment`, 2.10.4). v0.28.0 까지는 NR-6x 온돌을 1℃ 로 고정해
        두었는데, #29 가 NR-67D(`ondolUse` 2)에서 43.5℃ 설정이 그대로 동작함을 확인했다.
        """
        if self.is_dot:
            # 도트는 간격을 직접 준다 (앱 `hotWaterTemperatureIncrementUnitType` 0.5 비교)
            prefix = DOT_INCREMENT.get(use, use)
            unit = _number(self.feature.get(f"{prefix}TemperatureIncrementUnitType"))
            return 0.5 if unit == 0.5 else 1.0
        return 0.5 if _number(self.feature.get(f"{use}Use")) == 2 else 1.0

    # -- 기능 --------------------------------------------------------------

    def supports(self, name: str) -> bool:
        """`{name}Use` 가 1 이면 미지원이다 (앱이 그 탭을 흐리게 그린다).

        2 는 지원, 4 는 단 조절로 쓰인다. NR-40D 의 3 은 앱 코드에 비교가 없다 —
        1 이 아니므로 지원으로 본다(추정). 기능 목록이 아직 없으면 False.
        """
        if self.is_dot:
            return bool(self.feature) and name in DOT_SUPPORTED
        use = _number(self.feature.get(f"{name}Use"))
        return use is not None and use != 1

    def is_level(self, name: str) -> bool:
        """`{name}Use` 가 4 면 온도가 아니라 **단**(1 · 2 · 3)이다.

        앱이 같은 값으로 온수를 단 화면으로 그린다 (`SmartTokControlFragment.isHotWaterDan`).
        #35 NR-40D: `hotWaterTemperatureSettingUse` 4, 범위 1~3, 설정 3.
        """
        return _number(self.feature.get(f"{name}Use")) == 4

    def level_range(self, name: str) -> tuple[int, int] | None:
        """단 범위 (`hotWater` → `hotWaterTemperatureMin/Max`). 배율을 거치지 않는다 — 단은 온도가 아니다."""
        low = _number(self.feature.get(f"{name}TemperatureMin"))
        high = _number(self.feature.get(f"{name}TemperatureMax"))
        if low is None or high is None or low >= high:
            return None
        return int(low), int(high)

    def temperature_range(self, name: str) -> tuple[float, float] | None:
        """`inside` · `ondol` · `hotWater` 의 설정 범위(℃)."""
        low = self.celsius(self.feature.get(f"{name}TemperatureMin"))
        high = self.celsius(self.feature.get(f"{name}TemperatureMax"))
        if low is None or high is None or low >= high:
            return None
        return low, high

    @property
    def has_heat_intensity(self) -> bool:
        """난방 세기를 고를 수 있는가. 앱은 `heatingIntensityUse` 가 2 일 때만 보인다 (v0.33.0, #41)."""
        return (
            self.model_code in BOILER_HEAT_INTENSITY_MODELS
            and _number(self.feature.get("heatingIntensityUse")) == 2
        )

    # -- 상태 --------------------------------------------------------------

    @property
    def heat_intensity(self) -> str | None:
        """난방 세기 `약 · 중 · 강`. 모르는 값이면 None."""
        return BOILER_HEAT_INTENSITY_NAMES.get(_number(self.status.get("heatingIntensityModeSetting")))

    @property
    def operation_mode(self) -> int | None:
        number = _number(self.status.get("operationMode"))
        if number is None:
            return None
        if self.is_dot:
            # 우리 번호로 옮긴다. 모르는 값은 기존 번호와 겹치지 않게 100 을 더해 둔다 — `알 수 없음(10N)`
            return BOILER_DOT_MODES.get(int(number), 100 + int(number))
        return int(number)

    @property
    def is_on(self) -> bool | None:
        mode = self.operation_mode
        return None if mode is None else mode != BOILER_MODE_OFF

    @staticmethod
    def mode_name(mode: int | None) -> str | None:
        if mode is None:
            return None
        return BOILER_MODE_NAMES.get(mode, f"알 수 없음({mode})")

    def value(self, key: str) -> float | None:
        """온도 값 하나를 ℃ 로."""
        return self.celsius(self.status.get(key))

    def tenth(self, key: str) -> float | None:
        """×10 으로 오는 값 (NR-6x 의 실내 습도 · 외기 온도). 기종 배율과 상관없다."""
        number = _number(self.status.get(key))
        return None if number is None else number / 10

    @property
    def burning(self) -> bool | None:
        """지금 불이 붙어 있는가 — `operationBusy` 2 = 연소, 1 = 대기 (v0.25.0).

        `operationMode` 는 실내조절기에서 **고른** 모드라, 그것만으로는 지금 데우는
        중인지 알 수 없다. #29(포크 운영자, NR-67D)가 앱 2.10.4 의 modelCode 20 화면
        로직 · 설명서 · 실측(1 일 때 난방수 온도 그대로, 2 로 바뀐 뒤 공급·환수 온도가
        함께 오름)으로 맞춰 알려 주었다. 그 밖의 값은 추측하지 않고 None.
        """
        if not self.is_mgpp:
            return None  # NR-40D 도 키는 오지만 뜻을 확인하지 못했다
        busy = _number(self.status.get("operationBusy"))
        if busy == 2:
            return True
        if busy == 1:
            return False
        return None

    @property
    def operating_state(self) -> str | None:
        if self.is_on is False:
            return "꺼짐"
        burning = self.burning
        if burning is None:
            return None
        return "연소" if burning else "대기"

    @staticmethod
    def room_bits(ordering: int) -> str:
        """각방의 방 고르기 값. 1번 방 `10000000`, 2번 방 `01000000` … (앱 `hiPosition`)."""
        return "".join("1" if i == ordering else "0" for i in range(1, 9))

    def room_mode(self, ordering: int) -> int | None:
        mode = _number((self.rooms.get(ordering) or {}).get("operationMode"))
        return None if mode is None else int(mode)

    def room_value(self, ordering: int, key: str) -> float | None:
        return self.celsius((self.rooms.get(ordering) or {}).get(key))

    @property
    def room_count(self) -> int:
        count = _number(self.feature.get("roomCount"))
        return int(count) if count else len(self.rooms)

    # -- 받기 --------------------------------------------------------------

    def apply_response(self, response: dict[str, Any]) -> bool:
        """응답 하나를 반영한다. 기능 목록이 **처음** 들어왔으면 True.

        **덮어쓰지 않고 합친다.** 방송이 늘 전체를 싣는다는 보장이 없다 — 일부만
        온 것으로 갈아끼우면 나머지 값이 사라진다 (매트·에어원에서 겪은 일).
        """
        first_feature = False
        feature = response.get("feature")
        if isinstance(feature, dict):
            first_feature = not self.feature
            self.feature.update(feature)

        status = response.get("status")
        rooms: Any = None
        if isinstance(status, dict):
            self.status.update(status)
            rooms = status.get("rooms")  # 각방 Hi — 방 목록이 status 안에 든다
        elif isinstance(status, list):
            rooms = status
        if isinstance(rooms, list):
            for room in rooms:
                if not isinstance(room, dict):
                    continue
                ordering = _number(room.get("ordering"))
                if ordering is None:
                    continue
                self.rooms.setdefault(int(ordering), {}).update(room)

        if isinstance(feature, dict) or status is not None:
            self.last_message_at = time.monotonic()
        return first_feature

    def carry_over(self, old: BoilerDevice) -> None:
        """폴링마다 새로 만든다. 받아 둔 기능·상태를 잃지 않게 이어받는다."""
        self.feature = old.feature
        self.status = old.status
        self.rooms = old.rooms
        self.last_message_at = old.last_message_at
