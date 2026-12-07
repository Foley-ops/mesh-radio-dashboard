# SPDX-License-Identifier: GPL-3.0-only
import json
import re
import shutil
import subprocess
import unittest

from support import ROOT

PAGE = (ROOT / "index.html").read_text("utf-8")


class PageTest(unittest.TestCase):
    def test_every_api_call_sends_the_access_key(self):
        # Only the sign-in request and the street map check may skip api(), which adds X-Mesh-Token to every request.
        self.assertEqual(re.findall(r"fetch\(([^,)]*)", PAGE), ["'/api/sign-in'", "path", "streetTileProbe"])
        self.assertIn("const headers={'X-Mesh-Token':localStorage.getItem(tokenKey)||''};", PAGE)
        self.assertIn("fetch(path,body?{method:'POST',headers,body:JSON.stringify(body)}:{headers})", PAGE)

    def test_page_keeps_sign_in_and_new_header(self):
        for element in ('id="authPanel"', 'id="consoleHead"', 'id="helpDialog"', 'id="channelManager"',
                        'data-platform="@@PLATFORM@@"'):
            self.assertIn(element, PAGE)
        self.assertNotRegex(PAGE, r"(?m)^(<<<<<<<|=======|>>>>>>>)")

    def test_windows_wording_only_in_windows_help(self):
        for line in PAGE.splitlines():
            if re.search(r"Device Manager|in Windows|MAC address or COM port", line):
                self.assertIn('data-os="windows"', line)
        for system in ("windows", "macos", "linux"):
            self.assertIn(f'<li data-os="{system}">', PAGE)
            self.assertIn(f"html:not([data-platform={system}]) [data-os={system}]", PAGE)

    def test_ids_do_not_need_a_secure_page(self):
        # Browsers offer crypto.randomUUID only on https and localhost pages. Docker can serve this page to other
        # computers over plain http, where calling it would stop the page from starting.
        helper = re.search(r"(?ms)^function randomId\(\)\{.*?^\}", PAGE)
        self.assertIsNotNone(helper, "randomId() is missing")
        self.assertIn("typeof crypto.randomUUID==='function'", helper.group())
        self.assertIn("crypto.getRandomValues(new Uint8Array(16))", helper.group())
        self.assertNotIn("randomUUID", PAGE.replace(helper.group(), ""))
        self.assertIn("client=randomId();", PAGE)
        self.assertEqual(PAGE.count("randomId()"), 4)  # The helper and its three uses.

    def test_status_polls_wait_for_the_access_key(self):
        # The page asks every radio's status every 5 s. Without the key the dashboard would log each refusal.
        poll = re.search(r"(?ms)^async function refreshRadioStatuses\(\)\{.*?^\}", PAGE)
        self.assertIsNotNone(poll, "refreshRadioStatuses() is missing")
        self.assertIn("!$('authPanel').hidden)return;", poll.group())

    def test_page_confirms_the_new_writes_it_offers(self):
        # The bridge refuses these writes without confirm, so a page that drops it breaks the feature.
        for action in ("import_meshcore_contact", "send_advert"):
            with self.subTest(action=action):
                call = re.search(r"api\('/api/action',\{action:'" + action + r"'.*?\},id\)", PAGE)
                self.assertIsNotNone(call)
                self.assertIn("confirm:true", call.group())
        # LoRa settings use the same request text, so look inside the device settings function only.
        editor = re.search(r"(?ms)^async function runMeshtasticDeviceSettings\(.*?^\}", PAGE)
        self.assertIsNotNone(editor, "runMeshtasticDeviceSettings() is missing")
        choose = "const action=writing?'set_meshtastic_device_config':'get_meshtastic_device_config';"
        self.assertIn(choose, editor.group())
        self.assertIn("{action,args,confirm:writing,background}", editor.group())

    def test_channels_has_one_read_and_import_button(self):
        # "Read All" ran the same channel scan as "Read & import channels", which the hints and guides name.
        self.assertNotIn("readAllChannelSlots", PAGE)
        self.assertNotIn(">Read All<", PAGE)
        self.assertEqual(PAGE.count("chatRequest('scan_channel_library',{},"), 1)
        self.assertIn("$('scanChannelLibrary').onclick=()=>runChannelLibrary(", PAGE)
        for guide in ("README.md", "USER-GUIDE.md"):
            with self.subTest(guide=guide):
                text = (ROOT / guide).read_text("utf-8")
                self.assertNotIn("Read All", text)
                self.assertIn("**Read & import channels**", text)

    def test_advert_help_points_to_radio_actions_and_operator_mode(self):
        # Messages has no Send advert button. It is under Radio actions and in each Operator Mode pane.
        advert_help = page_code(r"<p>To announce a MeshCore radio.*?</p>")
        self.assertIn("open <strong>Radio actions</strong>, and click <strong>Send advert</strong> under "
                      "<strong>Advertise this node</strong>", advert_help)
        self.assertIn("<strong>Relay through repeaters</strong>", advert_help)
        self.assertIn("In <strong>Operator Mode</strong>, click <strong>Send advert</strong> below that radio’s message box",
                      advert_help)
        self.assertNotIn("below its message box", advert_help)
        # The help names the labels these controls really have.
        for label in ('<h3 id="advertActionHeading" data-metric-help="advertise">Advertise this node</h3>', "> Relay through repeaters</label>",
                      '<button id="sendRadioAdvert" type="submit" class="primary">Send advert</button>',
                      '<button type="button" data-action="advert" hidden>Send advert</button>',
                      '<option value="nearby">Nearby only (zero hop)</option>',
                      '<option value="flood">Via repeaters (flood)</option>'):
            self.assertIn(label, PAGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_reply_uses_each_firmwares_mention(self):
        # MeshCore reads @[name] as a mention. Meshtastic has no mention syntax and would show the brackets,
        # so Reply there inserts the plain @Name people type by hand.
        code = "\n".join([
            function("insertReplyMention"), page_code(r"(?m)^const foldMessageText=.*$"), function("mentionMatcher"),
            """const results=[],mc=name=>[true,name],mt=name=>[false,name];
            for(const replies of [[mc('Ann')],[mt('Ann')],[mt('Ann'),mt('Bob')],[mc('Ann'),mc('Bob')],[mt('Ann Lee')],
              [mc('Ann'),mt('Bob')],[mt('Ann'),mc('Bob')],[mt('Ann'),mt('Ann')]]){
              const draft={value:'hi',dataset:{},focus(){}};
              const messageDraft={replace(text){draft.value=text;return true;}};
              for(const [core,name] of replies)insertReplyMention(draft,messageDraft,name,core);
              results.push(draft.value);
            }
            // Mentions of me still finds both forms.
            const mine=mentionMatcher([{profile:{label:'Ann Lee'},history:{}}]);
            console.log(JSON.stringify({results,found:['@Ann Lee hi','@[Ann Lee] hi','@Ann hi'].map(mine)}));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            # Replying to someone else swaps the earlier mention instead of adding a second one.
            "results": ["@[Ann] hi", "@Ann hi", "@Bob hi", "@[Bob] hi", "@Ann Lee hi", "@Bob hi", "@[Bob] hi", "@Ann hi"],
            "found": [True, True, False],
        })
        # Messages and Operator Mode both pass the radio's firmware.
        self.assertEqual(PAGE.count("insertReplyMention("), 3)
        self.assertIn("const reply=name=>insertReplyMention($('draft'),chatMessageDraft,name,meshcoreMode());", PAGE)
        self.assertIn("insertReplyMention(pane.draft,pane.messageDraft,name,id.startsWith('meshcore:'));",
                      function("updateOperatorHistory"))


def page_code(pattern):
    found = re.search(pattern, PAGE)
    if found is None:
        raise AssertionError(f"Not found in the page: {pattern}")
    return found.group()


def function(name):
    return page_code(r"(?ms)^(?:async )?function " + name + r"\(.*?^\}")


class NodeMapPageTest(unittest.TestCase):
    def test_the_map_reads_without_transmitting(self):
        call = page_code(r"api\('/api/action',\{action:'node_map'[^}]*\},id\)")
        self.assertEqual(call, "api('/api/action',{action:'node_map',background:true},id)")
        # MeshCore's node scan broadcasts. Only the list's Scan for nodes button starts it, after the user confirms.
        self.assertEqual(PAGE.count("'scan_nodes'"), 1)
        handler = page_code(r"(?ms)^\$\('scanNodes'\)\.onclick=async\(\)=>\{.*?^\};")
        self.assertIn("api('/api/action',{action:'scan_nodes',confirm:core},id)", handler)
        # The question comes before any scan state, so Cancel changes nothing on screen.
        ask = handler.find("if(core&&!window.confirm(")
        self.assertNotEqual(ask, -1, "The MeshCore scan does not ask first")
        self.assertLess(ask, handler.index("nearbyScans.set(id,scan);"))
        # The list's help and the Help dialog say the MeshCore scan sends.
        self.assertIn("'Send a discovery request", function("renderNearbyNodes"))
        self.assertIn("On MeshCore, the scan sends a discovery request that nearby nodes answer", PAGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_a_meshcore_scan_asks_before_transmitting(self):
        code = "\n".join([
            """const elements={},log=[];
            const $=id=>elements[id]??={hidden:true};
            let activeRadio='',core=false,answer=false;
            const selected='Nearby nodes',nearbyScans=new Map(),nodeMaps=new Map(),radioConnections=new Map();
            const meshcoreMode=()=>core,radioName=(id=activeRadio)=>'Radio '+id;
            const renderNearbyNodes=()=>log.push('render'),status=async()=>{};
            const window={confirm:text=>{log.push(['confirm',text]);return answer;}};
            const api=async(path,body,id)=>{
              log.push(['api',path,body,id]);
              return {event:'nearby_nodes',data:{nodes:[]}};
            };""",
            page_code(r"(?ms)^\$\('scanNodes'\)\.onclick=async\(\)=>\{.*?^\};"),
            """(async()=>{
              const results={};
              const cases=[['cancelled',true,false],['accepted',true,true],['meshtastic',false,false]];
              for(const [name,meshcore,ok] of cases){
                log.length=0;activeRadio=name;core=meshcore;answer=ok;
                await $('scanNodes').onclick();
                const scan=nearbyScans.get(name);
                results[name]={log:[...log],scan:scan?{...scan,scannedAt:scan.scannedAt instanceof Date}:null};
              }
              console.log(JSON.stringify(results));
            })();""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        question = ("Scan for nodes from Radio {}?\n\n"
                    "The radio sends a discovery request, and nodes in direct range reply.")
        scan = {"action": "scan_nodes"}
        self.assertEqual(json.loads(result.stdout), {
            # Cancel sends nothing and sets no scan state.
            "cancelled": {"log": [["confirm", question.format("cancelled")]], "scan": None},
            "accepted": {
                "log": [["confirm", question.format("accepted")], "render",
                        ["api", "/api/action", {**scan, "confirm": True}, "accepted"], "render"],
                "scan": {"running": False, "error": "", "nodes": [], "scannedAt": True},
            },
            # Meshtastic only reads the radio's node list, so it does not ask.
            "meshtastic": {
                "log": ["render", ["api", "/api/action", {**scan, "confirm": False}, "meshtastic"], "render"],
                "scan": {"running": False, "error": "", "nodes": [], "scannedAt": True},
            },
        })

    def test_the_map_library_comes_from_the_dashboard(self):
        self.assertEqual(re.findall(r'<script src="([^"]*)"', PAGE), ["/vendor/leaflet/leaflet.js"])
        self.assertEqual(re.findall(r'<link [^>]*href="([^"]*)"', PAGE), ["/vendor/leaflet/leaflet.css"])
        for host in ("unpkg", "jsdelivr", "cdnjs", "googleapis"):
            self.assertNotIn(host, PAGE)
        # Without the library the rest of the page still works, and the map says what is wrong.
        self.assertIn("if(typeof L==='undefined'){", function("showNodeMap"))

    def test_street_tiles_follow_the_openstreetmap_tile_policy(self):
        self.assertIn("const streetTileUrl='https://tile.openstreetmap.org/{z}/{x}/{y}.png';", PAGE)
        self.assertIn("const tileReferrer='strict-origin-when-cross-origin';", PAGE)
        self.assertIn("L.tileLayer(streetTileUrl,{maxZoom:19,referrerPolicy:tileReferrer,attribution:streetAttribution})",
                      PAGE)
        self.assertIn('href="https://www.openstreetmap.org/copyright"', page_code(r"(?m)^const streetAttribution=.*$"))

    def test_the_tile_check_carries_no_key(self):
        self.assertIn("const streetTileProbe='https://tile.openstreetmap.org/0/0/0.png';", PAGE)
        probe = page_code(r"fetch\(streetTileProbe,\{[^}]*\}\)")
        self.assertIn("credentials:'omit'", probe)
        self.assertNotIn("headers", probe)

    def test_node_names_never_become_html(self):
        # Names come from other people's radios. Leaflet reads a string as HTML, so popups are built from elements.
        self.assertEqual(PAGE.count("innerHTML"), 1)  # As before the map.
        popups = re.findall(r"\.bindPopup\(([^\n]*?)\)\.addTo", PAGE)
        self.assertEqual(popups, ["()=>nodeMapPopup(node,core,own)", "()=>ownMapPopup(data.self)"])
        for name in ("nodeMapPopup", "ownMapPopup"):
            self.assertNotRegex(function(name), r"innerHTML|insertAdjacentHTML|outerHTML")
        for method in ("bindTooltip", "setContent", "setPopupContent", "insertAdjacentHTML", "outerHTML"):
            self.assertNotIn(method, PAGE)
        icons = re.findall(r"L\.divIcon\(\{([^}]*)\}\)", PAGE)
        # Ring labels and hop numbers are elements filled with textContent.
        self.assertEqual([re.findall(r"\bhtml:(\w+)", options) for options in icons], [[], ["label"], ["number"]])
        self.assertIn("number.textContent=index+1;", function("drawNodeTrace"))
        self.assertIn("name.textContent=hop.label;", function("renderNodeTracePanel"))

    def test_map_view_rules(self):
        draw = function("drawNodeMap")
        # Nodes heard over the radio set the rings and first view; far-off MQTT nodes would zoom it out.
        self.assertIn("const local=data.nodes.filter(node=>!node.via_mqtt),basis=local.length?local:data.nodes;", draw)
        self.assertIn("const rings=own?mapRings(own,basis):[];", draw)
        # Markers, circles and the first view use place(), which keeps neighbours across 180° beside this radio.
        self.assertIn("place=node=>L.latLng(node.lat,node.lon+360*Math.round((ref-node.lon)/360));", draw)
        self.assertNotIn("[node.lat,node.lon]", draw)
        # Keyboard users reach the popup's Details button at once.
        self.assertIn("nodeMap.on('popupopen',", function("createNodeMap"))
        # A finished list scan redraws only the list, so it can't close a popup in Map view.
        self.assertIn("if(id===activeRadio&&selected==='Nearby nodes'&&$('nearbyMapPanel').hidden)renderNearbyNodes();",
                      page_code(r"(?ms)^\$\('scanNodes'\)\.onclick=async\(\)=>\{.*?^\};"))

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_list_and_map_share_node_labels_and_map_helpers_work(self):
        for line in ("const role=nearbyRole(node,core);", "nearbyPath(node);",
                     "heard.textContent=nearbyHeard(node);"):
            self.assertIn(line, function("buildNearbyRows"))
        code = "\n".join([
            page_code(r"(?m)^const earliestRadioTime=.*$"), page_code(r"(?m)^const ringSteps=.*$"),
            page_code(r"(?ms)^const nearbyRole=.*?;$"), page_code(r"(?ms)^const nearbyPath=.*?;$"),
            page_code(r"(?ms)^const nearbyHeard=.*?;$"), function("nodeMapKind"), function("mapDistance"),
            function("mapRings"),
            """const own={distanceTo:([lat])=>lat*1000};
            const nodes=count=>Array.from({length:count},(_,index)=>({lat:index+1}));
            console.log(JSON.stringify({
              roles:[[{role:'ROUTER_LATE'},false],[{role:null},false],[{role:'Repeater'},true],[{},true]]
                .map(([node,core])=>nearbyRole(node,core)??null),
              paths:[{via_mqtt:true,hops:0},{hops:0},{hops:1},{hops:3},{hops:null},{hops:1.5}].map(nearbyPath),
              heard:[nearbyHeard({last_heard:null}),nearbyHeard({last_heard:100}),
                nearbyHeard({last_heard:1700000000})===new Date(1700000000000).toLocaleString()],
              kinds:[[{role:'Room server'},true],[{role:'Companion'},true],[{},false],[{role:'CLIENT_MUTE'},false],
                [{role:'ROUTER_LATE'},false],[{role:'TAK_TRACKER'},false],[{role:'TAK'},false]]
                .map(([node,core])=>nodeMapKind(node,core)),
              distances:[0.4,999.6,1000,2918,12345].map(mapDistance),
              rings:[mapRings(own,nodes(10)),mapRings(own,[]),mapRings(own,nodes(1)).at(-1),mapRings(own,[{lat:9e6}]),
                mapRings(own,[{lat:1},{lat:30}]),mapRings(own,[...nodes(19),{lat:5000}])]
            }));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            "roles": ["router late", None, "Repeater", None],
            "paths": ["Via MQTT", "Direct · 0 hops", "Relayed · 1 hop", "Relayed · 3 hops", "Unknown", "Unknown"],
            "heard": ["Unknown", "Unknown", True],
            "kinds": ["room", "client", "client", "client", "repeater", "sensor", "other"],
            "distances": ["0 m", "1000 m", "1 km", "2.9 km", "12 km"],
            # A few nodes are all inside the rings; one far node in twenty does not stretch them.
            "rings": [[5, 10, 15, 20], [0.5, 1, 1.5, 2], 2, [1000, 2000, 3000, 4000], [10, 20, 30, 40], [5, 10, 15, 20]],
        })


class RemoteStatusPageTest(unittest.TestCase):
    def test_every_status_field_has_a_label(self):
        from meshcore.parsing import parse_status
        labels = page_code(r"(?ms)^const responseLabels=.*?^const responseDates=")
        for key in parse_status(bytes(56), pubkey_prefix="00"):
            with self.subTest(key=key):
                self.assertRegex(labels, r"(?<![\w])" + key + ":'")
        summaries = function("renderRadioResponse")
        self.assertIn("status_response:'Status received from the node.'", summaries)
        self.assertIn("'Telemetry received from the node.'", summaries)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_only_a_remote_reply_says_the_node_sent_it(self):
        # Reading this radio's own telemetry returns the same event as a remote node's reply.
        code = "\n".join([function("renderRadioResponse"), """
            const element=()=>({textContent:'',className:'',hidden:false,open:false,replaceChildren(){},append(){}});
            const elements={},$=id=>elements[id]??=element(),radioResponses=new Map();
            function setIndicator(){}
            let activeRadio='meshcore:usb:COM4';
            console.log(JSON.stringify([['get_self_telemetry','telemetry_response'],['req_telemetry_sync','telemetry_response'],
              ['req_status_sync','status_response']].map(([action,event])=>{
                radioResponses.set(activeRadio,{action,command:action,radio:'Radio',result:{event,data:{}}});
                renderRadioResponse();
                return $('responseStatus').textContent;
              })));"""])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), ["Telemetry read from this radio.", "Telemetry received from the node.",
                                                     "Status received from the node."])

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_status_times_read_as_durations(self):
        code = "\n".join([
            page_code(r"(?ms)^const units=.*?^function responseValue\(.*?^\}"), function("overviewUptime"),
            """console.log(JSON.stringify({
              times:[['uptime',273600],['airtime',125],['rx_airtime',59],['uptime',0]]
                .map(([key,value])=>responseValue(key,value)),
              battery:responseValue('bat',3900)===responseNumbers.format(3900)+' mV',
              own:responseValue('uptime_secs',90)
            }));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        # The radio's own statistics keep their seconds.
        self.assertEqual(json.loads(result.stdout), {"times": ["3d 4h", "2m", "59s", "0s"], "battery": True,
                                                     "own": "90 s"})


class ExternalPowerPageTest(unittest.TestCase):
    def test_readings_say_external_power_instead_of_a_charge(self):
        self.assertIn("const batterySource=charge.external?'External power':", function("renderTelemetry"))
        readings = function("renderRadioReadings")
        self.assertIn("const entries=id==='get_bat'&&charge.external?[['power_source','External power'],", readings)
        self.assertIn("...Object.entries(values).filter(([key,value])=>key==='level'&&Number.isFinite(value))]"
                      ":Object.entries(values);", readings)
        # Radio Operations and Operator Mode show the power source instead of a dash or "Battery External power".
        readouts = function("operationsReadouts")
        self.assertIn("const formatted=external?'External power':tone==='neutral'?'—':", readouts)
        self.assertIn("if(external&&Number.isFinite(battery.level)&&battery.level>0){", readouts)
        self.assertIn("setIndicator(badge,label==='Battery'&&snapshot.battery.external?value:labels[label]+' '+value,tone);",
                      function("updateOperatorReadings"))

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_radio_operations_shows_external_power_and_the_voltage(self):
        code = "\n".join([
            page_code(r"(?ms)^const operationsReadingStatus=\{.*?^\};"), function("appendOperationsReading"),
            function("operationsReadouts"),
            """const element=tag=>({tag,textContent:'',className:'',dataset:{},children:[],
              append(...items){this.children.push(...items)},
              replaceChildren(...items){this.textContent='';this.children=items},
              get firstElementChild(){return this.children[0]},get lastElementChild(){return this.children.at(-1)},
              insertBefore(item,next){this.children.splice(next?this.children.indexOf(next):this.children.length,0,item)}});
            const setMetricHelp=(label,key,name)=>{label.textContent=name;};
            const document={createElement:element},elements={},$=id=>elements[id]??=element('div');
            const text=node=>typeof node==='string'?node:node.textContent+node.children.map(text).join('');
            function setIndicator(target,label){target.textContent=label;}
            const radioName=()=>'Desk',operationsTelemetry={},bluetoothSignals=new Map(),overviewByRadio=new Map();
            const overviewLoRaReadings=()=>[['Last LoRa RSSI',null,' dBm','neutral'],['Channel use',null,'%','neutral'],
              ['Last LoRa SNR',null,' dB','neutral']];
            const formatOverviewReading=(value,unit)=>value+unit;
            const activeRadio='meshtastic:usb:COM5';
            const battery=(battery)=>{
              overviewByRadio.set(activeRadio,{data:{},battery});
              operationsReadouts();
              const shown=$('operationsReadouts').children[0].children;
              return [shown[0].textContent,text(shown[1])];
            };
            console.log(JSON.stringify([battery({external:true,level:4200,tone:'neutral',samples:[]}),
              battery({percent:80,level:3950,tone:'good',samples:[]})]));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), [["Battery", "External power 4.20 V"], ["Battery", "80% Normal"]])

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_external_power_skips_the_voltage_estimate(self):
        code = "\n".join([
            page_code(r"(?m)^const responseNumbers=.*$"), function("isBatteryVoltage"), function("capacityTone"),
            function("batteryReading"), function("storageFreePercent"), function("readingTone"),
            function("channelUseTone"), function("overviewLoRaReadings"), function("formatOverviewReading"),
            function("overviewUptime"), function("overviewMetrics"),
            """const read=data=>batteryReading({get_bat:{event:'battery_info',data}});
            const external=read({level:4100,reported_battery_percent:null,external_power:true});
            const reported=read({level:3950,reported_battery_percent:80});
            console.log(JSON.stringify({
              external,
              reported,
              meshcore:read({level:3900}),
              overview:overviewMetrics({data:{},battery:external},false),
              overviewOnBattery:overviewMetrics({data:{},battery:reported},false)
            }));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        # A charging battery's voltage would read as about 90%, so the estimate is skipped on external power.
        self.assertEqual(json.loads(result.stdout), {
            "external": {"percent": None, "level": 4100, "external": True, "tone": "neutral", "samples": []},
            "reported": {"percent": 80, "level": 3950, "tone": "good", "samples": []},
            "meshcore": {"percent": 75, "level": 3900, "estimated": True, "tone": "good", "samples": [3900]},
            # The Battery label puts it in the battery column of Radio Operations and in Operator Mode.
            "overview": [["Battery", "External power", "neutral"], ["Voltage", "4.10 V", "neutral"]],
            "overviewOnBattery": [["Battery", "80%", "good"], ["Voltage", "3.95 V", "neutral"]],
        })


if __name__ == "__main__":
    unittest.main()
