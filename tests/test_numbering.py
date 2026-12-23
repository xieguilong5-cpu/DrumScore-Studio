import copy, sys, tempfile, unittest
from unittest.mock import patch
from pathlib import Path
from PIL import Image, ImageDraw
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import engine

def staff(width=620,bars=(),rest_segment=None,prefix=55):
    im=Image.new('L',(width,153),255);d=ImageDraw.Draw(im)
    for y in range(72,109,9):d.line((16,y,width-20,y),fill=0)
    for x in bars:d.line((x,72,x,108),fill=0)
    if rest_segment is not None:
        edges=[prefix,*bars];lo,hi=edges[rest_segment]+12,edges[rest_segment+1]-12
        d.rectangle((lo,87,hi,93),fill=0);d.line((lo,82,lo,98),fill=0);d.line((hi,82,hi,98),fill=0)
        d.text(((lo+hi)//2,50),'3',fill=0)
    return im

class Barlines(unittest.TestCase):
    def test_time_signature_after_a_barline_is_not_a_measure(self):
        im=staff(bars=(200,400,600));ImageDraw.Draw(im).line((414,72,414,108),fill=0,width=2)
        self.assertEqual(engine.barlines(im,72,9,55),[200,400,600])
    def test_final_double_barline_keeps_the_last_stroke(self):
        im=staff(bars=(200,400,588,600))
        self.assertEqual(engine.barlines(im,72,9,55),[200,400,600])
    def test_a_stem_from_a_beam_on_the_top_line_to_a_head_on_the_bottom_line(self):
        im=staff(bars=(300,600));d=ImageDraw.Draw(im)
        d.rectangle((150,72,180,75),fill=0)  # beam lying on the top line
        for x in (150,180):d.line((x,72,x,108),fill=0);d.ellipse((x-10,104,x,112),fill=0)  # heads on the bottom line
        d.rectangle((520,72,597,75),fill=0);d.line((597,72,597,108),fill=0);d.ellipse((587,104,597,112),fill=0)  # a beam ending ...
        self.assertEqual(engine.barlines(im,72,9,55),[300,600])  # ... a few pixels before the barline leaves it a barline

class GapOwners(unittest.TestCase):
    def test_marks_between_rows_are_kept_and_only_the_neighbours_notes_go(self):
        import numpy as np
        d=9;W=600;a=np.zeros((400,W),bool)
        def staff(y):
            for k in range(5):a[y+k*d,10:W-10]=True
        def bracket(x,y,up):
            a[y,x:x+40]=True
            for xx in (x,x+39):a[(y-6 if up else y):(y if up else y+7),xx]=True
        staff(40);staff(200)                     # the row above, ours at 200
        a[76:96,100]=True;bracket(90,150,True)   # above: its stem, its bracket under it (opens up)
        a[76:160,500]=True                       # a long stem of the row above, reaching low
        bracket(300,170,False)                   # our bracket over our staff (opens down)
        a[236:252,120]=True;bracket(110,262,True) # ours below: a stem, our bracket after a blank band
        a[300,400:420]=True;a[296:304,405]=True   # a mark of the row below, further down
        top,bottom,theirs,et,eb,mine=engine.settle_gaps(np.where(a,0,255).astype(np.uint8),200,150,72,d,-60,40)
        self.assertTrue(96<200+top<=144)         # the bracket under the row above is kept too (twice, not lost)
        self.assertTrue(theirs[150,500] and not theirs[150,95])  # its stem reaching into the crop is erased
        self.assertTrue(200+bottom>=304 and not theirs[262,120])  # our low bracket and the next row's mark kept
    def test_small_marks_above_are_kept_when_the_row_above_is_out_of_view(self):
        import numpy as np
        d=9;W=600;a=np.zeros((300,W),bool)
        for k in range(5):a[200+k*d,10:W-10]=True  # our staff; the row above is out of view
        a[95:150,10:W-10:40]=True                  # the stems of the row above, coming in from the top
        for x in (100,300):a[145:153,x:x+7]=True;a[148,x-1:x+8]=True  # our "o" marks over the staff
        a[165:200,200]=True                        # our stem
        r=engine.settle_gaps(np.where(a,0,255).astype(np.uint8),200,60,72,d,-40,40)
        self.assertIsNotNone(r)
        self.assertTrue(200+r[0]<=143,r[0])        # the marks are in, not cut off above the old cut
    def test_the_heading_is_kept_as_printed_without_the_credit(self):
        import numpy as np
        from PIL import Image
        a=np.full((300,1000),255,np.uint8)
        a[100:140,350:650]=0   # a title the reader missed
        a[160:175,460:540]=0   # artist
        a[200:220,30:150]=0    # tempo and style box
        a[200:218,900:960]=0   # the arranger's credit
        a[230:238,495:505]=0   # an o of the first row
        a[10:25,700:990]=0     # the watermark
        items=[dict(text='J=73 Shuffle',x=30,y=200,w=120,h=20),dict(text='某老师',x=900,y=200,w=60,h=18),dict(text='示例水印甲',x=700,y=10,w=290,h=15)]
        im,left,words=engine.header_block(Image.fromarray(a),0,dict(y=300,space=8,staff_left=40),items,1000)
        out=np.asarray(im)<150
        self.assertEqual(words,['J=73 Shuffle'])
        self.assertTrue(620<=out.shape[1]<640)                  # tempo to the title's end, nothing at the credit
        self.assertTrue(out[:30].any())                          # the title is there
        self.assertTrue(120<=im.height<130)                     # title to the tempo line: no o, no watermark

    def test_the_credit_is_taken_out_of_a_row_and_notes_stay(self):
        import numpy as np
        from PIL import Image,ImageDraw,ImageFont
        font=ImageFont.truetype(engine.FONT,24)
        mark=Image.new('L',(90,34),255);ImageDraw.Draw(mark).text((4,2),'某老师',font=font,fill=0)
        t=np.asarray(mark)<150
        row=Image.new('L',(600,120),255);d=ImageDraw.Draw(row)
        row.paste(mark.resize((117,44)),(400,6))   # the credit, a bit larger in the row
        d.line((0,90,600,90),fill=0,width=2);d.line((420,40,420,90),fill=0,width=2)  # a staff line, a stem into the box
        out=np.asarray(engine.erase_credit(row,t))<150
        self.assertFalse(out[6:50,430:517].any())        # the credit is gone
        self.assertTrue(out[90,:].all() and out[45:89,420].all())  # staff line and stem stay
        self.assertIsNone(engine.erase_credit(Image.new('L',(600,120),255),t))

    def test_a_repeat_box_running_into_the_first_measure_stays_at_the_row_start(self):
        import numpy as np
        d=9;anchor=72;target=Image.new('L',(200,153),255);dr=ImageDraw.Draw(target)
        dr.text((8,anchor-30),'12',fill=0)                          # the video's own number
        dr.rectangle((40,anchor-28,75,anchor-10),outline=0,width=2)  # "X3" box over the barline at 55
        head,kept=engine.row_head(target,55,anchor,d)
        a=np.asarray(head)<180
        self.assertTrue(kept and a[:,40:55].any())   # the box's left part stays
        self.assertFalse(a[:,5:30].any())            # the number goes

    def test_the_x_in_a_faint_repeat_box_over_the_row_start_is_not_taken_for_the_number(self):
        import numpy as np
        d=9;anchor=72;target=Image.new('L',(200,153),255);dr=ImageDraw.Draw(target)
        dr.text((8,anchor-30),'33',fill=0)                            # the video's own number
        dr.rectangle((30,anchor-30,70,anchor-10),outline=190,width=1)  # a thin, light frame ...
        for x in (38,52,64):dr.line((x,anchor-30,x+2,anchor-30),fill=255)  # ... broken in places
        dr.line((36,anchor-26,44,anchor-14),fill=0,width=2);dr.line((44,anchor-26,36,anchor-14),fill=0,width=2)  # the "X"
        head,kept=engine.row_head(target,48,anchor,d)
        a=np.asarray(head)<180
        self.assertTrue(a[anchor-26:anchor-13,36:45].any())  # the X stays
        self.assertFalse(a[:,5:28].any())                    # the number goes

    def test_the_next_rows_o_marks_are_taken_from_under_a_row_when_the_next_rows_have_them(self):
        import numpy as np
        d=9;lines=[72+i*d for i in range(5)]
        def row(os,y):
            im=Image.new('L',(400,153),255);dr=ImageDraw.Draw(im)
            for l in lines:dr.line((0,l,399,l),fill=0)
            for x in os:dr.ellipse((x-3,y-3,x+3,y+3),outline=0,width=1)
            return np.asarray(im)
        upper=row([50,100,150,200],146)
        # the next video row split over two printed rows: two o above each
        out,gone=engine.drop_next_rows_o(upper,[row([300,350],50),row([20,70],50)],d,lines,[lines,lines])
        self.assertEqual(len(gone),4);self.assertFalse((out[130:153]<160).any())
        out,gone=engine.drop_next_rows_o(upper,[row([300],50)],d,lines,[lines])  # fewer above the next rows: kept
        self.assertEqual(gone,[]);self.assertTrue((out==upper).all())
        word=upper.copy();ImageDraw.Draw(im:=Image.fromarray(word)).line((107,143,107,149),fill=0)  # an o in a word ("ol")
        out,gone=engine.drop_next_rows_o(np.asarray(im),[row([300,350],50),row([20,70],50)],d,lines,[lines,lines])
        self.assertEqual(len(gone),3)
        # beside a hairpin it is still a lone o; o above this row's own staff count too
        line=upper.copy();ImageDraw.Draw(im:=Image.fromarray(line)).line((157,146,188,146),fill=0)
        both=np.minimum(np.asarray(im),row([300,320,340,360],50))
        out,gone=engine.drop_next_rows_o(both,[row([20],50)],d,lines,[lines])
        self.assertEqual(len(gone),4);self.assertTrue((out[140:150,165:188]<160).any())  # the hairpin stays
        pair=row([50,59,100],146)  # "oo": two o side by side are still o, not a word
        out,gone=engine.drop_next_rows_o(pair,[row([300,320,340],50)],d,lines,[lines])
        self.assertEqual(len(gone),3)

    def test_the_next_rows_accents_and_triplets_go_from_under_a_row_but_its_own_stay(self):
        import numpy as np
        d=9;lines=[72+i*d for i in range(5)]
        def row(marks,y,own=()):
            im=Image.new('L',(500,170),255);dr=ImageDraw.Draw(im)
            for l in lines:dr.line((0,l,499,l),fill=0)
            for x in marks:dr.line((x,y-3,x+8,y),fill=0,width=2);dr.line((x+8,y,x,y+3),fill=0,width=2)  # ">"
            for x in own:  # this row's foot triplet: a stem to below the staff, "└3┘" under it
                dr.line((x,lines[4],x,lines[4]+30),fill=0,width=2);dr.line((x-6,lines[4]+40,x-6,lines[4]+34),fill=0,width=2);dr.line((x-6,lines[4]+40,x+16,lines[4]+40),fill=0,width=2);dr.line((x+16,lines[4]+40,x+16,lines[4]+34),fill=0,width=2)
            return np.asarray(im)
        upper=np.minimum(row([60,140,220],150),row([],0,own=[400]))
        out,gone=engine.drop_next_rows_marks([upper,row([80,160,240],50)],lines,d)
        self.assertEqual(gone,3);self.assertFalse((out[0][140:160,:300]<128).any())
        self.assertTrue((out[0][lines[4]+30:lines[4]+42,390:420]<128).any())  # the foot triplet stays
        out,gone=engine.drop_next_rows_marks([row([60],150),row([80],50)],lines,d)  # one alone: kept
        self.assertEqual(gone,0)

    def test_the_upper_rows_foot_triplets_go_from_over_a_row_but_its_own_brackets_and_accents_stay(self):
        import numpy as np
        d=9;lines=[72+i*d for i in range(5)]
        def row(up=(),down=(),accents=(),y=40):
            im=Image.new('L',(500,170),255);dr=ImageDraw.Draw(im)
            for l in lines:dr.line((0,l,499,l),fill=0)
            for x in up:  # "└3┘" (a gap in the line for the 3)
                dr.line((x,y-7,x,y),fill=0,width=2);dr.line((x,y,x+16,y),fill=0,width=2);dr.text((x+19,y-9),'3',fill=0);dr.line((x+28,y,x+44,y),fill=0,width=2);dr.line((x+44,y,x+44,y-7),fill=0,width=2)
            for x in down:  # "┌3┐"
                dr.line((x,y+7,x,y),fill=0,width=2);dr.line((x,y,x+16,y),fill=0,width=2);dr.text((x+19,y-5),'3',fill=0);dr.line((x+28,y,x+44,y),fill=0,width=2);dr.line((x+44,y,x+44,y+7),fill=0,width=2)
            for x in accents:dr.line((x,y-3,x+8,y),fill=0,width=2);dr.line((x+8,y,x,y+3),fill=0,width=2)
            return np.asarray(im)
        upper=row(up=[60,160],y=150)          # this row's own foot triplets, under its staff
        lower=row(up=[60,160],down=[300],accents=[420])
        out,gone=engine.drop_previous_rows_brackets([upper,lower],lines,d)
        self.assertEqual(gone,2)
        self.assertFalse((out[1][25:45,55:200]<128).any())      # the copies over the lower row go
        self.assertTrue((out[1][25:50,295:348]<128).any())      # its own "┌3┐" stays
        self.assertTrue((out[1][30:50,415:432]<128).any())      # an accent stays
        self.assertTrue((out[0]==upper).all())                  # the upper row keeps its own
        out,gone=engine.drop_previous_rows_brackets([row(),lower],lines,d)  # none under the row above: kept
        self.assertEqual(gone,0)

    def test_a_box_over_the_last_barline_is_cropped_whole(self):
        d=10;y=120;im=Image.new('RGB',(400,250),'white');dr=ImageDraw.Draw(im)
        for k in range(5):dr.line((20,y+k*d,300,y+k*d),fill=0)
        dr.rectangle((280,y-35,340,y-15),outline=0,width=2)  # "结尾solo" across the end of the staff
        self.assertEqual(engine.reach_right(im,2,307,y,110,d),343)
        im=Image.new('RGB',(400,250),'white');dr=ImageDraw.Draw(im)
        for k in range(5):dr.line((20,y+k*d,300,y+k*d),fill=0)
        dr.rectangle((320,y-35,360,y-15),outline=0,width=2)  # a mark wholly past the edge stays out
        self.assertEqual(engine.reach_right(im,2,307,y,110,d),307)

    def test_a_row_too_dense_for_four_measures_takes_fewer_instead_of_printing_small(self):
        full=[100]*12;tight=[80]*12;pres=[0]+[20]*11
        self.assertEqual(engine.rows_of_measures(12,set(),pres,full,tight),[[0,1,2,3],[4,5,6,7],[8,9,10,11]])
        full[5]=full[6]=200;tight[5]=tight[6]=170  # two dense measures: no four of them fit, even narrowed
        rows=engine.rows_of_measures(12,set(),pres,full,tight)
        self.assertEqual([k for g in rows for k in g],list(range(12)))
        self.assertTrue(all(pres[g[0]]+sum(tight[k] for k in g)<=420 for g in rows))
        self.assertEqual(rows[0],[0,1,2,3])
        self.assertEqual(engine.rows_of_measures(6,{2},pres,full[:6],tight[:6])[0],[0,1])  # a marked video row start still starts a row

    def test_a_multi_measure_rest_bar_narrows_but_note_heads_keep_their_width(self):
        import numpy as np
        d=9;lines=[72+i*d for i in range(5)];im=Image.new('L',(400,153),255);dr=ImageDraw.Draw(im)
        for l in lines:dr.line((0,l,399,l),fill=0)
        dr.rectangle((20,86,220,94),fill=0)  # the rest bar, thicker than a beam
        for x in (280,340):dr.ellipse((x-4,90-3,x+4,90+3),fill=0);dr.line((x+4,60,x+4,90),fill=0)
        g=np.asarray(im);narrow=engine.squeeze_row(g,320,lines);self.assertEqual(narrow.shape[1],320)
        def runs(a):  # widths of the dark stretches on the middle line: the bar, then the heads
            xs=np.where((a[86:94]<128).sum(0)>=6)[0];return [len(r) for r in np.split(xs,np.where(np.diff(xs)>1)[0]+1)]
        self.assertLess(runs(narrow)[0],runs(g)[0]);self.assertEqual(runs(narrow)[1:],runs(g)[1:])

    def test_a_row_is_spread_and_narrowed_only_by_repeated_columns(self):
        import numpy as np
        d=9;lines=[72+i*d for i in range(5)];im=Image.new('L',(300,153),255);dr=ImageDraw.Draw(im)
        for l in lines:dr.line((0,l,299,l),fill=0)
        for x in (40,120,200):dr.ellipse((x-4,90-3,x+4,90+3),fill=0);dr.line((x+4,60,x+4,90),fill=0)
        g=np.asarray(im);wide=engine.spread_row(g,420,lines);self.assertEqual(wide.shape,(153,420))
        cols=[c.tobytes() for c in g.T];self.assertEqual([c for i,c in enumerate(wide.T) if i==0 or not (c==wide.T[i-1]).all()][-1].tobytes(),cols[-1])
        heads=lambda a:[x for x in range(a.shape[1]) if (a[86:94,x]<128).sum()>=6]
        self.assertEqual(len(heads(wide)),len(heads(g)))   # every note head keeps its width
        narrow=engine.squeeze_row(wide,300,lines);self.assertEqual(narrow.shape[1],300)
        self.assertEqual(len(heads(narrow)),len(heads(g)))

    def test_a_box_over_a_barline_gives_each_measure_the_part_outside_it(self):
        import numpy as np
        d=9;anchor=72;target=Image.new('L',(300,153),255);dr=ImageDraw.Draw(target)
        for y in range(anchor,anchor+37,9):dr.line((0,y,299,y),fill=0)
        dr.line((150,anchor,150,anchor+36),fill=0)                    # the barline
        dr.rectangle((135,anchor-28,170,anchor-10),outline=0,width=2) # "X3" over it
        lp,rp=engine.edge_marks(target,40,151,anchor,d)
        self.assertIsNone(lp);self.assertEqual(rp.width,170-151+2)    # its right part, with the light edge
        lp,rp=engine.edge_marks(target,151,260,anchor,d)
        self.assertIsNone(rp);self.assertTrue((np.asarray(lp)<180).any())
        self.assertEqual(engine.edge_marks(target,40,120,anchor,d),(None,None))

    def test_a_mark_ending_at_the_edge_is_not_a_cut(self):
        import numpy as np
        from PIL import Image
        clean=np.full((40,60),255,np.uint8);clean[30:40,20:26]=0  # our "3" ends on the image's last row
        frame=np.full((100,60),255,np.uint8);frame[60:70,20:26]=0  # the same in the frame, nothing below it
        self.assertFalse(engine.edge_cut(Image.fromarray(clean),Image.fromarray(frame),39,70))
        frame[70:80,20:26]=0                                     # the stroke goes on past the cut
        self.assertTrue(engine.edge_cut(Image.fromarray(clean),Image.fromarray(frame),39,70))

class ClefBoundary(unittest.TestCase):
    def test_time_signature_stays_with_the_first_measure(self):
        im=staff(bars=(300,600));d=ImageDraw.Draw(im)
        d.rectangle((30,81,33,99),fill=0);d.rectangle((38,81,41,99),fill=0)  # percussion clef
        d.text((52,72),'5',fill=0);d.text((52,90),'4',fill=0);d.line((60,74,60,107),fill=0,width=2)  # time signature
        prefix=engine.clef_prefix(im,72,9,17)
        self.assertTrue(41<prefix<52,prefix)
        self.assertEqual(engine.barlines(im,72,9,prefix),[300,600])

class MultiRest(unittest.TestCase):
    def test_thick_bar_in_an_empty_measure_is_a_multirest(self):
        im=staff(bars=(200,400,600),rest_segment=1)
        self.assertEqual(engine.multirest_segments(im,72,9,55,[200,400,600]),[1])
    def test_measure_with_notes_is_not_a_multirest(self):
        im=staff(bars=(200,400,600),rest_segment=1);d=ImageDraw.Draw(im)
        for x in [230,270,330,370]:d.ellipse((x,94,x+9,100),fill=0);d.line((x+9,97,x+9,62),fill=0)
        self.assertEqual(engine.multirest_segments(im,72,9,55,[200,400,600]),[])
    def test_spans_follow_rest_position_after_bar_edits(self):
        row=dict(prefix=55,bars=[200,400,600],rests=[dict(x=300,count=14)])
        self.assertEqual(engine.row_spans(row),[1,14,1])
        row['bars']=[150,250,400,600]
        self.assertEqual(engine.row_spans(row),[1,1,14,1])
        row['rests'][0]['count']=None
        self.assertEqual(engine.row_spans(row),[1,1,1,1])

class Export(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.job=Path(self.tmp.name);(self.job/'rows').mkdir();(self.job/'frames').mkdir();self.rows=[]
        for idx,(start,bars,rest) in enumerate([(1,[150,300,450,600],None),(5,[200,400,600],1),(10,[300,600],None)]):
            rid=f'r{idx:03d}';im=staff(bars=bars,rest_segment=rest)
            if idx==2:ImageDraw.Draw(im).rectangle((bars[-1]-4,72,bars[-1],108),fill=0)
            im.save(self.job/'rows'/f'{rid}.png')
            Image.new('RGB',(640,300),'white').save(self.job/'frames'/f'{rid}.png')
            row=dict(id=rid,start=start,bars=bars,reviewed=True,issues=[],space=9,anchor=72,height=153,left=0,right=620,prefix=55,y=100,top=-62,bottom=68,frame=rid+'.png',time=idx*10,alternatives=[])
            if rest is not None:row['rests']=[dict(x=300,count=3,source='ocr')]
            self.rows.append(row)
        self.state=dict(title='休止验证',rows=self.rows,source_url='',id='t',status='review',revision=1)
    def tearDown(self):self.tmp.cleanup()
    def test_continuity_counts_rest_measures(self):
        check=engine.validation(self.rows)
        self.assertEqual(check['issues'],[]);self.assertEqual(check['measures'],11);self.assertEqual(self.rows[1]['measure_span'],5)
    def test_unknown_rest_count_blocks_export(self):
        self.rows[1]['rests'][0]['count']=None
        messages=[x['message'] for x in engine.validation(self.rows)['issues']]
        self.assertTrue(any('多小节休止' in m for m in messages))
        with self.assertRaisesRegex(engine.ScoreError,'连续性'):engine.export_pdf(self.job,self.state,{'endpoints_confirmed':True})
    def test_pdf_numbers_skip_the_rested_bars(self):
        name,audit=engine.export_pdf(self.job,self.state,dict(title='休止验证',margin=10,density='compact',endpoints_confirmed=True))
        self.assertEqual(audit['measures'],11);self.assertEqual(audit['printed_measures'],9)
        self.assertEqual(audit['multirests'],[dict(start=6,end=8,row='r001')])
        self.assertEqual([(x['number'],x['last_number']) for x in audit['provenance']],[(1,1),(2,2),(3,3),(4,4),(5,5),(6,8),(9,9),(10,10),(11,11)])
        # Four printed measures per system: the multirest is one printed measure.
        self.assertEqual([x['start'] for x in audit['layout']],[1,5,11]);self.assertEqual(audit['layout'][1]['measures'],[5,6,7,8,9,10]);self.assertEqual(audit['last_system'],[11])
    def test_manual_rest_count_is_saved_by_segment(self):
        row=copy.deepcopy(self.rows[1])
        engine.update_row(self.job,row,dict(rests=[dict(segment=2,count=14)]))
        self.assertEqual(engine.row_spans(row),[1,14,1])
        with self.assertRaises(engine.ScoreError):engine.update_row(self.job,copy.deepcopy(self.rows[1]),dict(rests=[dict(segment=4,count=3)]))
        with self.assertRaises(engine.ScoreError):engine.update_row(self.job,copy.deepcopy(self.rows[1]),dict(rests=[dict(segment=2,count=1)]))

def fake(rid,start,nbars,first_seen,rests=None):
    return dict(id=rid,start=start,bars=list(range(100,100+100*nbars,100)),prefix=50,left=0,right=2000,first_seen=first_seen,issues=[],rests=rests or [])

class Reconcile(unittest.TestCase):
    def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.job=Path(self.tmp.name)
    def tearDown(self):self.tmp.cleanup()
    def test_plausible_misreads(self):
        for read,real in [(99,66),(700,70),(3001,301),(295,265),(6,9)]:self.assertTrue(engine.plausible_misread(read,real),(read,real))
        for read,real in [(70,70),(12,45),(301,3),(17,1),(129,12),(84,82),(96,94)]:self.assertFalse(engine.plausible_misread(read,real),(read,real))
    def test_gap_is_filled_by_a_misread_row_and_flagged(self):
        rows=[fake('a',1,4,0),fake('b',5,4,3),fake('c',99,4,6),fake('d',13,4,9),fake('e',98,4,60),fake('f',102,4,63)]
        out=engine.reconcile_numbers(self.job,rows,[])
        self.assertEqual([r['start'] for r in out],[1,5,9,13,98,102])
        row=next(r for r in out if r['id']=='c');self.assertEqual(row['ocr_start'],99);self.assertIn('请对照原图核对',row['issues'][0])
        self.assertEqual(engine.validation(out)['issues'][-1]['row'],'d')
    def test_duplicate_row_under_a_misread_number_is_dropped(self):
        rows=[fake('a',1,4,0),fake('b',5,4,3),fake('c',50,4,4),fake('d',9,2,6)]
        out=engine.reconcile_numbers(self.job,rows,[])
        self.assertEqual([r['id'] for r in out],['a','b','d'])
        log=engine.read_json(self.job/'numbering.json')['actions'];self.assertEqual(log[0]['action'],'dropped_duplicate')
    def test_twin_read_over_overlapping_times_is_dropped(self):
        # 66 read as 99 in some frames: that group first shows up later than 15 s
        # after the row, but while the row is still on screen, at the same height.
        def seen(r,frame,y,first,last):r.update(frame=frame,y=y,space=10,first_seen=first,last_seen=last);return r
        rows=[seen(fake('a',1,4,0),'f1',100,0,10),seen(fake('b',5,4,3),'f1',300,3,12),seen(fake('c',9,4,20),'f2',100,20,40),
              seen(fake('x',6,4,38),'f2',101,38,45),seen(fake('d',13,4,41),'f3',300,41,50)]
        out=engine.reconcile_numbers(self.job,rows,[])
        self.assertEqual([r['id'] for r in out],['a','b','c','d'])
        # On screen together with the row at another height: a different row, kept.
        rows=[seen(fake('a',1,4,0),'f1',100,0,10),seen(fake('b',5,4,3),'f1',300,3,12),seen(fake('c',9,4,20),'f2',100,20,40),
              seen(fake('x',6,4,38),'f2',400,38,45),seen(fake('d',13,4,41),'f3',300,41,50)]
        self.assertIn('x',[r['id'] for r in engine.reconcile_numbers(self.job,rows,[])])
    def test_a_row_numbered_inside_a_multirest_is_a_misread_number(self):
        rows=[fake('a',1,1,0,[dict(x=80,count=16)]),fake('x',2,4,30),fake('b',17,4,3),fake('c',21,4,6)]
        self.assertEqual([r['id'] for r in engine.reconcile_numbers(self.job,rows,[])],['a','b','c'])
        self.assertEqual(engine.read_json(self.job/'numbering.json')['actions'][0]['action'],'dropped_inside_row')
    def test_an_unread_rest_takes_its_count_from_the_row_beside_it_not_a_misread_two(self):
        rows=[fake('a',1,1,0,[dict(x=80,count=None)]),fake('x',2,4,50),fake('b',5,4,1),fake('c',9,4,2)]
        out=engine.reconcile_numbers(self.job,rows,[])
        self.assertEqual([r['id'] for r in out],['a','b','c']);self.assertEqual(out[0]['rests'][0]['count'],4)
    def test_a_row_filling_a_gap_exactly_takes_the_missing_number(self):
        rows=[fake('a',1,4,0),fake('x',8,4,5),fake('b',9,4,10),fake('c',13,4,15)]
        out=engine.reconcile_numbers(self.job,rows,[])
        self.assertEqual([(r['id'],r['start']) for r in out],[('a',1),('x',5),('b',9),('c',13)])
    def test_a_row_one_barline_short_does_not_renumber_the_row_after_it(self):
        rows=[fake('a',1,4,0),fake('b',6,4,5),fake('c',10,4,10),fake('x',8,4,12)]
        out=engine.reconcile_numbers(self.job,rows,[])
        self.assertEqual([r['start'] for r in out if r['id'] in 'abc'],[1,6,10])
    def test_unread_rest_count_is_inferred_from_the_next_row(self):
        rows=[fake('a',1,4,0,[dict(x=350,count=None)]),fake('b',17,4,3)]
        out=engine.reconcile_numbers(self.job,rows,[])
        self.assertEqual(engine.row_spans(out[0]),[1,1,1,13]);self.assertEqual(out[0]['rests'][0]['source'],'sequence')
        self.assertTrue(any('推断为 13' in m for m in out[0]['issues']));self.assertEqual(engine.validation(out)['issues'],[])
    def test_unread_rest_next_to_a_read_rest_is_inferred_correctly(self):
        # 4 segments: plain, rest of 4 (read), plain, rest (unread) -> next row starts at 21
        rows=[fake('a',1,4,0,[dict(x=150,count=4),dict(x=350,count=None)]),fake('b',21,4,3)]
        out=engine.reconcile_numbers(self.job,rows,[])
        self.assertEqual(engine.row_spans(out[0]),[1,4,1,14]);self.assertEqual(engine.validation(out)['issues'],[])
    def test_single_frame_row_fills_an_exact_gap(self):
        rows=[fake('a',1,4,0),fake('c',9,4,6)];pool=[fake('p',5,4,3)]
        out=engine.reconcile_numbers(self.job,rows,pool)
        self.assertEqual([r['start'] for r in out],[1,5,9]);self.assertTrue(out[1]['issues'])

class Redetect(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.job=Path(self.tmp.name);(self.job/'frames').mkdir();(self.job/'rows').mkdir()
        Image.new('RGB',(64,64),'white').save(self.job/'frames/frame_00001.png');(self.job/'rows/r000.png').write_bytes(b'old')
    def tearDown(self):self.tmp.cleanup()
    def row(self,start,frame,bars,reviewed=False):
        return dict(id=f'r{start:03d}',start=start,frame=frame,y=100,top=-60,bottom=70,left=0,right=1000,prefix=50,bars=bars,issues=[],reviewed=reviewed)
    def test_only_identical_rows_keep_their_review(self):
        old=[self.row(1,'a.png',[200,400],True),self.row(3,'b.png',[200,400],True)]
        new=[self.row(1,'a.png',[200,400]),self.row(3,'c.png',[200,400])]
        with patch.object(engine,'find_candidates',return_value=[{}]),patch.object(engine,'rows_from_candidates',return_value=new):
            rows,kept=engine.redetect(self.job,old,lambda *a:None)
        self.assertEqual(kept,1);self.assertEqual([r['reviewed'] for r in rows],[True,False])
    def test_failure_restores_previous_row_images(self):
        with patch.object(engine,'find_candidates',side_effect=engine.ScoreError('boom')):
            with self.assertRaises(engine.ScoreError):engine.redetect(self.job,[],lambda *a:None)
        self.assertEqual((self.job/'rows/r000.png').read_bytes(),b'old')

class Automatic(unittest.TestCase):
    def test_header_gives_title_artist_and_tempo(self):
        items=[dict(text='•=137',x=38,y=239,w=72,h=22),dict(text='河北墨麒麟',x=510,y=143,w=236,h=47),dict(text='万能青年旅店',x=564,y=211,w=124,h=25),dict(text='某老师',x=1154,y=233,w=68,h=24)]
        self.assertEqual(engine.parse_header(items,1280),dict(title='河北墨麒麟',artist='万能青年旅店',tempo=137))
        self.assertEqual(engine.parse_header([dict(text='Private eyes',x=507,y=146,w=237,h=44)],1280),dict(title='Private eyes',artist=None,tempo=None))
    def test_accents_are_normalised_for_the_video_title_check(self):
        self.assertEqual(engine._norm('Maneskin'),engine._norm('Måneskin'))
    def test_marks_of_the_next_row_are_cut_off(self):
        im=staff(bars=(300,600));d=ImageDraw.Draw(im)
        d.line((200,100,200,125),fill=0)  # stem below the staff: same row
        d.text((400,140),'3',fill=0)       # tuplet of the next row, after a blank line
        cut=engine.below_staff_cut(im,72,9);self.assertIsNotNone(cut);self.assertTrue(126-72<=cut<140-72)
        self.assertIsNone(engine.below_staff_cut(staff(bars=(300,600)),72,9))
    def test_cut_through_a_glyph_is_detected_and_neighbour_strokes_erased(self):
        im=Image.new('L',(200,60),255);d=ImageDraw.Draw(im);d.line((50,0,50,30),fill=0,width=2);d.line((120,40,140,40),fill=0)
        self.assertTrue(engine.cut_crosses_glyph(im,20));self.assertFalse(engine.cut_crosses_glyph(im,35))
        out=engine.erase_from_edge(im,0);a=engine.np.asarray(out)
        self.assertEqual(int((a[:,50]<150).sum()),0);self.assertGreater(int((a[40]<150).sum()),10)
    def test_blue_playback_highlight_is_whitened_but_notes_stay(self):
        rgb=engine.np.full((10,10,3),255,'uint8');rgb[:,:5]=(180,205,240);rgb[5,7]=(0,90,255)
        g=engine.np.asarray(engine.clean_gray(rgb));self.assertEqual(int(g[:, :5].min()),255);self.assertLess(int(g[5,7]),50)
    def test_final_barline(self):
        im=staff(bars=(300,600));self.assertFalse(engine.final_barline(im,72,9,600))
        ImageDraw.Draw(im).rectangle((596,72,600,108),fill=0);self.assertTrue(engine.final_barline(im,72,9,600))

class GapMarks(unittest.TestCase):
    """Marks between two video rows: printed twice, or only under the upper row."""
    def rows(self,job,upper,lower):
        (job/'rows').mkdir()
        made=[]
        for i,(start,draw) in enumerate(((1,upper),(3,lower))):
            im=Image.new('L',(800,340),255);d=ImageDraw.Draw(im)
            for k in range(5):d.line((10,128+16*k,790,128+16*k),fill=0)
            d.line((400,128,400,192),fill=0);draw(d);im.save(job/'rows'/f'r{i}.png')
            made.append(dict(id=f'r{i}',start=start,space=16,anchor=128,left=50,bars=[400,790],prefix=20,measure_span=4,alternatives=[dict(frame='f.png',y=100+i*240)]))
        return made
    def ink(self,job,name,box):
        import numpy as np
        return int((np.asarray(Image.open(job/'rows'/name).convert('L').crop(box))<200).sum())
    def test_mark_twice_leaves_the_upper_row(self):
        with tempfile.TemporaryDirectory() as t:
            job=Path(t)
            rows=self.rows(job,lambda d:d.ellipse((300,270,312,286),outline=0,width=2),lambda d:d.ellipse((300,30,312,46),outline=0,width=2))
            self.assertEqual(engine.settle_gap_marks(job,rows),(1,0))
            self.assertEqual(self.ink(job,'r0.png',(290,260,320,295)),0)
            self.assertGreater(self.ink(job,'r1.png',(290,25,320,50)),0)
    def test_mark_only_above_moves_down(self):
        with tempfile.TemporaryDirectory() as t:
            job=Path(t)
            rows=self.rows(job,lambda d:d.ellipse((300,270,312,286),outline=0,width=2),lambda d:None)
            self.assertEqual(engine.settle_gap_marks(job,rows),(1,1))
            self.assertEqual(self.ink(job,'r0.png',(290,260,320,295)),0)
            self.assertGreater(self.ink(job,'r1.png',(290,25,320,50)),0)
    def test_own_bracket_stays(self):
        with tempfile.TemporaryDirectory() as t:
            job=Path(t)
            def own(d):d.line((300,262,300,270),fill=0,width=1);d.line((300,270,340,270),fill=0,width=1)
            def twin(d):d.line((300,22,300,30),fill=0,width=1);d.line((300,30,340,30),fill=0,width=1)
            rows=self.rows(job,own,twin)
            self.assertEqual(engine.settle_gap_marks(job,rows),(1,0))  # its copy over the lower staff goes
            self.assertGreater(self.ink(job,'r0.png',(295,258,345,275)),0)
            self.assertEqual(self.ink(job,'r1.png',(295,18,345,35)),0)

if __name__=='__main__':unittest.main()
