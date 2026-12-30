"""Read-only visual questions. Only an explicit pointing request may query the cursor."""
import copy
from unittest import TestCase
from unittest.mock import Mock

from core.desktop_assistant.skydive_session import SkydiveSessionService
from core.desktop_assistant.skydive_router import parse_voice_command
from core.desktop_assistant.skydive_paper_text import local_paper_match

WINDOW = dict(left=-1500, top=10, right=-300, bottom=910)
AREA = dict(left=-1400, top=50, right=-400, bottom=850)
RECT = dict(left=-1200, top=250, right=-800, bottom=450)
HEADER = '{"box":[200,250,600,500]}\n'
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
Q = "圈出论文中的公式二，解释它是怎么推导的"
SAFE = {"observe_uia", "capture_region", "overlay_ball", "overlay_annotate", "overlay_reply_card", "overlay_clear"}


class PaperTests(TestCase):
    def setUp(self):
        self.win = dict(hwnd=31, pid=77, app_name="msedge.exe", window_class="browser",
                        window_title="paper.pdf", window_rect=WINDOW.copy(), stop_gen=6, dpi=144, controls=[])
        self.lines = []
        self.commands = []
        self.exe = Mock(running=True)
        self.exe.start.return_value = {"ok": True}
        def ipc(sid, cmd, **kwargs):
            self.commands.append((cmd, kwargs))
            if cmd["type"] == "observe_uia":
                return dict(ok=True,data=copy.deepcopy(self.win))
            if cmd["type"] == "capture_region":
                return dict(ok=True,data=dict(hwnd=31,rect=AREA,image_png_base64=PNG,reading_lines=self.lines))
            return dict(ok=True,data={})
        self.exe.send_command.side_effect = ipc
        self.voice = Mock()
        self.voice.status.return_value = {"asr": {"available":True}, "continuous_enabled":True}
        self.voice.set_continuous.return_value = {"ok": True}
        self.voice.cancel_pending.return_value = False
        self.model = Mock()
        self.model.config.provider = "codex"
        self.model.complete_prompt.return_value = dict(ok=True, text=HEADER+"解释内容", provider="codex",used_vision=True)
        self.saved = []
        self.s = SkydiveSessionService(client=self.exe, model_client=self.model, voice=self.voice,
                                        on_config_patch=self.saved.append)
        self.addCleanup(self.s.close)
        self.s.start_session(start_mic=True,continuous_voice=True,external_vision_enabled=True,
                             allowed_apps=["msedge.exe"])
        self.commands.clear()
        self.ask = self.s.execute_voice_command

    def ops(self):
        return [x["type"] for x,_ in self.commands]

    def event(self, event, **kw):
        self.s._handle_executor_event({"event":event, **kw})

    def test_reading_routing_and_control_separation(self):
        for text in [Q,"帮我圈出损失函数并解释","论文里作者是怎么做实验的","这个公式是什么意思",
                     "这段话讲的是什么","图二的曲线代表什么","指出论文中的研究方法","把这段原文圈出来","解释一下这张图"]:
            self.assertEqual(parse_voice_command(text).kind, "paper_read",text)
        self.assertEqual(parse_voice_command("输入圈出论文里的公式").kind, "type_text")
        for text in ["如何在软件里画圈","什么是数据标注","不要圈出公式","这个周末天气怎么样"]:
            self.assertNotEqual(parse_voice_command(text).kind, "paper_read",text)
        self.assertEqual(self.ask(Q)["status"], "ignored_background")
        self.assertFalse(self.commands)

    def test_stream_ink_then_explanation_no_input(self):
        def run(prompt, on_delta, **kwargs):
            self.assertTrue(kwargs["image_png_bytes"].startswith(b"\x89PNG"))
            self.assertNotIn('paper.pdf', prompt)
            on_delta(HEADER[:9])
            self.assertNotIn("overlay_annotate",self.ops())
            on_delta(HEADER[9:])
            self.assertIn("overlay_annotate",self.ops())
            self.assertNotIn("overlay_reply_card",self.ops())
            on_delta("公式的解释")
            return dict(ok=True, text=HEADER+"公式的解释", provider="codex",used_vision=True)
        self.model.complete_prompt.side_effect=run
        r=self.ask("龙龙，"+Q)
        self.assertTrue(r["ok"] and r["no_input"] and r["annotated"])
        self.assertEqual(r["target_rect"],RECT)
        self.assertEqual(self.ops().count("capture_region"),1)
        self.assertEqual(self.model.complete_prompt.call_count,1)
        self.assertFalse(set(self.ops())-SAFE)
        for cmd,opts in self.commands:
            if cmd["type"] in ("capture_region","overlay_annotate","overlay_reply_card"):
                self.assertEqual(opts["window_hwnd"],31)
                self.assertEqual(opts["expected_stop_gen"],6)
            if cmd["type"]=="overlay_annotate":
                ellipse,pointer=cmd["annotations"]
                self.assertEqual(ellipse["kind"],"ellipse")
                self.assertEqual(ellipse["rect"],RECT)
                self.assertEqual(pointer["kind"],"virtual_cursor")
                self.assertFalse(pointer["clicking"])
            if cmd["type"]=="overlay_reply_card":
                self.assertNotIn("box",cmd["body"])
        self.assertEqual(self.s.get_status()["followup_remaining"],0)
        self.event("user_takeover",touch="wheel")
        self.assertIsNone(self.s._paper)
        self.assertEqual(self.ops()[-1],"overlay_clear")

    def test_no_visual_no_capture_with_local_label(self):
        self.s._external_vision_enabled=False
        self.win["controls"]=[dict(role="text",name="摘要",rect=RECT,hwnd=0,is_enabled=False)]
        r=self.ask("龙龙圈出摘要")
        self.assertTrue(r["annotated"])
        self.assertNotIn("capture_region",self.ops())
        self.model.complete_prompt.assert_not_called()
        self.assertTrue(self.ask("清除标注")["ok"])
        self.assertIsNone(self.s._paper)

    def test_ocr_local_only(self):
        self.lines=[dict(text="1 Abstract",rect=RECT)]
        self.assertTrue(self.ask("龙龙只圈出摘要")["annotated"])
        self.model.complete_prompt.assert_not_called()
        self.assertIsNone(local_paper_match("圈出摘要",{"reading_lines":self.lines*2},AREA))
        self.assertTrue(self.ask("清除标注")["ok"])
        self.assertIsNone(self.s._paper)

    def test_unknown_and_action_injection_never_dispatch(self):
        for header in ('{"box":null}', '{"op":"click","box":[1,2,3,4]}','{"box":[-1,0,400,800]}'):
            self.model.complete_prompt.return_value={"ok":True,"text":header+"\n请给出图号","provider":"codex"}
            r=self.ask("龙龙这个公式是什么意思")
            self.assertTrue(r["ok"])
            self.assertFalse(r["annotated"])
            self.assertFalse(set(self.ops())-SAFE)
            self.assertNotIn("overlay_annotate", self.ops())

    def test_changed_document_no_late_ink(self):
        def changed(prompt, on_delta, **kw):
            self.win["window_title"]="unrelated.pdf"
            on_delta(HEADER+"过时的答案")
            return dict(ok=True,text=HEADER+"过时的答案")
        self.model.complete_prompt.side_effect=changed
        self.assertFalse(self.ask("龙龙"+Q)["ok"])
        self.assertNotIn("overlay_annotate", self.ops())
        self.assertNotIn("overlay_reply_card",self.ops())

    def test_no_foreground_switch_or_sensitive_capture(self):
        self.assertFalse(self.ask(Q, source="keyboard",target_hwnd=88)["ok"])
        self.win["blocked_reason"]="sensitive_window_forbidden"
        self.assertFalse(self.ask("龙龙"+Q)["ok"])
        self.win.pop("blocked_reason")
        self.win["app_name"]="unlisted.exe"
        self.assertFalse(self.ask("龙龙"+Q)["ok"])
        self.assertNotIn("capture_region",self.ops())
        self.assertFalse(set(self.ops())-SAFE)
        self.model.complete_prompt.assert_not_called()

    def test_sensitive_pixels_do_not_reach_provider(self):
        self.lines = [{"blocked": True}]
        self.assertEqual(self.ask("龙龙"+Q)["error"], "sensitive_control_forbidden")
        self.model.complete_prompt.assert_not_called()

    def test_user_takeover_before_answer_drops_stale_response(self):
        def interrupted(prompt, on_delta, **kwargs):
            self.event("user_takeover", touch="wheel")
            on_delta(HEADER + "过期")
            return dict(ok=True, text=HEADER+"过期")
        self.model.complete_prompt.side_effect = interrupted
        self.assertFalse(self.ask("龙龙"+Q)["ok"])
        self.assertNotIn("overlay_reply_card", self.ops())
        self.assertNotIn("overlay_annotate", self.ops())

    def test_position_event_roundtrip_and_streaming(self):
        ball={"x":-720,"y":200}
        card={"x":1300,"y":350}
        self.event("ball_position",**ball)
        self.event("card_position",**card)
        self.event("ball_position",x=True,y=99999)
        self.assertEqual(self.saved,[{"desktop_assistant_ball_position":ball},{"desktop_assistant_card_position":card}])
        self.ask("龙龙"+Q)
        for cmd,_ in self.commands:
            if cmd["type"] in ("overlay_ball","overlay_reply_card"):
                self.assertEqual(cmd.get("position"),card if cmd["type"]=="overlay_reply_card" else ball)
        self.s.set_positions(None,None)
        self.assertIsNone(self.commands[-1][0].get("position"))

    def _cross_app(self):
        self.win.update(app_name="gemini.exe", monitor_rect=AREA)
        self.s._screen_on_request = True

    def test_gemini_voice_and_display_variants(self):
        for q in ["我现在电脑屏幕上这个公式是什么意思？", "我现在电脑上这一个公式是什么意思",
                  "我现在电脑界面上的正方形是啥意思", "我 现 在 电 脑 屏 幕 上 这 个 公 式 是 什 么 意 思",
                  "我现在电脑界面上的公式是什么意思", "这个正方形表示什么", "帮我看一下电脑上的方框是什么",
                  "在屏幕上显示的这个公式是什么意思", "现在Gemini里面的那个方框是什么意思",
                  "能不能看一下我现在的电脑界面", "帮我截图看看", "看下刚刚弹出的这个是什么",
                  "屏幕新出现的弹窗是什么意思", "看看屏幕有什么变化"]:
            self.assertIn(parse_voice_command(q).kind, ("paper_read", "question"), q)
        for q in ["正方形面积公式是什么", "怎样截图", "不要发截图，看看屏幕上的公式",
                  "别上传屏幕，讲讲这个公式", "不要截屏，解释这个方框", "怎么在电脑上截图",
                  "这个周末去哪里", "解释一下电阻率的计算公式", "我刚才问这个公式是什么意思",
                  "输入：我现在电脑屏幕上这个公式是什么意思？", "如果我问屏幕上的内容会截图吗"]:
            self.assertNotIn(parse_voice_command(q).kind, ("paper_read", "question"), q)

    def test_gemini_read_once_does_not_authorize_control(self):
        self._cross_app()
        q = "我现在电脑屏幕上这个公式是什么意思？"
        self.assertEqual(self.ask(q)["status"], "ignored_background")
        self.assertFalse(self.commands)
        res = self.ask(q, ptt=True)
        self.assertTrue(res["ok"] and res["annotated"] and res["no_input"], res)
        captures = [c for c, _ in self.commands if c["type"]=="capture_region"]
        self.assertEqual(len(captures),1)
        self.assertTrue(captures[0]["whole_screen"])
        self.assertEqual(captures[0]["reading_pid"],77)
        self.assertEqual(self.model.complete_prompt.call_count,1)
        self.assertTrue(self.model.complete_prompt.call_args.kwargs["image_png_bytes"])
        self.assertFalse(set(self.ops())-SAFE)
        self.assertFalse(self.s.policy.check_window_allowed(self.win)[0])
        other = self.ask("往下滚一屏", ptt=True)
        self.assertFalse(other["ok"])
        self.assertNotIn("scroll_steps",self.ops())

    def test_read_permission_does_not_fall_back_to_text(self):
        self.win.update(app_name="gemini.exe")
        q="我现在电脑屏幕上这个公式是什么意思"
        self.assertEqual(self.ask(q,ptt=True)["error"],"reading_scope")
        self._cross_app()
        self.model.supports_vision.return_value=False
        self.assertEqual(self.ask(q,ptt=True)["error"],"reading_no_model")
        self.model.supports_vision.return_value=True
        self.win.update(is_elevated=True)
        self.assertFalse(self.ask(q,ptt=True)["ok"])
        self.win.update(is_elevated=False,app_name="cmd.exe")
        self.assertFalse(self.ask(q,ptt=True)["ok"])
        self.assertNotIn("capture_region",self.ops())
        self.win.update(app_name="gemini.exe")
        self.lines=[dict(blocked=True)]
        self.assertFalse(self.ask(q,ptt=True)["ok"])
        self.lines=[]
        self.win["monitor_rect"]=WINDOW
        self.assertFalse(self.ask(q,ptt=True)["ok"])
        self.model.complete_prompt.assert_not_called()

    def test_card_move_preserves_note_and_never_captures(self):
        self._cross_app()
        orig=self.exe.send_command.side_effect
        def move(sid,cmd,**kw):
            result=orig(sid,cmd,**kw)
            if cmd["type"]=="overlay_move_card":
                result["data"]["card_rect"]=RECT
            return result
        self.exe.send_command.side_effect=move
        r=self.ask("龙龙在屏幕右上角写上方块电阻")
        self.assertTrue(r["ok"] and r["no_input"])
        original=self.s._paper
        for q, d in [("龙龙，把那个文字框往左移一点","left"),("再往下一点","down"),
                     ("文字框挪到左下角","bottom_left"),("把回答卡往右移100像素","right")]:
            self.assertTrue(self.ask(q,ptt=True)["ok"], q)
            self.assertIs(self.s._paper,original)
            self.assertEqual([c["direction"] for c,_ in self.commands if c["type"]=="overlay_move_card"][-1],d)
        self.assertEqual(self.ops().count("overlay_move_card"),4)
        self.assertNotIn("capture_region",self.ops())
        self.assertFalse(set(self.ops()) - SAFE - {"overlay_move_card"})
        self.assertTrue(self.ask("清除批注",ptt=True)["ok"])
        self.assertIsNone(self.s._paper)
        self.model.complete_prompt.assert_not_called()

    def test_change_question_same_image_returns_locally(self):
        self._cross_app()
        self.assertTrue(self.ask("龙龙看一下我现在的电脑屏幕")["ok"])
        res=self.ask("龙龙看看屏幕有什么变化")
        self.assertTrue(res["ok"],res)
        self.assertIn("没有变化",res["reply"])
        self.assertEqual(self.model.complete_prompt.call_count,1)
        self.assertEqual(self.ops().count("capture_region"),2)
        self.s.stop_session()
        self.assertIsNone(self.s._screen_index)

    def test_pointing_reference_is_explicit_and_location_scoped(self):
        self._cross_app()
        orig=self.exe.send_command.side_effect
        def pointed(sid,cmd,**kw):
            r=orig(sid,cmd,**kw)
            if cmd["type"]=="ping":
                r["data"].update(cursor=[-900,450],foreground_hwnd=31,stop_gen=6)
            return r
        self.exe.send_command.side_effect=pointed
        for q in ["我鼠标指的这个公式是什么意思", "鼠标指的这个公示是什么意思",
                  "解释一下我鼠标指的公式","帮我看一下我鼠标所在的位置",
                  "帮我解释一下我鼠标指的公式","鼠标指的东西是啥"]:
            before=self.ops().count("ping")
            r=self.ask(q,ptt=True)
            self.assertTrue(r["ok"] and r["kind"]=="paper_read",q)
            self.assertEqual(self.ops().count("ping"),before+1,q)
            self.assertIn("(500,500)", self.model.complete_prompt.call_args.args[0])
        self.assertFalse(set(self.ops())-SAFE-{"ping"})
        before=self.ops().count("ping")
        self.assertTrue(self.ask("龙龙解释一下这个公式")["ok"])
        self.assertEqual(self.ops().count("ping"),before)
        self.assertNotIn("(500,500)",self.model.complete_prompt.call_args.args[0])
        for q in ["输入：我鼠标指的公式是什么","教我怎么改鼠标指针的颜色","怎么获取鼠标位置",
                  "不要读鼠标位置，解释这个公式","为什么鼠标指针不动","不要截图，鼠标指的是什么"]:
            self.assertFalse(parse_voice_command(q).meta.get("pointed"),q)

    def test_pointer_outside_window_fallback_never_sends(self):
        self._cross_app()
        self.win["monitor_rect"]=WINDOW
        orig=self.exe.send_command.side_effect
        loc=[-1440,390]
        def pointed(sid,cmd,**kw):
            r=orig(sid,cmd,**kw)
            if cmd["type"]=="ping":
                r["data"].update(cursor=loc,foreground_hwnd=31,stop_gen=6)
            if cmd["type"]=="capture_region":
                r["data"].update(reading_window_only=True)
            return r
        self.exe.send_command.side_effect=pointed
        q="解释我鼠标指的公式"
        self.assertEqual(self.ask(q,ptt=True)["error"],"reading_pointer_outside")
        self.model.complete_prompt.assert_not_called()
        loc[0]=-810
        self.assertTrue(self.ask(q,ptt=True)["ok"])
        self.assertIn("(590,425)",self.model.complete_prompt.call_args.args[0])

    def test_only_current_card_can_reask_with_a_screen(self):
        self._cross_app()
        q="为什么会这样啊"
        res=self.ask(q,ptt=True)
        self.assertEqual(res["kind"],"chat")
        self.assertNotIn("capture_region",self.ops())
        card=[c for c,_ in self.commands if c["type"]=="overlay_reply_card"][-1]
        self.assertEqual(card["action_btn_id"],"screen_retry:"+res["card_id"])
        self.assertFalse(self.ask("看屏重答",source="keyboard",retry_owner=("wrong","wrong"))["ok"])
        self.assertTrue(self.ask("看屏重答",ptt=True)["ok"])
        self.assertIn(q,self.model.complete_prompt.call_args.args[0])
        self.assertFalse(self.ask("看屏重答",ptt=True)["ok"])
        self.assertEqual(self.ops().count("capture_region"),1)

    def _auto(self):
        from core.desktop_assistant.skydive_context import ScreenContext
        self._cross_app()
        self.s._context_enabled=True
        self.s._last_manual_input=-10
        self.s._live=live=ScreenContext(self.s)
        orig=self.exe.send_command.side_effect
        self.tiles=list(range(96))
        def auto(sid,cmd,**kw):
            r=orig(sid,cmd,**kw)
            if cmd.get("preview_only"):
                r["data"]={"hwnd":31,"tile_hashes":list(self.tiles)}
            elif cmd["type"]=="capture_region" and self.tiles[1] == 345:
                import io, base64
                from PIL import Image
                b=io.BytesIO()
                Image.new("RGB",(2,2),"blue").save(b,"PNG")
                r["data"]["image_png_base64"]=base64.b64encode(b.getvalue()).decode()
            return r
        self.exe.send_command.side_effect=auto
        return live

    def test_auto_stable_frames_fast_switches_and_privacy(self):
        live=self._auto()
        for t in [1,1.3,1.7]:
            self.win["window_title"]=str(t)
            live.tick(t)
        self.model.complete_prompt.assert_not_called()
        live.tick(3)
        self.assertEqual(live.sent,1)
        self.assertTrue(live.key)
        self.assertNotIn("ping",self.ops())
        self.tiles[0]=12345
        for t in [4,12,16,19,22]:
            live.tick(t)
        self.assertEqual(live.sent,1)
        self.tiles[:38]=[345]*38
        live.tick(25)
        self.assertEqual(live.sent,1)
        live.tick(29)
        self.assertEqual(live.sent,2)
        self.win["app_name"]="powershell.exe"
        live.tick(44)
        self.assertEqual(live.state,"protected")
        self.assertFalse(live.key)
        self.s._allow_screen_context=lambda:False
        live.tick(48)
        self.assertEqual(live.state,"paused")
        self.s.stop_session()
        live.tick(63)
        self.assertTrue(live.done.is_set())
        self.assertEqual(self.model.complete_prompt.call_count,2)

    def test_manual_input_invalidates_frame_not_authorization(self):
        from unittest.mock import patch
        live = self._auto()
        live.tick(1)
        live.tick(3)
        with patch.object(live, "_capture", return_value={"ok":False,"error_code":"stale_stop_generation"}):
            live.tick(16)
        self.assertEqual(live.state,"tracking")
        live.tick(18)
        self.assertEqual((live.state,live.reason,live.sent),("ready","",1))

    def test_live_reuse_bound_to_the_exact_question_image(self):
        live=self._auto()
        live.tick(1)
        live.tick(3)
        first=self.model.complete_prompt.call_args.kwargs
        self.model.complete_prompt.return_value.update(reused_screen=True)
        self.assertTrue(self.ask("这是什么意思啊",ptt=True)["ok"])
        second=self.model.complete_prompt.call_args.kwargs
        self.assertTrue(second["reuse_screen"])
        self.assertEqual(first["screen_key"],second["screen_key"])
        self.assertEqual(live.reused,1)
        self.win["window_title"]="another"
        self.assertTrue(self.ask("解释一下这个公式",ptt=True)["ok"])
        third=self.model.complete_prompt.call_args.kwargs
        self.assertFalse(third["reuse_screen"])
        self.assertNotEqual(first["screen_key"],third["screen_key"])
        self.assertNotIn("ping",self.ops())
