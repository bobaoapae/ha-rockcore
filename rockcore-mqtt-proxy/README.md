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

The installer clones the repository into `/opt/rockcore-proxy`, writes `docker/.env`, runs `docker compose up -d --build` (host network) and checks that port 1884 listens. With `--ha-config <dir>` it copies the integration unless HACS already manages `ha-rockcore`. It then discovers the modules and only points them at the proxy after you confirm (or with `--point-modules`; `-y` alone never touches the modules). `--uninstall` restores every module listed in `/var/lib/rockcore-proxy/rollback.json` before removing the container; if any revert fails it stops with exit 1 and leaves the proxy running (`--force` removes anyway). It only deletes the directory if it is a `bobaoapae/ha-rockcore` checkout. With `-y` it does not ask. With the keeper on, `--uninstall` stops the proxy before reverting (if it cannot stop it, it changes nothing); the listen IP and its units are removed only after every module was restored, right before `compose down`. **Remove the DNS rewrite / router NAT rule first**, otherwise the modules keep pointing at an IP or proxy that no longer exists. Re-running the installer over an existing `docker/.env` keeps `KEEP_NETP`, `KEEP_NETP_HOST`, `LISTEN_IP` and `ALLOWED_IPS` (it asks when interactive).

| Option / variable | Default |
|---|---|
| `listen_port` / `LISTEN_PORT` | 1884 |
| `upstream_host` / `UPSTREAM_HOST` | www.bra-mq.rc-ess.com |
| `upstream_port` / `UPSTREAM_PORT` | 1883 |
| `mqtt_host`, `mqtt_port`, `mqtt_user`, `mqtt_password` / `MQTT_*` | Supervisor broker (add-on), 127.0.0.1:1883 (installer); empty host disables the mirror |
| `force_local` / `FORCE_LOCAL` | comma-separated IPs or client ids that always use local mode |
| `allowed_ips` / `ALLOWED_IPS` | comma-separated module IPs allowed to connect; empty = any |
| `keep_netp` / `KEEP_NETP` | comma-separated module IPs the NETP keeper keeps pointed at the proxy; empty = off |
| `keep_netp_host` / `KEEP_NETP_HOST` | address written to the modules (required with `keep_netp`; without it the keeper is disabled with an ERROR and the proxy runs normally) |
| `keep_netp_port` / `KEEP_NETP_PORT` | 0 = `listen_port` |
| `keep_netp_interval` / `KEEP_NETP_INTERVAL` | 60 s |
| `keep_netp_stable` / `KEEP_NETP_STABLE` | 180 s of consecutive successful probes before the keeper touches a module |
| `keep_netp_probe` / `KEEP_NETP_PROBE` | 10 s between probes while a module answers without a session |
| `keep_netp_confirm` / `KEEP_NETP_CONFIRM` | 600 s for the module to connect after a write, else the old NETP is put back and the module suspended 6 h |
| `LISTEN_IP` (installer only) | set by `--listen-ip` |
| `log_level` / `LOG_LEVEL` | info (debug logs every packet) |

## Pointing the modules at the proxy

A module only reaches the proxy if its MQTT target (`AT+NETP`) or the address it resolves points there. Three ways, which can be combined:

