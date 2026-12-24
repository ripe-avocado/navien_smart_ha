"""v0.33.0 — NR-35D 난방 세기 읽기 · 바꾸기 (#41)."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

from harness import Report

import navien_smarthome.select as select_mod  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from navien_smarthome.boiler import BoilerDevice  # noqa: E402
from navien_smarthome.const import (  # noqa: E402
    CONF_BOILER_CONTROL,
    CONF_BOILER_CONTROL_EXPERIMENTAL,
)
from navien_smarthome.coordinator import NavienSmartCoordinator  # noqa: E402
from navien_smarthome.sensor import boiler_sensors  # noqa: E402

r = Report()
calls = []


async def control(boiler, command, param, room=None):
    calls.append((command, param, room))


def boiler(code="002", use=2, setting=3, mode=5):
    b = BoilerDevice({"deviceSeq": 1, "serviceCode": 100, "modelCode": code, "modelName": "NR",
                      "deviceId": "A1B2C3D4E5F60001", "connected": 1})
    b.apply_response({"feature": {"insideUse": 2, "heatingIntensityUse": use}})
    b.apply_response({"status": {"operationMode": mode, "heatingIntensityModeSetting": setting}})
    return b


def coordinator(b, experimental=True):
    c = SimpleNamespace(config_entry=SimpleNamespace(options={
        CONF_BOILER_CONTROL: True, CONF_BOILER_CONTROL_EXPERIMENTAL: experimental}),
        data={}, airone={}, boilers={b.device_id: b}, async_boiler_control=control)
    c.boiler_control_enabled = NavienSmartCoordinator.boiler_control_enabled.fget(c)
    c.boiler_experimental_enabled = NavienSmartCoordinator.boiler_experimental_enabled.fget(c)
    c.boiler_controllable = lambda x: NavienSmartCoordinator.boiler_controllable(c, x)
    return c


def selects(b, experimental=True):
    made = []
    original = select_mod.async_track_boilers
    select_mod.async_track_boilers = lambda h, e, c, factory, add: made.extend(factory(b))
    coord = coordinator(b, experimental)
    try:
        asyncio.run(select_mod.async_setup_entry(None, SimpleNamespace(runtime_data=coord), lambda *_: None))
    finally:
        select_mod.async_track_boilers = original
    for x in made:
        x.coordinator = coord  # 스텁의 CoordinatorEntity 는 담지 않는다
    return [x for x in made if type(x).__name__ == "BoilerHeatIntensitySelect"]


def sensors(b):
    made = [x for x in boiler_sensors(coordinator(b), b) if type(x).__name__ == "BoilerHeatIntensitySensor"]
    for x in made:
        x.coordinator = coordinator(b)
    return made


r.section("읽기")
for value, name in ((1, "약"), (2, "중"), (3, "강"), (0, None), (4, None), (None, None)):
    r.ok(sensors(boiler(setting=value))[0].native_value == name, f"{value} → {name}")

r.section("만드는 조건")
r.ok(len(sensors(boiler())) == 1 and selects(boiler(), experimental=False) == [],
     "실험 설정이 꺼져 있으면 센서만")
r.ok(len(selects(boiler())) == 1, "켜면 선택 목록도")
for b, why in ((boiler(use=1), "기능 값이 2 가 아니면"), (boiler(code="003"), "NR-40D"), (boiler(code="20"), "NR-6x"),
               (boiler(code="001"), "NR-30D"), (boiler(code="011"), "각방")):
    r.ok(sensors(b) == [] and selects(b) == [], f"만들지 않는다: {why}")

r.section("바꾸기")
b = boiler()
s = selects(b)[0]
r.ok(s._attr_options == ["약", "중", "강"] and s.current_option == "강", "선택지와 지금 값")
for level, name in ((1, "약"), (2, "중"), (3, "강")):
    asyncio.run(s.async_select_option(name))
    r.ok(calls[-1] == (("heat-intensity", 33554445), [level], None) and type(calls[-1][1][0]) is int,
         f"{name} → heat-intensity [{level}] (정수)")
r.ok(s.current_option == "강", "보일러가 알려줄 때까지 표시를 앞서 바꾸지 않는다")
b.apply_response({"status": {"heatingIntensityModeSetting": 2}})
r.ok(s.current_option == "중", "상태가 오면 바뀐다")

n = len(calls)
asyncio.run(s.async_select_option("최강"))
r.ok(len(calls) == n, "없는 세기는 보내지 않는다")
for mode, why in ((1, "꺼진 보일러"), (None, "상태를 모르는 보일러")):
    b.status["operationMode"] = mode
    try:
        asyncio.run(s.async_select_option("약"))
        r.ok(False, f"거절: {why}")
    except HomeAssistantError:
        r.ok(len(calls) == n, f"거절: {why}")

sys.exit(r.finish())
