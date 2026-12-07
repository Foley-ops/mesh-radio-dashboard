# SPDX-License-Identifier: GPL-3.0-only
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import support  # noqa: F401
import meshtastic_settings as settings
from meshtastic.protobuf import admin_pb2, localonly_pb2, mesh_pb2


class Radio:
    transport = "usb"
    address = "COM4"

    def __init__(self):
        local, modules = localonly_pb2.LocalConfig(), localonly_pb2.LocalModuleConfig()
        local.device.SetInParent()
        local.bluetooth.enabled = True
        local.bluetooth.fixed_pin = 123456
        local.network.wifi_ssid = "Home"
        local.network.wifi_psk = "original-Wi-Fi-secret"
        local.security.serial_enabled = True
        local.security.private_key = b"K" * 32
        local.security.public_key = b"P" * 32
        local.lora.use_preset = True
        local.lora.region = 1
        local.lora.tx_enabled = True
        modules.mqtt.username = "mqtt-user"
        modules.mqtt.password = "original-MQTT-secret"
        modules.telemetry.SetInParent()
        modules.remote_hardware.SetInParent()
        self.local = SimpleNamespace(localConfig=local, moduleConfig=modules, _sendAdmin=self.send)
        self.interface = SimpleNamespace(localNode=self.local,
                                         metadata=mesh_pb2.DeviceMetadata(firmware_version="2.7.26",
                                                                         hasWifi=True, hasBluetooth=True))
        self.owner = mesh_pb2.User(long_name="Original Node", short_name="Ab",
                                 is_licensed=True, is_unmessagable=True)
        self.sent = []
        self.reads = []
        self.fail_read = False
        self.fail_send = False
        self.adjust = lambda saved: None

    def read_admin(self, request, field):
        self.reads.append((request, field))
        if self.fail_read:
            return None
        if field == "get_owner_response":
            return self.owner
        is_config = field == "get_config_response"
        command = (settings.Admin.ConfigType.Name(request.get_config_request) if is_config
                   else settings.Admin.ModuleConfigType.Name(request.get_module_config_request))
        sections = settings.CONFIG_SECTIONS if is_config else settings.MODULE_SECTIONS
        section = next(section for section, (_, enum) in sections.items() if enum == command)
        admin = admin_pb2.AdminMessage()
        saved = self.local.localConfig if is_config else self.local.moduleConfig
        getattr(getattr(admin, field), section).CopyFrom(getattr(saved, section))
        return getattr(admin, field)

    def send(self, request, wantResponse):
        self.sent.append(request)
        variant = request.WhichOneof("payload_variant")
        if variant == "set_owner":
            self.owner.CopyFrom(request.set_owner)
        else:
            group = getattr(request, variant)
            section = group.WhichOneof("payload_variant")
            destination = self.local.localConfig if variant == "set_config" else self.local.moduleConfig
            saved = getattr(destination, section)
            saved.CopyFrom(getattr(group, section))
            self.adjust(saved)
        if self.fail_send:
            raise RuntimeError("Stopped responding after receiving the write.")


