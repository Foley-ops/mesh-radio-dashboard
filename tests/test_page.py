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

    def test_switching_radios_keeps_the_open_tab(self):
        # The tab bar is rebuilt from the new radio's catalog, then the open tab stays if that bar still has it.
        # It uses the same check as leaving Operator Mode, instead of a fixed list of four tabs.
        switch = function("selectRadio")
        self.assertNotIn("['Operator Mode','Nearby nodes','Channels','Settings']", switch)
        self.assertIn("tab(selected==='Operator Mode'||[...$('tabs').children].some(button=>button.textContent===selected)"
                      "?selected:'Overview');", switch)

    def test_channels_has_one_read_and_import_button(self):
        # "Read All" did the same as "Read & import channels", which the README and the empty-slot hint name.
        self.assertNotIn("readAllChannelSlots", PAGE)
        self.assertNotIn(">Read All<", PAGE)
        self.assertEqual(PAGE.count("chatRequest('scan_channel_library'"), 1)
        self.assertIn("$('scanChannelLibrary').onclick=()=>runChannelLibrary(", PAGE)

    def test_advert_help_points_to_operator_mode(self):
        # The Send advert button is only in Operator Mode panes, so the help says where to find it.
        # Radio actions has the same broadcast for anyone not using Operator Mode.
        advert_help = page_code(r"<p>To announce a MeshCore radio.*?</p>")
        self.assertIn("<strong>Operator Mode</strong>", advert_help)
        self.assertIn("<strong>Broadcast node announcement</strong> under <strong>Radio actions</strong>", advert_help)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_reply_uses_each_firmwares_mention(self):
        # MeshCore reads @[name] as a mention. Meshtastic has no mention syntax and would show the brackets,
        # so Reply there inserts the plain @Name people type by hand.
        code = "\n".join([
            function("insertReplyMention"),
            """const results=[];
            for(const [core,names] of [[true,['Ann']],[false,['Ann']],[false,['Ann','Bob']],[true,['Ann','Bob']]]){
              const draft={value:'hi',dataset:{},focus(){}};
              const messageDraft={replace(text){draft.value=text;return true;}};
              for(const name of names)insertReplyMention(draft,messageDraft,name,core);
              results.push(draft.value);
            }
            console.log(JSON.stringify(results));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        # Replying to someone else swaps the earlier mention instead of adding a second one.
        self.assertEqual(json.loads(result.stdout), ["@[Ann] hi", "@Ann hi", "@Bob hi", "@[Bob] hi"])
        # Messages and Operator Mode both pass the radio's firmware.
        self.assertIn("const reply=name=>insertReplyMention($('draft'),chatMessageDraft,name,meshcoreMode());", PAGE)
        self.assertIn("insertReplyMention(pane.draft,pane.messageDraft,name,id.startsWith('meshcore:'));", PAGE)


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
            const selected='Nearby nodes',nearbyScans=new Map(),radioConnections=new Map();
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
        self.assertEqual(len(icons), 2)
        # Marker icons have no content; the ring label is an element filled with textContent.
        self.assertEqual([re.findall(r"\bhtml:(\w+)", options) for options in icons], [[], ["label"]])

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
    def test_list_text_is_unchanged_and_map_helpers_work(self):
        # The list and the map share the role, path and last-heard text. These are the list's texts from before the map.
        for line in ("const role=nearbyRole(node,core);", "path.textContent=nearbyPath(node);",
                     "row.insertCell().textContent=nearbyHeard(node);"):
            self.assertIn(line, function("renderNearbyNodes"))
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
        self.assertIn("telemetry_response:'Telemetry received from the node.'", summaries)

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


class ReadableNamesPageTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_overview_shows_plain_names_units_and_durations(self):
        code = "\n".join([
            page_code(r"(?m)^const pretty=.*$"),
            page_code(r"(?ms)^const units=.*?^function responseValue\(.*?^\}"), function("overviewUptime"),
            function("fieldLabel"), page_code(r"(?m)^const overviewDurations=.*$"), function("overviewReading"),
            function("overviewMetrics"),
            """console.log(JSON.stringify({
              labels:['fw ver','max_channels','tx_air_secs','recv','hopsAway','someNewField','new_field'].map(fieldLabel),
              durations:[['uptime_secs',93784],['tx_air_secs',12],['rx_air_secs',0]]
                .map(([key,value])=>overviewReading(key,value,true)),
              meshtasticPower:overviewReading('tx_power',0,false),
              meshcorePower:overviewReading('tx_power',0,true)===responseNumbers.format(0)+' dBm',
              regions:[overviewReading('region','EU_868',false),overviewReading('region','UNSET',false)],
              percents:[['channel_utilization',13.586667,13.59],['tx_air_utilization',0.028027777,0.03],['battery_percent',85,85],
                ['tx_air_utilization',0.005,0.01],['tx_air_utilization',0,0]]
                .map(([key,value,shown])=>responseValue(key,value)===shown.toLocaleString()+'%'),
              tiny:[responseValue('airUtilTx',0.0041667),
                overviewMetrics({data:{get_stats_radio:{data:{channel_utilization:0.0017}},
                  get_stats_core:{data:{tx_air_utilization:0.0049}}},battery:{}},false).map(([,shown])=>shown)]
                .flat().map(shown=>shown==='<'+(0.01).toLocaleString()+'%'),
              degrees:responseValue('adv_lat',40.5)===responseNumbers.format(40.5)+'\u00b0'
            }));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            "labels": ["Protocol version", "Channel slots", "Time transmitting", "Packets received", "Recorded hop count",
                       "Some new field", "New field"],
            "durations": ["1d 2h", "12s", "0s"],
            # Meshtastic uses 0 for the region's default power. MeshCore's 0 dBm is a real setting.
            "meshtasticPower": "Automatic", "meshcorePower": True,
            "regions": ["EU 868", "Not set"],
            # Meshtastic reports up to seven decimals; two keep small values readable.
            "percents": [True, True, True, True, True],
            # A value above zero never rounds down to 0%.
            "tiny": [True, True, True],
            "degrees": True,
        })

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_overview_tiles_never_round_a_reading_down_to_zero(self):
        code = "\n".join([
            page_code(r"(?m)^const responseNumbers=.*$"), function("percentText"),
            page_code(r"(?m)^const readingHealth=.*$"), function("addTelemetryTile"),
            """const element=()=>({textContent:'',children:[],dataset:{},style:{setProperty(){}},classList:{toggle(){}},
              setAttribute(){},append(...children){this.children.push(...children)}});
            const document={createElement:element},tiles=[],target={append(tile){tiles.push(tile)}};
            const values=[[0.0017,'<'+(0.01).toLocaleString()],[0.0049,'<'+(0.01).toLocaleString()],[0.005,(0.01).toLocaleString()],
              [0,(0).toLocaleString()],[13.586667,(13.59).toLocaleString()],[85,(85).toLocaleString()]];
            for(const [value] of values)addTelemetryTile(target,{title:'Transmit airtime',value,unit:'%',fill:value});
            console.log(JSON.stringify(tiles.map((tile,index)=>{
              const number=tile.children[1];
              return number.textContent===values[index][1]&&number.children[0].textContent==='%';
            })));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), [True] * 6)

    def test_a_radio_without_a_position_shows_dashes(self):
        # MeshCore reports 0, 0 when no position is set. One zero alone is a real place on the equator or meridian.
        readings = function("renderRadioReadings")
        self.assertIn("const noPosition=values.adv_lat===0&&values.adv_lon===0;", readings)
        self.assertIn("const shown=noPosition&&(key==='adv_lat'||key==='adv_lon')?null:value;", readings)
        self.assertIn("overviewReading(key,shown,meshcore)", readings)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_command_fields_use_plain_names_and_mark_only_optional_values(self):
        code = "\n".join([
            page_code(r"(?m)^const pretty=.*$"), function("parameterType"), page_code(r"(?ms)^const parameterLabels=.*?\};"),
            function("form"),
            """const shown=[],elements={command:{},fields:{replaceChildren(){shown.length=0},append(label){shown.push(label)}}};
            const $=id=>elements[id];
            const document={createElement:tag=>({tag,textContent:'',append(child){this.input=child}})};
            const commands=[
              {id:'send_advert',params:[{name:'flood',type:"<class 'bool'>",default:false,required:false}]},
              {id:'set_tx_power',params:[{name:'val',type:"<class 'int'>",required:true}]},
              {id:'set_custom_var',params:[{name:'key',type:"<class 'str'>",required:true},
                {name:'value',type:"<class 'str'>",required:true}]},
              {id:'get_contacts',params:[{name:'lastmod',type:"<class 'int'>",default:0,required:false},
                {name:'timeout',type:"<class 'float'>",default:null,required:false},
                {name:'path_hash',type:'',default:true,required:false}]},
              {id:'remove_contact',params:[{name:'key',type:"<class 'str'>",required:true}]}];
            const labels={};
            for(const command of commands){
              elements.command.value=command.id;form();
              labels[command.id]=shown.map(label=>[label.textContent,label.input.type||'text']);
            }
            console.log(JSON.stringify(labels));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            # A checkbox can always be left unticked, so it has no "(optional)" note.
            "send_advert": [["Via repeaters (flood)", "checkbox"]],
            "set_tx_power": [["Transmit power (dBm)", "number"]],
            # A name for one command comes before the shared one.
            "set_custom_var": [["Variable name", "text"], ["Value", "text"]],
            "get_contacts": [["Changed since, in Unix seconds (optional)", "number"],
                             ["Timeout in seconds (optional)", "number"], ["Path hash", "checkbox"]],
            "remove_contact": [["Contact public key", "text"]],
        })

    def test_counts_use_the_singular_for_one(self):
        for phrase in ("(count===1?' message.':' messages.')", "(count===1?' message':' messages')+' before the inbox read",
                       "(unread===1?' slot is':' slots are')", "(channelCount===1?' channel and ':' channels and ')",
                       "(contactCount===1?' contact.':' contacts.')", "(count===1?' channel imported.':' channels imported.')"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, PAGE)


