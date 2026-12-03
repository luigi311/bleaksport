# BleakSport

## Device information and battery

The heart rate, running, and cycling muxes accept an optional
`on_device_info(address, info)` callback. `info` is a
`DeviceInfo` containing optional `battery_percent`, `manufacturer`, `model`, and
`firmware` fields, associated with one physical device rather than a fused sample.

```python
from bleaksport import HeartRateMux

mux = HeartRateMux(
    addr="AA:BB:CC:DD:EE:FF",
    on_sample=lambda sample: print(sample.heart_rate_bpm),
    on_device_info=lambda address, info: print(address, info.battery_percent),
)
await mux.start()
```

Metadata uses the existing connection and is read in the background. Battery
notifications are enabled before the first read when available. Reads repeat
every five minutes when notifications are unavailable or the initial reading
has not arrived. On BlueZ, a successful initial read selects polling. If the
read is unavailable or invalid, the connection can fall back to notifications.
If the subscription gives no reading within five minutes, BleakSport stops it
before retrying the read. If that read also fails, it restores notifications.
Keeping reads and notifications separate avoids duplicate updates from BlueZ.
For devices with several Battery Level characteristics, the first readable or
notifiable one supplies the percentage. Failed or invalid readings preserve the last
reading for that connection. Disconnecting cancels metadata work and emits an
empty `DeviceInfo` so consumers can clear stale readings. Queued battery
notifications from the disconnected session are ignored.

Running and cycling samples expose `source_addresses`, keyed by measurement
field name. Each address matches the key passed to `on_device_info`. These
addresses are excluded when serializing the sample.
