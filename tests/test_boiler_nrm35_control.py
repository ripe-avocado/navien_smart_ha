"""v0.31.0 — 각방 NRM-35D 방별 온도 · 외출 (실험, #40), NR-35D 예약 속성 (#37).

NRM-35D 는 방을 `param` 첫 칸으로 고른다 (`["01000000", 21.5]`). 빠지거나 여러 방이면 막는다.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

from harness import Report

import navien_smarthome.climate as climate_mod  # noqa: E402
import navien_smarthome.select as select_mod  # noqa: E402
import navien_smarthome.water_heater as heater_mod  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from navien_smarthome.api import NavienSmartApi, NavienSmartError  # noqa: E402
from navien_smarthome.boiler import BoilerDevice  # noqa: E402
from navien_smarthome.const import (  # noqa: E402
    BOILER_CMD_GOOUT,
    BOILER_CMD_INSIDE,
    CONF_BOILER_CONTROL,
    CONF_BOILER_CONTROL_EXPERIMENTAL,
)
from navien_smarthome.coordinator import NavienSmartCoordinator  # noqa: E402

r = Report()


def raw(code):
    return {"deviceSeq": 9, "serviceCode": 100, "modelCode": code, "modelName": "보일러",
            "deviceId": "A1B2C3D4E5F60011", "mqttTopicKey": "topickey", "connected": 1}


r.section("봉투 — 방은 param 첫 칸")
sent = []
api = NavienSmartApi.__new__(NavienSmartApi)
api._require_session = lambda: SimpleNamespace(user_seq=9)


async def fake_request(*a, **k):
    sent.append(k)

api._async_authed_request = fake_request


def send(code, mode, param, room):
    return asyncio.run(api.async_boiler_request(
        1, raw(code), "client", ("control", "res", 1), mode=mode, param=param, room=room))["payload"]


body = send("011", "inside-heat", [21.5], "01000000")
r.ok(body["request"]["param"] == ["01000000", 21.5], f"방1 21.5℃: {body['request']['param']}")
r.ok(not {"roomUseSetting", "command", "deviceType"} & set(body["request"]) and "protocolVersion" not in body,
     "NR-35D 봉투 그대로 — roomUseSetting · command 없음")
r.ok(send("011", "goout-on", [], "00001000")["request"]["param"] == ["00001000"], "방4 외출은 방 값만")

for label, mode, room in (
    ("방 없음", "inside-heat", None), ("전체 11111111", "inside-heat", "11111111"),
    ("두 방", "goout-on", "11000000"), ("0 뿐", "goout-on", "00000000"),
    ("7자리", "goout-on", "0100000"), ("9자리", "goout-on", "010000000"),
    ("전원", "power-off", "01000000"), ("온수", "hotwater-temperature", "10000000"),
):
    before = len(sent)
    try:
        send("011", mode, [], room)
        refused = False
    except NavienSmartError:
        refused = True
    r.ok(refused and len(sent) == before, f"보내지 않는다: {label}")

r.ok(send("120", "inside-heat", [43.0], "01000000")["request"]["param"] == [43.0]
     and send("120", "inside-heat", [43.0], "01000000")["request"]["roomUseSetting"] == "01000000",
     "NRM-65D 는 그대로")
r.ok(all(send(c, "inside-heat", [21], None)["request"]["param"] == [21] for c in ("20", "001", "002", "003")),
     "NR-6x · NR-30D · NR-35D · NR-40D 는 그대로")
asyncio.run(api.async_boiler_request(1, raw("011"), "client", ("status", "res", 1)))
r.ok(True, "상태 조회는 막지 않는다")

r.section("엔티티 — 방마다 온도조절기만")
b = BoilerDevice(raw("011"))
b.apply_response({"feature": {"roomCount": 4, "powerUse": 2, "gooutUse": 2, "insideUse": 2, "ondolUse": 1,
                              "insideTemperatureMin": 10, "insideTemperatureMax": 40,
                              "hotWaterTemperatureSettingUse": 2, "hotWaterTemperatureMin": 30,
                              "hotWaterTemperatureMax": 60}})
b.apply_response({"status": [
    {"ordering": 1, "operationMode": 5, "insideTemperature": 22.5, "insideTemperatureSetting": 17},
    {"ordering": 2, "operationMode": 5, "insideTemperature": 21, "insideTemperatureSetting": 15.5},
    {"ordering": 3, "operationMode": 4, "insideTemperature": 20, "insideTemperatureSetting": 16},
    {"ordering": 4, "operationMode": 1, "insideTemperature": 20, "insideTemperatureSetting": 18},
]})


calls = []


async def control(boiler, command, param, room=None):
    calls.append((command, param, room))


def coordinator(experimental):
    c = SimpleNamespace(config_entry=SimpleNamespace(options={
        CONF_BOILER_CONTROL: True, CONF_BOILER_CONTROL_EXPERIMENTAL: experimental}),
        data={}, airone={}, boilers={b.device_id: b}, async_boiler_control=control)
    c.boiler_control_enabled = NavienSmartCoordinator.boiler_control_enabled.fget(c)
    c.boiler_experimental_enabled = NavienSmartCoordinator.boiler_experimental_enabled.fget(c)
    c.boiler_controllable = lambda x: NavienSmartCoordinator.boiler_controllable(c, x)
    return c


def built(mod, experimental, boiler=b):
    """플랫폼이 이 보일러에 만드는 엔티티."""
    made = []
    original = mod.async_track_boilers
    mod.async_track_boilers = lambda h, e, c, factory, add: made.extend(factory(boiler))
    try:
        asyncio.run(mod.async_setup_entry(None, SimpleNamespace(runtime_data=coordinator(experimental)),
                                          lambda *_: None))
    finally:
        mod.async_track_boilers = original
    return made


r.ok(built(climate_mod, False) == [], "실험 설정이 꺼져 있으면 없다 (기본)")
rooms = built(climate_mod, True)
for x in rooms:
    x.coordinator = coordinator(True)  # 스텁의 CoordinatorEntity 는 담지 않는다
r.ok([type(x).__name__ for x in rooms] == ["BoilerRoomParamThermostat"] * 4, "켜면 방 네 개, 보일러 전체는 없다")
r.ok(built(heater_mod, True) == [], "온수는 만들지 않는다")
level = BoilerDevice(raw("011"), feature={**b.feature, "hotWaterTemperatureSettingUse": 4,
                                          "hotWaterTemperatureMin": 1, "hotWaterTemperatureMax": 3})
r.ok(built(select_mod, True, level) == [], "온수 단계도 만들지 않는다")

r.section("방 하나 — 온도 · 외출/실내난방")
living, room1, room2, room3 = rooms
r.ok(living._attr_name == "거실 난방" and room1._attr_name == "방1 난방", "이름은 앱 순서 이름")
r.ok(room1.target_temperature == 15.5 and room1._attr_target_temperature_step == 0.5, "15.5℃ · 0.5℃ 칸")
r.ok(room1._attr_hvac_modes == ["heat"], "끄기 버튼이 없다")
asyncio.run(room1.async_set_temperature(temperature=16))
r.ok(calls[-1] == (BOILER_CMD_INSIDE, [16.0], "01000000") and isinstance(calls[-1][1][0], float),
     f"방1 16℃: {calls[-1]}")
asyncio.run(room1.async_set_preset_mode("외출"))
r.ok(calls[-1] == (BOILER_CMD_GOOUT, [], "01000000"), f"방1 외출: {calls[-1]}")
asyncio.run(room2.async_set_preset_mode("실내난방"))
r.ok(calls[-1] == (BOILER_CMD_INSIDE, [16.0], "00100000"), f"방2 외출 → 실내난방, 지금 설정 그대로: {calls[-1]}")
before = len(calls)
asyncio.run(room1.async_set_hvac_mode("heat"))
r.ok(len(calls) == before, "이미 켜진 방에 heat 는 아무것도 안 보낸다")

for label, make in (
    ("외출인 방의 온도", lambda: room2.async_set_temperature(temperature=20)),
    ("꺼진 방의 온도", lambda: room3.async_set_temperature(temperature=20)),
    ("꺼진 방의 온도 + heat", lambda: room3.async_set_temperature(temperature=20, hvac_mode="heat")),
    ("꺼진 방의 실내난방", lambda: room3.async_set_preset_mode("실내난방")),
    ("꺼진 방의 외출", lambda: room3.async_set_preset_mode("외출")),
    ("방 켜기", lambda: room3.async_set_hvac_mode("heat")),
    ("방 끄기", lambda: room1.async_set_hvac_mode("off")),
    ("온도와 함께 끄기", lambda: room1.async_set_temperature(temperature=20, hvac_mode="off")),
):
    before = len(calls)
    try:
        asyncio.run(make())
        refused = False
    except HomeAssistantError:
        refused = True
    r.ok(refused and len(calls) == before, f"거절: {label}")

r.section("NR-35D 예약 값 속성 (#37)")
STATUS = {"operationMode": 8, "dayCycleReservationSetting": "000001000000000000010000",
          "timeCycleReservationSettingHour": 6, "timeCycleReservationSettingMinute": 30}


def attrs(code):
    d = BoilerDevice(raw(code), feature={"insideUse": 2}, status=dict(STATUS))
    c = SimpleNamespace(boilers={d.device_id: d})
    t = climate_mod.BoilerThermostat(c, d)
    t.coordinator = c
    return t.extra_state_attributes

got = attrs("002")
r.ok((got.get("day_cycle_reservation"), got.get("time_cycle_reservation_hour"),
      got.get("time_cycle_reservation_minute")) == ("000001000000000000010000", 6, 30), f"NR-35D: {got}")
r.ok("day_cycle_reservation" not in attrs("20"), "NR-6x 에는 없다 (형식 미확인)")

sys.exit(r.finish())
