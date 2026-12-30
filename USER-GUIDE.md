# Mesh Radio Tool v1.5 User Guide

Radio controls and readings depend on firmware, hardware, and connection type.

## Find the right page

| Page or control | Use it to |
| --- | --- |
| **Overview** | Check radio connections, compare readings, and review recent activity. |
| **Messages** | Send, receive, and search channel messages and direct messages on one radio. |
| **Channels** | Inspect radio slots and manage the saved channel library. |
| **Nearby nodes** | Discover or inspect nodes in a list and view reported positions on a map. |
| **Tracking** | Follow selected trackers, check their last position, and view saved trails. |
| **Weather** | View current and historical environmental telemetry from MeshCore and Meshtastic weather nodes. |
| **Readings** | Inspect the selected radio's measurements and request specific values. |
| **Contacts** | Search the selected radio's contacts, filter by node type, and run supported contact commands. |
| **Settings** | Read configuration across radios and edit settings on the selected radio. |
| **Radio actions** | Announce or reboot a radio and run advanced channel and message commands where available. |
| **Operator Mode** | Watch several radios and chat from their individual panels. |
| **Connection history** | View and filter saved connection events. |
| **Help** | Open the getting-started instructions or the full user guide. |
| **Check for updates** | Check for a supported release and install it from a launcher-managed copy. |

## Install, sign in, and connect

1. Use the download table and platform instructions in [README.md](README.md). Extract the full archive. On Windows run **Open Dashboard.cmd**. On macOS run **Open Dashboard.command**, following the README's first-launch instructions if macOS blocks it. On Linux run **open-dashboard.sh**. For Docker on Linux, use the README's Compose setup and the sign-in address printed in the dashboard logs.
2. The launcher opens the dashboard and signs in the browser. If you see **Sign this browser in**, reopen it from the launcher or enter the key from the data folder's `api-token` file and click **Sign in**. Keep the access key private.
3. Power on the radio. For Bluetooth, pair it in the operating system as needed. For USB, use a data cable and identify its serial port.
4. Click **Add radio**. Enter a **Label**, select **MeshCore** or **Meshtastic** under **Firmware**, and select **Bluetooth** or **USB serial** under **Connection**.
5. Click **Find radios** and choose under **Detected devices**, or enter the Bluetooth address or serial port manually. Use discovery on macOS for its Bluetooth device ID. USB examples are `COM4` on Windows, `/dev/cu.usbmodem…` on macOS, and `/dev/ttyACM0` on Linux.
6. Click **Save radio**. Select it in the **Radio** picker and click **Connect and refresh** if needed. The dashboard reads and imports channels on the first connection. Once a conversation appears in **Messages**, select it to start chatting.

### Shared radio controls

- **Radio** changes the target of the single-radio pages. Check the selected label before transmitting, writing a setting, or changing a channel.
- **Connect and refresh** connects the selected radio and updates its readings. **Disconnect** pauses automatic reconnection for that radio. After an unexpected drop the dashboard retries while the bridge runs. Replug USB at the saved port or return a Bluetooth radio to range.
- With multiple profiles, use the radio switch shortcut when shown. Use **Keep both radios refreshed** or its all-radios equivalent to keep background readings current. Use **Receive from both radios** or **Receive from all saved radios** to monitor inboxes together.
- **Remove radio** removes the selected profile after confirmation. To regain access to its saved history, add the same firmware, connection type, and address or serial port again.
- **Connection history** opens the saved log. Choose **All radios** or one radio and click **Refresh** to see new events. Use this log to distinguish a failed connection attempt, an unexpected drop, a reconnect, and a manual disconnect.

## Overview

