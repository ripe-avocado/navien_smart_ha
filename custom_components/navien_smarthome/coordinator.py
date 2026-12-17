"""기기 목록(REST)과 실시간 상태(MQTT)를 합친다.

폴링 주기가 긴 이유는 게으름이 아니다 — 기기가 상태를 스스로 올리는 것을 실측으로
확인했으므로, 폴링은 **재접속 후 초기 동기화와 기기 목록 변화 감지**만 담당한다.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    AwsCredentials,
    NavienSmartApi,
    NavienSmartAuthError,
    NavienSmartError,
)
from homeassistant.helpers.storage import Store

from .airone import AironeDevice, _dig
from .boiler import BoilerDevice
from .const import (
    AIRONE_AIR_ERROR_LOG_EVERY,
    AIRONE_CMD_CHANGE_MODE,
    AIRONE_CMD_POWER,
    AIRONE_CMD_STATUS,
    AIRONE_READBACK_DELAY_SECONDS,
    AIRONE_SILENCE_CHECK_SECONDS,
    AIRONE_TOPIC_FMT,
    AIRONE_UPDATE_INTERVAL_SECONDS,
    BOILER_CONTROL_MODELS,
    BOILER_DOT_MODELS,
    BOILER_EXPERIMENTAL_MODELS,
    BOILER_GRADUATED_MODELS,
    BOILER_KEEP_FIRST,
    BOILER_KEEP_MESSAGES,
    BOILER_HI_MODELS,
    BOILER_MGPP_MODELS,
    BOILER_NR35_MODELS,
    BOILER_PROBE_ONLY_MODELS,
    BOILER_PREFIX,
    BOILER_REQ_START,
    BOILER_REQ_STATUS,
    BOILER_STALE_SECONDS,
    BOILER_STATUS_DELAY_SECONDS,
    CONF_BOILER_CONTROL,
    CONF_BOILER_CONTROL_EXPERIMENTAL,
    DOMAIN,
    MIN_REFRESH_COOLDOWN_SECONDS,
    MODELS_AFTER_2024,
    OUT_OF_SCOPE_REASONS,
    REPORT_WANTED_NOTES,
    REPORT_WANTED_SERVICE_CODES,
    SERVICE_AIRONE,
    SERVICE_BOILER,
    SERVICE_NAMES,
    SIGNAL_BOILER_READY,
    SUPPORTED_SERVICE_CODES,
    TOPIC_PREFIX,
    UPDATE_INTERVAL_SECONDS,
)
from .models import NavienDevice
from .mqtt import NavienSmartMqtt

_LOGGER = logging.getLogger(__name__)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _boiler_id_length(raw: dict[str, Any]) -> int:
    """`deviceId` 최소 길이. 보통 MAC 12 + `additionalValue` 4 = 16, 도트는 MAC 만 12 다 (#38)."""
    return 12 if raw.get("modelCode") in BOILER_DOT_MODELS else 16


def _key_map(raw: dict[str, Any], depth: int = 5) -> str:
    """응답의 키 구조만 문자열로. **값은 담지 않는다** — 로그에 개인정보가 남는다."""

    def walk(value: Any, level: int) -> Any:
        if not isinstance(value, dict) or level <= 0:
            return "..." if isinstance(value, dict) else type(value).__name__
        return {key: walk(inner, level - 1) for key, inner in value.items()}

    return str(walk(raw.get("Properties"), depth))


class NavienSmartCoordinator(DataUpdateCoordinator[dict[str, NavienDevice]]):
    """`data` 는 `deviceId` → `NavienDevice` 다."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        api: NavienSmartApi,
        home_seq: int,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=UPDATE_INTERVAL_SECONDS),
            config_entry=entry,
            # **밖에서 우리를 얼마나 자주 깨울 수 있는지의 하한.**
            #
            # HA 기본값은 10초다(`REQUEST_REFRESH_DEFAULT_COOLDOWN`). 그대로 두면
            # `homeassistant.update_entity` 를 10초마다 부르는 자동화 하나가
            # 계정 하나로 하루 8,640번 나비엔 서버를 두드린다. 비공식 클라이언트가
            # 감당할 수도, 감당해서도 안 되는 양이다.
            #
            # `immediate=True` 는 기본값 그대로 둔다 — 첫 요청은 즉시 처리하고
            # 뒤이어 몰려오는 것만 하나로 묶는다. 「지금 새로고침」은 계속 먹는다.
            request_refresh_debouncer=Debouncer(
                hass,
                _LOGGER,
                cooldown=MIN_REFRESH_COOLDOWN_SECONDS,
                immediate=True,
            ),
        )
        self.api = api
        self.home_seq = home_seq
        # 지원하지 않는 기기까지 원본을 들고 있는다. 진단 내보내기에 필요하다 —
        # 환기청정·보일러 사용자가 제보할 때 이게 유일한 근거가 된다.
        self.raw_devices: list[dict[str, Any]] = []
        self.unsupported: list[dict[str, Any]] = []
        # 에어원은 매트와 상태 체계가 달라 같은 dict 에 섞지 않는다. 검증이 끝난
        # 매트 경로를 건드리지 않는 것이 우선이다.
        self.airone: dict[str, AironeDevice] = {}
        # 구세대는 `remote/status` 요청에 답하지 않는다. 마지막으로 받은 상태를
        # 남겨 두었다가 시작할 때 되살린다 — 그러지 않으면 첫 조작 전까지
        # 전원·모드·풍량이 모두 비어 보인다.
        self._store: Store = Store(hass, 1, f"{DOMAIN}.airone_state")
        # 되살린 기기. 진단에서 「지금 값이 복원된 것인지」를 가릴 수 있어야 한다 —
        # 전원이 「켜짐」으로 보이는데 실제로 꺼져 있을 수 있다.
        self.restored_devices: set[str] = set()
        # 「상태가 안 온다」와 「와도 못 붙인다」를 진단만으로 가리기 위한 집계.
        # 개인정보는 없다 — 개수와 키 이름뿐이다.
        self.drop_counts: dict[str, int] = {"mate_no_device": 0, "airone_no_device": 0}
        self._mqtt: NavienSmartMqtt | None = None
        self._skipped_logged: set[str] = set()
        # 보일러 상태 수집 기록. deviceId 별로 보낸 것과 받은 것을 시각과 함께 남긴다.
        # 엔티티는 없다 — 진단 파일로 지원 여부를 판단하려는 것이다.
        self.boiler_probe: dict[str, dict[str, list[dict[str, Any]]]] = {}
        # 설치(재시작)당 한 번만 묻는다. MQTT 가 다시 붙을 때마다 묻지 않는다.
        self._boiler_probed = False
        # 보일러 베타 (v0.22.0). 기기목록에 상태가 없어 MQTT 응답에서 채운다.
        self.boilers: dict[str, BoilerDevice] = {}
        # 오래 조용해서 다시 물은 시각. 답이 없어도 폴링마다 묻지 않게 한다.
        self._boiler_asked_at: dict[str, float] = {}
        # 진단용 집계 — 개수와 보낸 명령(모드·값)뿐이다. 식별자는 없다.
        self.boiler_stats: dict[str, int] = {"polls": 0, "control_fail": 0}
        self.boiler_commands: list[dict[str, Any]] = []
        # **폴링이 돌기는 하는지**를 남긴다.
        #
        # 이슈 #1 에서 공기질 값이 열 시간 동안 그대로였는데, 조회 실패도 빈 응답도
        # 0 이었다. 「방이 조용했다」와 「우리가 아예 못 읽었다」가 같은 모양으로
        # 보였다 — 폴링 쪽 시각이 없어서다.
        self.poll_stamp: float | None = None
        self.poll_failures = 0
        # **`NavienSmartError` 만 세면 나머지가 통째로 안 보인다.** 이슈 #1 에서
        # 폴링이 설치 직후 한 번만 돌고 멈췄는데 `poll_failures` 가 0 이었다.
        # 우리 예외가 아닌 것(응답 모양이 달라 생긴 `TypeError` 같은)이 나면
        # 카운터에도 진단에도 흔적이 없다. 종류를 가리지 않고 세고, 마지막
        # 것을 남긴다 — **개인정보는 없다. 예외 이름과 메시지뿐이다.**
        self.poll_last_error: str | None = None
        # **「불렀는데 실패」와 「아예 안 부름」을 가른다.**
        #
        # 이슈 #1 에서 폴링이 설치 직후 한 번만 돌고 멈췄다. 실패 횟수는 0 이고,
        # 제보자가 로그를 `navien` 으로 검색해 전부 줬는데 HA 가 갱신 실패 때
        # 반드시 찍는 `Error fetching ... data` 가 **없었다.**
        #
        # 그러면 남는 것은 둘뿐이다 — 우리가 못 잡는 예외로 죽거나,
        # **HA 가 다음 차례를 아예 안 잡거나.** 성공 시각만으로는 못 가린다.
        # 시도 자체를 세면 한 줄로 갈린다.
        #
        #   시도가 늘어난다  → 부르고 있다. 우리가 실패하는 것이다
        #   시도가 멈춰 있다 → HA 가 안 부른다. 예약 쪽 문제다
        self.poll_attempts = 0

    # -- 수집 --------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, NavienDevice]:
        self.poll_attempts += 1
        try:
            return await self._async_collect()
        except (NavienSmartAuthError, ConfigEntryAuthFailed, UpdateFailed):
            raise
        except Exception as err:
            # **여기까지 오면 우리가 예상 못 한 것이다.** 그대로 올려보내면
            # HA 는 다시 잡아주지만 우리 진단에는 아무것도 안 남는다.
            self.poll_failures += 1
            self.poll_last_error = f"{type(err).__name__}: {err}"
            _LOGGER.exception("갱신 중 예상 못 한 오류가 났습니다")
            raise UpdateFailed(self.poll_last_error) from err

    async def _async_collect(self) -> dict[str, NavienDevice]:
        try:
            raw_devices = await self.api.async_get_devices(self.home_seq)
        except NavienSmartAuthError as err:
            self.poll_failures += 1
            self.poll_last_error = f"인증 실패: {err}"
            raise ConfigEntryAuthFailed(str(err)) from err
        except NavienSmartError as err:
            self.poll_failures += 1
            self.poll_last_error = f"기기목록 조회 실패: {err}"
            raise UpdateFailed(str(err)) from err

        previous = self.data or {}
        devices: dict[str, NavienDevice] = {}
        self.raw_devices = raw_devices
        self.unsupported = []

        previous_airone = self.airone
        airone: dict[str, AironeDevice] = {}

        for raw in raw_devices:
            # **항목이 dict 가 아닐 수 있다.** 그때 `.get` 을 부르면
            # `AttributeError` 가 나고, 우리 예외가 아니라 갱신이 조용히 멈춘다.
            if not isinstance(raw, dict):
                _LOGGER.warning(
                    "기기 목록에 예상 못 한 항목이 있어 건너뜁니다 (%s)",
                    type(raw).__name__,
                )
                continue
            # 매트는 정수로 오는 것을 확인했다. 에어원도 그럴 거라 단정하지 않는다 —
            # 문자열로 오면 비교가 조용히 실패해 기기가 통째로 사라진다.
            service_code = _as_int(raw.get("serviceCode"))
            if service_code not in SUPPORTED_SERVICE_CODES:
                self.unsupported.append(raw)
                self._log_unsupported(raw)
                continue

            if service_code == SERVICE_AIRONE:
                parsed = self._parse_airone(raw, previous_airone)
                if parsed is not None:
                    airone[parsed.device_id] = parsed
                continue

            device = NavienDevice.parse(raw)
            if device is None:
                self._log_skip(raw, "응답에서 기기를 해석하지 못했습니다")
                continue

            control = device.heat_control
            if control is None:
                self._log_skip(
                    raw, "functions.heatControl 이 없어 난방 제어를 만들지 않습니다"
                )
            elif not control.is_known:
                # 값 체계를 모르는 항목은 추측해서 명령을 보내지 않는다.
                self._log_skip(
                    raw,
                    f"heatControl.unit '{control.unit}' 은 확인된 값이 아닙니다. "
                    "난방 제어 엔티티를 만들지 않고 건너뜁니다",
                )

            # 이미 받아둔 실시간 상태를 잃지 않는다.
            #
            # **기록도 함께 이어받는다.** 기기 객체는 폴링마다 새로 만든다.
            # 이어받을 것을 빠뜨리면 그 값이 조용히 0 으로 돌아간다 — 진단 기록이
            # 그렇게 매번 지워지고 있었다(v0.9.5).
            if (old := previous.get(device.device_id)) is not None:
                device.reported = old.reported
                device.command_log = old.command_log
                device.state_log = old.state_log

            if device.is_four_season:
                self._log_four_season(device)
            if device.has_unknown_season:
                self._log_unknown_season(device)

            devices[device.device_id] = device

        self.airone = airone

        previous_boilers = self.boilers
        boilers: dict[str, BoilerDevice] = {}
        for raw in self.boiler_targets:
            boiler = BoilerDevice(raw)
            if (old := previous_boilers.get(boiler.device_id)) is not None:
                boiler.carry_over(old)
            boilers[boiler.device_id] = boiler
        self.boilers = boilers
        self._ask_quiet_boilers()

        self._tune_interval()
        await self._async_update_air_sensors()
        self.poll_stamp = time.monotonic()
        self.poll_failures = 0
        self.poll_last_error = None
        return devices

    def _tune_interval(self) -> None:
        """에어원이 있으면 폴링을 짧게 한다.

        매트 상태는 MQTT 로 오지만 **공기질은 REST 로만 읽을 수 있다.** 매트 기준
        주기(15분)로는 미세먼지 수치가 쓸모없어진다.
        """
        wanted = timedelta(
            seconds=(
                AIRONE_UPDATE_INTERVAL_SECONDS
                if self.airone
                else UPDATE_INTERVAL_SECONDS
            )
        )
        if self.update_interval != wanted:
            _LOGGER.debug("폴링 주기를 %s 로 바꿉니다", wanted)
            self.update_interval = wanted
        # **하한도 같이 따라간다.** 밖에서 우리를 깨우는 속도가 우리 폴링 주기보다
        # 빨라지면 하한이라 부를 수 없다. `Debouncer.cooldown` 은 다음 타이머를
        # 잡을 때 읽으므로 여기서 바꿔도 안전하다.
        self._debounced_refresh.cooldown = wanted.total_seconds()

    def _parse_airone(
        self, raw: dict[str, Any], previous: dict[str, AironeDevice]
    ) -> AironeDevice | None:
        """에어원 하나를 해석한다. 만들 수 없으면 이유를 로그에 남긴다."""
        device = AironeDevice.parse(raw)
        if device is None:
            self._log_skip(
                raw,
                "응답에 deviceId·deviceSeq 가 없어 기기를 만들지 못했습니다 "
                f"(Properties 구조: {_key_map(raw)})",
            )
            self.unsupported.append(raw)
            return None

        if _as_int(device.model_code) is None:
            # 「구세대」로 뭉개면 안 된다. 값을 못 읽은 것과 구세대인 것은 다르다.
            self._log_skip(
                raw,
                f"modelCode '{device.model_code}' 를 숫자로 읽지 못해 세대를 "
                "가릴 수 없습니다. 이 로그를 제보해 주세요",
            )
            self.unsupported.append(raw)
            return None

        if not device.modes:
            # **기기는 만든다.** 전원·운전상태·오류는 상태 응답에서 오므로
            # 메타데이터가 없어도 쓸 수 있다. 고르는 엔티티만 빠진다.
            self._log_skip(
                raw,
                "능력 메타데이터를 찾지 못해 운전 모드·풍량·목표 습도는 만들지 "
                "않습니다. 전원과 상태 엔티티는 만듭니다 "
                f"(찾은 곳: Properties.data.did.reported / 실제 구조: {_key_map(raw)}). "
                "이 로그를 제보해 주시면 바로 넓힐 수 있습니다",
            )

        # 이미 받아둔 실시간 상태와 공기질을 잃지 않는다.
        #
        # **기록과 집계도 함께 이어받는다.** 이걸 빠뜨려서 v0.9.3 에 넣은 공기질
        # 감지가 통째로 헛돌았다 — 폴링마다 새 객체가 되니 실패 횟수가 3에 닿을
        # 수 없고, 15분 경고가 **한 번도 울릴 수 없었다.**
        if (old := previous.get(device.device_id)) is not None:
            device.reported = old.reported
            device.air_sensors = old.air_sensors
            device.sensor_kinds = old.sensor_kinds
            device.last_humidity = old.last_humidity
            device.command_log = old.command_log
            device.humidity_log = old.humidity_log
            device.air_sensor_stamp = old.air_sensor_stamp
            device.air_sensor_empty = old.air_sensor_empty
            device.air_sensor_errors = old.air_sensor_errors
            device.air_sensor_unchanged = old.air_sensor_unchanged
            device.air_sensor_probed = old.air_sensor_probed

        self._log_airone_found(device)
        return device

    def _log_airone_found(self, device: AironeDevice) -> None:
        """에어원을 찾았다는 것을 한 번만 알린다.

        **v0.9.3 에서 `WARNING` 을 내렸다.** 「실기기로 검증하지 않았습니다 —
        동작하지 않거나 값이 이상할 수 있습니다」라고 찍고 있었다. 두 가지가 틀렸다.

        1. **사실이 아니다.** 상태·제어·목표 습도가 제보로 확인됐다
        2. **`WARNING` 은 문제가 있을 때만 쓴다.** HA 로그 화면은 기본으로
           경고 이상만 보여준다. 그래서 제보자가 이 줄을 오류로 알고 이슈에
           붙였다 — 아무 문제가 없는데 걱정을 만들었다

        모델은 계속 늘어난다. 그래서 검증된 모델 목록을 코드에 적지 않는다.
        무엇을 찾았는지만 남기고, 이상하면 알려 달라고 한다.
        """
        key = f"{device.device_seq}:airone_found"
        if key in self._skipped_logged:
            return
        self._skipped_logged.add(key)
        _LOGGER.info(
            "환기청정을 찾았습니다 (%s, modelCode=%s). 운전 모드 %d가지를 서버 "
            "정보에서 찾았습니다. 값이 앱과 다르거나 조작이 안 되면 이슈로 "
            "알려 주세요.",
            device.nickname,
            device.model_code,
            len(device.selectable_modes),
        )

    async def _async_update_air_sensors(self) -> None:
        """공기질 값을 읽는다.

        상태 메시지에는 센서 종류만 있고 값이 없다 — 값은 `/air-sensor` 에만 있다.
        """
        for device in self.airone.values():
            if not device.available:
                continue
            if not device.wants_air_sensors:
                # **센서가 없다고 기기가 밝혔고, 한 번 물어봐도 비어 있던 경우.**
                # 5분마다 헛도는 요청이 하나 줄고, 그만큼 폴링이 실패할 자리도
                # 줄어든다. 나중에 에어모니터를 달면 기기목록에 잡혀서 다시 묻는다.
                self._log_no_air_sensors(device)
                continue
            try:
                airs = await self.api.async_get_air_sensor(
                    self.home_seq, device.device_seq
                )
            except NavienSmartError as err:
                device.air_sensor_errors += 1
                # **조용히 넘기지 않는다.** 빈 응답으로 값을 지우지 않기로 한
                # 뒤로는 조회가 계속 실패해도 화면에 옛 값이 그대로 남는다.
                # 사용자는 「값이 앱과 다르다」로만 보게 되고 원인을 알 수 없다.
                if device.air_sensor_errors % AIRONE_AIR_ERROR_LOG_EVERY == 0:
                    _LOGGER.warning(
                        "%s 공기질을 %d회 연속 못 읽었습니다. 화면에 남아 있는 값은 "
                        "그 전에 받은 것입니다 (%s)",
                        device.model_name,
                        device.air_sensor_errors,
                        err,
                    )
                else:
                    _LOGGER.debug("%s 공기질 조회 실패: %s", device.nickname, err)
                continue
            device.air_sensor_errors = 0
            device.air_sensor_probed = True
            unknown = device.set_air_sensors(airs)
            if unknown:
                self._log_skip(
                    device.raw,
                    "확인되지 않은 공기질 항목은 만들지 않습니다: "
                    + ", ".join(sorted(set(unknown))),
                )

    def _log_no_air_sensors(self, device: AironeDevice) -> None:
        """공기질을 안 묻기로 한 것을 **한 번만** 알린다.

        조용히 건너뛰면 「공기질 엔티티가 왜 없냐」는 물음에 답할 근거가 없다.
        판단이 틀렸다면 이 줄이 제보로 돌아온다.
        """
        key = f"{device.device_id}:no-air-sensors"
        if key in self._skipped_logged:
            return
        self._skipped_logged.add(key)
        _LOGGER.info(
            "%s 는 공기질 센서를 갖고 있지 않다고 알려왔습니다 "
            "(룸콘 센서 목록 비어 있음, 에어모니터 없음, 한 번 조회한 결과도 비어 있음). "
            "공기질을 조회하지 않습니다. 앱에는 공기질이 보이는데 HA 에 없다면 제보해 주세요",
            device.model_name,
        )

    def _log_unsupported(self, raw: dict[str, Any]) -> None:
        """지원하지 않는 기기를 만나면 이유를 알린다.

        조용히 버리면 사용자는 통합이 고장난 줄 안다. 제보를 받을 대상에만
        제보 경로를 안내하고, 범위 밖 기기에는 헛된 기대를 주지 않는다.
        """
        service_code = raw.get("serviceCode")
        key = f"{raw.get('deviceSeq')}:unsupported"
        if key in self._skipped_logged:
            return
        self._skipped_logged.add(key)
        name = SERVICE_NAMES.get(service_code, f"serviceCode {service_code}")

        if raw in self.boiler_targets:
            _LOGGER.info(
                "%s (modelName=%s) 를 베타로 연결합니다 — 상태 보기. "
                "NR-6x 는 제어도 됩니다 (통합 설정의 '보일러 제어 사용').",
                name,
                raw.get("modelName"),
            )
            return

        if service_code in REPORT_WANTED_SERVICE_CODES:
            _LOGGER.warning(
                "%s 를 찾았습니다 (modelName=%s). 아직 지원하지 않습니다 — %s. "
                "지원을 원하시면 설정 → 기기 및 서비스 → 나비엔 스마트 → "
                "⋮ 메뉴의 '통계정보 다운로드' 를 이슈에 붙여 주세요. "
                "기기ID·IP·MAC·별칭은 자동으로 가려집니다.",
                name,
                raw.get("modelName"),
                REPORT_WANTED_NOTES.get(service_code, "실기기 정보가 필요합니다"),
            )
            return

        _LOGGER.info(
            "%s (modelName=%s) 는 건너뜁니다 — %s.",
            name,
            raw.get("modelName"),
            OUT_OF_SCOPE_REASONS.get(service_code, "이 통합의 범위가 아닙니다"),
        )

    def _log_four_season(self, device: NavienDevice) -> None:
        """사계절 기기를 만나면 한 번만 알린다.

        난방은 그대로 쓸 수 있다. 냉방은 값 체계가 확인되지 않아 그 구간에서만
        제어를 비활성으로 둔다. 아래 값이 제보로 오면 냉방을 열 수 있다.
        """
        key = f"{device.device_seq}:four_season"
        if key in self._skipped_logged:
            return
        self._skipped_logged.add(key)
        cool = device.cool_control
        _LOGGER.info(
            "사계절 모델을 찾았습니다 (%s, modelCode=%s). 냉방(COOL) 범위는 "
            "%s~%s 입니다. 앱에서 COOL 로 바꾸시면 HA 도 그 범위로 따라갑니다 — "
            "**냉방에서는 좌우가 같은 온도로 동작하므로** 어느 쪽을 조작해도 "
            "양쪽에 같은 값이 갑니다.",
            device.nickname,
            device.model_code,
            cool.range_min if cool else "?",
            cool.range_max if cool else "?",
        )

    def _log_unknown_season(self, device: NavienDevice) -> None:
        """`season` 이 우리가 아는 값이 아닐 때 한 번만 알린다.

        앱 상수는 WARM(0) / COOL(2) 둘뿐인데 규격표에는 `Cool+` 라는 이름도 있다.
        **다른 값이 오면 난방으로 두고 알린다** — 냉방 범위를 잘못 적용하는 것보다
        안전하다.
        """
        key = f"{device.device_seq}:season:{device.season}"
        if key in self._skipped_logged:
            return
        self._skipped_logged.add(key)
        _LOGGER.warning(
            "%s 의 season 값 %s 를 해석하지 못해 난방으로 다룹니다 "
            "(아는 값: 0 난방 / 2 냉방). 냉방 중이신데 이 로그가 보이면 "
            "이 줄과 통계정보를 이슈에 붙여 주세요 — 바로 넓힐 수 있습니다.",
            device.nickname,
            device.season,
        )

    def _log_skip(self, raw: dict[str, Any], reason: str) -> None:
        """건너뛴 내용을 설치 로그에 남긴다. 조용히 버리지 않는다."""
        key = f"{raw.get('deviceSeq')}:{reason}"
        if key in self._skipped_logged:
            return
        self._skipped_logged.add(key)
        _LOGGER.warning(
            "기기 건너뜀 (deviceSeq=%s, modelName=%s): %s",
            raw.get("deviceSeq"),
            raw.get("modelName"),
            reason,
        )

    # -- 실시간 ------------------------------------------------------------

    async def async_start_mqtt(self) -> None:
        prefixes = {
            prefix
            for device in (self.data or {}).values()
            if (prefix := TOPIC_PREFIX.get(device.service_code))
        }
        if self.airone and (prefix := TOPIC_PREFIX.get(SERVICE_AIRONE)):
            prefixes.add(prefix)
        if self.boiler_probe_targets:
            prefixes.add(BOILER_PREFIX)
        if not prefixes:
            _LOGGER.debug("구독할 기기가 없어 MQTT 를 시작하지 않습니다")
            return

        session = self.api.session
        self._mqtt = NavienSmartMqtt(
            self.hass,
            home_seq=self.home_seq,
            user_seq=session.user_seq if session else self.home_seq,
            topic_prefixes=prefixes,
            credentials_provider=self._async_aws_credentials,
            on_reported=self._handle_reported,
            on_subscribed=self._async_request_initial_state,
            on_airone_reported=self._handle_airone_reported,
            on_boiler_message=self._handle_boiler_message,
        )
        await self._mqtt.async_start()

    async def _async_request_initial_state(self) -> None:
        """켜져 있는 기기에 상태를 올려달라고 한다.

        shadow 이벤트는 **변화가 있을 때만** 온다. 그래서 구독만 해두면 아무 조작이
        없는 동안 상태가 비어 있다 — 엔티티가 계속 `unknown` 으로 남는다.

        제어 필드 없이 `event.modelCode` 만 담아 보내면 기기가 현재 상태를
        `reported` 로 올린다. 앱도 같은 방식을 쓴다.
        **설정을 바꾸지 않는다** — 보낼 값이 없기 때문이다.

        꺼져 있는 기기에는 보내지 않는다. 응답하지 않고 shadow 에만 쌓인다.

        **그래서 섀도우 조회를 먼저 한다.** 서버에 저장된 마지막 문서를 달라는
        읽기라 **꺼져 있는 기기도 답한다.** 붙인 직후 설정값이 바로 생기고,
        `climate` 가 「보낼 구역 값이 없습니다」로 막히는 일이 없어진다.
        """
        for device in (self.data or {}).values():
            # **먼저 저장된 것을 읽는다.** 온·오프라인을 가리지 않는다 —
            # 기기가 아니라 서버가 답하기 때문이다. 실기기 두 대로 확인했다.
            try:
                await self.api.async_request_shadow(self.home_seq, device.raw)
                _LOGGER.debug("%s 섀도우를 조회했습니다", device.nickname)
            except NavienSmartError as err:
                # 실패해도 아래 요청이 남아 있다. v0.13.x 와 같은 상태가 될 뿐이다.
                _LOGGER.debug("%s 섀도우 조회 실패: %s", device.nickname, err)

            if not device.available:
                _LOGGER.debug("%s 는 오프라인이라 초기 상태를 요청하지 않습니다", device.nickname)
                continue
            try:
                await self.api.async_control(self.home_seq, device.raw, {})
                _LOGGER.debug("%s 에 초기 상태를 요청했습니다", device.nickname)
            except NavienSmartError as err:
                _LOGGER.warning("%s 초기 상태 요청 실패: %s", device.model_name, err)

        for airone in self.airone.values():
            if not airone.available:
                _LOGGER.debug("%s 는 오프라인이라 상태를 요청하지 않습니다", airone.nickname)
                continue
            try:
                await self._async_airone_request(airone, AIRONE_CMD_STATUS, None)
                _LOGGER.debug("%s 에 초기 상태를 요청했습니다", airone.nickname)
            except NavienSmartError as err:
                _LOGGER.warning("%s 초기 상태 요청 실패: %s", airone.model_name, err)
                continue
            self._schedule_airone_silence_check(airone)

        if self.boiler_probe_targets and not self._boiler_probed:
            self._boiler_probed = True
            # 기다리는 동안 MQTT 재접속 감시를 막지 않도록 따로 돌린다.
            self.hass.async_create_background_task(
                self._async_probe_boilers(), name="navien_smart_boiler_probe"
            )

    # -- 보일러 상태 수집 --------------------------------------------------

    @property
    def boiler_targets(self) -> list[dict[str, Any]]:
        """상태를 물어볼 보일러. 요청 형식을 아는 modelCode 만."""
        return [
            raw
            for raw in self.raw_devices
            if raw.get("serviceCode") == SERVICE_BOILER
            and raw.get("modelCode")
            in BOILER_MGPP_MODELS | BOILER_NR35_MODELS | BOILER_HI_MODELS | BOILER_DOT_MODELS
            and len(raw.get("deviceId") or "") >= _boiler_id_length(raw)
        ]

    @property
    def boiler_probe_targets(self) -> list[dict[str, Any]]:
        """상태를 **묻기만** 하는 보일러까지 더한 목록 (v0.27.1).

        `boiler_targets` 는 엔티티를 만드는 기종, 여기는 거기에 자료만 모으는 기종
        (`BOILER_PROBE_ONLY_MODELS`)을 더한 것이다. 통계정보의 식별자 가리기도
        이 목록을 써야 한다 — 그렇지 않으면 묻기만 하는 기종의 MAC 이 토픽에 남는다.
        """
        return self.boiler_targets + [
            raw
            for raw in self.raw_devices
            if raw.get("serviceCode") == SERVICE_BOILER
            and raw.get("modelCode") in BOILER_PROBE_ONLY_MODELS
            and len(raw.get("deviceId") or "") >= _boiler_id_length(raw)
        ]

    def _boiler_record(self, device_id: str) -> dict[str, list[dict[str, Any]]]:
        return self.boiler_probe.setdefault(
            device_id, {"sent": [], "first": [], "received": []}
        )

    async def _async_probe_boilers(self) -> None:
        """앱이 보일러 화면을 열 때와 같은 읽기 요청 두 개를 보낸다."""
        for request, pause in (
            (BOILER_REQ_START, BOILER_STATUS_DELAY_SECONDS),
            (BOILER_REQ_STATUS, 0),
        ):
            for raw in self.boiler_probe_targets:
                entry: dict[str, Any] = {
                    "request": request[0],
                    "at": round(time.monotonic(), 1),
                }
                client_id = self._mqtt.client_id if self._mqtt is not None else ""
                try:
                    entry["body"] = await self.api.async_boiler_request(
                        self.home_seq, raw, client_id, request
                    )
                    entry["result"] = "ok"
                except NavienSmartError as err:
                    entry["result"] = f"{type(err).__name__}: {err}"
                    _LOGGER.debug("보일러 %s 요청 실패: %s", request[0], err)
                self._boiler_record(raw["deviceId"])["sent"].append(entry)
            if pause:
                await asyncio.sleep(pause)

    @callback
    def _handle_boiler_message(self, topic: str, body: Any) -> None:
        """받은 그대로 남긴다. 어느 보일러 것인지는 토픽의 deviceId 로 가른다."""
        device_id = next(
            (raw["deviceId"] for raw in self.boiler_probe_targets if raw["deviceId"] in topic),
            "unknown",
        )
        record = self._boiler_record(device_id)
        message = {"at": round(time.monotonic(), 1), "topic": topic, "body": body}
        if len(record["first"]) < BOILER_KEEP_FIRST:
            record["first"].append(message)
        else:
            received = record["received"]
            received.append(message)
            del received[:-BOILER_KEEP_MESSAGES]
        self._apply_boiler_message(device_id, body)

    @callback
    def _apply_boiler_message(self, device_id: str, body: Any) -> None:
        """응답에 든 기능·상태를 반영한다. 봉투는 `{topic, payload: {response}}`."""
        boiler = self.boilers.get(device_id)
        if boiler is None or not isinstance(body, dict):
            return
        if str(body.get("topic") or "").endswith("controlfail"):
            self.boiler_stats["control_fail"] += 1
            # 별칭이 아니라 모델명을 남긴다 — 사용자가 로그를 이슈에 붙인다.
            _LOGGER.warning("%s 가 명령을 거절했습니다 (controlfail)", boiler.model_name)
        payload = body.get("payload")
        response = payload.get("response") if isinstance(payload, dict) else None
        if not isinstance(response, dict):
            return
        if boiler.apply_response(response):
            # 무엇을 지원하는지 이제 안다. 플랫폼이 엔티티를 더한다.
            async_dispatcher_send(
                self.hass,
                SIGNAL_BOILER_READY.format(self.config_entry.entry_id),
                device_id,
            )
        self._async_push_update(self.data or {})

    def _ask_quiet_boilers(self) -> None:
        """오래 조용한 보일러에만 상태를 묻는다.

        상태가 바뀌면 보일러가 스스로 보낸다 (#20). 그래서 폴링마다 묻지 않고,
        `BOILER_STALE_SECONDS` 동안 아무것도 안 온 보일러에만 한 번 묻는다.
        처음 붙을 때는 `_async_probe_boilers` 가 묻는다.
        """
        if not self._boiler_probed or not self.mqtt_connected:
            return
        now = time.monotonic()
        for boiler in self.boilers.values():
            last = max(
                boiler.last_message_at or 0.0,
                self._boiler_asked_at.get(boiler.device_id, 0.0),
            )
            if now - last < BOILER_STALE_SECONDS:
                continue
            self._boiler_asked_at[boiler.device_id] = now
            self.boiler_stats["polls"] += 1
            self.hass.async_create_background_task(
                self._async_ask_boiler(boiler), name="navien_smart_boiler_status"
            )

    async def _async_ask_boiler(self, boiler: BoilerDevice) -> None:
        """기능 목록이 없으면 start 부터, 있으면 status 만 묻는다."""
        requests = [BOILER_REQ_STATUS] if boiler.feature else [BOILER_REQ_START, BOILER_REQ_STATUS]
        for index, request in enumerate(requests):
            if index:
                await asyncio.sleep(BOILER_STATUS_DELAY_SECONDS)
            try:
                await self.api.async_boiler_request(
                    self.home_seq, boiler.raw, self.mqtt_client_id, request
                )
            except NavienSmartError as err:
                _LOGGER.debug("%s 상태 요청 실패: %s", boiler.model_name, err)
                return

    # -- 보일러 제어 ---------------------------------------------------------

    @property
    def boiler_control_enabled(self) -> bool:
        """통합 설정의 「보일러 제어 사용」. **기본은 켜짐** (v0.24.0).

        v0.22.0~v0.23.0 은 실험이라 기본으로 꺼 두었다. NR-6x 두 대(#20 NR-67D ·
        #26 NR-60DS)에서 전원 · 실내 · 온돌 · 외출 · 온수가 모두 확인돼 기본을 바꿨다.
        직접 끈 사람(False 로 저장)은 그대로 꺼져 있다. 제어 대상은 여전히
        `BOILER_CONTROL_MODELS` 뿐이다.
        """
        return bool(self.config_entry.options.get(CONF_BOILER_CONTROL, True))

    @property
    def boiler_experimental_enabled(self) -> bool:
        """「NR-35D 제어 (실험)」. 기본 꺼짐 (v0.26.0, NR-40D 는 v0.27.0 에 기본 제어로 옮김)."""
        return bool(self.config_entry.options.get(CONF_BOILER_CONTROL_EXPERIMENTAL, False))

    def boiler_controllable(self, boiler: BoilerDevice) -> bool:
        if boiler.model_code in BOILER_GRADUATED_MODELS:
            # **실험 스위치로 쓰던 사람을 끊지 않는다** (v0.27.2, #35). v0.26.x 에서 NR-40D 는
            # 실험 스위치로 켰다. NR-6x 가 없어서 기본 스위치를 꺼 둔 사람이 v0.27.0 에서
            # 제어를 잃었다. 둘 중 하나만 켜져 있어도 제어한다. 도트(001)도 같다 (v0.30.0-beta.3).
            return self.boiler_control_enabled or self.boiler_experimental_enabled
        if boiler.model_code in BOILER_CONTROL_MODELS:
            return self.boiler_control_enabled
        if boiler.model_code in BOILER_EXPERIMENTAL_MODELS:
            return self.boiler_experimental_enabled
        return False

    async def async_boiler_control(
        self,
        boiler: BoilerDevice,
        command: tuple[str, int],
        param: list[Any],
        room: str | None = None,
    ) -> None:
        """명령 하나를 보낸다. 결과는 보일러가 보내는 상태 방송으로 돌아온다."""
        if not self.boiler_controllable(boiler):
            raise HomeAssistantError(
                "이 보일러는 제어가 꺼져 있습니다. 통합 설정의 '구성' 에서 켜 주세요."
            )
        mode, code = command
        entry: dict[str, Any] = {"at": round(time.monotonic(), 1), "mode": mode, "param": list(param)}
        if room is not None:
            entry["room"] = room
        self.boiler_commands.append(entry)
        del self.boiler_commands[:-BOILER_KEEP_MESSAGES]
        try:
            await self.api.async_boiler_request(
                self.home_seq,
                boiler.raw,
                self.mqtt_client_id,
                ("control", "res", code),
                mode=mode,
                param=param,
                room=room,
            )
        except NavienSmartError as err:
            raise HomeAssistantError(f"보일러에 명령을 보내지 못했습니다: {err}") from err

    async def async_stop_mqtt(self) -> None:
        if self._mqtt is not None:
            await self._mqtt.async_stop()
            self._mqtt = None

    @property
    def mqtt_client_id(self) -> str:
        return self._mqtt.client_id if self._mqtt is not None else ""

    @property
    def mqtt_connected(self) -> bool:
        return self._mqtt is not None and self._mqtt.connected

    @property
    def poll_age(self) -> float | None:
        """마지막으로 **끝까지 성공한** 폴링 뒤 흐른 초."""
        if self.poll_stamp is None:
            return None
        return round(time.monotonic() - self.poll_stamp, 1)

    @property
    def mqtt_stats(self) -> dict[str, Any]:
        """받은 개수·버린 개수. 진단에 담아 로그 없이도 가릴 수 있게 한다."""
        stats: dict[str, Any] = dict(self._mqtt.stats) if self._mqtt else {}
        stats.update(self.drop_counts)
        return stats

    async def _async_aws_credentials(self) -> AwsCredentials | None:
        """접속·재접속 시마다 새 자격증명을 받는다.

        `/auth/token/refresh` 는 AWS 자격증명을 주지 않으므로 `secured-sign-in` 을
        다시 부르는 것이 유일한 경로다.
        """
        try:
            return await self.api.async_refresh_aws_credentials()
        except NavienSmartAuthError:
            session = await self.api.async_login()
            return session.aws

    @callback
    def _handle_reported(self, device_id: str, reported: dict[str, Any]) -> None:
        """MQTT 로 들어온 `reported` 를 반영한다. HA 이벤트 루프에서 불린다."""
        devices = self.data or {}
        device = devices.get(device_id)
        if device is None:
            # 새로 등록된 기기일 수 있다. 다음 폴링에서 잡힌다.
            self.drop_counts["mate_no_device"] += 1
            _LOGGER.debug("모르는 기기의 보고 무시: %s", device_id)
            return
        # **덮어쓰지 않는다.** 사계절 모델이 부분 응답을 보낸다 (`apply_reported`).
        device.apply_reported(reported)
        self._async_push_update(devices)

    @callback
    def _handle_airone_reported(self, device_id: str, reported: dict[str, Any]) -> None:
        """에어원 상태를 반영한다. HA 이벤트 루프에서 불린다.

        기기목록의 `deviceId` 와 `did.roomController.deviceId` 가 다를 수 있어
        양쪽으로 찾는다.
        """
        device = self.airone.get(device_id)
        if device is None:
            device = next(
                (d for d in self.airone.values() if d.physical_device_id == device_id),
                None,
            )
        if device is None:
            self.drop_counts["airone_no_device"] += 1
            _LOGGER.debug("모르는 에어원의 보고 무시: %s", device_id)
            return
        # **덮어쓰지 않는다.** 명령 응답은 부분 페이로드로 온다 (`apply_reported` 주석).
        device.apply_reported(reported)
        # 기기가 실제로 올린 값이 왔으니 더 이상 복원값이 아니다.
        self.restored_devices.discard(device.device_id)
        self._async_remember_state()
        self._async_push_update(self.data or {})

    @callback
    def _async_push_update(self, data: dict[str, NavienDevice]) -> None:
        """MQTT 로 받은 상태를 엔티티에 알린다. **폴링 예약은 건드리지 않는다.**

        전에는 `async_set_updated_data()` 를 썼는데 그게 폴링을 굶겼다.
        HA 원본을 보면 그 함수가 이렇게 한다.

            def async_set_updated_data(self, data):
                self._async_unsub_refresh()        # 예약된 다음 폴링을 취소
                self._debounced_refresh.async_cancel()
                ...
                if self._listeners:
                    self._schedule_refresh()       # 지금부터 다시 세는 것

        **메시지가 올 때마다 다음 폴링이 5분 뒤로 밀린다.** 에어원은 46초에
        한 번꼴로 올라오므로 300초 타이머가 영영 안 터진다. 매트는 19시간에
        여섯 번이라 멀쩡했다 — 에어원 사용자만 공기질이 멈춘 이유다 (#1 · #12 · #13).

        `async_update_listeners()` 는 엔티티에 알리기만 하고 예약을 안 건드린다.
        그것만 쓴다.
        """
        self.data = data
        # MQTT 로 신선한 값이 왔으니 엔티티를 살려둔다. 예약만 안 건드릴 뿐
        # 나머지는 `async_set_updated_data` 와 같게 한다.
        self.last_update_success = True
        self.async_update_listeners()

    def _async_remember_state(self) -> None:
        """마지막 상태를 남긴다. 실패해도 동작을 막지 않는다."""
        snapshot = {
            device_id: device.reported
            for device_id, device in self.airone.items()
            if device.reported
        }
        if snapshot:
            self._store.async_delay_save(lambda: snapshot, 5)

    async def async_restore_state(self) -> None:
        """저장해 둔 마지막 상태를 되살린다.

        **되살린 값은 잠정이다.** 기기가 스스로 올리거나 조작을 하면 바로
        덮인다. 아무것도 안 보이는 것보다는 마지막으로 알던 값이 낫다.
        """
        try:
            stored = await self._store.async_load()
        except Exception as err:  # noqa: BLE001 - 저장소 문제로 통합을 막지 않는다
            _LOGGER.debug("에어원 상태 복원 실패: %s", err)
            return
        if not isinstance(stored, dict):
            return
        for device_id, reported in stored.items():
            device = self.airone.get(device_id)
            if device is not None and isinstance(reported, dict) and not device.reported:
                device.apply_reported(reported)
                self.restored_devices.add(device_id)
        if self.restored_devices:
            _LOGGER.debug(
                "에어원 %s대의 마지막 상태를 되살렸습니다. 기기가 새로 올리기 전까지는 "
                "잠정값입니다", len(self.restored_devices)
            )

    # -- 제어 --------------------------------------------------------------

    async def _async_airone_request(
        self,
        device: AironeDevice,
        command: str,
        desired: dict[str, Any] | None,
    ) -> None:
        client_id = self._mqtt.client_id if self._mqtt is not None else ""
        # 무엇을 보냈는지 남긴다. 진단에서 순서를 봐야 가릴 수 있는 문제가 있다.
        device.note_command(command, desired)
        await self.api.async_airone_request(
            self.home_seq,
            device_seq=device.device_seq,
            service_code=device.service_code,
            model_code=device.model_code,
            physical_device_id=device.physical_device_id,
            command=command,
            client_id=client_id,
            desired=desired,
            # 세대 차이는 전송 계층에서만 흡수한다. 위쪽은 세대를 모른다.
            legacy=not device.is_v2_generation,
        )

    async def async_airone_power(self, device: AironeDevice, turn_on: bool) -> None:
        try:
            await self._async_airone_request(
                device, AIRONE_CMD_POWER, device.build_power_desired(turn_on)
            )
        except NavienSmartAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        self._schedule_airone_readback(device)

    async def async_airone_mode(
        self,
        device: AironeDevice,
        mode: int,
        option: int,
        air_volume: int | None = None,
        humidity: int | None = None,
    ) -> None:
        # **목표 습도를 나중에 한 번 더 보내는 장치를 v0.9.1 에서 걷어냈다.**
        #
        # v0.9.0 에서 「모드에 들어간 뒤에 다시 보내면 되지 않을까」로 넣었다.
        # 실기기 제보로 두 가지가 드러났다.
        #
        # 1. **기기가 목표 습도를 상태로 돌려주지 않는다.** 관측 여덟 건이 모두
        #    비어 있었다. 그래서 「되돌려졌는지」를 판정할 수가 없고, 재전송은
        #    영원히 성공하지 못한 것으로 취급되어 모드를 바꿀 때마다 한 번 더
        #    나갔다
        # 2. **사용자 조작을 덮었다.** 판정에서 `mode` 만 비교하고 `option` 을
        #    빼먹어, 같은 제습 안에서 풍량만 바꾸면 8초 뒤에 되돌려 놓았다.
        #    제보 기록에 터보 → 기본풍량으로 끌려간 순간이 그대로 남았다
        #
        # 근거 없이 계속 쏘지 않는다. 습도는 모드 변경에 실어 한 번만 보내고,
        # 기기가 그것을 받는지 여부는 진단 기록으로 판단한다.
        desired = device.build_mode_desired(mode, option, air_volume, humidity)
        try:
            await self._async_airone_request(device, AIRONE_CMD_CHANGE_MODE, desired)
        except NavienSmartAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        self._schedule_airone_readback(device)

    @callback
    def _schedule_airone_silence_check(self, device: AironeDevice) -> None:
        """상태를 요청했는데 끝내 안 오면 알린다.

        **조용한 실패가 가장 잡기 어렵다.** 요청은 성공(HTTP 200)했는데 응답이
        오지 않으면 엔티티가 영구히 「알 수 없음」으로 남고, 사용자는 통합이
        고장난 줄 안다. 어디까지 갔는지 로그에 남겨야 제보로 가릴 수 있다.
        """
        device_id = device.device_id

        async def _check(_now: Any) -> None:
            target = self.airone.get(device_id)
            if target is None or target.reported:
                return
            key = f"{target.device_seq}:silent"
            if key in self._skipped_logged:
                return
            self._skipped_logged.add(key)
            prefix = TOPIC_PREFIX.get(SERVICE_AIRONE)
            _LOGGER.warning(
                "%s 에 상태를 요청했지만 %d초 안에 응답이 오지 않았습니다. "
                "요청은 정상 전송됐습니다 — 보낸 곳: %s, 듣는 곳: %s/%s/#. "
                "엔티티가 「알 수 없음」으로 남습니다. 이 로그와 통계정보를 "
                "이슈에 붙여 주시면 원인을 좁힐 수 있습니다.",
                target.nickname,
                AIRONE_SILENCE_CHECK_SECONDS,
                AIRONE_TOPIC_FMT.format(
                    model_code=target.model_code,
                    device_id=target.physical_device_id,
                    command=AIRONE_CMD_STATUS,
                ),
                self.home_seq,
                prefix,
            )

        async_call_later(self.hass, AIRONE_SILENCE_CHECK_SECONDS, _check)

    @callback
    def _schedule_airone_readback(self, device: AironeDevice) -> None:
        """명령을 보낸 뒤 상태를 한 번 다시 물어본다.

        **낙관적 갱신을 하지 않는다.** 명령이 접수됐다고 UI 를 먼저 바꿔놓으면,
        기기가 거부했을 때 사용자는 "됐다가 되돌아간다" 를 겪는다 — 실패를
        성공처럼 보이게 하는 셈이다. 매트에서 같은 이유로 안 했다.

        대신 실제 상태를 다시 읽는다. 기기가 스스로 올려주는 것이 정상이지만,
        안 올려도 이 한 번으로 따라잡는다.
        """
        device_id = device.device_id

        async def _readback(_now: Any) -> None:
            target = self.airone.get(device_id)
            if target is None or not target.available:
                return
            try:
                await self._async_airone_request(target, AIRONE_CMD_STATUS, None)
            except NavienSmartError as err:
                _LOGGER.debug("%s 상태 재확인 실패: %s", target.nickname, err)

        async_call_later(self.hass, AIRONE_READBACK_DELAY_SECONDS, _readback)

    async def async_send(self, device: NavienDevice, desired: dict[str, Any]) -> None:
        """명령을 보낸 뒤 낙관적 갱신은 하지 않는다.

        기기가 `reported` 를 올려줄 때까지 기다린다. 명령이 shadow 에 들어간 시점의
        이벤트(`reported` 없는 `/accepted`)를 상태로 쓰면 HA 가 기기보다 앞서 나간다.
        """
        # 무엇을 보냈는지 남긴다. 냉방은 「보낸 값이 그대로 돌아오는가」를 봐야
        # 닫히는 구간이라 이 기록이 근거가 된다.
        device.note_command(desired)
        # 앱과 같이 2024년 이후 모델에만 싣는다 (이슈 #23). 빈 초기 요청에는 싣지
        # 않는다 — HA 가 시작할 때마다 매트가 울린다.
        if int(device.model_code) in MODELS_AFTER_2024:
            desired = {**desired, "beep": True}
        try:
            await self.api.async_control(self.home_seq, device.raw, desired)
        except NavienSmartAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
