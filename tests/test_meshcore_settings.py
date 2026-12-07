# SPDX-License-Identifier: GPL-3.0-only
import unittest

import support  # noqa: F401
from meshcore.events import Event, EventType
from meshcore_settings import read_meshcore_editor, write_meshcore_editor


class Companion:
    def __init__(self):
        self.info = {
            "public_key": "01" * 32, "name": "Test Companion",
            "adv_lat": 29.5, "adv_lon": -98.6, "tx_power": 20, "max_tx_power": 22,
            "radio_freq": 915, "radio_bw": 62.5, "radio_sf": 7, "radio_cr": 5,
            "manual_add_contacts": False, "telemetry_mode_base": 1, "telemetry_mode_loc": 2,
            "telemetry_mode_env": 0, "adv_loc_policy": 1, "multi_acks": 0,
        }
        self.hardware = {"fw ver": 10, "model": "Example", "ver": "1.17.0", "ble_pin": 824613,
                         "repeat": True, "path_hash_mode": 1}
        self.autoadd = {"config": 0b10100010, "max_hops": 5}
        self.sensors = {"gps": "1", "gps_interval": "60", "password": "secret sensor"}
        self.scope = {}
        self.cli = {}
        self.cli_requests = []
        self.writes = []

    async def send_device_query(self):
        return Event(EventType.DEVICE_INFO, dict(self.hardware))

    async def send_appstart(self):
        return Event(EventType.SELF_INFO, dict(self.info))

    async def get_autoadd_config(self):
        return Event(EventType.AUTOADD_CONFIG, dict(self.autoadd))

    async def get_custom_vars(self):
        return Event(EventType.CUSTOM_VARS, dict(self.sensors))

    async def set_name(self, value):
        self.writes.append(("name", value))
        self.info["name"] = value
        return Event(EventType.OK, {})

    async def set_radio(self, frequency, bandwidth, spreading_factor, coding_rate, repeat=None):
        self.writes.append(("modulation", repeat))
        self.info.update(radio_freq=int(frequency * 1000) / 1000, radio_bw=int(bandwidth * 1000) / 1000,
                         radio_sf=spreading_factor, radio_cr=coding_rate)
        self.hardware["repeat"] = bool(repeat)
        return Event(EventType.OK, {})

    async def set_tx_power(self, value):
        self.writes.append(("tx_power", value))
        self.info["tx_power"] = value
        return Event(EventType.OK, {})

    async def set_other_params_from_infos(self, values):
        self.writes.append(("other", values))
        self.info.update(values)
        return Event(EventType.OK, {})

    async def set_autoadd_config(self, flag, max_hops=None):
        self.writes.append(("autoadd", flag, max_hops))
        self.autoadd["config"] = flag
        if max_hops is not None:
            self.autoadd["max_hops"] = max_hops
        return Event(EventType.OK, {})

    async def set_path_hash_mode(self, value):
        self.writes.append(("path_hash_mode", value))
        self.hardware["path_hash_mode"] = value
        return Event(EventType.OK, {})

    async def set_custom_var(self, key, value):
        self.writes.append(("custom", key, value))
        self.sensors[key] = value
        return Event(EventType.OK, {})

    async def set_devicepin(self, pin):
        self.writes.append(("pin", pin))
        self.hardware["ble_pin"] = pin
        return Event(EventType.OK, {})

    async def get_default_flood_scope(self):
        return Event(EventType.DEFAULT_FLOOD_SCOPE, dict(self.scope))

    async def set_default_flood_scope(self, scope):
        from hashlib import sha256
        self.writes.append(("scope", scope))
        self.scope = {"scope_name": scope, "scope_key": sha256(scope.encode("utf-8")).hexdigest()[:32]} if scope else {}
        return Event(EventType.OK, {})

    async def run_cli_command(self, command):
        self.cli_requests.append(command)
        verb, field, *args = command.split(" ", 2)
        if verb == "get" and field in self.cli:
            return Event(EventType.CLI_REPLY, {"text": f"> {self.cli[field]}"})
        if verb == "set" and args and field in self.cli:
            self.cli[field] = args[0]
            return Event(EventType.CLI_REPLY, {"text": "OK"})
        return Event(EventType.CLI_REPLY, {"text": "Error: unsupported"})


def values(reply):
    return {field["id"]: field["value"] for field in reply["fields"]}


class MeshCoreSettingsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.radio = Companion()

    async def save(self, section, changes):
        current = await read_meshcore_editor(self.radio, section)
        return await write_meshcore_editor(self.radio, section, current["revision"], changes)

    async def test_lora_write_preserves_repeat_and_signed_power_round_trips(self):
        reply = await self.save("lora", {"radio_freq": 869.618, "radio_bw": 62.365, "tx_power": -9})
        self.assertEqual(self.radio.writes, [("modulation", 1), ("tx_power", 247)])
        self.assertEqual(values(reply)["tx_power"], -9)
        self.assertEqual(values(reply)["radio_freq"], 869.618)
        self.assertTrue(values(reply)["repeat"])
        self.assertNotIn("warning", reply)

    async def test_untouched_concurrent_other_preferences_trigger_stale_revision(self):
        state = await read_meshcore_editor(self.radio, "contacts")
        self.radio.info["telemetry_mode_base"] = 2
        with self.assertRaisesRegex(ValueError, "changed"):
            await write_meshcore_editor(self.radio, "contacts", state["revision"], {"manual_add_contacts": True})
        self.assertEqual(self.radio.writes, [])

    async def test_shared_settings_preserve_unknown_autoadd_bits_and_other_fields(self):
        reply = await self.save("contacts", {"auto_add_repeaters": True, "manual_add_contacts": True})
        self.assertEqual(self.radio.autoadd, {"config": 0b10100110, "max_hops": 5})
        self.assertEqual(self.radio.info["telemetry_mode_loc"], 2)
        self.assertEqual(self.radio.info["adv_loc_policy"], 1)
        self.assertTrue(values(reply)["manual_add_contacts"])

    async def test_old_firmware_omits_new_flags_and_preserves_autoadd_without_hop_limit(self):
        self.radio.hardware = {"fw ver": 4}
        self.radio.autoadd.pop("max_hops")
        self.assertEqual(values(await read_meshcore_editor(self.radio, "telemetry")), {})
        reply = await self.save("contacts", {"auto_add_companions": False})
        self.assertNotIn("path_hash_mode", values(reply))
        self.assertNotIn("autoadd_max_hops", values(reply))
        self.assertEqual(self.radio.writes, [("autoadd", 0b10100000, None)])

    async def test_validation_stops_entire_write_before_making_any_changes(self):
        with self.assertRaises(ValueError):
            await self.save("lora", {"tx_power": 23, "radio_bw": 83.35})
        with self.assertRaises(ValueError):
            await self.save("identity", {"name": "⬤" * 32})
        self.assertEqual(self.radio.writes, [])

    async def test_wrong_readback_is_shown_as_a_warning_with_actual_values(self):
        async def no_effect(name):
            return Event(EventType.OK, {})
        self.radio.set_name = no_effect
        reply = await self.save("identity", {"name": "Other name"})
        self.assertIn("Node name", reply["warning"])
        self.assertEqual(values(reply)["name"], "Test Companion")

    async def test_pin_and_unknown_sensor_values_do_not_enter_browser_response(self):
        first = await read_meshcore_editor(self.radio, "bluetooth")
        self.radio.hardware["ble_pin"] = 666444
        second = await read_meshcore_editor(self.radio, "bluetooth")
        self.assertEqual(first, second)
        reply = await self.save("bluetooth", {"ble_pin": "184567"})
        self.assertEqual(values(reply), {"ble_pin": None})
        self.assertNotIn("warning", reply)
        sensors = await self.save("sensors", {"gps": False})
        self.assertEqual(values(sensors), {"gps": False, "gps_interval": 60})
        self.assertNotIn("secret sensor", str(sensors))

    async def test_persistent_region_write_and_clear_hide_scope_keys(self):
        changed = await self.save("scope", {"scope_name": "test-region"})
        self.assertEqual(values(changed), {"scope_name": "#test-region"})
        self.assertNotIn(self.radio.scope["scope_key"], str(changed))
        self.assertNotIn("warning", changed)
        cleared = await self.save("scope", {"scope_name": ""})
        self.assertEqual(values(cleared), {"scope_name": ""})

    async def test_newer_cli_shows_supported_controls_and_verifies_values(self):
        self.assertNotIn("display", [item["id"] for item in (await read_meshcore_editor(self.radio))["sections"]])
        self.radio.hardware["fw ver"] = 14
        self.radio.cli = {"ui.show_clock": "0", "ui.backlight_delay": "always on (-1)"}
        reply = await self.save("display", {"ui.show_clock": True})
        self.assertIn("set ui.show_clock 1", self.radio.cli_requests)
        self.assertEqual(values(reply), {"ui.show_clock": True, "ui.backlight_delay": -1})
        self.assertNotIn("warning", reply)
        self.assertNotIn("ui.max_partial", values(reply))

    async def test_wifi_password_has_write_acknowledgment_without_password_read(self):
        self.radio.hardware["fw ver"] = 14
        self.radio.cli = {"wifi.enabled": "0", "wifi.ssid": "(not set)", "wifi.pwd": "old-password"}
        reply = await self.save("wifi", {"wifi.ssid": "new network", "wifi.pwd": "new-password"})
        self.assertNotIn("get wifi.pwd", self.radio.cli_requests)
        self.assertEqual(self.radio.cli["wifi.pwd"], "new-password")
        self.assertEqual(values(reply), {"wifi.enabled": False, "wifi.ssid": "new network", "wifi.pwd": None})
        self.assertIn("accepted", reply["notice"])
        self.assertNotIn("warning", reply)
