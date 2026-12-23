import json, sys, tempfile, threading, unittest, urllib.error, urllib.request
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import engine, server

def lines(d,top,n,space,x0=60,x1=1180,fill=(150,150,150)):
    for k in range(n):y=round(top+k*space);d.line((x0,y,x1,y),fill=fill,width=1)

def page(bass=True,watermark=False,cursor=None):
    """A Guitar Pro style page: staff + tablature systems joined by a left line."""
    im=Image.new('RGB',(1280,720),(244,244,244));d=ImageDraw.Draw(im);systems=[]
    for top in (60,330):
        lines(d,top,5,10);tab=top+80;n=4 if bass else 6;lines(d,tab,n,14)
        bottom=tab+(n-1)*14;d.line((60,top,60,bottom),fill=(20,20,20),width=2)
        for x in (340,620,900,1180):
            d.line((x,top,x,top+40),fill=(10,10,10),width=2);d.line((x,tab,x,bottom),fill=(10,10,10),width=2)
        for x in range(120,1160,60):d.ellipse((x,top+12,x+9,top+19),fill=(0,0,0));d.text((x,tab+12),'7',fill=(0,0,0))
        systems.append((top,bottom))
    if watermark:d.rectangle((300,120,700,300),fill=(212,212,212))
    if cursor:d.line((cursor,50,cursor,500),fill=(185,195,175),width=2)
    return im,systems

class Detection(unittest.TestCase):
    def test_staff_and_bass_tab_form_one_system(self):
        im,_=page(bass=True)
        found=engine.detect_systems(im,'bass')
        self.assertEqual([[n for _,n,_ in c['staves']] for c in found],[[5,4],[5,4]])
        self.assertEqual([c['y'] for c in found],[60,330])
        self.assertEqual(engine.detect_systems(im,'guitar'),[])
    def test_guitar_tab_detected_through_watermark(self):
        im,_=page(bass=False,watermark=True)
        self.assertEqual([[n for _,n,_ in c['staves']] for c in engine.detect_systems(im,'guitar')],[[5,6],[5,6]])

class Cleaning(unittest.TestCase):
    def test_watermark_removed_but_light_staff_line_kept(self):
        # A pale staff line (202 on a 244 page) under a semi-transparent watermark
        # that darkens the page to 212: multiplied, the line is about 175 there.
        v=np.full((60,200),244,np.int16);v[30,:]=202
        v[10:50,20:180]=(v[10:50,20:180].astype(np.int32)*212//244).astype(np.int16)
        out=engine.notation_value(v)
        self.assertEqual(int(out[20,100]),255)                   # watermark gone
        self.assertLess(int(out[30,100]),240)                    # line kept
    def test_light_cursor_line_is_not_kept(self):
        v=np.full((60,200),244,np.int16);v[:,100]=185
        self.assertTrue((engine.notation_value(v)[:,100]==255).all())

class Barlines(unittest.TestCase):
    def row(self,cursor=None):
        im,_=page(bass=True,cursor=cursor);c=engine.detect_systems(im,'bass')[0]
        job=Path(tempfile.mkdtemp());(job/'frames').mkdir();im.save(job/'frames'/'frame_00001.png')
        c.update(frame='frame_00001.png',ocr_confidence=1,instrument='bass')
        clean,raw,meta=engine.row_material(job,c)
        return engine.close_system(engine.barlines(clean,meta['anchor'],c['space'],meta['prefix'],meta['staves']),c,meta),meta
    def test_barlines_cross_staff_and_tab(self):
        bars,meta=self.row();self.assertEqual(len(bars),4)
    def test_playback_cursor_is_not_a_barline(self):
        bars,meta=self.row(cursor=480);self.assertEqual(len(bars),4)

class Labels(unittest.TestCase):
    def test_measure_number_below_section_name_is_chosen(self):
        im=Image.new('RGB',(400,200),(244,244,244));d=ImageDraw.Draw(im)
        lines(d,120,6,14,40,380);d.rectangle((60,60,100,80),fill=(0,0,0))      # section name block, 1.4x taller than digits
        d.text((48,104),'13',fill=(0,0,0))
        c=dict(space=14.0,y=120,staff_left=40)
        label=np.asarray(engine.tab_label(im,c))
        ys,xs=np.where(label<128);self.assertTrue(len(ys)>0)
        self.assertLess(label.shape[0],120)                                   # tight crop for Vision

class Export(unittest.TestCase):
    def test_tall_systems_export_on_fewer_rows_per_page(self):
        tmp=Path(tempfile.mkdtemp());(tmp/'rows').mkdir();(tmp/'frames').mkdir();rows=[]
        for i in range(12):
            im=Image.new('L',(620,400),255);d=ImageDraw.Draw(im)
            for k in range(5):d.line((16,80+10*k,600,80+10*k),fill=0)
            for k in range(4):d.line((16,160+14*k,600,160+14*k),fill=0)
            for x in (150,300,450,600):d.line((x,80,x,120),fill=0);d.line((x,160,x,202),fill=0,width=4 if (i==11 and x==600) else 1)
            rid=f'r{i:03d}';im.save(tmp/'rows'/f'{rid}.png');Image.new('RGB',(640,500),'white').save(tmp/'frames'/f'{rid}.png')
            rows.append(dict(id=rid,start=1+4*i,bars=[150,300,450,600],reviewed=True,issues=[],space=10,anchor=80,height=400,extent=122,staves=[[0,5,10],[80,4,14]],
                             left=0,right=620,prefix=55,y=100,top=-60,bottom=140,frame=rid+'.png',time=i*3,alternatives=[]))
        with unittest.mock.patch.object(engine,'auto_verify',return_value=dict(passed=True,failures=[])):
            name,audit=engine.export_pdf(tmp,dict(title='贝斯',rows=rows,source_url='',id='t',instrument='bass'),dict(title='贝斯',margin=10,density='compact'))
        self.assertTrue(name.endswith('_A4贝斯谱.pdf'));self.assertEqual(audit['measures'],48);self.assertGreater(audit['pages'],1)

class Server(unittest.TestCase):
    def test_instrument_is_validated_and_stored(self):
        tmp=tempfile.TemporaryDirectory();orig=server.JOBS;server.JOBS=Path(tmp.name)
        try:
            jid,path=server.new_job(instrument='guitar');self.assertEqual(server.get_state(jid)['instrument'],'guitar');self.assertEqual(server.get_state(jid)['title'],'新吉他谱')
            with self.assertRaises(server.APIError):server.instrument_of('ukulele')
            self.assertEqual(server.instrument_of(None),'drums')
        finally:server.JOBS=orig;tmp.cleanup()

import unittest.mock
if __name__=='__main__':unittest.main()