class MeshtasticSettingsTest(unittest.TestCase):
    def setUp(self):
        self.radio = Radio()

    def get(self, section):
        return settings.editable_settings(self.radio, section)

    def save(self, section, **changes):
        return settings.editable_settings(self.radio, section, self.get(section)["revision"], changes)

    def test_discovery_uses_reported_sections_and_module_bitmask(self):
        self.radio.interface.metadata.excluded_modules = mesh_pb2.ExcludedModules.MQTT_CONFIG
        result = settings.editable_settings(self.radio)
        sections = {section["id"] for section in result["sections"]}
        self.assertIn("owner", sections)
        self.assertIn("telemetry", sections)
        self.assertNotIn("mqtt", sections)
        self.assertNotIn("audio", sections)
        self.assertNotIn("sessionkey", sections)
        self.assertEqual([], self.radio.reads)
        with self.assertRaises(ValueError):
            self.get("mqtt")

    def test_hardware_and_transport_limit_fields(self):
        self.radio.interface.metadata.hasWifi = False
        self.radio.transport = "ble"
        self.assertNotIn("wifi_ssid", {field["id"] for field in self.get("network")["fields"]})
        fields = {field["id"]: field for field in self.get("bluetooth")["fields"]}
        self.assertEqual((True, None), (fields["fixed_pin"]["readonly"], fields["fixed_pin"]["value"]))
        with self.assertRaisesRegex(ValueError, "Use USB"):
            self.save("bluetooth", enabled=False)
        self.assertEqual([], self.radio.sent)

    def test_secrets_are_masked_and_other_changes_preserve_them(self):
        for section in ("network", "mqtt", "security", "bluetooth"):
            reply = self.get(section)
            self.assertFalse(any(field["secret"] and field["value"] is not None for field in reply["fields"]
                                 if "secret" in field))
            serialized = json.dumps(reply)
            for secret in ("original-Wi-Fi-secret", "original-MQTT-secret", "mqtt-user", "123456"):
                self.assertNotIn(secret, serialized)
        saved = self.save("network", wifi_ssid="New SSID", **{"ipv4_config.ip": 1234})
        network = self.radio.sent[-1].set_config.network
        self.assertEqual((network.wifi_ssid, network.ipv4_config.ip), ("New SSID", 1234))
        self.assertEqual(network.wifi_psk, "original-Wi-Fi-secret")
        self.assertIn("verified", saved["notice"])
        self.save("mqtt", password="another-MQTT-secret")
        self.assertEqual(self.radio.sent[-1].set_module_config.mqtt.password, "another-MQTT-secret")

    def test_masked_write_verification_and_placeholder_preservation(self):
        self.radio.local.localConfig.network.wifi_psk = "sekrit"
        with self.assertRaisesRegex(ValueError, "Enter a replacement"):
            self.save("network", wifi_ssid="The other SSID")
        self.radio.adjust = lambda saved: setattr(saved, "wifi_psk", "sekrit")
        with patch.object(settings, "sleep"):
            result = self.save("network", wifi_psk="another-password")
        self.assertNotIn("notice", result)
        self.assertIn("masks Wi-Fi password", result["warning"])
        self.assertNotIn("another-password", json.dumps(result))
        self.assertEqual(len(self.radio.sent), 1)

    def test_private_key_and_managed_mode_stay_unchanged_with_key_replacement(self):
        from base64 import b64encode

        key = b64encode(b"A" * 32).decode("ascii")
        result = self.save("security", admin_key=json.dumps([key]))
        sent = self.radio.sent[-1].set_config.security
        self.assertEqual(list(sent.admin_key), [b"A" * 32])
        self.assertEqual(sent.private_key, b"K" * 32)
        self.assertNotIn(key, json.dumps(result))
        with self.assertRaisesRegex(ValueError, "Managed mode"):
            self.save("security", is_managed=True)

    def test_owner_patch_keeps_license_short_name_and_message_preference(self):
        result = self.save("owner", long_name="  New Node  ")
        self.assertIn("verified", result["notice"])
        sent = self.radio.sent[-1].set_owner
        self.assertEqual((sent.long_name, sent.short_name), ("New Node", "Ab"))
        self.assertTrue(sent.is_licensed)
        self.assertTrue(sent.is_unmessagable)
        with self.assertRaisesRegex(ValueError, "UTF-8 bytes"):
            self.save("owner", short_name="🔧x")

    def test_revision_covers_unknown_values_and_is_bound_to_endpoint(self):
        revision = self.get("lora")["revision"]
        self.radio.local.localConfig.lora.hop_limit = 4
        with self.assertRaisesRegex(ValueError, "settings changed"):
            settings.editable_settings(self.radio, "lora", revision, {"ignore_mqtt": True})
        revision = self.get("lora")["revision"]
        self.radio.address = "COM5"
        with self.assertRaisesRegex(ValueError, "settings changed"):
            settings.editable_settings(self.radio, "lora", revision, {"ignore_mqtt": True})
        with self.assertRaises(ValueError):
            self.save("lora", hop_limit=5)
        self.assertEqual([], self.radio.sent)

    def test_custom_lora_validates_interdependent_fields(self):
        with self.assertRaises(ValueError):
            self.save("lora", use_preset=False)
        self.save("lora", use_preset=False, bandwidth=125, coding_rate=5, spread_factor=7)
        self.assertEqual(self.radio.sent[-1].set_config.lora.region, 1)
        self.assertTrue(self.radio.sent[-1].set_config.lora.tx_enabled)

    def test_radio_adjustment_reports_actual_fields_without_retrying_write(self):
        self.radio.adjust = lambda saved: setattr(saved, "device_update_interval", 30)
        with patch.object(settings, "sleep"):
            result = self.save("telemetry", device_update_interval=15)
        self.assertIn("device update interval", result["warning"].lower())
        fields = {field["id"]: field["value"] for field in result["fields"]}
        self.assertEqual(fields["device_update_interval"], 30)
        self.assertEqual(1, len(self.radio.sent))

    def test_reconnect_verifies_pending_write_without_sending_again(self):
        self.radio.fail_send = True
        with self.assertRaises(settings.EditableSettingsReadError) as raised:
            self.save("telemetry", device_update_interval=15)
        pending = raised.exception.pending
        self.radio.fail_read = True
        result = settings.finish_editable_settings(self.radio, pending, from_handshake=True)
        self.assertIn("verified", result["notice"])
        self.assertEqual(1, len(self.radio.sent))


if __name__ == "__main__":
    unittest.main()