- In **Radio Operations**, check **Radios** for link status, battery, LoRa signal, channel use, loaded slots, and the time of the last read. A dash indicates that the radio has not reported the value. Click **Refresh all** to update the radio summaries.
- Select a radio and set **Chart range** to **15 minutes**, **1 hour**, or **6 hours**. MeshCore charts show LoRa RSSI, noise floor, and packets received per minute when available. Meshtastic charts show channel utilization and transmit airtime. Allow time for samples to accumulate after connecting.
- **Bluetooth signal** is the most recent signal heard from the device's Bluetooth advertisements. It can age while the device is connected. **Last packet signal** is the LoRa reading from mesh traffic. Use connection history to investigate repeated drops instead of relying on either reading alone.
- Open **Detailed readings** for the selected radio. Choose **View all radios** and expand individual rows to compare firmware, power, uptime, and protocol-specific activity.
- Use **Radio settings → Read radio settings** to discover available controls for the selected radio. Follow the Settings procedure below to apply a change. Use **View full history** to open the complete connection log.

## Messages

### Read, send, and search

1. Select the radio, then open **Messages**. Select a loaded channel or a conversation under **Direct messages**.
2. On MeshCore, click **Import inbox** to pull queued messages or turn on **Receive while open** for periodic checks. Meshtastic traffic is recorded as it arrives while connected. Check any inbox warning for the radio and reason.
3. Type in **Message**, optionally use **Insert emoji**, and click **Send**. Verify the conversation name above the composer. Watch the byte limit, especially when using emoji. When **Reply** appears on a channel message, use it to insert a sender mention into the draft. **Accepted by radio** indicates the local radio accepted the send. A hop count of zero means the packet arrived without a repeater. Some MeshCore messages report a direct route without a count.
4. Scroll back for earlier messages and click **Jump to latest** to return to new traffic. Open **Removed channels** to read saved conversations for unloaded or replaced channels.
5. Expand **Search messages**. Enter text from the message, sender, or conversation. Use **To me** for mentions and incoming direct messages, **Mentions of me** or **Direct messages to me** to narrow the results, or **All messages** for a broader search. Click a match to open it in context. Use **Show more matches** when available.

Conversations in **Messages** and **Operator Mode** follow the order MRT logs sends and receives. Incoming messages still show the timestamp reported by the radio.

### MeshCore rooms

1. In **Messages**, open **Rooms** and use **Find rooms** to read the selected radio's saved room servers. You can also open a saved room from **Nearby nodes**. In **Operator Mode**, import contacts if needed and choose the room in that radio's **Conversation** selector.
2. Select **Join room** and enter the room's password if it requires one. Older posts can arrive over several inbox checks. Turn on **Receive while open** or use **Import inbox** to keep checking. **Read-only** access lets you catch up without posting.
3. Type a post and send it. **Posted** means the room server acknowledged it. Joining again after a disconnect can restore recent posts, and MRT keeps the room history it already received. Room passwords are used for the join and are not saved by MRT.

#### Create and manage a room

1. In **Messages → Rooms**, click **Create room**, or choose **Add radio → Set up room server**. Use the MeshCore firmware flasher linked in the dialog to prepare a spare radio with **Room Server** firmware. Connect that radio over USB and read the host. MRT verifies the firmware role and shows the room’s public key before enabling changes.
2. Set the room name and admin and guest passwords. Choose whether visitors can read without the guest password. Match the host’s frequency, bandwidth, spreading factor, and coding rate to the companion radios that will use it. Restart the host if the dashboard asks after a LoRa change.
3. Use **Sync clock** to set the host’s time from the computer when needed. Click **Announce room** to make it discoverable on the mesh. On your companion radio, use **Find rooms** once the room’s advert has been saved to its contacts.
4. Open the room conversation in **Messages** or **Operator Mode**, then choose **Manage room**. Sign in with the room’s admin password to read status, telemetry, and settings over the mesh. With MeshCore Room Server firmware v1.7.3 or later, choose **Read room settings** to check the current values. You can change the room name and allow or disallow read-only visitor logins. **Save over the mesh** verifies each change with the room server. The editor displays the reported LoRa configuration. Use **Edit settings by USB** for password or LoRa changes and to announce a new name so other radios can discover it.

### Contacts, channel tools, and region scope

