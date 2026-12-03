# LabLoom

A browser-configured dashboard for self-hosted services. Add, test, edit, group, and reorder cards from the dashboard. On the first visit, you can continue without a password or set an admin password. Integrations read metrics from the server, so your browser never needs the service credentials.

## Unraid

Build the Dockerfile from this checkout with `docker build -t labloom:local .`, or use the GHCR image after the repository's Container image workflow publishes it. For this project the intended image is `ghcr.io/matthewaasi/labloom:latest`. GHCR package visibility must permit whatever account pulls it.

Under **Docker → Add Container** set the Repository to the image, use Bridge networking, map a free host port to container port **8080**, and map an appdata folder such as `/mnt/user/appdata/labloom` to **/data** with read/write access. The folder needs to be writable by UID/GID **1000:1000**. Open the mapped port on your Unraid host and choose **Continue without a password** or set a password of at least 12 characters. Use **Manage** to turn password protection on or off. In passwordless mode, anyone who can reach LabLoom can manage its integrations. Keep appdata private and back it up. Integration credentials are stored in the local state file. Keep passwordless installs on a trusted LAN. For password-protected installs behind a trusted HTTPS reverse proxy, set `LABLOOM_SECURE_COOKIE=1`.

Use service addresses reachable **from the container**. A bare Docker container name requires a shared user-defined Docker network. Use each app's base URL, including a reverse-proxy path prefix if needed.

| Integration | Connection | Card |
| --- | --- | --- |
| Radarr, Sonarr | API key | Queue and health notice counts |
| slskd | Read-only API key | Connection status and reported transfer file counts |
| qBittorrent | WebUI credentials | Upload/download rate and connection |
| Deluge | WebUI password, with a connected daemon | Downloads, seeds, torrents |
| Jellyfin | API key | Playing sessions and connected sessions |
| Plex | Plex server token | Active streams |
| Audiobookshelf | API token | Visible library count |
| Immich | Key with server statistics access | Photos, videos, storage |
| UniFi | Local Network integration API key | Gateway uplink rates when reported |
| APC UPS | Reachable apcupsd NIS, e.g. `tcp://192.168.1.10:3551` | Power state, battery, load, runtime |
| Website link | HTTP(S) URL | Clickable link |

### UniFi WAN

On your UDM Pro Max, use a local Network Integration key from **UniFi Network → Integrations**. Use the console's base URL. When one site and one gateway are found, the adapter selects them; otherwise enter the site and device IDs shown by the local Integration API. LabLoom reads the latest device statistics about every four seconds while the dashboard is open. Actual freshness is determined by the gateway and its reported heartbeat is shown when present. Compare the displayed rates against the Network console while a WAN transfer is active. The exact response from UDM Pro Max on Network 11.0.104 has not yet been verified on hardware.

### APC Smart-UPS

Connect the UPS over USB to a machine running apcupsd, then point LabLoom at that machine's NIS endpoint. The SmartConnect Ethernet port serves APC's cloud platform. Local network monitoring through a separate management card would require its own adapter. This integration has not yet been verified with the user's physical UPS.

## Local development

Run `LABLOOM_DATA=./data LABLOOM_BIND=127.0.0.1 python3 server.py` and open port 8080. The application uses Python's standard library and browser JavaScript. Use the app's **Test connection** button to confirm an integration against your installed version.

## Dashboard sections and defaults

**Manage** lists integrations alphabetically. Use **Edit dashboard order** to arrange cards on the overview. The **Dashboard Section** field accepts an existing section or a new name.

For new integrations, LabLoom prefills the host from the address you opened in your browser and the integration's standard port. If you use a different host, a reverse proxy, or an Unraid port mapping, edit the suggested address before saving. Website links have no default address.

Service logos are bundled and served locally. Originals from [Radarr](https://github.com/Radarr/Radarr), [Sonarr](https://github.com/Sonarr/Sonarr), [Deluge](https://github.com/deluge-torrent/deluge), [Jellyfin](https://github.com/jellyfin/jellyfin-ux), [Audiobookshelf](https://github.com/advplyr/audiobookshelf), and [Immich](https://github.com/immich-app/immich) are distributed alongside project logos from [Dashboard Icons](https://github.com/homarr-labs/dashboard-icons) for slskd, qBittorrent, Plex, UniFi, and APC. Brand marks belong to their respective owners.
