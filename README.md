# Mesh Radio Tool

[Mesh Radio Tool](https://meshradiotool.com/) is a free, local desktop dashboard
for MeshCore and Meshtastic companion radios. Read messages, map nearby nodes
and check signal quality without switching apps. In **Operator Mode**, keep up
to six radio panels side by side, each with its own conversation and reply box.
The two networks stay separate.

Connect over USB serial or Bluetooth on Windows, macOS or Linux. The dashboard
runs on your computer and opens in your browser. You can also run it in Docker
on a Linux host.

## Download

Get the file for your computer from the
[latest release](https://github.com/rforesyth-alt/mesh-radio-dashboard/releases/latest).
You don't need the source code unless you run the dashboard in Docker. Each
download includes its own Python runtime and radio libraries, and works
offline once extracted.

| Computer | File |
| --- | --- |
| Windows 10 or 11 (x64) | `Mesh-Radio-Dashboard-vX.Y.Z-Windows-x64.zip` |
| Mac with Apple silicon, macOS 11 or later | `Mesh-Radio-Dashboard-vX.Y.Z-macOS-arm64.tar.gz` |
| Mac with an Intel processor, macOS 11 or later | `Mesh-Radio-Dashboard-vX.Y.Z-macOS-x64.tar.gz` |
| Linux x64 (glibc 2.17 or later) | `Mesh-Radio-Dashboard-vX.Y.Z-Linux-x64.tar.gz` |
| Linux arm64, such as a Raspberry Pi 4 or 5 with a 64-bit OS | `Mesh-Radio-Dashboard-vX.Y.Z-Linux-arm64.tar.gz` |

`SHA256SUMS.txt` in each release lists the checksum of every download in
the table.

See how to use [Mesh Radio Tool with Meshtastic](https://meshradiotool.com/meshtastic-dashboard)
or [with MeshCore](https://meshradiotool.com/meshcore-dashboard), or
[compare the two networks](https://meshradiotool.com/meshcore-vs-meshtastic).

Read the [Mesh Radio Tool User Guide](USER-GUIDE.md) for setup and instructions
for each dashboard page. In an extracted download, open **User Guide.html**
beside the launcher to read it offline. In the dashboard, choose
**Help → Open User Guide**.

### Windows

1. Extract the entire ZIP to a folder you can keep, such as
   `Documents\Mesh Radio Tool`.
2. Double-click **Open Dashboard.cmd** in the extracted folder. The dashboard
   opens at `http://127.0.0.1:8765/` in your default browser.
3. Click **Add radio**. For Bluetooth, pair the radio in Windows first. For
   USB serial, plug in the radio and check its COM port in Device Manager.
   Use **Find radios** or enter a Bluetooth address or COM port, then select
   the radio firmware and click **Save radio**.

Keep the `runtime` folder beside **Open Dashboard.cmd** when moving the app.

### macOS

1. Double-click the downloaded `.tar.gz` to extract it, and move the
   **Mesh Radio Dashboard** folder somewhere you can keep, such as
   `Documents`.
2. Double-click **Open Dashboard.command**. The release isn't signed by Apple,
   so the first time macOS blocks it. Open **System Settings → Privacy &
   Security**, choose **Open Anyway** for *Open Dashboard.command*, and
   confirm. Alternatively, run this once in Terminal:

   ```sh
   xattr -dr com.apple.quarantine ~/Documents/"Mesh Radio Dashboard"
   ```

3. A Terminal window starts the dashboard and opens it in your browser. Keep
   that window open while you use it. Press Ctrl+C or close it to stop.
4. Allow Bluetooth access for Terminal when macOS asks. macOS shows Bluetooth
   radios as a device ID instead of a MAC address, so use **Find radios**.
   USB radios appear as `/dev/cu.usbmodem…` or `/dev/cu.usbserial…`.

### Linux

1. Extract the download: `tar -xzf Mesh-Radio-Dashboard-*.tar.gz`
2. Run `./open-dashboard.sh` in the extracted **Mesh Radio Dashboard**
   folder. It opens the dashboard in your browser and keeps running in that
   terminal. Press Ctrl+C to stop it. A browser running under your own
   account signs in by itself. Without a desktop browser, open
   `http://127.0.0.1:8765/` and paste the key from the `api-token` file in the
   data folder.
3. For USB serial, add yourself to the group that owns the port, usually
   `dialout` (`uucp` on Arch), then sign out and back in:
   `sudo usermod -aG dialout "$USER"`. Ports appear as `/dev/ttyACM0` or
   `/dev/ttyUSB0`. The paths under `/dev/serial/by-id/` stay the same when you
   replug the radio.
4. Bluetooth uses BlueZ. Pair the radio with `bluetoothctl` or your desktop's
   Bluetooth settings first.

### Docker

Docker suits a 64-bit Linux computer (x64 or arm64) that stays on, such as a
Raspberry Pi 4 or 5 with a 64-bit OS next to the radio. 32-bit systems,
including 32-bit Raspberry Pi OS, can't build the image because some radio
libraries aren't published for them. Docker Desktop on macOS and Windows
can't pass USB or Bluetooth radios into containers, so use the downloads
there.

1. Download **Source code (tar.gz)** from the
   [latest release](https://github.com/rforesyth-alt/mesh-radio-dashboard/releases/latest),
   extract it, and in the extracted folder copy `.env.example` to `.env`.
2. In `.env`, uncomment the `COMPOSE_FILE` line for your radios. For USB, also
   set `MESH_SERIAL_DEVICE` to the port on the host, such as
   `/dev/serial/by-id/usb-Heltec…`, and `MESH_SERIAL_GROUP` to the number of
   the group that owns it (`stat -L -c %g` followed by that path; the
   default, 20, suits Debian, Ubuntu, and Raspberry Pi OS). Inside the
   container the radio is
   always `/dev/ttyACM0`, so save it in the dashboard with that address.
3. Build and start it with `docker compose up -d --build`. The first build
   downloads Python and the radio libraries, so it takes a few minutes. Then
   run `docker compose logs dashboard` and open a `Dashboard:` address it prints,
   one for each name the dashboard answers to. That address signs your
   browser in.

The dashboard listens on `127.0.0.1:8765` of the host by default. To reach it
from other computers on a trusted network, set `MESH_DASHBOARD_BIND=0.0.0.0`
and list the names you'll use in `MESH_DASHBOARD_EXTRA_HOSTS`, such as
`raspberrypi.local:8765`. Traffic is plain HTTP, so keep it on a network you
trust.

Data lives in the `dashboard-data` volume. To update, extract the new
release's source code, copy your `.env` into it, and run
`docker compose up -d --build` in that folder. The new container keeps the
same volume.

The Bluetooth add-on runs the container as root with the host's system D-Bus,
because BlueZ only accepts requests from users its D-Bus policy allows. Root
on the system bus can also manage the host's services, so anyone holding the
access key could take over the host. When you use the add-on, keep the
dashboard on `127.0.0.1` and don't share the key.

## Access key

The dashboard only answers browsers that hold its access key. The launcher
signs your browser in when it opens the dashboard, and the browser remembers
the key. On Linux the dashboard gives the key to a browser running under the
same account, so the key never appears in a command line that other accounts
can read. If the dashboard asks for the key, open it from the launcher again,
or paste the key from the `api-token` file in the data folder. In Docker,
`docker compose logs dashboard` shows the sign-in address. The key stops
other programs, other accounts on the same computer, and websites you visit
from controlling your radios.

In Docker you can set a fixed key with `MESH_DASHBOARD_TOKEN` in `.env`. It
needs at least 16 characters and no spaces. Use a random key, such as the
output of `openssl rand -hex 24`.

Before the launcher hands the key to a running dashboard, the dashboard must
prove it already holds the key. If another program has taken the port, the
launcher says so instead of opening it.

## Update the dashboard

Use **Check for Updates** in the dashboard header. If a newer release is
available for your platform, choose **Install and restart**. The app verifies
GitHub's checksum, installs the new version beside the previous one, and backs
up the saved database before restarting. If the new version fails to start,
the previous version reopens.

Updates install from the launcher, so start the dashboard with **Open
Dashboard** (`.cmd`, `.command`, or `open-dashboard.sh`). Keep the launcher in
its folder so it can open the installed version. In Docker, rebuild from the
new release's source code instead, as described under Docker.

## Channels and messages

In **Messages**, open **Channel tools** to import channels and contacts or
find public channels by name or place. Click **Import inbox** to bring in
messages queued by the radio, or turn on **Receive while open** for automatic
inbox checks. Local radio coverage and settings determine whether you'll
receive traffic.

Meshtastic radios don't keep a message queue, so the dashboard saves each
Meshtastic message as soon as it arrives. Disconnecting, reconnecting, or
updating doesn't lose them.

To start a MeshCore direct message, expand **Direct messages** below the
message box and click **Add contact**. The radio’s **Operator Mode** pane
also has an **Add contact** button. Paste a MeshCore contact link or the
full 64-digit hexadecimal public key. You can name a contact added by key.
The dashboard saves the contact on the selected radio and makes it available
in Direct messages. The other person also needs your MeshCore contact to
receive your direct messages.

Incoming messages show the number of relays in **Messages** and **Operator
Mode** when the radio supplies a count. Zero hops means no repeater relayed
the packet. MeshCore can report a direct route without giving its hop count.

Select an empty slot to add a channel. MeshCore supports hashtag channels
and named channels with a shared hexadecimal key. For Meshtastic, use the
channel's existing shared key or generate a key for a new channel and save
it before closing the form. The dashboard checks the slot before writing.
Secondary channels can be removed from the conversation list. Their saved
messages remain under **Removed channels**. If a slot later holds a different
channel, for example after a change in another app, the earlier
conversation also moves to **Removed channels** under its old name.

For each MeshCore channel, open **Region scope** in **Messages** or
**Operator Mode**, choose a scope, and click **Save scope**. **Radio default**
uses the radio's setting. **Named region** uses the region name configured
by your local mesh. **Unscoped** sends without a region filter and requires
MeshCore companion firmware that supports overriding the radio's default.
The dashboard remembers the choice separately for each channel on each
radio. It applies to outgoing channel messages across your browsers.

### Keep more channels than your radio can hold

Open **Channels** and click **Read & import channels**. The slot list shows
what your selected radio reported, including its capacity and which slots
are empty. The scan adds restorable channels to **Saved channels** and
reports how many were already present. The same channel name and shared
key are saved once per radio. The primary slot stays protected.

- **Read slot** verifies one row before editing it. Click
  **Read & import channels** again to verify every slot.
- **Add** fills an empty secondary slot with a saved or new channel.
- **Remove** frees a secondary slot and keeps its configuration and saved
  messages. **Swap** replaces the channel with another saved configuration.
  Reloading a saved channel restores its conversation.
- Use **Save a new channel** to store a configuration for later. You can
  also choose **Load** beside a saved channel and pick a destination slot.

Each radio has its own library. The saved channel keys are stored in the
dashboard database and its update backups, in the data folder listed under
[Your saved data](#your-saved-data). Keep those files private.

## Radio settings

Open **Settings** to see current settings for each connected radio. The
dashboard shows the settings each firmware reports and labels unavailable
or older readings.

Click **Edit radio settings** on a radio's card and choose a **Setting
category**. The editor uses that radio's firmware and available
configuration to decide which controls to show. Change the values you
need, click **Save settings**, and confirm the radio name and fields in
the prompt. Settings read back from the radio appear in the editor. If
the firmware only acknowledges a write, the editor identifies it as
acknowledged. **Read this section** reloads the radio's current settings.

Some controls depend on the radio's firmware version, hardware, and
USB or Bluetooth connection. For MeshCore, this editor uses Companion
firmware. Manage messaging channel slots in **Channels**.

### Change Meshtastic LoRa settings

Open **Settings**, then click **Edit LoRa settings** on the card for the
radio you want to change. The editor reads the region, modem preset,
frequency slot, hop limit, transmit enabled setting, and transmit power.
Use frequency slot `0` to let the radio choose. Frequency slots are
separate from the messaging slots listed in **Channels**. Set transmit
power to `0` to use the radio's automatic power setting.

Click **Save LoRa settings** and confirm the change. The dashboard reads
the settings back and shows the reported values if the radio adjusts
them. The same settings apply across that radio's messaging channels.

### Change the Meshtastic device role and rebroadcast mode

Select a Meshtastic radio and open **Settings → Meshtastic device settings**.
The panel shows the role and rebroadcast mode read from the selected radio.
Choose the new values, save, and confirm. The dashboard reads the settings
back from the radio. Meshtastic may restart and apply firmware defaults when
changing roles. Use USB to reconnect if the new role limits Bluetooth.

### Set a MeshCore radio's clock

In the editor, a MeshCore radio's **Radio clock** category says how far the
radio's clock is from this computer's. Click **Use this computer's time**,
then **Save settings**, and confirm. The time is taken when you confirm. A
clock within about 5 seconds of this computer's counts as matching. MeshCore
radios can't set their clock back, so the button is off for a radio that is
ahead.

## Several radios

Use **Add radio** for each device. The dashboard reads its channel slots on
the first connection and imports them into **Channels → Saved channels**.
On **Overview**, choose **View all radios**
to see connection, firmware, power, and radio activity summaries together.
Expand a radio to see its full readings. **Operator Mode** gives each radio its own
conversation selector, message history, and composer. Turn on **Receive from
both radios** (or **Receive from all saved radios**) to monitor them together.
The controls below each composer let you read the inbox or import channels
and contacts. On MeshCore, **Send advert** announces that radio to nearby
nodes or through repeaters, depending on the range you choose.
The radio picker changes the active controls while each radio can stay
connected. The dashboard retries dropped Bluetooth and USB connections
while the bridge is running. Reconnect a USB radio to its saved port. A
radio shows **Reconnecting** until it returns. Use **Disconnect** to pause
retries and **Connect and refresh** (**Connect** in Operator Mode) to resume.

**Bluetooth signal** shows the most recent signal strength the computer
heard from a radio's Bluetooth advertisement. Radios may stop advertising
while connected. **Last packet signal** shows the LoRa signal instead.
Open **Connection history** to see saved connection attempts, drops,
reconnections, and disconnects. You can filter the list by radio.

To stop monitoring a saved radio, select it in the radio picker and click
**Remove radio**. Check the name and connection details before confirming.
Adding the same firmware and address or serial port again restores access to
its saved dashboard history.

## Map of nearby nodes

Select a radio, open **Nearby nodes**, and choose **Map**. The map shows
every node the radio already knows that has reported a location: MeshCore
saved contacts, or the Meshtastic node list. Loading the map reads what the
radio has stored and sends nothing over the mesh. Click a node for its
role, path, last heard time, and distance from your radio, then **Details**
for everything the radio has about it. A dashed circle marks a Meshtastic
node that shares only an approximate location. When your radio reports its
own location, rings show distances from it. Choose **Refresh map** to read
the radio again.

With **Street map** on, the map shows streets from
[OpenStreetMap](https://www.openstreetmap.org/copyright). Your browser then
loads map images from OpenStreetMap's servers, which see your IP address
and the area you view. With **Street map** off, or when OpenStreetMap can't
be reached, the map shows nodes on a plain background with distance rings
and nothing is sent to OpenStreetMap.

## Your saved data

Profiles, message history, saved channels and their keys, Operator Mode
preferences, and the access key are shared by browsers on this computer and
stored in:

| System | Folder |
| --- | --- |
| Windows | `%LOCALAPPDATA%\MeshCoreDashboard` |
| macOS | `~/Library/Application Support/MeshCoreDashboard` |
| Linux | `~/.local/share/MeshCoreDashboard` (or `$XDG_DATA_HOME`) |
| Docker | the `dashboard-data` volume |

Set `MESH_DASHBOARD_DATA` to use another folder. The downloads contain only
the program. Every recipient sets up their own radios. Keep the data folder
private and separate from copies of the program you share.

## Local API

The bridge listens on the loopback interface. Send the access key in an
`X-Mesh-Token` header with every `/api/` request. Only `GET /api/health` and
the version summary from `GET /api/updates/status` answer without it.
Read `GET /api/catalog` for available commands. Send JSON to
`POST /api/action` with an action and arguments. You can specify a saved
radio ID, such as `meshtastic:usb:COM4` or `meshtastic:usb:/dev/ttyACM0`,
with `radio`. Commands that transmit, change settings, query remote nodes,
or consume messages require `"confirm":true`. After `disconnect`, a Bluetooth
radio stays disconnected, and the dashboard stops retrying it, until an
`overview` request sends `"resume":true`. `node_map` returns the nodes the
radio already knows that have a location. It reads stored data only and
needs no confirmation.

The bundled MeshCore public channel listings come from the
[CC0 community catalog](https://github.com/marcelverdult/meshcore-channels).

## Bundled components

The Windows download includes Python 3.14.10 from the Python Software
Foundation. The macOS and Linux downloads include Python 3.14.10 from
[python-build-standalone](https://github.com/astral-sh/python-build-standalone).
See `runtime/LICENSE.txt` (Windows) or `runtime/licenses` (macOS and
Linux), and the
[upstream release](https://www.python.org/downloads/release/python-31410/).
Package notices and licenses are in each dependency's `.dist-info`
directory under the runtime's packages folder.

Source archives for the bundled Meshtastic and Certifi packages are in
`third-party-source`.

The map uses [Leaflet](https://leafletjs.com) 1.9.4, included unmodified
in `vendor/leaflet` with its BSD 2-Clause license.

## Weather telemetry

Open **Weather** to view environmental readings from MeshCore and Meshtastic
nodes across connected receivers. MRT journals Meshtastic environment reports
received over LoRa and periodically requests telemetry from saved MeshCore
sensor contacts. Supported readings have 24-hour, 7-day and 30-day histories,
with current measurements available on the Nearby nodes map and in Operator
Mode. MeshCore telemetry access and the available measurements depend on the
sensor's firmware and configuration. See the [User Guide](USER-GUIDE.md#weather)
for setup and history details.

## License

The dashboard source is licensed under the GNU General Public License,
version 3 only. See [LICENSE](LICENSE) for the full text.
Bundled third-party components retain their respective licenses.

## For maintainers

### Run from source and test

With Python 3.14, in a virtual environment:

```sh
python -m venv .venv
. .venv/bin/activate    # Windows: .venv\Scripts\activate
python -m pip install --require-hashes -r requirements.txt
python -m unittest discover -s tests
```

`python bridge.py` starts the dashboard with your usual data folder. To try a
change without touching it, start a separate instance with its own data
folder and port:

```sh
MESH_DASHBOARD_DATA="${TMPDIR:-/tmp}/mesh-dashboard-dev" MESH_DASHBOARD_PORT=8875 python bridge.py
```

In PowerShell, use a separate window, because `$env:` settings last until the
window closes. Set `$env:MESH_DASHBOARD_DATA = Join-Path $env:TEMP 'mesh-dashboard-dev'`
and `$env:MESH_DASHBOARD_PORT = '8875'`, then run `python bridge.py`.
Open the `Dashboard:` address the bridge prints. It signs your browser in to
that instance, where you can set up test radios. Press Ctrl+C to stop it, and
close that PowerShell window when you're done.

To check the syntax of every Python file without installing the
dependencies, run `python -m compileall -q -l . tests`.

`requirements.in` lists the direct dependencies. `requirements.txt` pins every
dependency with hashes for all platforms. Regenerate it with the command at
its top.

After backing up and applying tested local changes to an installed Windows
copy, run `"Open Dashboard.cmd" --restart` from Command Prompt in that copy.
The launcher waits for active radio commands, restarts the dashboard, and
opens the browser when it responds. Start the dashboard with the updated
launcher before using this command. Use **Check for Updates** for releases.

### Build a download

Install [uv](https://docs.astral.sh/uv/) and Python 3.14, then run, from a
clean checkout:

```sh
python build_release.py linux-x64    # or windows-x64, macos-arm64, macos-x64, linux-arm64
```

The archive is written to `dist/`. Any platform can build any target: the
build downloads the pinned runtime and installs each dependency as that
platform's wheel. `tests/smoke_bundle.py` starts an extracted download and
checks that it answers.

### Publish a release

Use a separate checkout of the [public release repository](https://github.com/rforesyth-alt/mesh-radio-dashboard).
Its `origin` is the destination for the release tag below. The private
development repository can run CI and package checks.

1. Set `VERSION` to the new version, such as `1.3.1`, and commit it.
2. Tag the commit and push the tag:
   `git tag v1.3.1 && git push origin v1.3.1`

The **Release** workflow runs the tests on Windows, macOS, and Linux, checks
that the Docker Compose setup builds and answers on x64 and arm64 Linux,
builds all five downloads,
and starts four of them on matching runners. The macOS Intel download is
built but not started, because no Intel Mac runner is used. The workflow then
creates the GitHub release with the downloads and `SHA256SUMS.txt`. Docker
users build their own image from the release's source code, so nothing is
published to a container registry. Run the workflow by hand from the Actions
tab to build and test without publishing.