- **MeshCore direct messages** — Expand **Direct messages → Add contact**. Paste a MeshCore contact link or a full 64-digit hexadecimal public key. If adding by key, enter a name if desired. Click **Save to radio**, then select that contact. The other operator also needs your MeshCore contact to receive your direct messages.
- **Meshtastic direct messages** — Import channels and contacts to load known destinations. Choose the intended node under **Direct messages**, or open an existing direct conversation.
- **Channel tools → Import channels and contacts** reads the selected radio's current conversations and contacts. **Manage channels** opens the library and slot editor.
- **Find public channels** uses the bundled MeshCore directory. Search by name or place, select a result, choose an empty slot as needed, and complete **Add to radio**. A directory entry identifies a channel. Actual traffic depends on your area's mesh and radio settings.
- **Add a channel** — Open an **Empty slots** entry or choose a slot in the form. For MeshCore, enter a hashtag channel or provide the shared hexadecimal key for a named channel. For Meshtastic, enter the existing shared key or use **Generate key** for a new shared channel. Use **Show key** to check the value privately and retain a copy for authorized participants. Click **Add to radio**. **Remove channel** unloads a secondary slot and retains its saved conversation.
- **MeshCore Region scope** — Select a live channel, expand **Region scope**, and choose **Radio default**, **Named region**, or **Unscoped**. For **Named region**, enter the exact name used by your mesh. **Unscoped** requires companion firmware that supports overriding the default. Click **Save scope**. The preference follows that channel on that radio across browsers and applies to outbound channel messages. If the dashboard reports that it could not restore the radio default, follow the recovery message before sending again.

## Channels

1. Select a radio and open **Channels**. Click **Read & import channels** to verify every slot and save restorable configurations to the library. Use the slot map and filters to find loaded or empty slots, or use **Read slot** to verify a single row. The primary slot is protected.
2. To fill an empty secondary slot, click **Add**, choose a saved or new channel, and confirm. You can also click **Load** beside a configuration under **Saved channels** and pick a destination.
3. To free a slot, click **Remove** and confirm. The dashboard preserves the configuration and conversation. Click **Swap** to replace the channel with another saved configuration. Check the slot read-back after each write.
4. For a configuration you want to keep for later, expand **Save a new channel**, enter its name and key as required, and click **Save to library**. Each radio has its own library. Reloading a saved channel restores its conversation even if the slot previously held another channel.

## Nearby nodes

- **List → Scan for nodes** — Select the radio and start a scan. MeshCore asks you to confirm, then sends a discovery request, listens for direct LoRa replies for about 12 seconds, and fills in known contact information. Meshtastic reads its existing node list. On Meshtastic, use **Direct only** to see nodes with a reported zero-hop route.
- Use **Find node** to search by name or ID. Sort by fewest hops, strongest RSSI, highest SNR, or most recently heard. Expand **Details** for additional information, such as position and telemetry, when the radio supplies it.
- **Map** plots nodes with a reported position from the radio's saved contacts or node list. Choose **Refresh map** to reread it. Click a marker to inspect the node and **Details** for the full record. Distance rings appear when your own radio reports a position. A dashed circle indicates approximate Meshtastic location, and faded markers identify nodes heard through MQTT.
- Open **Trace Path** on the map, choose a destination, and confirm the trace packet. On MeshCore, choose a saved repeater with a known route. If its route is missing, use **List → Scan for nodes** first. A recent direct reply lets you trace that saved repeater without changing its route. On Meshtastic, choose a saved node. The numbered route shows each reported hop and its signal-to-noise ratio where available. Select **Outbound** or **Return** to switch which direction is drawn. Hops without a known location stay in the list and leave a gap on the map.
- Turn off **Street map** to use the plain background. With it on, the browser requests map tiles from OpenStreetMap, which sees your IP address and the area viewed. Loading the node map itself sends no packets over the mesh.

## Tracking

