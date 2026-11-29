# Rockcore MQTT Proxy

Relays the Wi-Fi modules (HF-LPT270) of Rockcore RC8021 micro-inverters to the Rockcore cloud and mirrors their MQTT traffic to your local broker, so Home Assistant can read the inverters over the LAN while the RC-C app keeps working.

[Português (Brasil)](#português-brasil) below.

## How it works

Each module is pointed at the proxy (`AT+NETP=MQTT,1884,<proxy ip>`) instead of `www.bra-mq.rc-ess.com:1883`. For every module connection the proxy:

- **Passthrough (normal):** opens its own connection to the cloud and relays the bytes unchanged in both directions (one cloud session per module, as before).
- **Local (fallback):** if the cloud does not answer the module's CONNECT with a CONNACK (return code 0) within 5 s (no TCP, or TCP accepted but silent), the proxy answers the module itself (CONNACK, SUBACK, PUBACK, PINGRESP and the `register`/`save`/`err` acks the cloud would send on `jowoiot/toEdge/<client id>`, with the local time in `tsend`). Every 10 minutes it tests the cloud again with a real CONNECT (the module's own bytes), waits for CONNACK rc 0 and sends DISCONNECT; only when that succeeds it closes the module connection and the module reconnects in passthrough.
- In both modes the PUBLISH packets on the session's own topics, `jowoiot/toServer/v2/<client id>` and `jowoiot/toEdge/<client id>` (either direction), are copied to the local broker on the **same topic**; any other topic is relayed to the cloud byte for byte (or PUBACKed in local mode) but never mirrored. Mirrored messages are raw payload, QoS 0, not retained. UART noise inside a payload (`HF42B6AT+SEND=306`) is copied as is; the integration does the parsing. If a stream stops looking like MQTT, mirroring stops for that connection and the relay continues untouched.
- The mirror never blocks the relay: while the broker is down up to 1000 messages are queued (oldest dropped), messages older than 120 s are discarded on reconnect (consumers use the receive time as the reading time), and the client reconnects with a 1 to 60 s backoff.
- **Access:** with `allowed_ips` set, a connection from any other IP is closed right after its CONNECT (WARNING in the log). A new connection with a client id that is already connected replaces the old one only if it comes from the same IP or from an IP in `allowed_ips`; otherwise the new one is refused.

## Topics

| Topic | Content |
|---|---|
| `jowoiot/toServer/v2/<client id>` | module data (mirrored) |
| `jowoiot/toEdge/<client id>` | acks from the cloud or from the proxy (mirrored) |
| `rockcore/proxy/status` | retained JSON: version, upstream `last_ok`/`last_error`, `force_local`, and per client `ip`, `mode`, `connected_since`, `last_message`, `messages`. Every 60 s and on every change |
| `rockcore/proxy/availability` | `online` / `offline` (LWT), retained |
| `rockcore/proxy/cmd` | `{"force_local": ["192.168.81.108", "062025121208"]}` replaces the forced-local list (empty list clears it) and closes the affected connections; `{"close": "<ip or client id>"}` closes one connection |

The client id is `06` + the printed serial without its first two digits (serial `012025121208` gives `062025121208`).

## Installation

**Home Assistant OS / Supervised (add-on):** Settings, Add-ons, Add-on store, menu, Repositories, add `https://github.com/bobaoapae/ha-rockcore`, install "Rockcore MQTT Proxy". With `mqtt_host` empty it uses the Mosquitto broker add-on.

**Home Assistant in Docker (standalone):**

```bash
git clone https://github.com/bobaoapae/ha-rockcore /tmp/ha-rockcore
sudo /tmp/ha-rockcore/install.sh            # interactive
sudo /opt/rockcore-proxy/install.sh --update
sudo /opt/rockcore-proxy/install.sh --uninstall
```

The installer clones the repository into `/opt/rockcore-proxy`, writes `docker/.env`, runs `docker compose up -d --build` (host network) and checks that port 1884 listens. With `--ha-config <dir>` it copies the integration unless HACS already manages `ha-rockcore`. It then discovers the modules and only points them at the proxy after you confirm (or with `--point-modules`; `-y` alone never touches the modules). `--uninstall` restores every module listed in `/var/lib/rockcore-proxy/rollback.json` before removing the container; if any revert fails it stops with exit 1 and leaves the proxy running (`--force` removes anyway). It only deletes the directory if it is a `bobaoapae/ha-rockcore` checkout. With `-y` it does not ask.

| Option / variable | Default |
|---|---|
| `listen_port` / `LISTEN_PORT` | 1884 |
| `upstream_host` / `UPSTREAM_HOST` | www.bra-mq.rc-ess.com |
| `upstream_port` / `UPSTREAM_PORT` | 1883 |
| `mqtt_host`, `mqtt_port`, `mqtt_user`, `mqtt_password` / `MQTT_*` | Supervisor broker (add-on), 127.0.0.1:1883 (installer); empty host disables the mirror |
| `force_local` / `FORCE_LOCAL` | comma-separated IPs or client ids that always use local mode |
| `allowed_ips` / `ALLOWED_IPS` | comma-separated module IPs allowed to connect; empty = any |
| `log_level` / `LOG_LEVEL` | info (debug logs every packet) |

## Module tool: `tools/hf_at.py`

Python 3.9+, standard library only. Talks to the module AT interface (UDP 48899).

