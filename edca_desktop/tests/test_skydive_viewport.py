from unittest import TestCase
import io
from PIL import Image, ImageDraw

from core.desktop_assistant.skydive_reading import ReadingStream
from core.desktop_assistant.skydive_viewport import select_view
from core.desktop_assistant.models import AssistantConfig


class ViewportTests(TestCase):
    area = dict(left=-2000,top=-80,right=0,bottom=1120)

    def image(self, change=None):
        image=Image.new("RGB",(1000,600),"white")
        if change:
            ImageDraw.Draw(image).rectangle(change,fill="teal")
        out=io.BytesIO()
        image.save(out,"PNG")
        return out.getvalue()

    def test_initial_scope_disabled(self):
        for raw in [{},{"desktop_assistant_external_vision":True},
                    {"desktop_assistant_screen_on_request":True},
                    {"desktop_assistant_external_vision":True,"desktop_assistant_screen_on_request":"yes"}]:
            self.assertFalse(AssistantConfig.from_settings(raw).screen_on_request)
        raw=dict(desktop_assistant_external_vision=True,desktop_assistant_screen_on_request=True)
        self.assertTrue(AssistantConfig.from_settings(raw).to_settings_patch()["desktop_assistant_screen_on_request"])

    def test_delta_is_only_used_when_the_user_asks_for_the_new_part(self):
        a,b=self.image(),self.image((50,130,300,230))
        prev=select_view(a,self.area,"看一下我的屏幕",None,1,None)[2]
        q="刚刚弹出的框是什么意思"
        for prompt,identity,kind in [(q,1,"changed"),(q,2,"screen"),("讲讲这个公式",1,"screen"),
                                     ("看看整个屏幕上新出现的文字",1,"screen")]:
            png,area,idx,mode=select_view(b,self.area,prompt,None,identity,prev)
            self.assertEqual(mode,kind,prompt)
            if kind=="changed":
                self.assertLess(Image.open(io.BytesIO(png)).width,1000)
                self.assertEqual(area["left"],-2000)
                self.assertGreaterEqual(area["right"],-1400)
            else:
                self.assertEqual(png,b)
        # A one-pixel change in a tiny superscript invalidates equality.
        tiny=self.image((142,153,142,153))
        self.assertEqual(select_view(tiny,self.area,q,None,1,prev)[3],"screen")

    def test_named_target_crop_maps_back_to_real_coordinates(self):
        rect=dict(left=-1430,top=400,right=-990,bottom=484)
        png,area,_,mode=select_view(self.image(),self.area,"公式二是什么意思",rect,1,None)
        self.assertEqual(mode,"target")
        self.assertLess(area["left"],rect["left"])
        self.assertGreater(area["right"],rect["right"])
        result=ReadingStream(self.area,area).finish('{"box":[250,250,750,750]}\n式二')[0]
        self.assertEqual(result["left"],area["left"]+(area["right"]-area["left"])//4)