**Discovered trackers** automatically lists recently heard devices while a receiver is connected. Meshtastic nodes reporting Tracker or TAK Tracker roles are identified as configured trackers. MeshCore sensor adverts identify possible trackers, not confirmed trackers: a sensor may be stationary. Ordinary clients, repeaters, room servers and nodes of unknown role are excluded by default; enable **Show other position nodes** to include these devices when they report coordinates. A GPS position alone does not establish that a device is configured as a tracker. The filter applies to both the discovery list and its map pins; devices already being tracked are unaffected. Known radio-cache entries are marked separately from live reports. Discovery retains the latest observation for up to 24 hours while the service runs. Each discovery card shows a compact name and summary (role, firmware, and battery when available). Expand the card to see the full identity, position, and last-heard information. Select **Track** on a discovery card or select a hollow map pin to start saving that device’s trail. An available discovery position becomes a last-known pin until a new position report arrives.

1. Open **Tracking → Add tracker**. Known nodes load automatically from the connected receiver, or choose **Read known nodes** to refresh the list. Find the tracker by name or ID. If a node is missing or no receiver is connected, select **Enter a node ID manually** and enter its full MeshCore public key or Meshtastic node ID. You can also choose **Track node** from its details in **Nearby nodes**. Configure the overdue threshold for each tracker’s reporting schedule.
2. Select a tracker to see its position and receiving radios. **Follow** keeps the selected tracker in view. Switch between **1 hour**, **24 hours**, and **7 days** to review the trail. Gaps in reporting break the trail. Approximate positions show an area of uncertainty.
3. MRT records Meshtastic position packets and signed MeshCore adverts with coordinates from connected receivers, even when the browser tab is closed while the dashboard service keeps running. Some adverts carry manually set coordinates. A saved position is marked as cached until a new report arrives. **Last heard** may be more recent than the last position. Meshtastic battery, speed, and altitude appear when the tracker sends the corresponding data.
4. MRT stores tracker history on the computer for watched devices. The default is seven days, with longer retention configurable per tracker. **Clear history** erases positions already recorded for that tracker. **Stop tracking** also stops recording it. **Street map** is enabled by default. Turn it off for a plain background; the browser remembers your choice. When enabled, the browser requests tiles for the viewed area from OpenStreetMap, which sees your IP address and the area viewed.

## Weather

1. Connect a receiver and open **Weather**. Meshtastic nodes appear after they send supported environmental telemetry over LoRa. The sensor must have environmental measurement and reporting enabled in its firmware.
2. MeshCore sensor contacts are queried approximately every five minutes while a receiver is connected. If a saved contact with another role has environment sensors, expand its details in **Nearby nodes** and choose **Read weather** and confirm to request its telemetry. A successful weather reply adds it to future polling. The sensor must permit telemetry requests from your companion. Readings sent through an existing MeshCore telemetry subscription are also recorded when the sender can be resolved to a saved contact.
3. Choose a weather node to see its latest temperature, humidity, pressure, wind, rain, and battery measurements as available. Each measurement shows its own time. **Last weather reading** tracks environmental measurements and **Last telemetry** includes separate battery reports. MeshCore SAR-compatible wind and rain extensions are supported, with rain shown as its reported accumulation because the wire format has no time period. Meshtastic rain reports include their one-hour or 24-hour period when supplied.
4. Choose **24 hours**, **7 days**, or **30 days** and select a measurement to see its history chart. Expand **View recorded values** for the latest 500 readings in that range. Very dense histories are sampled evenly for display. The service retains 30 days of timestamped history on your computer and preserves the latest known measurements. Collection continues while the dashboard service is running, including when the browser is closed.
5. In **Nearby nodes → Map**, open a weather node's pin to see its readings or choose **View weather** to open its history. A node needs a reported location to appear on the map. In **Operator Mode**, expand **Live weather** for readings across both protocols.

## Readings

