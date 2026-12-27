<p align="center">
  <img src="assets/labloom-icon.png" alt="LabLoom logo" width="128">
</p>

# LabLoom

A browser-configured dashboard for self-hosted services. Add, test, edit, group, and reorder cards from the dashboard. On the first visit, you can continue without a password or set an admin password. Integrations read metrics from the server, so your browser never needs the service credentials.

## Docker

Build the Dockerfile from this checkout with `docker build -t labloom:local .`, or use the GHCR image after the repository's Container image workflow publishes it. For this project the intended image is `ghcr.io/matthewaasi/labloom:latest`. GHCR package visibility must permit whatever account pulls it.

Run it with Docker on any host, for example:

```bash
docker run -d --name labloom \
  -p 8080:8080 \
  -v /path/to/labloom:/data \
  ghcr.io/matthewaasi/labloom:latest
```

Map a free host port to container port **8080** and a data folder to **/data** with read/write access. The folder needs to be writable by UID/GID **1000:1000**. Open the mapped port and choose **Continue without a password** or set a password of at least 12 characters. Use **Manage** to turn password protection on or off. In passwordless mode, anyone who can reach LabLoom can manage its integrations. Keep the data folder private and back it up. Integration credentials are stored in the local state file. Keep passwordless installs on a trusted LAN. For password-protected installs behind a trusted HTTPS reverse proxy, set `LABLOOM_SECURE_COOKIE=1`.

When you change a service address or relax TLS verification, re-enter its credentials before testing or saving. Changing a login name also requires the password again.

Use service addresses reachable **from the container**. A bare Docker container name requires a shared user-defined Docker network. Use each app's base URL, including a reverse-proxy path prefix if needed.

| Integration | Connection | Card |
| --- | --- | --- |
| Radarr, Sonarr, Lidarr | API key | Queue, import warnings, health, missing media, calendar and free space |
| slskd | Read-only API key | Connection, active or queued transfers, transfer rates, share stats and Unread messages |
| qBittorrent | WebUI credentials | Transfer rates, states, session totals, disk space and optional category filter |
| SABnzbd | API Key from Config → General | Queue status, throughput, remaining size, disk space, post-processing and history |
| Deluge | WebUI password | Daemon connection, rates, torrent states, peers and disk space |
| Jellyfin | API key | Playing, paused, transcodes, libraries, recently added and session details |
| Plex | Plex server token | Playing, paused, transcodes, local/remote streams, libraries and session details |
| Seerr | API key from Seerr settings | Pending, approved, available and failed request counts, open issues and recent requests |
| Audiobookshelf | API token | Library item count, hours, storage, authors, recent titles and listening stats |
| Immich | API key with permissions for the selected metrics | Counts, storage, jobs and usage |
| UniFi | Local Network API key; optional local view-only account for WAN health | Devices, gateway health, connected clients and available WAN telemetry |
| UniFi Protect Sensors | Local Protect Integration API key | All adopted USL-Environmental sensors: temperature (°F), relative humidity, ambient light, leak reports, battery and connection |
| APC UPS | Reachable apcupsd NIS, e.g. `tcp://192.168.1.10:3551` | Power, charge, estimated runtime, load, voltage and event details |
| Emporia Vue | Emporia account email and password | Whole-home power, circuit breakdown, monitor connection |
| Emporia EV Charger | Emporia account email and password | Charger status, charge rate, current session, charging power |
| EcoVacs T90 Pro Omni | EcoVacs account email and password | Robot state, battery, station, suction, work mode, last clean, totals, component lifespan, room list, and cleaning controls (see below) |
| Unraid Host | Read-only host collector mount | Host CPU, RAM, and Intel iGPU engine usage |

Use **Manage → Edit → Show on card** to select fields. Existing cards without a saved selection use the new defaults. Selected metrics that a service cannot supply show **Unavailable**, along with the reason when LabLoom can determine one — for example, a request that failed or timed out, or a field the console no longer reports. Use **Test connection** to see how many selections returned data and why the rest are unavailable. Optional viewer and device names are off by default. For Audiobookshelf, **Test connection** populates the library choices; a blank library field uses the first accessible library. qBittorrent, Deluge, and slskd can display separate rates or a combined download/upload row in Mbps or MiB/s. For qBittorrent, the category applies to torrent counts, active details and rates; session totals and disk space are client-wide.

### UniFi WAN

