"""Score layouts beyond the first creator's: small single-digit numbers, systems
at the frame edge, start repeats and final barlines found one pixel off."""
import sys, unittest
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import engine

class LayoutTests(unittest.TestCase):
    def test_untile_reads_one_copy(self):
        self.assertEqual(engine.untile('1 1 1'),'1')
        self.assertEqual(engine.untile('141414'),'14')
        self.assertEqual(engine.untile('9 6 6'),'')
        self.assertEqual(engine.untile(''),'')

    def test_tile_label_repeats_the_glyph(self):
        im=Image.new('L',(60,40),255);ImageDraw.Draw(im).rectangle((28,10,30,24),fill=0)
        tile=engine.tile_label(im,4,30);a=np.asarray(tile)<128
        runs=engine.clusters(np.where(a.any(0))[0],1)
        self.assertEqual(len(runs),3)
        self.assertIsNone(engine.tile_label(Image.new('L',(20,20),255)))

    def test_stems_cut_by_the_frame_edge_are_accepted(self):
        a=np.full((100,200),255,np.uint8)
        for x in (40,90,140):a[60:100,x:x+2]=0  # stems running off the bottom
        g=Image.fromarray(a)
        self.assertFalse(engine.cut_crosses_glyph(g,98,d=14))
        self.assertTrue(engine.cut_crosses_glyph(g,98))  # without d the old strict rule applies
        a[90:100,100:130]=0  # a beam or notehead cut by the edge is not
        self.assertTrue(engine.cut_crosses_glyph(Image.fromarray(a),98,d=14))
        b=np.full((100,200),255,np.uint8);b[40:60,50:52]=0
        self.assertTrue(engine.cut_crosses_glyph(Image.fromarray(b),50,d=14))  # inside the frame: strict

    def test_final_barline_found_one_pixel_right_of_its_core(self):
        d=15;anchor=20;a=np.full((100,300),255,np.uint8)
        for k in range(5):a[anchor+k*d,:]=0
        a[anchor:anchor+4*d+1,270:272]=0;a[anchor:anchor+4*d+1,276:283]=0;a[anchor:anchor+4*d+1,283]=170  # thin, thick, grey edge
        g=Image.fromarray(a)
        self.assertGreaterEqual(engine.barline_width(g,anchor,d,283),6)
        self.assertTrue(engine.final_barline(g,anchor,d,283))

    def test_start_repeat_after_the_clef_is_not_a_measure(self):
        d=15;anchor=30;w=900;a=np.full((140,w),255,np.uint8)
        for k in range(5):a[anchor+k*d,:]=0
        prefix=40
        for x in (prefix+int(3.2*d),300,560,880):a[anchor:anchor+4*d+1,x:x+2]=0
        bars=engine.barlines(Image.fromarray(a),anchor,d,prefix)
        self.assertEqual(len(bars),3)
        self.assertGreater(bars[0],prefix+4.5*d)

    @staticmethod
    def digit(loop_at_bottom):
        """A 6 (loop at the bottom) or 9 (loop at the top) as glyphs() returns it."""
        g=np.zeros((24,16))
        lo,hi=(13,23) if loop_at_bottom else (0,10)
        g[lo:hi+1,2:4]=1;g[lo:hi+1,12:14]=1;g[lo:lo+2,2:14]=1;g[hi-1:hi+1,2:14]=1  # the loop
        if loop_at_bottom:g[0:lo,2:4]=1  # 6: tail up the left
        else:g[hi:24,12:14]=1  # 9: tail down the right
        return g

    def test_six_and_nine_by_loop_position(self):
        six,nine=self.digit(True),self.digit(False)
        self.assertEqual(engine.six_or_nine(six),'6');self.assertEqual(engine.six_or_nine(nine),'9')
        self.assertEqual(engine.fix_69('99',[six,six]),'66')
        self.assertEqual(engine.fix_69('69',[nine,six]),'96')
        self.assertEqual(engine.fix_69('99',[six]),'99')  # merged glyphs: left alone
        self.assertEqual(engine.six_or_nine(np.zeros((24,16))),None)

    def test_multirest_after_the_time_signature(self):
        d=9;anchor=72;a=np.full((153,620),255,np.uint8)
        for k in range(5):a[anchor+k*d,16:600]=0
        for x in (300,600):a[anchor:anchor+4*d+1,x]=0
        a[anchor+d:anchor+3*d,70:73]=0  # time signature digits standing in the first measure
        a[87:94,110:280]=0;a[82:99,110]=0;a[82:99,279]=0  # the thick bar
        self.assertEqual(engine.multirest_segments(Image.fromarray(a),anchor,d,55,[300,600]),[0])

    def test_strokes_between_staves_go_to_the_nearer_staff(self):
        d=10;y=60;a=np.full((300,400),255,np.uint8)
        for top in (y,190):
            for k in range(5):a[top+k*d,:]=0
        a[100:126,50:52]=0  # our stem hangs below our staff
        g=Image.fromarray(a);dr=ImageDraw.Draw(g);dr.ellipse((146,170,155,179),outline=0,width=2)  # their open hi-hat "o"
        top,bottom,theirs,moved_top,moved_bottom=engine.owned_cut(g,0,400,y,d,-80,90,80,90)
        self.assertEqual(bottom,68);self.assertTrue(moved_bottom);self.assertFalse(moved_top)
        self.assertTrue(theirs[170:180,146:156].any());self.assertFalse(theirs[100:126,50:52].any())
        dr.rectangle((250,140,256,150),fill=0)  # a stroke halfway between: whose is it?
        self.assertIsNone(engine.owned_cut(g,0,400,y,d,-80,90,80,90))

    @staticmethod
    def staff_row(d=10,w=400):
        a=np.full((9*d,w),255,np.uint8);anchor=2*d
        for k in range(5):a[anchor+k*d,:]=0
        return a,anchor

    def test_repeat_dots_are_found_and_lookalikes_are_not(self):
        d=10;a,anchor=self.staff_row(d)
        for x in (200,390):a[anchor:anchor+4*d+1,x:x+2]=0  # barlines
        for cy in (anchor+15,anchor+25):a[cy-2:cy+3,183:188]=0  # :| before the barline at 200
        im=Image.fromarray(a);row=dict(space=d,anchor=anchor,prefix=20,bars=[200,390])
        self.assertEqual(engine.find_repeats(im,row),{'start':[],'end':[0]})
        b,_=self.staff_row(d)
        b[anchor:anchor+4*d+1,390:392]=0;b[anchor+18:anchor+23,60:360]=0  # a multirest bar...
        b[anchor+12:anchor+29,60:62]=0;b[anchor+12:anchor+29,358:360]=0  # ...with its end strokes
        self.assertEqual(engine.find_repeats(Image.fromarray(b),dict(space=d,anchor=anchor,prefix=20,bars=[390])),{'start':[],'end':[]})

    def test_a_gap_after_a_repeat_sign_is_still_a_gap(self):
        def row(i,start,n,**rep):return dict(id=f'r{i}',start=start,bars=list(range(100,100+100*n,100)),prefix=10,left=0,right=10000,rests=[],repeats=dict(start=rep.get('s',[]),end=rep.get('e',[])))
        ok=lambda rows:[x['message'] for x in engine.validation(rows)['issues']]
        self.assertTrue(ok([row(0,1,4,s=[0],e=[3]),row(1,9,4)]))  # a gap after :| is a missed row, not played numbering
        self.assertEqual(ok([row(0,1,4,s=[0],e=[3]),row(1,5,4)]),[])  # as written
        self.assertTrue(ok([row(0,1,4,s=[0],e=[3]),row(1,7,4)]))  # neither
        self.assertTrue(ok([row(0,1,4),row(1,9,4)]))  # no repeat sign: a gap is a misread
        self.assertTrue(ok([row(0,1,4,s=[1]),row(1,5,4,e=[1]),row(2,14,4)]))

    def test_multirest_counts_are_settled_by_the_numbering(self):
        def row(i,start,bars,rests=()):return dict(id=f'r{i}',start=start,bars=bars,prefix=10,left=0,right=10000,rests=[dict(x=x,**v) for x,v in rests],issues=[])
        # 6 read as 9: bars 54-55 are a multirest, then 3 more; the next row starts at 62
        rows=[row(0,54,[300,500,700],[(150,dict(count=9))]),row(1,62,[300,600,900,1200]),row(2,66,[300])]
        engine.settle_rest_counts(rows);self.assertEqual(rows[0]['rests'][0]['count'],6);self.assertIn('按下一行编号推断',rows[0]['issues'][0])
        # two readings each; only 5 + 6 fits bar 14
        rows=[row(0,1,[300,500,700,900],[(150,dict(count=None,ocr_text=['5','L0'])),(400,dict(count=None,ocr_text=['6','9']))]),row(1,14,[300,600]),row(2,16,[300])]
        engine.settle_rest_counts(rows);self.assertEqual([x['count'] for x in rows[0]['rests']],[5,6])
        # the next number is not confirmed by the row after it: nothing is guessed
        rows=[row(0,54,[300,500,700],[(150,dict(count=9))]),row(1,62,[300,600]),row(2,70,[300])]
        engine.settle_rest_counts(rows);self.assertEqual(rows[0]['rests'][0]['count'],9)

    def test_another_multirest_reading_is_taken_before_renumbering(self):
        row=dict(start=54,bars=[300,500,700],prefix=10,rests=[dict(x=150,count=9)])
        self.assertEqual(engine.other_rest_reading(row,lambda n:n==62),[6])  # 6 read as 9: bar 62 exists
        self.assertIsNone(engine.other_rest_reading(row,lambda n:n==63))  # nothing fits
        self.assertEqual(row['rests'][0]['count'],9)  # left as read

    def test_multirest_digits_by_template_and_loop(self):
        self.assertEqual(engine.loop_digit(self.digit(True)),'6');self.assertEqual(engine.loop_digit(self.digit(False)),'9')
        im=Image.new('L',(120,120),255);ImageDraw.Draw(im).text((20,10),'7',fill=0,font=engine.ImageFont.truetype('/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf',80))
        self.assertEqual(engine.template_digits(im),'7')
        self.assertIn(7,engine.rest_choices(dict(count=None,ocr_text=['L'])))  # Vision's "L" is a bold 7

    def test_a_thin_double_barline_ends_a_piece(self):
        d=9;anchor=20;a=np.full((80,300),255,np.uint8)
        for k in range(5):a[anchor+k*d,:]=0
        a[anchor:anchor+4*d+1,290:292]=0;a[anchor:anchor+4*d+1,285:287]=0  # ||
        g=Image.fromarray(a);self.assertTrue(engine.double_barline(g,anchor,d,291));self.assertFalse(engine.final_barline(g,anchor,d,291))
        a[anchor-8:anchor+4*d+1,285:287]=0  # the first stroke is a stem rising above the staff
        self.assertFalse(engine.double_barline(Image.fromarray(a),anchor,d,291))

    def test_numbers_read_upside_down_are_misreadings(self):
        self.assertEqual(engine.upside_down('119'),'611');self.assertEqual(engine.upside_down('123'),'')
        self.assertTrue(engine.plausible_misread(611,119));self.assertTrue(engine.plausible_misread(601,109))
        self.assertFalse(engine.plausible_misread(612,119))

    def test_a_box_beside_a_measure_number_is_blanked(self):
        im=Image.new('L',(212,132),255);d=ImageDraw.Draw(im)
        d.rectangle((40,50,60,90),fill=0)  # the number (a solid stroke)
        d.rectangle((110,35,200,115),outline=0,width=4);d.rectangle((130,60,150,95),fill=0)  # "X3" in its box
        out=np.asarray(engine.blank_boxes(im))
        self.assertTrue((out[50:90,40:60]<128).all());self.assertTrue((out[35:116,110:201]==255).all())

    def test_a_confusable_number_is_settled_by_video_order(self):
        def row(i,start,t):return dict(id=f'r{i}',start=start,bars=[100,200,300,400],prefix=10,left=0,right=1000,rests=[],first_seen=t,y=100)
        rows=[row(0,1,0),row(1,5,10),row(2,6,20),row(3,13,30)]  # "9" read as 6, seen between 5 and 13
        engine.settle_numbers_by_time(rows);self.assertEqual([r['start'] for r in rows],[1,5,9,13])
        rows=[row(0,1,0),row(1,5,10),row(2,6,10),row(3,13,30)]  # same page: the order is unclear, nothing changes
        engine.settle_numbers_by_time(rows);self.assertEqual(sorted(r['start'] for r in rows),[1,5,6,13])

if __name__=='__main__':unittest.main()
