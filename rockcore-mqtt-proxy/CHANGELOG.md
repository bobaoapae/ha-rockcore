# Changelog

## 1.0.0

- First release: per-module passthrough to the Rockcore cloud with byte-exact relay.
- Local fallback (CONNACK, SUBACK, PUBACK, PINGRESP and the register/save/err acks) when the cloud is unreachable, with a cloud re-check every 10 minutes.
- Every PUBLISH, in both directions, mirrored to the local MQTT broker on the same topic.
- Only the session's own topics (`jowoiot/toServer/v2/<client id>`, `jowoiot/toEdge/<client id>`) are mirrored.
- `allowed_ips` option; a client id already connected is only replaced from the same IP or an allowed IP.
- Passthrough requires the cloud CONNACK (rc 0) within 5 s; the periodic cloud check does a real CONNECT/DISCONNECT.
- Mirror queue drops messages older than 120 s on reconnect.
- `rockcore/proxy/status` (retained), `rockcore/proxy/availability` (LWT) and `rockcore/proxy/cmd` (`force_local`, `close`).