class ExternalPowerPageTest(unittest.TestCase):
    def test_readings_say_external_power_instead_of_a_charge(self):
        self.assertIn("const batterySource=charge.external?'External power':", function("renderTelemetry"))
        readings = function("renderRadioReadings")
        self.assertIn("const entries=id==='get_bat'&&charge.external?[['power_source','External power'],", readings)
        self.assertIn("...Object.entries(values).filter(([key,value])=>key==='level'&&Number.isFinite(value))]"
                      ":Object.entries(values);", readings)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_external_power_skips_the_voltage_estimate(self):
        code = "\n".join([
            page_code(r"(?m)^const responseNumbers=.*$"), function("isBatteryVoltage"), function("capacityTone"),
            function("batteryReading"), function("overviewMetrics"),
            """const read=data=>batteryReading({get_bat:{event:'battery_info',data}});
            const external=read({level:4100,reported_battery_percent:null,external_power:true});
            console.log(JSON.stringify({
              external,
              reported:read({level:3950,reported_battery_percent:80}),
              meshcore:read({level:3900}),
              overview:overviewMetrics({data:{},battery:external},false)
            }));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        # A charging battery's voltage would read as about 90%, so the estimate is skipped on external power.
        self.assertEqual(json.loads(result.stdout), {
            "external": {"percent": None, "level": 4100, "external": True, "tone": "neutral", "samples": []},
            "reported": {"percent": 80, "level": 3950, "tone": "good", "samples": []},
            "meshcore": {"percent": 75, "level": 3900, "estimated": True, "tone": "good", "samples": [3900]},
            "overview": [["Power", "External power", "neutral"], ["Voltage", "4.10 V", "neutral"]],
        })


class RemoveRadioPageTest(unittest.TestCase):
    def test_the_toolbar_offers_remove_radio(self):
        self.assertIn('<button id="removeRadio" type="button" disabled>Remove radio</button>', PAGE)
        self.assertIn("$('removeRadio').onclick=()=>removeRadio(activeRadio);", PAGE)
        self.assertIn("$('removeRadio').disabled=removeUnavailable(activeRadio);", function("updateDisconnectButton"))

    def test_a_radio_cannot_be_removed_while_the_settings_editor_uses_it(self):
        self.assertIn("||editableSettingsRequests.has(radioEndpoint(id));", function("removeUnavailable"))
        # The editor's requests start and end in updateEditableSettings, on any tab, so it refreshes the button there.
        update = function("updateEditableSettings")
        self.assertLess(update.index("updateDisconnectButton();"), update.index("if(!visible)return;"))

    def test_removing_a_radio_asks_first(self):
        remove = function("removeRadio")
        self.assertIn("window.confirm(", remove)
        self.assertLess(remove.index("window.confirm("), remove.index("op:'remove_profile'"))

    def test_other_browsers_follow_a_removal(self):
        # A server with no radios left empties the list, and a removed active radio gives way to another.
        apply = function("applyDashboardState")
        self.assertNotIn("nextProfiles.length&&", apply)
        self.assertIn("if(!profiles.some(profile=>profile.id===activeRadio)){", apply)
        self.assertIn("operatorPanels.delete(id);", function("renderOperatorMode"))


class MessageTimePageTest(unittest.TestCase):
    # A MeshCore message's time is the sender's clock, which can be wrong. receivedAt is when the dashboard read it,
    # which can be long after it arrived if it waited in the radio.
    def helpers(self):
        return [page_code(r"(?m)^const earliestRadioTime=.*$"), function("senderClockWrong"),
                page_code(r"(?m)^const messageTime=.*$"), function("messageTimeDetails")]

    def test_messages_show_and_sort_by_one_time(self):
        rest = PAGE
        for helper in self.helpers():
            rest = rest.replace(helper, "")
        self.assertNotRegex(rest, r"(?:message|\b[ab])\.time\b")
        self.assertIn("const details=[sender,...messageTimeDetails(message)];", function("messageBubble"))
        self.assertIn("receivedAt:id.startsWith('meshcore:')?now:undefined", function("receiveInbox"))

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_read_time_replaces_only_a_sender_time_that_cannot_be_right(self):
        code = "\n".join([*self.helpers(), """
            const read=1700000000000,minute=60*1000,day=24*60*minute,ahead={time:read+5*minute+1,receivedAt:read};
            const december=Date.UTC(2026,11,6);
            const same=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
            // A question that waited in the radio, our reply sent before it was read, and a post from a clock that is
            // an hour ahead.
            const question={text:'question',time:read,receivedAt:read+10*minute};
            const reply={text:'reply',out:true,time:read+5*minute};
            const future={text:'future',time:read+60*minute,receivedAt:read+6*minute};
            console.log(JSON.stringify({
              order:[future,reply,question].sort((a,b)=>messageTime(a)-messageTime(b)).map(message=>message.text),
              times:[question,reply,future].map(messageTime).map(time=>(time-read)/minute),
              waited:messageTimeDetails({time:read-60*minute,receivedAt:read}).length,
              edge:messageTimeDetails({time:read+5*minute,receivedAt:read}).length,
              ahead:same(messageTimeDetails(ahead),
                [new Date(read).toLocaleString(),'Sender’s clock '+new Date(ahead.time).toLocaleString()]),
              unset:[messageTime({time:5000,receivedAt:read}),messageTimeDetails({time:5000,receivedAt:read}).length],
              missing:messageTime({receivedAt:read}),
              // MeshCore radios whose clock was never set count from 15 May 2024 (nRF52) or 1 March 2026 (ESP32).
              // With the inbox seen empty an hour before the read, those times can't be right.
              neverSet:[1715770351000,1772323200000].map(time=>messageTime({time,receivedAt:december,waitingSince:december-60*minute})),
              window:[-5*minute,-5*minute-1].map(offset=>messageTimeDetails({time:read+offset,receivedAt:read+60*minute,waitingSince:read}).length),
              unknownStart:messageTime({time:read-400*day,receivedAt:read}),
              meshtastic:same(messageTimeDetails({time:read}),[new Date(read).toLocaleString()])
            }));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            "order": ["question", "reply", "future"], "times": [0, 5, 6], "waited": 1, "edge": 1, "ahead": True,
            "unset": [1700000000000, 2], "missing": 1700000000000, "meshtastic": True,
            "neverSet": [1796515200000, 1796515200000], "window": [1, 2], "unknownStart": 1665440000000})


