"""Difficulty rating: symbols read from a drawn row, and the rating's ordering."""
import sys, tempfile, unittest
from pathlib import Path
from PIL import Image, ImageDraw
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import difficulty as D

def drawn_row(d=12):
    """One 4/4 measure: hi-hat x above the staff with 16th beams, snare with a ghost note, kick below."""
    W,H=40*d,17*d;a=8*d;im=Image.new('L',(W,H),255);g=ImageDraw.Draw(im)
    for k in range(5):g.line((0,a+k*d,W,a+k*d),fill=0,width=1)
    xs=[4*d+i*3*d for i in range(8)]
    for i,x in enumerate(xs):
        cy=a-d/2;g.line((x-d*.45,cy-d*.45,x+d*.45,cy+d*.45),fill=0,width=2);g.line((x-d*.45,cy+d*.45,x+d*.45,cy-d*.45),fill=0,width=2)  # hi-hat x
        g.line((x+d*.45,cy,x+d*.45,a-3.6*d),fill=0,width=2)  # stem up
    g.rectangle((xs[0]+d*.45,a-3.6*d,xs[-1]+d*.45,a-3.1*d),fill=0)  # first beam
    g.rectangle((xs[0]+d*.45,a-2.85*d,xs[-1]+d*.45,a-2.35*d),fill=0)  # second beam: 16ths
    for x in (xs[2],xs[4],xs[6]):g.line((x+d*.45,a+2*d,x+d*.45,a-d/2),fill=0,width=2)  # the shared stem reaches down to the snare
    for x in (xs[2],xs[6]):g.ellipse((x-d*.6,a+1.55*d,x+d*.6,a+2.45*d),fill=0)  # snare, third space
    gx=xs[4];g.ellipse((gx-d*.6,a+1.55*d,gx+d*.6,a+2.45*d),fill=0)  # ghost note...
    g.arc((gx-1.3*d,a+1.1*d,gx-.7*d,a+2.9*d),100,260,fill=0,width=2);g.arc((gx+.7*d,a+1.1*d,gx+1.3*d,a+2.9*d),-80,80,fill=0,width=2)  # ...in parentheses
    for x in (xs[0],xs[3]):
        g.ellipse((x-d*.6,a+3.55*d,x+d*.6,a+4.45*d),fill=0);g.line((x-d*.55,a+4*d,x-d*.55,a+7*d),fill=0,width=2)  # kick, stem down
    g.line((W-d,a,W-d,a+4*d),fill=0,width=2)
    row=dict(id='r000',anchor=a,space=d,prefix=2*d,bars=[W-d],start=1,rests=[])
    return im,row

def measure(onsets,beams=1,foot=0,marks=(),flams=(),trip=0,number=1):
    ons=[dict(x=i*10,drums=set(o),heads=[dict(drum=x,step=0,ghost=('ghost' in o and x=='snare')) for x in o if x!='ghost']) for i,o in enumerate(onsets)]
    return dict(number=number,onsets=ons,stems=[],marks=[dict(type=m) for m in marks],flams=list(flams),triplets=trip,hand_beams=beams,foot_beams=foot,tremolo=0,width=100,d=10)

