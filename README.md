# Mesh Radio Tool for Windows

Use MeshCore and Meshtastic companion radios over Windows Bluetooth or USB
serial. The dashboard runs on your PC and opens in Brave, Edge, or Chrome.

## Download and open the dashboard

Get the Windows ZIP from the [latest GitHub release](https://github.com/rforesyth-alt/mesh-radio-dashboard/releases/latest).

This ZIP is for Windows 10 or 11 on x64 PCs. It includes the runtime and radio
libraries. You can use it without an internet connection once extracted.

1. Extract the entire ZIP to a folder you can keep, such as
   `Documents\Mesh Radio Tool`.
2. Double-click **Open Dashboard.cmd** in the extracted folder. The local
   dashboard opens at `http://127.0.0.1:8765/` in your default browser.
3. Click **Add radio**. For Bluetooth, pair the radio in Windows first. For
   USB serial, plug in the radio and check its COM port in Device Manager.
   Use **Find radios** or enter a Bluetooth address or COM port, then select
   the radio firmware and click **Save radio**.

Keep the `runtime` folder beside **Open Dashboard.cmd** when moving the app.
If a previous release's bridge is still running, the launcher can reopen
it. The bundled runtime starts on the next fresh launch.

Click **Help** in the dashboard header for setup and messaging instructions.

## Update the dashboard

Use **Check for Updates** in the dashboard header. If GitHub has a newer
Windows x64 ZIP, choose **Install and restart**. The app verifies GitHub's
checksum, installs the new version beside the previous one, and backs up
the saved database before restarting. If the new version fails to start,
the previous version reopens.

Your profiles, messages, and Operator Mode preferences are in the shared
local database. Keep your existing launcher in its folder so it can open
the currently installed version. If you run the bridge directly for
development, use **Open Dashboard.cmd** to install updates from the UI.

## Channels and messages

In **Messages**, use **Import channels and contacts** to load conversations
and **Import inbox** to bring in messages queued by the radio. Turn on
**Receive while open** for automatic inbox checks. Use **Find public channels**
to look up community listings by name or place. Local radio coverage and
settings determine whether you'll receive traffic.

To start a MeshCore direct message, click **Add contact** in **Messages** or
in that radio’s **Operator Mode** pane. Paste a MeshCore contact link or the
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
messages remain under **Removed channels**.

For each MeshCore channel, open **Region scope** in **Messages** or
**Operator Mode**, choose a scope, and click **Save scope**. **Radio default**
uses the radio’s setting. **Named region** uses the region name configured
by your local mesh. **Unscoped** sends without a region filter and requires
MeshCore companion firmware that supports overriding the radio’s default.
The dashboard remembers the choice separately for each channel on each
radio. It applies to outgoing channel messages across your browsers.

### Keep more channels than your radio can hold

Open **Channels** and click **Read & import channels**. The slot list shows
what your selected radio reported, including its capacity and which slots
are empty. The scan adds restorable channels to **Saved channels** and
reports how many were already present. The same channel name and shared
key are saved once per radio. The primary slot stays protected.

- **Save a new channel** adds a configuration to the library without using
  a slot.
- **Unload** frees a secondary slot and keeps its configuration and saved
  messages. Reloading the same channel restores those messages to its
  conversation.
- Choose **Load** beside a saved channel and pick an empty slot or replace
  a loaded secondary channel. A swap keeps the outgoing channel in the
  library. Read the slots again after changing channels from another app.

Each radio has its own library. The dashboard database and its local
backups contain the saved channel keys. Keep those files private.

## Radio settings

Open **Settings** to see current settings for each connected radio. The
dashboard shows the settings each firmware reports and labels unavailable
or older readings. Select a radio in the picker to edit its settings.

### Set the Meshtastic modem preset

Select a Meshtastic radio and open **Settings**. The **Meshtastic LoRa
settings** panel reads the radio's region, modem preset, and frequency
slot. Pick the settings used by your local mesh. A frequency slot of
`0` lets the radio choose the slot automatically. Frequency slots are
separate from the messaging slots listed in **Channels**.

Click **Save LoRa settings** and confirm the change. The dashboard reads
the settings back from the radio and reports whether the change was
verified. The same settings apply across that radio's messaging channels.

### Change the Meshtastic device role and rebroadcast mode

Select a Meshtastic radio and open **Settings → Meshtastic device settings**.
The panel shows the role and rebroadcast mode read from the selected radio.
Choose the new values, save, and confirm. The dashboard reads the settings
back from the radio. Meshtastic may restart and apply firmware defaults when
changing roles. Use USB to reconnect if the new role limits Bluetooth.

## Several radios

Use **Add radio** for each device. On **Overview**, choose **View all radios**
to see connection, firmware, power, and radio activity summaries together.
Expand a radio to see its full readings. **Operator Mode** gives each radio its own
conversation selector, message history, and composer. Turn on **Receive from
both radios** (or **Receive from all saved radios**) to monitor them together.
The controls below each composer let you read the inbox or import channels
and contacts. On MeshCore, **Send advert** announces that radio to nearby
nodes or through repeaters, depending on the range you choose.
The radio picker changes the active controls while each radio can stay
connected. The dashboard service retries Bluetooth connections that drop
regardless of which tab or radio you are viewing. A radio shows
**Reconnecting** until it returns. Use **Disconnect** to pause retries
before opening a different Bluetooth client, and **Connect** to resume.

## Your saved data

Profiles, message history, and Operator Mode preferences are shared by
browsers on this PC and stored in
`%LOCALAPPDATA%\MeshCoreDashboard\dashboard.sqlite3`. The ZIP contains the
program and setup files. Every recipient sets up their own radios. Keep the
database private and separate from copies of the program you share.

## Local API

The bridge listens on the loopback interface. Read `GET /api/catalog` for
available commands. Send JSON to `POST /api/action` with an action and
arguments. You can specify a saved radio ID, such as `meshtastic:usb:COM4`,
with `radio`. Commands that transmit, change settings, query remote nodes,
or consume messages require `"confirm":true`.

The bundled MeshCore public channel listings come from the
[CC0 community catalog](https://github.com/marcelverdult/meshcore-channels).

## Bundled components

This distribution includes Python 3.14.10 from the Python Software
Foundation. See `runtime/LICENSE.txt` in the Windows ZIP and the
[upstream release](https://www.python.org/downloads/release/python-31410/).
Package notices and licenses are in each dependency's `.dist-info`
directory under `runtime/packages`.

Source archives for the bundled Meshtastic and Certifi packages are in
`third-party-source`.

## Develop the dashboard

Use Windows x64 and Python 3.14 to work with the dependencies pinned for
the portable release. Open a dedicated PowerShell window in this checkout
and run the following commands to use a separate development database and
port.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:LOCALAPPDATA = Join-Path $env:TEMP 'MeshRadioTool-dev'
$env:MESH_DASHBOARD_PORT = '8875'
.\.venv\Scripts\python.exe bridge.py
```

Open [the development dashboard](http://127.0.0.1:8875/). You can set up
test radios in this instance. Stop the bridge with Ctrl+C and close the
dedicated PowerShell window when done.

For a dependency-free Python syntax check in either environment, run:

```text
python -m compileall -q bridge.py build_windows_zip.py channel_library.py dashboard_launcher.py dashboard_store.py dashboard_updates.py meshcore_ble.py meshcore_contacts.py meshtastic_radio.py
```

## License

The dashboard source is licensed under the GNU General Public License,
version 3 only. See [LICENSE](LICENSE) for the full text.
Bundled third-party components retain their respective licenses.

## Build the Windows ZIP from source

For maintainers, run `python build_windows_zip.py output.zip` from this
checkout with Python 3.12 or newer and pip available. The build downloads
the pinned Windows x64 runtime, library packages listed in
`requirements.txt`, and the corresponding third-party source archives.
People using the finished Windows ZIP can run it by extracting it and
opening `Open Dashboard.cmd`.
