# Mesh Radio Dashboard for Windows

Use MeshCore and Meshtastic companion radios over Windows Bluetooth or USB
serial. The dashboard runs on your PC and opens in Brave, Edge, or Chrome.

## Download and open the dashboard

Get the Windows ZIP from the [latest GitHub release](https://github.com/rforesyth-alt/mesh-radio-dashboard/releases/latest).

This ZIP is for Windows 10 or 11 on x64 PCs. It includes the runtime and radio
libraries. You can use it without an internet connection once extracted.

1. Extract the entire ZIP to a folder you can keep, such as
   `Documents\Mesh Radio Dashboard`.
2. Double-click **Open Dashboard.cmd** in the extracted folder. The local
   dashboard opens at `http://127.0.0.1:8765/` in your default browser.
3. Click **Add radio**. For Bluetooth, pair the radio in Windows first. For
   USB serial, plug in the radio and check its COM port in Device Manager.
   Use **Find radios** or enter a Bluetooth address or COM port, then select
   the radio firmware and click **Save radio**.

Keep the `runtime` folder beside **Open Dashboard.cmd** when moving the app.
If a previous release's bridge is still running, the launcher can reopen
it. The bundled runtime starts on the next fresh launch.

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

Incoming messages show the number of relays in **Messages** and **Operator
Mode** when the radio supplies a count. Zero hops means no repeater relayed
the packet. MeshCore can report a direct route without giving its hop count.

Select an empty slot to add a channel. MeshCore supports hashtag channels
and named channels with a shared hexadecimal key. For Meshtastic, use the
channel's existing shared key or generate a key for a new channel and save
it before closing the form. The dashboard checks the slot before writing.
Secondary channels can be removed from the conversation list. Their saved
messages remain under **Removed channels**.

## Several radios

Use **Add radio** for each device. **Operator Mode** gives each radio its own
conversation selector, message history, and composer. Turn on **Receive from
both radios** (or **Receive from all saved radios**) to monitor them together.
The radio picker changes the active controls while each radio can stay
connected. Use **Disconnect** before opening a different Bluetooth client
for the same radio.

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
