"""v0.30.0 — 도트 NR-30D (modelCode 001) 상태 · 제어 (#38)."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

from harness import Report

from navien_smarthome.boiler import BoilerDevice  # noqa: E402
from navien_smarthome.climate import BoilerThermostat  # noqa: E402
from navien_smarthome.const import (  # noqa: E402
    BOILER_CMD_GOOUT,
    BOILER_CMD_HOTWATER_ONLY,
    BOILER_CMD_INSIDE,
    BOILER_CMD_ONDOL,
    BOILER_CMD_POWER_ON,
)
from navien_smarthome.coordinator import NavienSmartCoordinator  # noqa: E402
from navien_smarthome.sensor import boiler_sensors  # noqa: E402

r = Report()

MAC = "A1B2C3D4E5F6"  # 도트는 deviceId 가 MAC 12자뿐이다
RAW = {"deviceSeq": 1, "serviceCode": 100, "modelCode": "001", "modelName": "NR-30D",
       "deviceId": MAC, "connected": 1}
FEATURE = {"insideTemperatureIncrementUnitType": 0.5, "insideTemperatureMin": 10, "insideTemperatureMax": 40,
           "ondolTemperatureIncrementUnitType": 1, "ondolTemperatureMin": 40, "ondolTemperatureMax": 80,
           "hotWaterTemperatureIncrementUnitType": 1, "hotWaterTemperatureMin": 35, "hotWaterTemperatureMax": 60}
STATUS = {"operationMode": 3, "operationBusy": 1, "errorCode": 0, "heatLevel": 0,
          "insideTemperature": 22, "insideTemperatureSetting": 21.5,
          "ondolTemperatureSetting": 55, "hotWaterTemperatureSetting": 45}

r.section("대상 고르기 — deviceId 12자")
fake = SimpleNamespace(raw_devices=[RAW, {**RAW, "deviceSeq": 2, "modelCode": "003"}])
targets = NavienSmartCoordinator.boiler_targets.fget(fake)
r.ok([t["deviceSeq"] for t in targets] == [1], f"도트는 12자로 대상, 003 은 여전히 16자 필요: {[t['deviceSeq'] for t in targets]}")

dot = BoilerDevice(RAW)
r.ok(not dot.supports("inside"), "기능 목록 전에는 아무것도 지원하지 않는다")
dot.apply_response({"feature": FEATURE})
dot.apply_response({"status": STATUS})

r.section("모드 번호 — 도트 실측 (#38)")
for raw_mode, name in ((1, "꺼짐"), (2, "외출"), (3, "실내난방"), (4, "온돌난방"), (8, "온수전용")):
    dot.status["operationMode"] = raw_mode
    r.ok(dot.mode_name(dot.operation_mode) == name, f"도트 {raw_mode} → {name}")
dot.status["operationMode"] = 5
r.ok(dot.mode_name(dot.operation_mode) == "알 수 없음(105)", "모르는 값은 다른 번호와 겹치지 않게")
dot.status["operationMode"] = 3

r.section("간격 · 값")
r.ok(dot.step_for("inside") == 0.5 and dot.step_for("ondol") == 1.0
     and dot.step_for("hotWaterTemperatureSetting") == 1.0, "간격은 IncrementUnitType 으로")
r.ok(dot.encode_for("inside", 22.5) == 22.5 and isinstance(dot.encode_for("ondol", 50), int),
     "실내는 소수, 온돌은 정수 (제보자가 보낸 그대로)")
r.ok(dot.value("insideTemperatureSetting") == 21.5, "℃ 그대로")
r.ok(dot.temperature_range("inside") == (10.0, 40.0), "범위")

r.section("엔티티")
names = [e._attr_name for e in boiler_sensors(SimpleNamespace(), dot)]
r.ok(set(names) >= {"운전 모드", "실내 온도", "실내 설정 온도", "온돌 설정 온도", "온수 설정 온도"},
     f"상태 센서: {names}")

calls = []


async def control(boiler, command, param, room=None):
    calls.append((command, param))


coord = SimpleNamespace(boilers={dot.device_id: dot}, async_boiler_control=control)
t = BoilerThermostat(coord, dot)
t.coordinator = coord
r.ok(t._presets == ["실내난방", "온돌난방", "외출", "온수전용"], f"프리셋: {t._presets}")
r.ok(t.preset_mode == "실내난방", f"모드 3 은 실내난방: {t.preset_mode}")

r.section("명령 — 제보자가 확인한 모양")
asyncio.run(t.async_set_preset_mode("외출"))
r.ok(calls[-1] == (BOILER_CMD_GOOUT, []), f"외출 param [] : {calls[-1]}")
asyncio.run(t.async_set_preset_mode("온돌난방"))
r.ok(calls[-1] == (BOILER_CMD_ONDOL, [55]) and isinstance(calls[-1][1][0], int), f"온돌 [저장값 정수]: {calls[-1]}")
asyncio.run(t.async_set_preset_mode("실내난방"))
r.ok(calls[-1] == (BOILER_CMD_INSIDE, [21.5]), f"실내 [저장값]: {calls[-1]}")
asyncio.run(t.async_set_preset_mode("온수전용"))
r.ok(calls[-1] == (BOILER_CMD_HOTWATER_ONLY, [45]) and isinstance(calls[-1][1][0], int),
     f"온수전용 [온수 설정 정수]: {calls[-1]}")
asyncio.run(t.async_set_temperature(temperature=23.5))
r.ok(calls[-1] == (BOILER_CMD_INSIDE, [23.5]), f"실내 온도 0.5 칸: {calls[-1]}")
asyncio.run(t.async_set_hvac_mode("heat"))
r.ok(calls[-1] == (BOILER_CMD_POWER_ON, []), f"전원 param [] : {calls[-1]}")

r.section("제어 스위치 — 기본으로 옮겼다 (v0.30.0-beta.3)")


def can(control, experimental):
    c = SimpleNamespace(boiler_control_enabled=control, boiler_experimental_enabled=experimental)
    return NavienSmartCoordinator.boiler_controllable(c, dot)


r.ok(can(True, False), "기본 스위치만 켜도 제어")
r.ok(can(False, True), "실험 스위치로 쓰던 사람도 끊기지 않는다 (#35 와 같은 실수 막기)")
r.ok(not can(False, False), "둘 다 끄면 상태만")

sys.exit(r.finish())