class RoomPostAuthorPageTest(unittest.TestCase):
    # A MeshCore room server post carries its author's 8-digit public key prefix in signature.
    def test_browser_saved_posts_keep_their_author_as_text(self):
        self.assertIn("author:p.txt_type===2?p.signature:undefined", function("receiveInbox"))
        self.assertIn("meta.textContent=details.join(' · ');", function("messageBubble"))
        self.assertNotRegex(function("authorFor"), r"innerHTML|insertAdjacentHTML|outerHTML")

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_room_posts_show_who_wrote_them(self):
        code = "\n".join([
            function("contactFor"), function("groupFor"), function("titleFor"), function("authorFor"),
            function("messageParts"), page_code(r"(?m)^const earliestRadioTime=.*$"), function("senderClockWrong"),
            page_code(r"(?m)^const messageTime=.*$"),
            page_code(r"(?m)^const foldMessageText=.*$"), function("mentionMatcher"), function("searchSavedMessages"),
            """function radioName(id){return id;}
            const room='112233445566'+'0'.repeat(52);
            const history={channels:{0:'Public'},contacts:{
              // Eve's key starts like the room's, so only the room's own posts can find the room by their author.
              [room]:'Hilltop room',['11223344'+'9'.repeat(56)]:'Eve',['a1b2c3d4'+'1'.repeat(56)]:'Ann',
              ['cafe0001'+'2'.repeat(56)]:'Cy',['cafe0001'+'3'.repeat(56)]:'Di'
            },messages:[
              {peer:'112233445566',author:'a1b2c3d4',text:'hello',time:1},
              {peer:'112233445566',author:'ffeeddcc',text:'who',time:2},
              {peer:'112233445566',author:'11223344',text:'from the server',time:3},
              {peer:'112233445566',text:'no author',time:4},
              {channel:0,text:'Bo: hi',time:5},
              {peer:'112233445566',out:true,text:'mine',time:6},
              {peer:'112233445566',author:'cafe0001',text:'two contacts',time:7}
            ]};
            const found=searchSavedMessages([{profile:{id:'meshcore:usb:COM4'},history}],'ann','all');
            console.log(JSON.stringify({
              senders:history.messages.map(message=>messageParts(message,history,groupFor(message,history)).sender),
              threads:[...new Set(history.messages.filter(message=>message.peer).map(message=>groupFor(message,history)))]
                .map(thread=>titleFor(thread,history)),
              search:found.map(match=>[match.body,match.sender,match.conversation])
            }));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            # A known author shows their contact name. An unknown or ambiguous one shows the key prefix. A post by the
            # room server itself, an older post without an author, and our own message keep their usual sender.
            "senders": ["Ann", "ffeeddcc", "Hilltop room", "Hilltop room", "Bo", "You", "cafe0001"],
            # Posts stay in the room's conversation.
            "threads": ["Hilltop room"],
            "search": [["hello", "Ann", "Hilltop room"]],
        })


class RadioClockPageTest(unittest.TestCase):
    def test_this_computers_time_is_offered_only_in_a_meshcore_radio_clock(self):
        fill = function("fillEditableSettings")
        offer = "if(section==='clock'&&state.radio.startsWith('meshcore:')){"
        self.assertIn(offer, fill)
        self.assertLess(fill.index("state.fields=result.fields.map(editableField);"), fill.index(offer))
        # The editor's Save settings, after its prompt, is the only way the page sets the clock.
        self.assertNotIn("set_time", PAGE)
        self.assertNotIn("get_time", PAGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_button_fills_in_this_computers_time_and_the_save_takes_it_again(self):
        code = "\n".join([
            page_code(r"(?m)^const earliestRadioTime=.*$"), function("overviewUptime"), function("radioClockCheck"),
            function("offerComputerTime"),
            """let now=1700000000750;Date.now=()=>now;  // A browser's clock is almost never on a whole second.
            // A button made with createElement submits its form unless its type is changed.
            const document={createElement:tag=>({tag,type:tag==='button'?'submit':'',textContent:'',disabled:false,attributes:{},
              setAttribute(name,value){this.attributes[name]=value;}})};
            let saves=0;const updateEditableSave=()=>saves++;
            function clockField(value){
              const listeners=[],control={value:String(value),addEventListener:(type,listener)=>listeners.push([type,listener])};
              const row={children:[],append(...items){this.children.push(...items);}};
              return {entry:{id:'time',label:'Unix time (seconds)',value},row,control,type:'integer',
                typed(text){control.value=text;listeners.forEach(([type,listener])=>type==='input'&&listener());}};
            }
            const shown=field=>{offerComputerTime(field);const [use,note]=field.row.children;
              return {button:use.textContent,type:use.type,off:use.disabled,note:note.textContent,
                described:use.attributes['aria-describedby']===note.id};};
            const behind=clockField(1700000000-3600),typed=clockField(1700000000-3600),ahead=clockField(1700000090);
            const results={behind:shown(behind),ahead:shown(ahead)};
            // Read back after a save on a slow link: set 2.5 s after the prompt closed, and read 2 s later.
            now=1700000004500;results.slowSave=shown(clockField(1700000002));now=1700000000750;
            behind.row.children[0].onclick();
            results.filled={value:behind.control.value,computerTime:behind.computerTime,saves};
            shown(typed);typed.row.children[0].onclick();typed.typed('1700000500');
            results.typed=typed.computerTime;
            const editableForm={reportValidity:()=>true},elements={saveEditableSettings:{disabled:false}},$=id=>elements[id];
            const activeRadio='meshcore:usb:COM4',radioName=id=>id;
            let editableSettingsState,sent=[],prompts=[];
            const window={confirm:message=>{prompts.push(message);now+=30000;return true;}};  // 30 s on the prompt
            const editableDraft=()=>({changes:editableSettingsState.fields.map(field=>[field.entry,Number(field.control.value)]),dirty:true});
            const loadEditableSettings=(section,changes)=>sent.push([section,changes]);""",
            page_code(r"(?ms)^editableForm\.onsubmit=event=>\{.*?^\};"),
            """for(const field of [behind,typed]){
              editableSettingsState={radio:activeRadio,revision:'r',label:'',confirmation:'',section:'clock',
                sections:[{id:'clock',label:'Radio clock'}],fields:[field]};
              editableForm.onsubmit({preventDefault(){}});
            }
            results.sent=sent;results.prompts=prompts.length;
            console.log(JSON.stringify(results));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            "behind": {"button": "Use this computer’s time", "type": "button", "off": False, "described": True,
                       "note": "The radio clock is 1h 0m behind this computer."},
            # MeshCore radios refuse a time earlier than their own clock.
            "ahead": {"button": "Use this computer’s time", "type": "button", "off": True, "described": True,
                      "note": "The radio clock is 1m ahead of this computer. MeshCore radios can’t set their clock back."},
            "slowSave": {"button": "Use this computer’s time", "type": "button", "off": True, "described": True,
                         "note": "The radio clock matches this computer."},
            "filled": {"value": "1700000000", "computerTime": True, "saves": 1},
            "typed": False,
            # This computer's time is taken after the prompt closes. A typed time is saved as typed.
            "sent": [["clock", {"time": 1700000030}], ["clock", {"time": 1700000500}]],
            "prompts": 2,
        })

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_clock_check_explains_the_difference(self):
        code = "\n".join([
            page_code(r"(?m)^const earliestRadioTime=.*$"), function("overviewUptime"), function("radioClockCheck"),
            """const t=1700000000;
            console.log(JSON.stringify([[t,t+1.4],[t-300,t],[t+90,t],[0,t],[null,t],[t-5,t+0.9],[t-6,t],[t-7,t],[t+5,t],[t+6,t],[t+6,t+0.5]]
              .map(([radio,now])=>radioClockCheck(radio,now))));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        # MeshCore radios refuse a time earlier than their own clock, so a radio that is ahead can't be synced.
        self.assertEqual(json.loads(result.stdout), [
            {"text": "The radio clock matches this computer.", "canSet": False},
            {"text": "The radio clock is 5m behind this computer.", "canSet": True},
            {"text": "The radio clock is 1m ahead of this computer. MeshCore radios can’t set their clock back.",
             "canSet": False},
            {"text": "The radio clock is not set.", "canSet": True},
            {"text": "The radio clock is not set.", "canSet": True},
            # Within about 5 s counts as matching. The radio counts whole seconds, so t-5 at t+0.9 may be 4.9 s behind.
            {"text": "The radio clock matches this computer.", "canSet": False},
            {"text": "The radio clock matches this computer.", "canSet": False},
            {"text": "The radio clock is 7s behind this computer.", "canSet": True},
            {"text": "The radio clock matches this computer.", "canSet": False},
            {"text": "The radio clock is 6s ahead of this computer. MeshCore radios can’t set their clock back.",
             "canSet": False},
            {"text": "The radio clock is 5s ahead of this computer. MeshCore radios can’t set their clock back.",
             "canSet": False},
        ])

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_editor_shows_the_clock_note_only_for_a_meshcore_radio_clock(self):
        code = "\n".join([
            page_code(r"(?m)^const earliestRadioTime=.*$"), function("overviewUptime"), function("radioClockCheck"),
            function("offerComputerTime"), function("editableField"), function("fillEditableSettings"),
            """Date.now=()=>1700000000000;
            const element=tag=>({tag,children:[],attributes:{},textContent:'',value:'',
              append(...items){this.children.push(...items);},setAttribute(name,value){this.attributes[name]=value;},
              addEventListener(){},replaceChildren(...items){this.children=items;}});
            const document={createElement:element},editableFields=element('fieldset'),editableForm={hidden:true};
            const elements={editableSettingsDescription:element('p')},$=id=>elements[id],updateEditableSave=()=>{};
            // The clock section as read_meshcore_editor returns it.
            const reply=(section,value)=>({section,revision:'r',fields:[{id:'time',label:'Unix time (seconds)',type:'integer',
              value,min:0,max:4294967295,step:1,help:'The firmware only accepts a time at or after the current radio time.'}]});
            function note(radio,section,value){
              const state={radio,sections:[{id:'clock',label:'Radio clock'},{id:'identity',label:'Name and location'}]};
              fillEditableSettings(state,reply(section,value),section);
              const row=editableFields.children[0],shown=row.children.find(item=>item.id==='editableClockNote');
              return shown?[shown.textContent,row.children.find(item=>item.tag==='button').disabled]:null;
            }
            console.log(JSON.stringify({meshcore:note('meshcore:usb:COM4','clock',1700000000-3600),
              meshtastic:note('meshtastic:usb:COM5','clock',1700000000-3600),
              otherSection:note('meshcore:usb:COM4','identity',1700000000-3600),
              notRead:note('meshcore:usb:COM4','clock',null)}));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        self.assertEqual(json.loads(result.stdout), {
            "meshcore": ["The radio clock is 1h 0m behind this computer.", False],
            "meshtastic": None, "otherSection": None, "notRead": None,
        })


if __name__ == "__main__":
    unittest.main()