1. **NETP keeper (automatic, in the proxy).** Set `keep_netp` to the module IPs and `keep_netp_host` to the address the modules must use (the installer's `--keep-netp` fills both with the discovered modules and this host, and adds the modules to `allowed_ips` when that is set; a `keep_netp` IP outside a non-empty `allowed_ips` is ignored with an ERROR, since its connections would be refused). A module counts as connected when the proxy has a session from its IP or with its client id (read once with `AT+MQID`; behind the router's NAT a module arrives with the router's IP). For a module that is not connected the proxy tries the AT handshake (UDP 48899) every `keep_netp_interval` (60 s); once it answers, every `keep_netp_probe` (10 s). Only after `keep_netp_stable` (180 s) of consecutive successful probes (any failure, or a session, starts over; this skips the dusk flicker and the minutes after boot) it reads `AT+NETP` and, if it differs, writes `AT+NETP=MQTT,<port>,<host>` live (no restart) and reads it back. If no session of that module appears within `keep_netp_confirm` (10 min), it writes back the NETP it read before and leaves the module alone for 6 h (WARNING); this also undoes a wrong `keep_netp_host`/port. Limits per module: one write every 10 min; 3 in an hour suspend it for 6 h (that count only resets after a session that lasted 5 min); 6 a day at most, never reset. An invalid host or port disables only the keeper (ERROR), the proxy keeps running. The keeper can only send the handshake, `+ok`, `AT+MQID`, `AT+NETP` (read and write) and `AT+Q`; anything else is refused in code. Its state is in `rockcore/proxy/status` under `keeper` (`last_seen_at`, `netp`, `last_write`, `awaiting_session`, `suspended_until` per IP). Needs: the proxy host reaches UDP 48899 of the modules (same VLAN, or routed and not filtered). Use it always when that is possible.
2. **DNS.** Make `www.bra-mq.rc-ess.com` resolve, **only for the module IPs**, to an address where the proxy listens on 1883. With the standalone install, `install.sh --listen-ip <ip>` adds a free IP of the LAN to this host and redirects `<ip>:1883` to the proxy port (`rockcore-proxy-listen.service`, `Restart=on-failure`, re-applied every 5 min by `rockcore-proxy-listen.timer`; the IP is not added if `arping -D` sees another host using it; changing `--listen-ip` tears the old one down first; the host's Mosquitto already owns `0.0.0.0:1883`, so the proxy cannot listen there itself). Never rewrite the name for everyone: the proxy itself resolves it to reach the real cloud.
   - AdGuard Home (custom filtering rule): `||www.bra-mq.rc-ess.com^$dnsrewrite=NOERROR;A;192.168.81.210,client=192.168.81.105|192.168.81.106`
   - Pi-hole / dnsmasq: dnsmasq has no per-client answer for a name; use a separate dnsmasq instance (or Pi-hole group) that only the modules use as their DNS (DHCP option 6 for their reservations) with `address=/www.bra-mq.rc-ess.com/192.168.81.210`. A global `address=` line breaks the proxy's own upstream.
   - Works without UDP 48899 access and covers the minutes right after boot, but only if the modules use that DNS server and respect its answer.
3. **NAT on the router.** Redirect the modules' cloud connections to the proxy. MikroTik example (cloud IP from `:resolve www.bra-mq.rc-ess.com`):
   ```
   /ip firewall nat add chain=dstnat src-address-list=rockcore-modules dst-address=<cloud ip> protocol=tcp dst-port=1883 action=dst-nat to-addresses=192.168.81.200 to-ports=1884 comment="rockcore modules -> proxy"
   /ip firewall nat add chain=srcnat src-address-list=rockcore-modules dst-address=192.168.81.200 protocol=tcp dst-port=1884 action=masquerade comment="rockcore hairpin"
   ```
   The masquerade is needed when modules and proxy share a subnet (hairpin); then the proxy sees the router's IP, which is why sessions are matched by client id and why `allowed_ips` must include the router. Better: put the cloud name in an address list (`/ip firewall address-list add list=rockcore-mq address=www.bra-mq.rc-ess.com`) and use `dst-address-list`, because **the cloud IP can change**. Needs nothing on the modules; covers the boot period.

**Recommendation:** keeper + one of the two diversions as a safety net for the period right after each boot, when the inverter may have put NETP back to the cloud and the keeper is still waiting for the module to settle.

### Known module behaviour (measured 2026-11-30)

- Writing `AT+NETP` live, without `AT+Z`, makes a working module reconnect to the new target at once, and it stays stable.
- `AT+Z` (restarting only the Wi-Fi module while the inverter is on) leaves the inverter in a registration loop: the module publishes only the `g1..g8` message every ~5 s, the cloud answers `register` each time, no readings (`pa1..`, `p5`/`p6`) for 5-30 min, until the cloud closes the connection. In that state NETP went back to `MQTT,1883,www.bra-mq.rc-ess.com` by itself: the inverter's microcontroller talks AT to the module over the UART (TMODE=cmd, hence the `HF42B6AT+SEND=` noise) and rewrites the configuration whenever it re-initialises the module. **Never send `AT+Z` automatically**, and expect NETP to fall back at any restart (the module powers down with the panels every dusk and dawn).
- An `AT+Q` right after `AT+Z` cancels the restart.
- `AT+SMTLK` puts the module in SmartLink mode and it disappears from Wi-Fi for 5 min to 2 h. Never send AT commands outside an explicit list.
- `AT+WEBU` is stored, but after the inverter's own power-up initialisation the web UI asks for **no credentials at all** (measured on 7 modules, 2026-12-01; it was already so before any change). Only an `AT+Z` restart made it enforce the password, which is not usable (see above). The page shows the Wi-Fi password, so restrict TCP 80 to the modules at the router if you can.
- Confirmed on 2026-11-30/12-01 across a dusk and a dawn: the inverter rewrites NETP to the cloud hostname at every power-up and in the restarts at dusk. With a DNS rewrite the modules land on the proxy immediately; with the keeper alone they reach it about 3-4 min after each power-up (one write per module per morning).
- Local and cloud energy agree over days. Each side may skip one ~10 min `p6` step at a reconnection boundary (the integration when switching sources, the cloud after the dawn power-up), so a single day can differ by ~0.1 kWh per inverter (about 1 %); an integral of the 30 s DC power matched the local count within the inverter efficiency.
- The host Mosquitto publishes `0.0.0.0:1883` (Docker userland proxy), so the proxy cannot listen on 1883 of the host IP (hence `--listen-ip`).

## Module tool: `tools/hf_at.py`

Python 3.9+, standard library only. Talks to the module AT interface (UDP 48899).

```bash
python3 tools/hf_at.py discover [--broadcast 192.168.81.255] [--all]
python3 tools/hf_at.py query 192.168.81.108
python3 tools/hf_at.py set-netp 192.168.81.108 1884 192.168.81.200
python3 tools/hf_at.py set-webu 192.168.81.108 admin 'new-password' [--reboot]
python3 tools/hf_at.py check-webu 192.168.81.108 admin 'new-password'
python3 tools/hf_at.py backup 192.168.81.108
python3 tools/hf_at.py revert 192.168.81.108 [--webu]
```

`discover` and `query` only read. Before any write the original `VER`, `WEBU`, `NETP`, `MQLOGIN`, `MQID` and `MQTOPIC` are stored in the rollback file (`/var/lib/rockcore-proxy/rollback.json` when writable, otherwise `./rollback.json`); the first entry of an IP is never overwritten. Nothing is written if any query failed or if `NETP` is not `MQTT,<port>,<host>`. If the module already points at the proxy (port 1884 or the host being written) and has no rollback entry, the tool refuses; pass the real original with `--original "MQTT,1883,www.bra-mq.rc-ess.com"`. If `/var/lib/rockcore-proxy/rollback.json` exists but is not writable, the tool stops instead of falling back to `./rollback.json`. `set-netp` and `revert` write live and do not restart the module (`--reboot` adds `AT+Z`, not recommended, see *Known module behaviour*). `set-webu` only writes WEBU, which applies on the next natural restart (every evening); `check-webu` (read-only) later reports 200 or 401 for a user/password. `--reboot` restarts the module (`AT+Z`) and verifies `/status_en.html` right away (200 with the new password, 401 with the old one), at the cost described in *Known module behaviour*. `revert` warns when the IP is in `KEEP_NETP` of the proxy's `.env` (`/opt/rockcore-proxy/docker/.env`, or `--env FILE`): the keeper would point it back, so take it out of `KEEP_NETP` first. `backup` only records the module's values in the rollback file (the installer runs it for `--keep-netp`, since the keeper writes NETP without the tool).

**Security note:** the web UI password (`AT+WEBU`) does **not** protect the AT interface: its handshake `HF-A11ASSISTHREAD` is fixed, so anyone on the same network can still reconfigure the module. Changing it (`AT+ASWD`) may break the manufacturer app and is out of scope. Keep the modules on an isolated VLAN.

To undo by hand: `AT+NETP=MQTT,1883,www.bra-mq.rc-ess.com` (`hf_at.py revert`).

---

## Português (Brasil)

> **Medido em 30/11–01/12/2026:** o inversor regrava o NETP para a nuvem a cada religamento (amanhecer e reinícios do anoitecer); com DNS o módulo cai no proxy na hora, só com o keeper uns 3–4 min depois. A web UI do módulo não pede senha depois do religamento natural, mesmo com `AT+WEBU` gravado: se puder, bloqueie a porta 80 dos módulos no roteador. Local e nuvem batem ao longo dos dias; num dia isolado podem diferir ~0,1 kWh por inversor (cada lado pode pular um degrau de `p6` numa reconexão).

Proxy que repassa os módulos Wi-Fi (HF-LPT270) dos microinversores Rockcore RC8021 para a nuvem da Rockcore e espelha o MQTT deles no broker local. O Home Assistant lê os inversores pela rede local e o app RC-C continua funcionando.

**Como funciona:** cada módulo é apontado para o proxy (`AT+NETP=MQTT,1884,<ip do proxy>`).
- **Repasse (normal):** uma conexão própria com a nuvem por módulo, bytes sem alteração nos dois sentidos.
- **Local (reserva):** se a nuvem não conectar em 5 s, o proxy responde ele mesmo (CONNACK, SUBACK, PUBACK, PINGRESP e os acks `register`/`save`/`err`, com a hora local no `tsend`). A cada 10 min testa a nuvem; quando ela volta, fecha a conexão do módulo, que reconecta já em repasse.
- **Local** só quando a nuvem não devolve CONNACK rc 0 em 5 s (sem TCP ou TCP mudo). O teste a cada 10 min faz um CONNECT de verdade e manda DISCONNECT.
- Nos dois modos, só os PUBLISH dos tópicos do próprio módulo (`jowoiot/toServer/v2/<client id>` e `jowoiot/toEdge/<client id>`, dos dois sentidos) vão para o broker local no **mesmo tópico**, payload cru, QoS 0, sem retain. Outros tópicos seguem para a nuvem byte a byte, mas não são espelhados.
- `allowed_ips` (vazio = qualquer IP): IP fora da lista é fechado logo depois do CONNECT. Um client id já conectado só é substituído por conexão do mesmo IP ou de IP da lista. Lixo da UART no payload é copiado como veio. Se o broker cair, o repasse continua e o espelho reconecta (fila de 1000 mensagens).

**Apontar os módulos para o proxy** (combináveis; detalhes e exemplos na seção em inglês *Pointing the modules at the proxy*):
1. **Keeper do NETP (automático, no proxy):** `keep_netp` = IPs dos módulos, `keep_netp_host` = endereço que eles devem usar (`install.sh --keep-netp` preenche os dois). Para cada módulo sem sessão no proxy (casando por IP ou pelo client id lido uma vez com `AT+MQID`, porque via NAT ele chega com o IP do roteador), tenta o handshake AT a cada 60 s e, quando ele responde, a cada 10 s; só depois de 180 s de sondas seguidas com sucesso (qualquer falha ou sessão zera) lê o NETP e, se estiver diferente, grava `AT+NETP=MQTT,<porta>,<host>` ao vivo (sem reiniciar) e confere. Se o módulo não aparecer no proxy em 10 min, grava de volta o NETP anterior e deixa o IP quieto por 6 h (cobre host/porta errados). Limites por módulo: 1 escrita a cada 10 min; 3 numa hora suspendem por 6 h (só zera depois de sessão de 5 min); 6 por dia no máximo. IP de `keep_netp` fora de `allowed_ips` (não vazio) é ignorado com ERROR; host/porta inválidos desligam só o keeper. Só manda handshake, `+ok`, `AT+MQID`, `AT+NETP` (leitura e escrita) e `AT+Q`; o resto é recusado no código. Precisa alcançar o UDP 48899 dos módulos.
2. **DNS:** `www.bra-mq.rc-ess.com` apontando para o `--listen-ip` **só para os IPs dos módulos** (AdGuard: `$dnsrewrite` com `client=ip1|ip2`; dnsmasq/Pi-hole não respondem por cliente: instância separada só para os módulos). Regra global quebra o upstream do próprio proxy.
3. **NAT no roteador** (MikroTik: dst-nat dos módulos para `<ip da nuvem>:1883` → proxy:1884 + masquerade de hairpin; o IP da nuvem pode mudar, use address-list com o nome).

Recomendação: keeper + um dos dois desvios como rede de segurança logo depois de cada boot. O `--listen-ip` cria `rockcore-proxy-listen.service` (com `Restart=on-failure`) e `rockcore-proxy-listen.timer` (reaplica a cada 5 min); não adiciona o IP se o `arping -D` achar outro host usando. No `--uninstall`, **tire antes o rewrite de DNS / a regra de NAT**, senão os módulos ficam apontando para um IP que não existe. `hf_at.py revert` avisa se o IP está no `KEEP_NETP` (o keeper reapontaria).

**Comportamento conhecido dos módulos (medido em 30/11/2026):** gravar `AT+NETP` ao vivo, sem `AT+Z`, faz o módulo reconectar na hora e fica estável. `AT+Z` (reiniciar só o módulo com o inversor ligado) deixa o inversor num loop de registro (só a mensagem `g1..g8` a cada ~5 s, sem leituras por 5–30 min) e o NETP volta sozinho para a nuvem: o microcontrolador do inversor regrava a configuração pela UART quando reinicializa o módulo (o módulo desliga com o painel todo amanhecer e anoitecer). Nunca mandar `AT+Z` automaticamente. `AT+Q` logo depois de `AT+Z` cancela o reinício. `AT+SMTLK` põe o módulo em SmartLink e ele some do Wi-Fi por 5 min a 2 h. `AT+WEBU` só vale depois de um reinício (acontece todo dia). O Mosquitto do host ocupa `0.0.0.0:1883`, por isso o `--listen-ip`.

**Tópicos:** `rockcore/proxy/status` (JSON retido com o modo e a última mensagem de cada módulo), `rockcore/proxy/availability` (`online`/`offline`), `rockcore/proxy/cmd` (`{"force_local": [...]}` troca a lista de quem fica sempre em modo local; `{"close": "<ip ou client id>"}` fecha uma conexão).

**Instalação:**
- HA OS / Supervised: adicionar o repositório `https://github.com/bobaoapae/ha-rockcore` na loja de add-ons e instalar "Rockcore MQTT Proxy". Com `mqtt_host` vazio usa o broker do add-on Mosquitto.
- HA em Docker: `sudo ./install.sh` (instala em `/opt/rockcore-proxy`; `--update` atualiza; `--uninstall` restaura o NETP de cada módulo do `/var/lib/rockcore-proxy/rollback.json` e remove o container; se algum módulo falhar, para com o proxy no ar, salvo `--force`). O instalador só aponta os módulos se você confirmar ou com `--point-modules`; com `-y` sozinho ele não mexe nos módulos.

**Ferramenta `tools/hf_at.py`:** `discover`, `query`, `check-webu` (só leitura; 200 ou 401), `backup` (só grava o arquivo de rollback), `set-netp` e `revert` (ao vivo, sem reiniciar; `--reboot` não recomendado), `set-webu` (só grava; vale no próximo reinício natural, conferir com `check-webu`; `--reboot` reinicia e confere na hora, não recomendado). Antes de gravar, guarda os valores originais no arquivo de rollback e nunca sobrescreve a primeira entrada de um IP. Não grava se alguma consulta falhar, se o NETP não for `MQTT,<porta>,<host>` ou se ele já apontar para o proxy (aí use `--original "MQTT,1883,www.bra-mq.rc-ess.com"`).

**Segurança:** a senha da web UI (`AT+WEBU`) **não** protege a interface AT: o handshake `HF-A11ASSISTHREAD` é fixo, então qualquer um na mesma rede ainda reconfigura o módulo. Trocar essa senha (`AT+ASWD`) pode quebrar o app do fabricante e fica fora do escopo. Deixe os módulos numa VLAN isolada.

**Desfazer à mão:** `AT+NETP=MQTT,1883,www.bra-mq.rc-ess.com` (`hf_at.py revert <ip>`).