1. Select the radio, open **Readings**, and choose **Refresh readings**. Look at the reported radio identity, firmware, battery or storage, and available radio and packet statistics.
2. Use **Radio diagnostics** for the selected radio. The **Packet receive log** shows per-packet metadata such as signal level (RSSI), signal-to-noise ratio (SNR), and packet type when the radio reports them. The log keeps recent entries in memory while the dashboard is running.
3. Use the **Noise floor**, **Airtime**, and **Signal waterfall** views to see how conditions change over time. MeshCore transmit and receive airtime are calculated from the change in radio counters. Meshtastic reports transmit airtime and channel usage. The waterfall plots measured signal levels over time on the radio’s tuned channel. Available readings depend on the firmware.
4. Expand **Read a specific value**, choose a command such as **Radio clock**, **Battery and storage**, or **Firmware and hardware**, then click **Run command**. Inspect **Radio response**, and expand **Raw JSON** if you need the underlying fields.

## Contacts

- Select a radio and open **Contacts**. Click **Read contacts** to refresh its saved list. Search by name or node ID and filter by **Node type**. The list shows the last-heard time when available.
- Expand **Contact commands and response** to read an advert path or run a supported status, telemetry, or path discovery request. Fill in the displayed parameters, click **Run command**, confirm when prompted, and inspect **Radio response**.
- Use the path reset command when you intend to clear a stored route. Use contact removal only for the selected contact you intend to delete from the radio. For routine MeshCore contact import, use **Add contact** in Messages or Operator Mode.

## Settings

### Read and edit one radio

1. Open **Settings**. Use **Refresh settings** under **Current settings for all radios** to compare reported configurations. The selected-radio snapshot shows the current target. Check for an older or unavailable reading before relying on it.
2. Click **Edit radio settings** on the radio's card or **Find editable settings** for the selected radio. Choose a **Setting category**. Use **Refresh setting categories** to rediscover the available sections, or **Read this section** to reload current values.
3. Edit the fields you need and click **Save settings**. Review the target and changed fields, then confirm. Check the values the firmware reports afterward. When the radio only acknowledges the write, the editor labels the result as acknowledged.
4. Expand **Radio commands and response** for the protocol-specific command form. Select a command, complete the parameters, review the target, and click **Run command**. Check **Radio response** for the outcome.

### What the settings categories control

| Firmware | Available uses, depending on the radio |
| --- | --- |
| MeshCore Companion | **Name and location** sets the advertised identity. **LoRa radio** controls frequency, modulation, and output power. **Contacts and routing** changes how contacts and paths are learned. **Announcements and telemetry** controls what gets shared. **Timing and airtime** adjusts receive and transmit timing. **Radio clock** takes a Unix timestamp in seconds and says how far the radio's clock is from this computer's. **Use this computer's time** fills it in; it is off when the clock matches or is ahead, because MeshCore can't set its clock back. |
| MeshCore Companion, continued | **GPS and sensors** configures supported sensor boards. **Bluetooth pairing** changes the PIN. **Default region scope** applies the radio's default for outgoing traffic. **Hardware and calibration**, **Display and controls**, and **Wi-Fi network** appear on compatible units. Wi-Fi changes take effect after a restart. |
| Meshtastic core | **Device options**, **Position**, **Power**, **Network**, **Display**, **Advanced LoRa**, **Bluetooth**, and **Security** configure the corresponding device behavior. Use **Position** for location reporting and **Advanced LoRa** for supported modulation and frequency overrides. Bluetooth changes can require pairing again. |
| Meshtastic modules | Choose a reported module to edit it. Examples include **MQTT** for broker integration, **Serial module** for serial data, **External notification** for alerts, **Store and forward** for firmware message forwarding, **Range test** for link testing, and **Telemetry** for measurements. Other firmware-dependent sections include **Canned messages**, **Audio**, **Remote hardware**, **Neighbor info**, **Ambient lighting**, **Detection sensor**, **Paxcounter**, **Status message**, **Traffic management**, and **TAK**. |

### Meshtastic quick controls