class DifficultyTests(unittest.TestCase):
    def test_drawn_row_is_read(self):
        im,row=drawn_row();res=D.recognise(im,row)
        drums=sorted(h['drum'] for h in res['heads'])
        self.assertEqual(drums.count('hihat'),8);self.assertEqual(drums.count('snare'),3);self.assertEqual(drums.count('kick'),2)
        self.assertTrue(any(h.get('ghost') for h in res['heads'] if h['drum']=='snare'))
        up=[s for s in res['stems'] if s.get('up')];self.assertTrue(up);self.assertEqual(max(s['beams'] for s in up),2)

    def test_drum_positions(self):
        self.assertEqual(D.drum_of(1,'filled'),'kick');self.assertEqual(D.drum_of(5,'filled'),'snare');self.assertEqual(D.drum_of(9,'filled'),'hihat')
        self.assertEqual(D.drum_of(8,'x'),'ride');self.assertEqual(D.drum_of(8,'filled'),'tom');self.assertEqual(D.drum_of(-1,'x'),'hihat_foot');self.assertEqual(D.drum_of(11,'x'),'crash')
        self.assertEqual(D.spans_text([3,4,5,9,10,20]),'3–5、9–10、20')

    def test_busy_funk_rates_above_a_plain_eighth_groove(self):
        plain=[measure([('hihat','kick'),('hihat',),('hihat','snare'),('hihat',),('hihat','kick'),('hihat',),('hihat','snare'),('hihat',)],number=n) for n in range(1,33)]
        funk=[]
        for n in range(1,33):
            ons=[('hihat','kick'),('hihat',),('hihat','snare','ghost'),('kick',),('hihat','snare'),('hihat',),('kick',),('hihat',)]*2
            funk.append(measure(ons,beams=2,foot=2,marks=('open','accent'),number=n))
        for n in (8,16,24,32):funk[n-1]=measure([('tom',),('tom',),('floor_tom',),('snare',)]*4,beams=2,number=n)
        base=dict(beats=4,unit=4,feel_words=[])
        easy=D.rate(dict(base,tempo=90,measures=plain,played=plain));hard=D.rate(dict(base,tempo=110,measures=funk,played=funk))
        self.assertLess(easy['overall'],hard['overall']);self.assertLessEqual(easy['overall'],4.5)
        names=' '.join(t['name'] for t in hard['techniques'])
        for word in ('鬼音','开镲','重音','通鼓过门'):self.assertIn(word,names)
        self.assertEqual(hard['facts']['fills'],[8,16,24,32])
        self.assertIn('每分钟 110 拍',' '.join(hard['tips']))

    def test_document_is_written(self):
        plain=[measure([('hihat','kick'),('hihat',),('hihat','snare'),('hihat',)]*2,number=n) for n in range(1,9)]
        r=D.rate(dict(beats=4,unit=4,feel_words=[],tempo=100,measures=plain,played=plain))
        with tempfile.TemporaryDirectory() as tmp:
            p=D.write_document(Path(tmp)/'说明.pdf','测试歌','测试乐队',r)
            self.assertGreater(p.stat().st_size,2000);self.assertTrue(p.read_bytes().startswith(b'%PDF'))

    def test_bar_timing_from_beams_and_spacing(self):
        d=10;lines=[80,90,100,110,120]
        def stem(x,beams,dot=False):return dict(x0=x,x1=x+1,y0=40,y1=78,up=True,beams=beams,dotted=dot,heads=[dict(x=x-5)])
        eighths=[stem(30+40*i,1) for i in range(8)]
        a=D.voice_times(eighths,[],4,d,lines,True);self.assertEqual([t for _,t,_ in a],[0,.5,1,1.5,2,2.5,3,3.5])
        self.assertTrue(D.spacing_ok(a,30+40*8,d))
        # "eighth + two sixteenths" per beat: 12 notes
        mix=[];x=30
        for b in range(4):
            for beams,gap in ((1,40),(2,26),(2,26)):mix.append(stem(x,beams));x+=gap
        a=D.voice_times(mix,[],4,d,lines,True);self.assertEqual([t for _,t,_ in a][:3],[0,.5,.75])
        # a bar that only adds up by coincidence (wrong beams + a missing note) fails the spacing check
        odd=[stem(30,1),stem(70,1),stem(110,1),stem(150,1),stem(172,2),stem(192,1),stem(212,2),stem(252,1),stem(292,1)]
        a=D.voice_times(odd,[],4,d,lines,True);self.assertIsNotNone(a);self.assertFalse(D.spacing_ok(a,370,d))
    def test_rhythm_cells_and_runs(self):
        cells=D.beat_cells([0,.5,.75,1,1.25,1.5,1.75,2.75,3,3.5],4)
        names=[D.cell_name(cells[b])[0] for b in range(4)]
        self.assertEqual(names,['前八后十六','四个十六分','十六分反拍 a','八分音符'])
        self.assertEqual(D.cell_name(D.beat_cells([0,1/3,2/3],1)[0])[0],'八分三连音')
        self.assertEqual(D.regular_runs([0,.25,.5,.75,1.5,2,2.5]),[(.25,4),(.75,2),(.5,3)])
    def test_skills_give_a_stage_with_evidence(self):
        def bar(n,events,fills=False):
            ons=[dict(t=t,x=t,drums=set(ds),heads=[dict(drum=x,ghost=False) for x in ds]) for t,ds in events]
            return dict(number=n,onsets=ons,parsed=True,inferred=False,quarters=4,stems=[],marks=[],flams=[],triplets=0,hand_beams=1,foot_beams=0,tremolo=0,width=100,d=10)
        plain=[(0,('hihat','kick')),(.5,('hihat',)),(1,('hihat','snare')),(1.5,('hihat',)),(2,('hihat','kick')),(2.5,('hihat','kick')),(3,('hihat','snare')),(3.5,('hihat',))]
        bars=[bar(n,plain) for n in range(1,9)]
        an=dict(beats=4,unit=4,tempo=100,feel_words=[],measures=bars,played=bars)
        r=D.rate(an);k=D.skills(an,r)
        self.assertEqual(k['stage'],2)
        names={i['name']:i for i in k['items']}
        self.assertEqual(names['底鼓落在八分反拍（&）']['measures'],list(range(1,9)))
        self.assertTrue(names['底鼓落在八分反拍（&）']['focus'])
        self.assertEqual(k['coverage']['exact'],8)
        funk=[(t,('hihat',)+(('snare',) if t in (1,3) else ())+(('snare',) if t==1.75 else ())+(('kick',) if t in (0,2.75) else ())) for t in [i/4 for i in range(16)]]
        bars2=[bar(n,funk) for n in range(1,9)];an2=dict(an,measures=bars2,played=bars2)
        k2=D.skills(an2,D.rate(an2));self.assertEqual(k2['stage'],6)
        self.assertTrue(any('Funk' in i['name'] and i['focus'] for i in k2['items']))

if __name__=='__main__':unittest.main()