On your UDM Pro Max, use a local Network Integration key from **UniFi Network → Integrations**. Use the console's base URL. When one site and one gateway are found, the adapter selects them; otherwise enter the site and device IDs shown by the local Integration API. LabLoom checks gateway statistics and available WAN health about every four seconds while the dashboard is open. For classic WAN health, enter the local site slug (default `default`) and, if needed, a local view-only Network username and password. WAN rates require WAN-specific fields. WAN latency is read from per-uplink uptime statistics when the health endpoint no longer reports a top-level value, which newer Network releases do not. WAN packet loss comes from the console's aggregated dashboard data; firmware that does not serve that endpoint leaves the field Unavailable with the reason shown. Gateway sample age is based on the reported device heartbeat. Compare actual values against the Network console on your gateway. UDM Pro Max on Network 11.0.104 still needs hardware verification.

### UniFi Protect Sensors (USL)

USL-Environmental sensors are UniFi Protect / SuperLink devices, not UniFi Network devices, so this card uses the Protect Local Integration API (`/proxy/protect/integration/v1/sensors`) rather than the Network API used by the UniFi WAN card. Create a local Integration API key in Protect (or UniFi OS) → **Integrations** on the same gateway and use the console's base URL, exactly as for UniFi WAN. One card aggregates every adopted sensor that reports temperature, humidity and ambient light; other Protect sensor types are ignored. Temperatures arrive in Celsius and are shown in °F by default. Leak reports show when Protect last reported an internal or external leak, and low-battery sensors are listed separately. Readings are live only — no history is recorded. Use **Test connection** against your Protect version; this adapter has not yet been verified against a live console in this checkout.

Under **Manage → Edit**, each sensor row can be configured: show or hide temperature, relative humidity, ambient light, battery and connection state (all on by default), switch temperatures between °F and °C, and restrict the card to comma-separated sensor names (blank shows all). Existing cards keep showing every reading until you change these settings.

### APC Smart-UPS

Connect the UPS over USB to a machine running apcupsd, then point LabLoom at that machine's NIS endpoint. The SmartConnect Ethernet port serves APC's cloud platform. Local network monitoring through a separate management card would require its own adapter. This integration has not yet been verified with the user's physical UPS.

### Emporia Vue and EV Charger

Emporia does not offer an API-key program, so LabLoom signs in to the Emporia cloud with your account email and password using the same AWS Cognito flow as the Emporia app and its official MCP server. Add one **Emporia Vue** integration for the energy monitor and one **Emporia EV Charger** integration for the charger; both can use the same account credentials, stored like other integration secrets in the local state file. LabLoom finds each device automatically and reports an error asking for a serial when the account has more than one monitor or charger; the optional serial field picks one explicitly.

The Vue card shows whole-home power plus a per-circuit breakdown using the channel names from your Emporia app, and the charger card shows live status, configured charge rate, session energy/duration/cost, and charging power. Readings come from the Emporia cloud at the integration's polling interval (20 seconds by default), so compare against the Emporia app rather than treating LabLoom as a metering-grade source.

### EcoVacs T90 Pro Omni

