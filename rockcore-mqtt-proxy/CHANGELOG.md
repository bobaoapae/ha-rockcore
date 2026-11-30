# Changelog

## 1.1.0

- NETP keeper (`keep_netp`, `keep_netp_host`, `keep_netp_port`, `keep_netp_interval`, `keep_netp_stable`, `keep_netp_probe`, `keep_netp_confirm`): keeps the listed modules pointed at the proxy by writing `AT+NETP` live when a module has no session and has answered 180 s of consecutive 10 s probes. If the module does not connect within 10 min the old NETP is written back and the module is left alone for 6 h. Limits per module: one write every 10 min, 3 per hour (6 h suspension; reset only by a 5 min session), 6 per day. IPs outside a non-empty `allowed_ips` are ignored; an invalid host or port disables only the keeper. AT allowlist (handshake, `+ok`, `AT+MQID`, `AT+NETP`, `AT+Q`), never `AT+Z`. State under `keeper` in `rockcore/proxy/status`.
- Sessions are matched to modules by IP or by client id (modules behind the router's NAT).
- README: the three ways of pointing the modules at the proxy (keeper, DNS, router NAT) and the module behaviour measured on 2026-11-30.

## 1.0.0

- First release: per-module passthrough to the Rockcore cloud with byte-exact relay.
- Local fallback (CONNACK, SUBACK, PUBACK, PINGRESP and the register/save/err acks) when the cloud is unreachable, with a cloud re-check every 10 minutes.
- Every PUBLISH, in both directions, mirrored to the local MQTT broker on the same topic.
- Only the session's own topics (`jowoiot/toServer/v2/<client id>`, `jowoiot/toEdge/<client id>`) are mirrored.
- `allowed_ips` option; a client id already connected is only replaced from the same IP or an allowed IP.
- Passthrough requires the cloud CONNACK (rc 0) within 5 s; the periodic cloud check does a real CONNECT/DISCONNECT.
- Mirror queue drops messages older than 120 s on reconnect.
- `rockcore/proxy/status` (retained), `rockcore/proxy/availability` (LWT) and `rockcore/proxy/cmd` (`force_local`, `close`).
