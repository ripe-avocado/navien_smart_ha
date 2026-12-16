"""시작 때 공기질 응답이 비어 있어도 나중에 센서가 생긴다 (v0.29.1, #36).

`sensor_kinds` 를 setup 때 한 번만 읽어서, 첫 `/air-sensor` 응답이 비면 재시작 전까지
공기질 엔티티가 하나도 안 생겼다. 제보자(seojingyo)의 패치 — 폴링마다 새 항목을 더한다.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

from harness import Report, make_airone

import navien_smarthome.sensor as sensor_mod  # noqa: E402

r = Report()

device = make_airone(filters=[])
listeners = []
coord = SimpleNamespace(
    data={}, airone={device.device_id: device},
    async_add_listener=lambda fn: listeners.append(fn) or (lambda: None),
)
entry = SimpleNamespace(runtime_data=coord, async_on_unload=lambda f: None)
added: list = []
sensor_mod.async_track_boilers = lambda *a, **k: None

asyncio.run(sensor_mod.async_setup_entry(None, entry, lambda ents: added.extend(ents)))
air = lambda: [e for e in added if isinstance(e, (sensor_mod.AironeAirSensor, sensor_mod.AironeMonitorSensor))]
r.ok(air() == [], "시작 때 응답이 비면 공기질 엔티티 없음")
r.ok(len(listeners) == 1, "폴링 리스너를 단다")

device.set_air_sensors([{"type": "pm2Dot5", "value": 10}, {"type": "co2", "value": 600}])
listeners[0]()
r.ok(len(air()) == 2, f"다음 폴링에 값이 오면 2종이 생긴다: {len(air())}")
listeners[0]()
r.ok(len(air()) == 2, "또 불러도 중복으로 안 만든다")
device.set_air_sensors([{"type": "radon", "value": 30}])
listeners[0]()
r.ok(len(air()) == 3, "새 항목만 더한다")
r.ok(len({e._attr_unique_id for e in air()}) == 3, "unique_id 가 겹치지 않는다")

sys.exit(r.finish())