```bash
python3 tools/hf_at.py discover [--broadcast 192.168.81.255] [--all]
python3 tools/hf_at.py query 192.168.81.108
python3 tools/hf_at.py set-netp 192.168.81.108 1884 192.168.81.200 [--reboot]
python3 tools/hf_at.py set-webu 192.168.81.108 admin 'new-password'
python3 tools/hf_at.py revert 192.168.81.108 [--webu]
```

`discover` and `query` only read. Before any write the original `VER`, `WEBU`, `NETP`, `MQLOGIN`, `MQID` and `MQTOPIC` are stored in the rollback file (`/var/lib/rockcore-proxy/rollback.json` when writable, otherwise `./rollback.json`); the first entry of an IP is never overwritten. Nothing is written if any query failed or if `NETP` is not `MQTT,<port>,<host>`. If the module already points at the proxy (port 1884 or the host being written) and has no rollback entry, the tool refuses; pass the real original with `--original "MQTT,1883,www.bra-mq.rc-ess.com"`. If `/var/lib/rockcore-proxy/rollback.json` exists but is not writable, the tool stops instead of falling back to `./rollback.json`. `set-webu` reboots the module (`AT+Z`; the inverter keeps producing) and verifies `/status_en.html`: 200 with the new password and 401 with the old one.

**Security note:** the web UI password (`AT+WEBU`) does **not** protect the AT interface: its handshake `HF-A11ASSISTHREAD` is fixed, so anyone on the same network can still reconfigure the module. Changing it (`AT+ASWD`) may break the manufacturer app and is out of scope. Keep the modules on an isolated VLAN.

To undo by hand: `AT+NETP=MQTT,1883,www.bra-mq.rc-ess.com` (`hf_at.py revert`).

---

## Português (Brasil)

Proxy que repassa os módulos Wi-Fi (HF-LPT270) dos microinversores Rockcore RC8021 para a nuvem da Rockcore e espelha o MQTT deles no broker local. O Home Assistant lê os inversores pela rede local e o app RC-C continua funcionando.

**Como funciona:** cada módulo é apontado para o proxy (`AT+NETP=MQTT,1884,<ip do proxy>`).
- **Repasse (normal):** uma conexão própria com a nuvem por módulo, bytes sem alteração nos dois sentidos.
- **Local (reserva):** se a nuvem não conectar em 5 s, o proxy responde ele mesmo (CONNACK, SUBACK, PUBACK, PINGRESP e os acks `register`/`save`/`err`, com a hora local no `tsend`). A cada 10 min testa a nuvem; quando ela volta, fecha a conexão do módulo, que reconecta já em repasse.
- **Local** só quando a nuvem não devolve CONNACK rc 0 em 5 s (sem TCP ou TCP mudo). O teste a cada 10 min faz um CONNECT de verdade e manda DISCONNECT.
- Nos dois modos, só os PUBLISH dos tópicos do próprio módulo (`jowoiot/toServer/v2/<client id>` e `jowoiot/toEdge/<client id>`, dos dois sentidos) vão para o broker local no **mesmo tópico**, payload cru, QoS 0, sem retain. Outros tópicos seguem para a nuvem byte a byte, mas não são espelhados.
- `allowed_ips` (vazio = qualquer IP): IP fora da lista é fechado logo depois do CONNECT. Um client id já conectado só é substituído por conexão do mesmo IP ou de IP da lista. Lixo da UART no payload é copiado como veio. Se o broker cair, o repasse continua e o espelho reconecta (fila de 1000 mensagens).

**Tópicos:** `rockcore/proxy/status` (JSON retido com o modo e a última mensagem de cada módulo), `rockcore/proxy/availability` (`online`/`offline`), `rockcore/proxy/cmd` (`{"force_local": [...]}` troca a lista de quem fica sempre em modo local; `{"close": "<ip ou client id>"}` fecha uma conexão).

**Instalação:**
- HA OS / Supervised: adicionar o repositório `https://github.com/bobaoapae/ha-rockcore` na loja de add-ons e instalar "Rockcore MQTT Proxy". Com `mqtt_host` vazio usa o broker do add-on Mosquitto.
- HA em Docker: `sudo ./install.sh` (instala em `/opt/rockcore-proxy`; `--update` atualiza; `--uninstall` restaura o NETP de cada módulo do `/var/lib/rockcore-proxy/rollback.json` e remove o container; se algum módulo falhar, para com o proxy no ar, salvo `--force`). O instalador só aponta os módulos se você confirmar ou com `--point-modules`; com `-y` sozinho ele não mexe nos módulos.

**Ferramenta `tools/hf_at.py`:** `discover`, `query` (só leitura), `set-netp`, `set-webu` (reinicia o módulo e confere a senha nova por HTTP), `revert`. Antes de gravar, guarda os valores originais no arquivo de rollback e nunca sobrescreve a primeira entrada de um IP. Não grava se alguma consulta falhar, se o NETP não for `MQTT,<porta>,<host>` ou se ele já apontar para o proxy (aí use `--original "MQTT,1883,www.bra-mq.rc-ess.com"`).

**Segurança:** a senha da web UI (`AT+WEBU`) **não** protege a interface AT: o handshake `HF-A11ASSISTHREAD` é fixo, então qualquer um na mesma rede ainda reconfigura o módulo. Trocar essa senha (`AT+ASWD`) pode quebrar o app do fabricante e fica fora do escopo. Deixe os módulos numa VLAN isolada.

**Desfazer à mão:** `AT+NETP=MQTT,1883,www.bra-mq.rc-ess.com` (`hf_at.py revert <ip>`).
