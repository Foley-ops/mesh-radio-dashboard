# SPDX-License-Identifier: GPL-3.0-only
import json
import re
import shutil
import subprocess
import unittest

from support import ROOT

PAGE = (ROOT / "index.html").read_text("utf-8")


class ReadableNamesPageTest(unittest.TestCase):
    def run_node(self, *parts):
        result = subprocess.run(["node", "-"], input="\n".join(parts), capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    @staticmethod
    def readings_code():
        return [page_code(r"(?ms)^const radioSettingHelpKeys=.*?^\}\);"),
                page_code(r"(?m)^const pretty=.*$"), page_code(r"(?ms)^const units=.*?^function responseValue\(.*?^\}"),
                function("overviewUptime"), function("durationText"), function("fieldLabel"), function("overviewReading")]

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_readings_show_plain_names_units_and_durations(self):
        overview = [function(name) for name in ("storageFreePercent", "capacityTone", "readingTone", "channelUseTone",
                                                "overviewLoRaReadings", "formatOverviewReading", "overviewMetrics")]
        shown = self.run_node(*self.readings_code(), *overview, """console.log(JSON.stringify({
          labels:['fw ver','max_channels','tx_air_secs','recv','queue_len','recv_errors','hopsAway','someNewField','new_field']
            .map(fieldLabel),
          durations:[['uptime_secs',93784],['tx_air_secs',12],['rx_air_secs',0],['uptimeSeconds',3660],['tx_air_secs',125]]
            .map(([key,value])=>responseValue(key,value)),
          meshtasticPower:overviewReading('tx_power',0,false),
          meshcorePower:overviewReading('tx_power',0,true)===responseNumbers.format(0)+' dBm',
          regions:[responseValue('region','EU_868'),responseValue('region','UNSET')],
          values:[responseValue('repeat',false),responseValue('manual_add_contacts',true),responseValue('recv_errors',null)],
          percents:[['channel_utilization',13.586667,13.59],['tx_air_utilization',0.028027777,0.03],['battery_percent',85,85],
            ['storage_free',90,90],['tx_air_utilization',0.005,0.01],['tx_air_utilization',0,0]]
            .map(([key,value,shown])=>responseValue(key,value)===shown.toLocaleString()+'%'),
          readouts:[formatOverviewReading(13.586667,'%')===(13.59).toLocaleString()+'%',
            formatOverviewReading(60,'%',true)==='\\u2248'+(60).toLocaleString()+'%',
            formatOverviewReading(-112,' dBm')===responseNumbers.format(-112)+' dBm'],
          tiny:[responseValue('airUtilTx',0.0041667),formatOverviewReading(0.0049,'%'),
            ...overviewMetrics({data:{get_stats_radio:{data:{channel_utilization:0.0017}},
              get_stats_core:{data:{tx_air_utilization:0.0049}}},battery:{}},false).map(([,shown])=>shown)]
            .map(shown=>shown==='<'+(0.01).toLocaleString()+'%'),
          units:[responseValue('adv_lat',40.5)===responseNumbers.format(40.5)+'\\u00b0',
            responseValue('temperature',21.5)===responseNumbers.format(21.5)+' \\u00b0C',
            responseValue('level',3720)===responseNumbers.format(3720)+' mV']
        }));""")
        self.assertEqual(shown, {
            "labels": ["Protocol version", "Channel slots", "Time transmitting", "Packets received", "Packets waiting to send",
                       "Receive errors", "Recorded hop count", "Some new field", "New field"],
            "durations": ["1d 2h", "12s", "0s", "1h 1m", "2m 5s"],
            # Meshtastic uses 0 for the region's default power. MeshCore's 0 dBm is a real setting.
            "meshtasticPower": "Automatic", "meshcorePower": True,
            "regions": ["EU 868", "Not set"],
            "values": ["No", "Yes", "—"],
            # Meshtastic reports up to seven decimals; two keep small values readable.
            "percents": [True] * 6,
            "readouts": [True] * 3,
            # A value above zero never rounds down to 0%.
            "tiny": [True] * 4,
            # Degrees follow the number; other units come after a space.
            "units": [True] * 3,
        })

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_reading_cards_use_the_same_names_and_values(self):
        stubs = """const document={createElement:tag=>({tag,textContent:'',className:'',dataset:{},children:[],
          append(...items){this.children.push(...items)},setAttribute(){},replaceChildren(){this.children=[]}})};
        function renderTelemetry(){}
        function setMetricHelp(){}
        const cards_shown=(data,charge,meshcore)=>{
          const target=document.createElement('div');
          renderRadioReadings(null,target,data,charge,meshcore);
          return Object.fromEntries(target.children.map(box=>{
            const list=box.children.find(child=>child.tag==='dl');
            const rows=[];
            for(let index=0;list&&index<list.children.length;index+=2)
              rows.push([list.children[index].textContent,list.children[index+1].children[0].textContent]);
            return [box.children[0].textContent,rows];
          }));
        };
        const tones=(data,charge)=>{
          const target=document.createElement('div');
          renderRadioReadings(null,target,data,charge,true);
          return target.children.flatMap(box=>box.children.filter(child=>child.tag==='dl')
            .flatMap(list=>list.children.filter(child=>child.tag==='dd').map(value=>value.children[0].dataset.tone)));
        };"""
        shown = self.run_node(
            *self.readings_code(), page_code(r"(?m)^const cards=.*$"), page_code(r"(?m)^const readingHealth=.*$"),
            function("storageFreePercent"), function("capacityTone"), function("readingTone"), function("renderRadioReadings"),
            stubs, """console.log(JSON.stringify({
              meshcore:cards_shown({send_appstart:{data:{adv_lat:0,adv_lon:0,radio_sf:7,manual_add_contacts:false}},
                send_device_query:{data:{'fw ver':9,max_channels:40}},
                get_bat:{data:{level:3720,used_kb:100,total_kb:1000}},
                get_stats_core:{data:{uptime_secs:93784,queue_len:0}},
                get_stats_packets:{data:{recv:12345,recv_errors:null,newCounter:2}}},
                {percent:60,estimated:true,tone:'good'},true),
              located:cards_shown({send_appstart:{data:{adv_lat:0,adv_lon:-105.25}}},{percent:null,tone:'neutral'},true)
                ['Node profile'],
              meshtastic:cards_shown({send_appstart:{data:{region:'EU_868',tx_power:0}},
                get_stats_core:{data:{tx_air_utilization:0.0280278}}},{percent:null,tone:'neutral'},false),
              tones:tones({get_bat:{data:{level:3300}},get_stats_radio:{data:{last_rssi:-120,last_snr:-12,noise_floor:-110}},
                get_stats_packets:{data:{recv:5}}},{percent:15,estimated:true,tone:'warning'})
            }));""")
        self.assertEqual(shown["meshcore"], {
            # MeshCore reports 0, 0 when the radio has no position.
            "Node profile": [["Latitude", "—"], ["Longitude", "—"], ["Spreading factor", "7"],
                             ["Add contacts manually", "No"]],
            "Firmware and hardware": [["Protocol version", "9"], ["Channel slots", "40"]],
            "Battery and storage": [["Battery voltage", "3,720 mV"], ["Battery charge (est.)", "≈60%"],
                                    ["Storage used", "100 KB"], ["Total storage", "1,000 KB"], ["Storage available", "90%"]],
            "Radio signal": [],
            "System health": [["Uptime", "1d 2h"], ["Packets waiting to send", "0"]],
            # A field the page has no name for yet reads like one in the radio responses.
            "Packet activity": [["Packets received", "12,345"], ["Receive errors", "—"], ["New counter", "2"]],
        })
        # One zero alone is a real place on the equator or the prime meridian.
        self.assertEqual(shown["located"], [["Latitude", "0°"], ["Longitude", "-105.25°"]])
        self.assertEqual(shown["meshtastic"]["Node profile"], [["Region", "EU 868"], ["Transmit power", "Automatic"]])
        self.assertEqual(shown["meshtastic"]["System health"], [["Transmit airtime", "0.03%"]])
        # Each value carries its health for the status pill colours; plain values stay neutral.
        self.assertEqual(shown["tones"], ["warning", "warning", "bad", "warning", "neutral", "neutral"])

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_radio_responses_use_the_same_rules_as_the_readings(self):
        stubs = """const element=()=>({textContent:'',className:'',hidden:false,open:false,dataset:{},children:[],
          append(...items){this.children.push(...items)},replaceChildren(...items){this.children=items},setAttribute(){}});
        const document={createElement:element},elements={};
        const $=id=>elements[id]??=element();
        function setIndicator(){}
        function setMetricHelp(){}
        let activeRadio='';
        const respond=(radio,event,data)=>{
          activeRadio=radio;
          radioResponses.set(radio,{action:'send_appstart',command:'Node profile',radio:'Radio',result:{event,data}});
          renderRadioResponse();
          const list=$('responseBody').children[0],rows=[];
          for(let index=0;index<list.children.length;index+=2)rows.push([list.children[index].textContent,list.children[index+1].children[0]]);
          // Render again: Raw JSON is built from the saved reply, which the card must not change.
          renderRadioResponse();
          return {rows,raw:JSON.parse($('response').textContent).data};
        };"""
        shown = self.run_node(*self.readings_code(), function("responseFields"), function("renderRadioResponse"), stubs,
                              """console.log(JSON.stringify({
              meshcore:respond('meshcore:usb:COM4','self_info',{adv_lat:0,adv_lon:0,tx_power:0}),
              meshtastic:respond('meshtastic:usb:COM5','self_info',{region:'UNSET',tx_power:0})
            }));""")
        # The card reads like the readings; Raw JSON still shows what the radio sent.
        self.assertEqual(shown["meshcore"]["rows"], [["Latitude", "—"], ["Longitude", "—"],
                                                     ["Transmit power", "0 dBm"]])
        self.assertEqual(shown["meshcore"]["raw"], {"adv_lat": 0, "adv_lon": 0, "tx_power": 0})
        self.assertEqual(shown["meshtastic"]["rows"], [["Region", "Not set"], ["Transmit power", "Automatic"]])
        self.assertEqual(shown["meshtastic"]["raw"], {"region": "UNSET", "tx_power": 0})

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_room_status_uses_the_same_names_and_units(self):
        shown = self.run_node(*self.readings_code(), """console.log(JSON.stringify(
            [['uptime_seconds',90000],['airtime_seconds',75],['noise_floor_dbm',-110],['last_rssi_dbm',-90],['last_snr_db',7],
              ['full_evts',4]].map(([key,value])=>[fieldLabel(key),responseValue(key,value)])));""")
        self.assertEqual(shown, [["Uptime", "1d 1h"], ["Time transmitting", "1m 15s"], ["Noise floor", "-110 dBm"],
                                 ["Last packet RSSI", "-90 dBm"], ["Last packet SNR", "7 dB"], ["Error flags", "4"]])
        self.assertIn("key==='type'&&typeof value==='string'?'Sensor type':fieldLabel(key)", function("responseFields"))

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_overview_tiles_never_round_a_reading_down_to_zero(self):
        shown = self.run_node(
            page_code(r"(?m)^const responseNumbers=.*$"), page_code(r"(?m)^const percentNumbers=.*$"),
            function("percentText"), page_code(r"(?m)^const readingHealth=.*$"), function("addTelemetryTile"),
            """const element=()=>({textContent:'',children:[],dataset:{},style:{setProperty(){}},classList:{toggle(){}},
              setAttribute(){},append(...children){this.children.push(...children)}});
            const document={createElement:element},tiles=[],target={append(tile){tiles.push(tile)}};
            function setMetricHelp(){}
            const values=[[0.0017,'<'+(0.01).toLocaleString()],[0.0049,'<'+(0.01).toLocaleString()],[0.005,(0.01).toLocaleString()],
              [0,(0).toLocaleString()],[13.586667,(13.59).toLocaleString()],[85,(85).toLocaleString()]];
            for(const [value] of values)addTelemetryTile(target,{title:'Transmit airtime',value,unit:'%',fill:value});
            addTelemetryTile(target,{title:'Packets received',value:12345.5});
            console.log(JSON.stringify([...tiles.slice(0,-1).map((tile,index)=>{
              const number=tile.children[1];
              return number.textContent===values[index][1]&&number.children[0].textContent==='%';
            }),tiles.at(-1).children[1].textContent===(12345.5).toLocaleString()]));""")
        self.assertEqual(shown, [True] * 7)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_command_fields_use_plain_names_and_mark_only_optional_values(self):
        shown = self.run_node(
            page_code(r"(?m)^const pretty=.*$"), function("parameterType"), page_code(r"(?ms)^const parameterLabels=.*?\};"),
            function("bindCommandForm"),
            """const element=tag=>({tag,textContent:'',type:tag==='input'?'text':undefined,append(child){this.input=child}});
            const document={createElement:element},radioName=()=>'Desk MC';
            class Option{constructor(text,value){this.text=text;this.value=value;}}
            const shown=[],select={replaceChildren(...options){this.value=options[0]?.value}};
            const fields={replaceChildren(){shown.length=0},append(label){shown.push(label)}};
            const commands=[
              {id:'send_advert',group:'Radio actions',params:[{name:'flood',type:"<class 'bool'>",default:false,required:false}]},
              {id:'set_tx_power',group:'Settings',params:[{name:'val',type:"<class 'int'>",default:null,required:true}]},
              {id:'set_time',group:'Settings',params:[{name:'val',type:"<class 'int'>",default:null,required:true}]},
              {id:'set_custom_var',group:'Settings',params:[{name:'key',type:"<class 'inspect._empty'>",default:null,required:true},
                {name:'value',type:"<class 'inspect._empty'>",default:null,required:true}]},
              {id:'set_manual_add_contacts',group:'Settings',params:[{name:'manual_add_contacts',type:"<class 'bool'>",
                default:null,required:true}]},
              {id:'get_contacts',group:'Contacts',params:[{name:'lastmod',type:"<class 'inspect._empty'>",default:0,required:false},
                {name:'timeout',type:"<class 'inspect._empty'>",default:5,required:false},
                {name:'path_hash',type:'',default:true,required:false}]},
              {id:'remove_contact',group:'Contacts',params:[{name:'key',type:'bytes | str | typing.Dict[str, typing.Any]',
                default:null,required:true}]},
              {id:'send_chan_msg',group:'Channels and messages',params:[{name:'chan',type:"<class 'int'>",default:null,required:true},
                {name:'msg',type:"<class 'str'>",default:null,required:true},
                {name:'timestamp',type:'int | bytes | None',default:null,required:false}]},
              {id:'set_channel',group:'Channels and messages',params:[
                {name:'channel_secret',type:"<class 'bytes'>",default:null,required:false}]}];
            const show=bindCommandForm(select,fields,{}),labels={};
            for(const command of commands){
              show(command.group);
              select.value=command.id;
              select.onchange();
              labels[command.id]=shown.map(label=>[label.textContent,label.input.type]);
            }
            console.log(JSON.stringify(labels));""")
        self.assertEqual(shown, {
            # A checkbox can always be left unticked, so it has no "(optional)" note.
            "send_advert": [["Via repeaters (flood)", "checkbox"]],
            # A name for one command comes before the shared one.
            "set_tx_power": [["Transmit power (dBm)", "number"]],
            "set_time": [["Time in Unix seconds", "number"]],
            "set_custom_var": [["Variable name", "text"], ["Value", "text"]],
            "set_manual_add_contacts": [["Add contacts manually", "checkbox"]],
            "get_contacts": [["Changed since, in Unix seconds (optional)", "number"],
                             ["Timeout in seconds (optional)", "number"], ["Path hash", "checkbox"]],
            "remove_contact": [["Contact public key", "text"]],
            # Channel slots name the radio, as before.
            "send_chan_msg": [["Channel slot on Desk MC", "number"], ["Message", "text"],
                              ["Timestamp in Unix seconds (optional)", "number"]],
            "set_channel": [["Shared key (optional)", "password"]],
        })

    def test_counts_use_the_singular_for_one(self):
        for phrase in ("const imported=()=>'Imported '+count+(count===1?' message.':' messages.');",
                       "(count===1?' message':' messages')+' before the inbox read",
                       "(unread===1?' slot is':' slots are')", "(channelCount===1?' channel and ':' channels and ')",
                       "(contactCount===1?' contact.':' contacts.')", "(count===1?' channel imported.':' channels imported.')",
                       "(library.saved.length===1?' channel':' channels')+' in the library.'"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, PAGE)
        self.assertNotRegex(PAGE, r"'Imported '\+count\+' messages|\+' slots are unverified|\+' channels and '")

    def test_buttons_and_guides_use_the_same_names(self):
        guide = (ROOT / "USER-GUIDE.md").read_text("utf-8")
        readme = (ROOT / "README.md").read_text("utf-8")
        # Operator Mode and Messages both call the inbox button Import inbox.
        self.assertIn('<button type="button" data-action="receive">Import inbox</button>', PAGE)
        self.assertIn("operatorAction(pane,'Importing inbox…',()=>receiveInbox(false,id))", PAGE)
        self.assertIn('<button id="updateCheck" type="button">Check for updates</button>', PAGE)
        self.assertIn('<option value="">Find radios first</option>', PAGE)
        for button in ("Save over the mesh", "Edit settings by USB"):
            self.assertIn(">" + button + "</button>", PAGE)
            self.assertIn("**" + button + "**", guide)
        for name, text in (("page", PAGE), ("user guide", guide), ("README", readme)):
            with self.subTest(document=name):
                self.assertNotIn("Read inbox", text)
                self.assertNotIn("Check for Updates", text)
                self.assertNotIn("Scan for devices", text)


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
    def test_reading_weather_asks_before_transmitting(self):
        code = "\n".join([function("weatherNearbyButton"), """
            const log=[],activeRadio='mc',nodeMap=null,weatherHistory=[{id:'meshcore:ab'}],notice={};
            let answer=false,saved=null;
            const document={createElement:()=>({})},$=()=>notice,radioName=()=>'Desk';
            const weatherNodeFor=()=>saved,trackingId=(kind,id)=>kind+':'+id;
            const openWeatherNode=async id=>log.push(['open',id]);
            const window={confirm:text=>{log.push(['confirm',text]);return answer;}};
            const api=async(path,body,id)=>{log.push(['api',path,body,id]);return {id:'meshcore:ab'};};
            (async()=>{
              const results=[];
              for(const [ok,known] of [[false,null],[true,null],[false,{id:'meshcore:ab'}]]){
                log.length=0;answer=ok;saved=known;
                await weatherNearbyButton({id:'ab',name:'Hilltop'},true).onclick();
                results.push([...log]);
              }
              console.log(JSON.stringify(results));
            })();"""])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        cancelled, accepted, viewed = json.loads(result.stdout)
        self.assertEqual([entry[0] for entry in cancelled], ["confirm"])
        self.assertTrue(cancelled[0][1].startswith("Read weather from Hilltop?\n\nDesk sends a telemetry request"))
        self.assertEqual(accepted[1:], [["api", "/api/weather", {"node_id": "ab", "confirm": True}, "mc"],
                                        ["open", "meshcore:ab"]])
        # View weather only opens readings that are already saved.
        self.assertEqual(viewed, [["open", "meshcore:ab"]])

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
            function("durationText"),
            """console.log(JSON.stringify({
              times:[['uptime',273600],['airtime',125],['rx_airtime',59],['uptime',0]]
                .map(([key,value])=>responseValue(key,value)),
              battery:responseValue('bat',3900)===responseNumbers.format(3900)+' mV',
              own:[['uptime_secs',90],['tx_air_secs',3599],['rx_air_secs',3600]].map(([key,value])=>responseValue(key,value))
            }));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        # The radio's own statistics read as durations too. Below an hour they keep their seconds, so 90 s is not "1m".
        self.assertEqual(json.loads(result.stdout), {"times": ["3d 4h", "2m 5s", "59s", "0s"], "battery": True,
                                                     "own": ["1m 30s", "59m 59s", "1h 0m"]})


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
            page_code(r"(?m)^const responseNumbers=.*$"), page_code(r"(?m)^const percentNumbers=.*$"),
            function("percentText"), function("isBatteryVoltage"), function("capacityTone"),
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


class RadioClockPageTest(unittest.TestCase):
    def test_this_computers_time_is_offered_only_in_a_meshcore_radio_clock(self):
        fill = function("fillEditableSettings")
        offer = "if(section==='clock'&&state.radio.startsWith('meshcore:')){"
        self.assertIn(offer, fill)
        self.assertLess(fill.index("state.fields=result.fields.map(editableField);"), fill.index(offer))
        # The editor's Save settings, after its prompt, is the only way the page sets the clock. The page names
        # set_time only to label the generic command form's field.
        self.assertEqual(re.findall(r"set_time[\w.]*", PAGE), ["set_time.val"])
        self.assertNotIn("get_time", PAGE)

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_button_fills_in_this_computers_time_and_the_save_takes_it_again(self):
        code = "\n".join([
            page_code(r"(?m)^const earliestRadioTime=.*$"), function("overviewUptime"), function("durationText"),
            function("radioClockCheck"), function("offerComputerTime"),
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
                      "note": "The radio clock is 1m 30s ahead of this computer. MeshCore radios can’t set their clock back."},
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
            page_code(r"(?m)^const earliestRadioTime=.*$"), function("overviewUptime"), function("durationText"),
            function("radioClockCheck"),
            """const t=1700000000;
            console.log(JSON.stringify([[t,t+1.4],[t-300,t],[t+90,t],[0,t],[null,t],[t-5,t+0.9],[t-6,t],[t-7,t],[t+5,t],[t+6,t],[t+6,t+0.5]]
              .map(([radio,now])=>radioClockCheck(radio,now))));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        # MeshCore radios refuse a time earlier than their own clock, so a radio that is ahead can't be synced.
        self.assertEqual(json.loads(result.stdout), [
            {"text": "The radio clock matches this computer.", "canSet": False},
            {"text": "The radio clock is 5m 0s behind this computer.", "canSet": True},
            {"text": "The radio clock is 1m 30s ahead of this computer. MeshCore radios can’t set their clock back.",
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
            # 5.5 s ahead counts as ahead, so it must not read as 5 s.
            {"text": "The radio clock is 6s ahead of this computer. MeshCore radios can’t set their clock back.",
             "canSet": False},
        ])

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_editor_shows_the_clock_note_only_for_a_meshcore_radio_clock(self):
        code = "\n".join([
            page_code(r"(?m)^const earliestRadioTime=.*$"), function("overviewUptime"), function("durationText"),
            function("radioClockCheck"), function("offerComputerTime"), function("editableField"), function("fillEditableSettings"),
            page_code(r"(?ms)^const radioSettingHelpKeys=.*?^\}\);"),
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


class RemoveRadioPageTest(unittest.TestCase):
    def test_a_radio_cannot_be_removed_while_the_settings_editor_uses_it(self):
        controls = function("updateRadioSelectionControls")
        self.assertIn("||editableSettingsRequests.has(radioEndpoint(id));", controls)
        # The editor's requests start and end in updateEditableSettings, on any tab, so it refreshes the button there.
        update = function("updateEditableSettings")
        self.assertLess(update.index("updateRadioSelectionControls();"), update.index("if(!visible)return;"))


class SettingsSnapshotPageTest(unittest.TestCase):
    @staticmethod
    def bridge_sections():
        """The settings the bridge reads from each firmware, as the Settings tab receives them."""
        import asyncio
        import bridge
        from meshcore.events import Event, EventType
        from meshtastic.protobuf import localonly_pb2
        from test_meshtastic import device_config, meshtastic_device

        config = localonly_pb2.LocalConfig()
        config.lora.use_preset = True
        config.device.CopyFrom(device_config("ROUTER"))
        device, _ = meshtastic_device("2.7.15")
        replies = {"send_appstart": {"name": "Hilltop"},
                   "send_device_query": {"model": "T-Beam", "ver": "2.7.15", "max_channels": 8}}
        device.run = lambda name: {"data": replies[name]}
        device.interface.localNode.localConfig = config
        device.read_lora_settings = lambda: config.lora

        class Commands:
            async def send_appstart(self):
                return Event(EventType.SELF_INFO, {"name": "Base", "radio_freq": 910.525})

            async def send_device_query(self):
                return Event(EventType.DEVICE_INFO, {"model": "RAK4631", "ver": "1.17.1", "max_channels": 40})

            async def get_autoadd_config(self):
                return None

            async def get_tuning(self):
                return Event(EventType.TUNING_PARAMS, {"rx_delay": 0, "airtime_factor": 1000})

        return {"meshtastic:usb:COM5": bridge.meshtastic_settings_sections(device),
                "meshcore:usb:COM4": asyncio.run(bridge.meshcore_settings_sections(Commands()))}

    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_the_selected_radio_card_shows_the_model_and_firmware(self):
        code = "\n".join([
            page_code(r"(?m)^let settingsSnapshotSections.*$"), function("renderSettingsSnapshot"),
            "const read=" + json.dumps(self.bridge_sections()) + ";",
            """const elements={},$=id=>elements[id]??={textContent:''};
            const fleetSettingsCache=new Map(),fleetSettingsReads=new Set(),radioEndpoint=id=>id,radioName=()=>'Radio';
            const connectionState=()=>({label:'Connected',tone:'good'}),operationsTime=()=>'now';
            function setIndicator(){}
            let activeRadio,shown;
            const renderSettingSections=(target,sections)=>{shown=sections;};
            const card={};
            for(const [id,sections] of Object.entries(read)){
              activeRadio=id;
              fleetSettingsCache.set(id,{id,sections,checkedAt:1});
              renderSettingsSnapshot();
              card[id]=shown.map(({name,fields})=>[name,fields.map(({label,value})=>label+': '+value)]);
            }
            console.log(JSON.stringify(card));""",
        ])
        result = subprocess.run(["node", "-"], input=code, capture_output=True, encoding="utf-8", check=True, timeout=30)
        card = json.loads(result.stdout)
        self.assertEqual(card["meshtastic:usb:COM5"][0], ["Device", ["Hardware model: T-Beam", "Firmware version: 2.7.15",
                                                                     "Role: Router", "Channel slots: 8"]])
        self.assertEqual(card["meshcore:usb:COM4"][0], ["Device", ["Hardware model: RAK4631", "Firmware version: 1.17.1",
                                                                   "Channel slots: 40"]])
        self.assertEqual([name for name, _ in card["meshcore:usb:COM4"]], ["Device", "LoRa"])


class TuningLabelsPageTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is not installed")
    def test_raw_tuning_values_say_they_are_multiplied_by_1000(self):
        # Set tuning sends both numbers to the radio as typed, and the Tuning settings reading and the Settings board show
        # them as the radio sends them. The settings editor shows them divided by 1000 under its own names, so typing
        # its "Airtime factor 1" into Set tuning would set 0.001.
        shown = self.run_node(
            page_code(r"(?m)^const pretty=.*$"), function("parameterType"), page_code(r"(?ms)^const parameterLabels=.*?\};"),
            function("bindCommandForm"), "const units={};",
            page_code(r"(?ms)^const responseLabels=.*?(?=^const responseDates=)"), function("fieldLabel"),
            """const element=tag=>({tag,textContent:'',append(child){this.input=child}});
            const document={createElement:element},radioName=()=>'Desk MC';
            class Option{constructor(text,value){this.text=text;this.value=value;}}
            const shown=[],select={replaceChildren(...options){this.value=options[0]?.value}};
            const fields={replaceChildren(){shown.length=0},append(label){shown.push(label)}};
            const commands=[{id:'set_tuning',group:'Settings',params:[{name:'rx_dly',type:"<class 'int'>",required:true},
              {name:'af',type:"<class 'int'>",required:true}]}];
            bindCommandForm(select,fields,{})('Settings');
            console.log(JSON.stringify({form:shown.map(label=>label.textContent),
              reading:['rx_delay','airtime_factor'].map(fieldLabel)}));""")
        expected = ["Receive delay base (× 1000)", "Airtime factor (× 1000, 1000 = 1.0)"]
        self.assertEqual(shown, {"form": expected, "reading": expected})
        board = {section["name"]: section["fields"] for section in SettingsSnapshotPageTest.bridge_sections()["meshcore:usb:COM4"]}
        self.assertEqual(board["Tuning"], [{"label": expected[0], "value": 0}, {"label": expected[1], "value": 1000}])
        # The editor's names are the same without the scale.
        editor = (ROOT / "meshcore_settings.py").read_text("utf-8")
        self.assertIn('_numeric("rx_delay", "Receive delay base", tuning["rx_delay"] / 1000', editor)
        self.assertIn('_numeric("airtime_factor", "Airtime factor", tuning["airtime_factor"] / 1000', editor)

    def run_node(self, *parts):
        result = subprocess.run(["node", "-"], input="\n".join(parts), capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


if __name__ == "__main__":
    unittest.main()