EcoVacs has no public API-key program, so this integration signs in to the Ecovacs cloud with the account email and password and talks to the robot through the community `deebot-client` library (REST login plus a persistent MQTT session, the same transport Home Assistant's Ecovacs integration uses). Unlike the other integrations this one is **not read-only**: the card has Start full clean, Pause, Resume, Stop & dock, Dock, station actions (empty dustbin, wash mop, dry mop), and a room-clean form (rooms, suction, work mode, water, passes) plus saved app scenarios fetched with `getQuickCommand`.

Once an EcoVacs integration is configured, an **EcoVacs** tab also appears in the sidebar. The page puts a stats strip (charge, state, station, suction, work mode, cleaned area/time, totals, clean count, error) above a dominant floorplan area, with the same controls in a panel on the right. The floorplan is requested from `deebot-client`'s SVG map; if no map is returned, the page shows the room list instead of a blank map. There is no cleaning-percentage in the library's stats — cleaned area and time are shown as reported.

Below the map, a **Schedules** panel manages LabLoom-owned schedules: name, days, time, timezone, and an action (full clean, selected rooms, saved scenario, dock, or station action) with suction, work mode, water, and passes where they apply. Schedules are stored in `dashboard.json` and fired by the background ticker even with no browser open, once per occurrence with a 15-minute catch-up window. Schedules created in the ECOVACS Home app still run on the robot, but `deebot-client` 18.x exposes no schedule command, so LabLoom cannot list or edit those — the panel says so rather than pretending otherwise.

The floorplan needs `deebot-client` 18.x, which requires **Python ≥ 3.14** (the image base is `python:3.14-slim`). Released `deebot-client` only accepts map outline version `"1"`, but firmware 1.10x sends `"2"`, so `ecovacs.py` applies the upstream fix from [deebot-client PR #1870](https://github.com/DeebotUniverse/client.py/pull/1870) at runtime (accept `"1"` and `"2"`, still skip `"0"`, still analyse anything else). The patch is a no-op once a release ships the fix. It is covered by handler tests against both stubbed and real `deebot-client` 18.9.0; a live-robot map render has not been verified.

The integration is built for **firmware 1.10x** (verified payloads on 1.103.0, for both `twunby` and `k2iwaq` hardware classes). Cleaning uses `clean_V2` custom commands — the V1 `clean` command is rejected with `20003 rcp not support` on this firmware — and stop uses `stop_and_return`, the only stop form accepted on `twunby`. Room cleans send `freeClean` as `1,<room id>` elements joined by `;`, with suction, work mode, water, and clean count set globally first.

One persistent session is kept per account and shared by every EcoVacs card on that account. Do not run a second tool against the same account at the same time: opening many short-lived deebot-client sessions can knock the robot offline on the Ecovacs cloud, and recovery needs a power-cycle.

Use **Test connection** before saving; if the account has several vacuums, enter a device name or ID. The country code defaults to `US`. This adapter has **not yet been verified against a live robot** — the payload builders and control dispatch are unit-tested with mocks, and the session layer has not been run against a real account. Compare behaviour against the Ecovacs app and report any mismatch.

### Emporia history viewer

Once an Emporia integration is configured, an **Emporia** tab appears in the header. The viewer reads the samples stored in LabLoom’s Postgres history. Set the `LABLOOM_PG_*` variables to start recording. The **Live** view shows the last 30 minutes of power draw and checks for new samples every 30 seconds. Vue monitors show whole-home power and one color-coded line per recorded circuit. Use the filters above the graph to choose which lines to display. Hover anywhere over the plot to see the nearest sample time and the wattage for each visible line. The Today / Week / Month / Year presets show energy use in kWh, stacked by circuit, with a per-circuit breakdown underneath. When more than one monitor or charger of the same type has recorded samples, a device selector lets you chart a single device. Click a day bar for hourly detail or a month bar for a daily breakdown. Use **Back** to return. The EV charger gets the same viewer for charging energy.

The charts integrate the watts LabLoom records at each poll into kWh per bucket, so they are estimates from the polling snapshots rather than Emporia's metered totals — compare them against the Emporia app with that in mind. Samples only exist from the moment Postgres history was enabled, per-circuit samples from v1.26 on, and the Year view is bounded by the retention setting.

### Unraid host CPU, RAM, and Intel iGPU

1. Save [`scripts/unraid-host-stats.sh`](scripts/unraid-host-stats.sh) on Unraid, for example at `/boot/config/labloom-host-stats.sh`. The script uses Bash, standard Linux utilities, and the host's existing `intel_gpu_top` command for optional GPU readings.
2. Start it from the Unraid terminal:

   ```bash
   nohup bash /boot/config/labloom-host-stats.sh > /var/log/labloom-host.log 2>&1 </dev/null &
   ```

   To restore collection after reboot, run the same command from your Unraid startup script or a User Scripts startup job.
3. In **Docker → LabLoom → Edit**, add a **Path** with host path `/run/labloom-host`, container path `/host-stats`, and **Read Only** mode. Apply the change.
4. In LabLoom, add **Unraid Host** and use **Test connection**. The card uses the local mount and requires no address or credential.

CPU usage is based on host CPU counter deltas. RAM used is total less available RAM. The Intel collector reports Video and Render/3D utilization, with optional Copy and Video Enhance where the driver provides them. If multiple engines in a class are reported individually, the card shows the busiest one. The collector writes samples about every two seconds and LabLoom expires samples after ten seconds. CPU and RAM remain available without GPU telemetry. If Intel GPU selection needs to be explicit, set `LABLOOM_INTEL_DEVICE=drm:/dev/dri/card0`, substituting the device shown by `intel_gpu_top -L`. The `LABLOOM_HOST_STATS` environment variable sets the directory LabLoom reads the collector's `system` and `gpu` files from (default `/host-stats`); a file is used only when its modification time is at most ten seconds old.

When the Unraid Host integration reports fresh samples, LabLoom pins a banner to the bottom of the screen with live graphs of the last 60 seconds. Every plottable host metric can be shown: choose from **CPU usage, RAM used, RAM available, Intel iGPU Video, Intel iGPU Render/3D, Intel iGPU Copy, and Intel iGPU Video Enhance** under **Settings → Unraid banner** (the Copy and Video Enhance graphs appear only while the collector reports those engines). Each graph's value axis states its unit: the percent graphs plot on a fixed 0–100 scale, and the GiB graphs scale against the host's total memory. The banner keeps its own rolling 60-second window in the browser, so it works with or without the Postgres history.

### Metric history in Postgres (optional)

LabLoom normally keeps only the latest snapshot of each service in memory. When you give it a Postgres database, it also stores numeric metric samples and draws near-live sparklines on cards that have them. The Emporia card sparklines chart the last 15 minutes of power so they track current draw rather than a whole day. History is off until you set connection variables on the container:

| Variable | Purpose |
| --- | --- |
| `LABLOOM_PG_URL` | Full DSN such as `postgresql://labloom:secret@192.168.1.10:5432/labloom` (overrides the individual variables) |
| `LABLOOM_PG_HOST`, `LABLOOM_PG_PORT` | Database host and port (default 5432) |
| `LABLOOM_PG_DATABASE`, `LABLOOM_PG_USER`, `LABLOOM_PG_PASSWORD` | Database name (default `labloom`), role, and password |
| `LABLOOM_PG_SSL` | Set to `1` when the server requires TLS |

LabLoom creates its `labloom_samples` table and indexes on first connection. Version 2.6 adds a nullable sample ID and indexes automatically. The database role needs permission to alter the table and create indexes. Existing samples remain readable. Use PostgreSQL 12 or newer for the Emporia chart queries.

The **Settings** dialog shows connection status and lets you set retention (1–3650 days, default 90). A background worker prunes hourly and buffers up to 512 pending samples in memory during a transient outage. A full queue drops new samples and logs the event. Restarting can discard pending writes. History recording continues when power is hidden on a card.

Sparklines need numeric originals, which only some integrations emit today: the Emporia Vue logs whole-home power and every branch circuit's power in watts, and the EV charger logs charge rate and charging power. Each sparkline labels its value axis with the highest and lowest sample in view. The Emporia tab charts the Vue's and charger's samples (see above). Other integrations will gain sparklines as their readers report raw values alongside display strings.

## Local development

Run `LABLOOM_DATA=./data LABLOOM_BIND=127.0.0.1 python3 server.py` and open port 8080. The application uses Python's standard library and browser JavaScript. Run `python3 -m unittest discover -s tests` and `node --test tests/dashboard.test.js` for the server and dashboard checks. Use the app's **Test connection** button to confirm an integration against your installed version.

## Settings

Open **Settings** to configure three separate sections:

- **Polling intervals** — seconds between checks for each integration type. Enter a whole number from 2 to 3600, or leave it blank to use the default. Changes apply to all cards of that type and persist in appdata.
- **Database (Postgres history)** — retention (1–3650 days, default 90) and a **Test connection** button that verifies the database answers queries.
- **Unraid banner** — which live graphs the bottom-of-screen banner shows: CPU usage, RAM used, RAM available, and each Intel iGPU engine the collector reports.

Library counts from Plex and the Arr integrations and qBittorrent free space refresh at most once every five minutes per card. Live rates and activity follow the configured interval. The dashboard checks for new samples every two seconds while open, and **Test connection** runs immediately.

## Dashboard sections and defaults

**Manage** shows the same sections and card order as the overview, with edit controls on each card. Use **Edit dashboard order** to reveal Earlier/Later buttons for moving cards within their visible section. The **Dashboard Section** field accepts an existing section or a new name.

For new integrations, LabLoom prefills the host from the address you opened in your browser and the integration's standard port. If you use a different host, a reverse proxy, or a port mapping, edit the suggested address before saving.

Every downloader labels its active transfer count **Active downloads**, and cards in the Downloads section turn green while that count is above zero. A slskd card also shows **Unread messages** and turns cyan while any private message is unacknowledged.

Service logos are bundled and served locally. Originals from [Radarr](https://github.com/Radarr/Radarr), [Sonarr](https://github.com/Sonarr/Sonarr), [Lidarr](https://github.com/Lidarr/Lidarr), [Deluge](https://github.com/deluge-torrent/deluge), [Jellyfin](https://github.com/jellyfin/jellyfin-ux), [Audiobookshelf](https://github.com/advplyr/audiobookshelf), [Immich](https://github.com/immich-app/immich), and [SABnzbd](https://github.com/sabnzbd/sabnzbd/blob/develop/icons/logo-arrow.svg) are distributed alongside project logos from [Dashboard Icons](https://github.com/homarr-labs/dashboard-icons) for slskd, qBittorrent, Plex, Seerr, UniFi, and APC. Brand marks belong to their respective owners.