- **Edit LoRa settings** or **Meshtastic quick controls → Meshtastic LoRa settings** — Click **Read settings**, then choose the intended region, modem preset, frequency slot, hop limit, transmit enablement, and transmit power. Frequency slot **0** lets the firmware choose the frequency slot. Power **0** uses automatic power. Frequency slots control the radio channel in the RF band, while messaging slots in **Channels** hold conversation configurations. Click **Save LoRa settings**, confirm, and compare the returned values. These LoRa settings apply across the radio's messaging channels.
- **Edit role and rebroadcast** or **Meshtastic device settings** — Click **Read device settings**, choose the role and rebroadcast mode for the node, and use **Save device settings**. Confirm the changes and check the values reported after the save. A role change can restart the unit and apply firmware defaults. Reconnect by USB if its new role limits Bluetooth.

## Radio actions

- Click **Send advert** on a supporting MeshCore radio to announce the node to nearby listeners. Enable **Relay through repeaters** for a relayed advert, then confirm the send.
- Click **Restart radio** and confirm the selected device. Wait for it to reconnect and refresh its readings. **Radio response** shows the result of the request. Expand **Raw JSON** for the underlying fields.
- Open **Advanced commands** for channel and message operations such as reading a slot, reading the next queued message, or sending to a channel or contact. Select the command, supply the arguments shown, and click **Run advanced command**. Review the confirmation for writes, sends, or inbox consumption. Use **Channels** and **Messages** for normal slot management and conversation history.

## Operator Mode

1. Click **Operator Mode**. The first six saved radios appear by default. Click **Choose radios** to pick up to six panels, then click **Apply**. MRT remembers your choices across browsers. Hidden radios stay connected. To keep checking all of their inboxes, select **Receive from all saved radios** in the picker or radio toolbar.
2. Each visible panel has its radio’s link status, readings when available, a **Conversation** selector, and a composer. Use **Connect** or **Disconnect** on the specific panel.
3. Select **All messages** to watch mixed traffic, or pick a channel, direct conversation, or archived thread. The **Last hour** traffic summary shows recent received and sent message activity. Use **Show older messages** and **Back to latest** to navigate the log.
4. Pick a live conversation to reply. When **Send to** appears, choose a channel or contact explicitly. Check the radio label, type the message, and click **Send**. MeshCore channel messages can use the same **Region scope** control as Messages.
5. Use **Import inbox** for a manual check, **Import channels and contacts** to refresh destinations, and **Add contact** on MeshCore to save a contact.
6. Expand **Search messages across radios** to find a past message. Results for visible radios open in their Operator Mode panel. Results for hidden radios open in **Messages**.
7. On MeshCore, click **Send advert**, choose **Nearby only (zero hop)** for direct listeners or **Via repeaters (flood)** for a relayed announcement, and confirm with **Send advert**. Click **Exit Operator Mode** to return to the regular workspace.

## Help, updates, and saved data

- **Help** opens **Getting started**. Use **Open Add radio** for initial setup or **Open User Guide** for instructions on each screen. Open **User Guide.html** beside the launcher to read it offline.
- From a launcher-managed installation, click **Check for updates** and use **Install and restart** when a compatible update is offered. The launcher verifies the download, retains the previous version, and backs up saved data before restarting. It can reopen the previous version if startup fails. Docker installations update by rebuilding with the new release's source and the existing Compose settings and data volume.
- Saved profiles, message history, channel configurations and keys, and dashboard preferences are stored with the local dashboard and shared between signed-in browsers connected to it. The default data folder is `%LOCALAPPDATA%\MeshCoreDashboard` on Windows, `~/Library/Application Support/MeshCoreDashboard` on macOS, and `~/.local/share/MeshCoreDashboard` on Linux unless the data location is overridden. Docker uses the `dashboard-data` volume. Keep that folder, its backups, and the access key private.
- If a radio fails to connect, verify its firmware choice, address or port, pairing or USB permissions, and whether another program is using the connection. Use **Connection history** to check which step failed. If channels are missing, verify the intended radio is active and use **Read & import channels**. If a settings change interrupts Bluetooth, try USB and check the configuration that the radio reports.
