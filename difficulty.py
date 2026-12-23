"""Difficulty of a drum score, read from the extracted rows on this Mac (no model
calls). Each row image is reduced to stems, beams and noteheads; noteheads are
mapped to drums by staff position, then the song is rated on speed, rhythm,
coordination, fills, feel and techniques, with the measures where each occurs."""
from __future__ import annotations
import collections, math, os, re, shutil, subprocess
from pathlib import Path
import numpy as np
from PIL import Image
from scipy import ndimage

# Staff steps: 0 = bottom line, 1 = first space ... 8 = top line (standard drum notation).
def drum_of(step,kind):
    # Above the staff only cymbals are written, whatever the head looks like at
    # video resolution; the shape decides only on the top line and below the staff.
    if step>=10 or kind=='crash':return 'crash'
    if step==9:return 'hihat'
    if step==8:return 'ride' if kind=='x' else 'tom'
    if step<=0:return 'hihat_foot' if kind=='x' else 'kick'
    if step==1:return 'kick'
    if step<=3:return 'floor_tom'
    if step<=5:return 'snare'
    return 'tom'

HANDS={'snare','tom','floor_tom','hihat','ride','crash','cymbal'};FEET={'kick','hihat_foot'}

def staff_lines(ink,a,d,light=None):
    """The real top line and spacing: the stored anchor can be a pixel or two off,
    never a whole line. Pale lines count too (light: the grey threshold mask)."""
    prof=(light if light is not None else ink).sum(1).astype(float);H=len(prof);best=None
    for top in range(max(0,int(a-.6*d)),min(H,int(a+.6*d)+1)):
        for sp in np.arange(d*.92,d*1.08,.25):
            ys=[int(round(top+k*sp)) for k in range(5)]
            if ys[-1]>=H:continue
            score=sum(prof[y] for y in ys)
            if best is None or score>best[0]:best=(score,top,sp)
    if not best:return [a+k*d for k in range(5)]
    _,top,sp=best;lines=[]
    for k in range(5):  # video scaling makes the gaps uneven by a pixel: snap each line
        y0=int(round(top+k*sp));lo,hi=max(0,y0-2),min(H,y0+3)
        lines.append(float(lo+int(np.argmax(prof[lo:hi]))))
    return lines

def step_of(lines,y):
    """Staff step of height y (0 = bottom line, 8 = top line), following the real lines."""
    ys=lines[::-1];k=np.interp(-y,[-v for v in ys],[0,2,4,6,8],left=None,right=None)
    gap=(ys[0]-ys[-1])/8
    if y>ys[0]:k=(ys[0]-y)/gap
    elif y<ys[-1]:k=8+(ys[-1]-y)/gap
    return int(round(float(k)))

def find_rests(others,stems,marks,lines,d):
    """Rests: stemless shapes on the staff. Each gets the durations it may stand for
    (a quarter and a sixteenth rest look alike at video resolution); the bar's total decides."""
    out=[]
    for o in others:
        if o['top']<lines[0]-1.6*d or o['bottom']>lines[4]+1.6*d:continue
        if any(abs((s['x0']+s['x1'])/2-o['x'])<=.5*d+o['w']/2 and s['y0']<o['bottom'] and s['y1']>o['top'] for s in stems):continue
        wd,hd=o['w']/d,o['h']/d
        if .8<=wd<=2.0 and .3<=hd<=.85 and o['fill']>=.65:opts=['bar'] if abs(o['top']-lines[1])<=.35*d else [2.0]
        elif 1.8<=hd<=3.6 and .5<=wd<=1.4:opts=[1.0,.25]
        elif 1.0<=hd<1.8 and .45<=wd<=1.3:opts=[.5]
        elif hd>3.6 and wd<=1.6:opts=[.125]
        else:continue
        if any(m['type']=='dot' and .2*d<=m['x']-o['x']-o['w']/2<=1.2*d and abs(m['y']-o['y'])<=1.2*d for m in marks):
            opts=[v*1.5 if v!='bar' else v for v in opts]
        voice=True if o['y']<lines[2]-.25*d else False if o['y']>lines[2]+.25*d else None
        out.append(dict(x=o['x'],y=o['y'],options=opts,voice=voice))
    return out

def recognise(img,row):
    """Symbols of one row image: noteheads (x, step, kind, size), stems with their
    beam count, and small marks (open hi-hat, accent, parentheses, tremolo)."""
    g=np.asarray(img.convert('L'));ink=g<150;H,W=ink.shape;d=float(row['space']);a=float(row['anchor'])
    lines=staff_lines(ink,a,d,g<200);a=lines[0];d=(lines[4]-lines[0])/4
    # Staff lines out entirely (put back below only where a symbol crosses);
    # ledger lines are thin, so only thin strokes go there and beams stay.
    clean=ink.copy();staff_y=[]
    for k in (-3,-2,-1,0,1,2,3,4,5,6,7):
        y=int(round(lines[k])) if 0<=k<=4 else int(round(a+k*d))
        if not 2<=y<H-2:continue
        if 0<=k<=4:clean[max(0,y-1):y+2]=False;staff_y.append(y)
        else:clean[max(0,y-1):y+2]&=(ink[max(0,y-2)]|ink[min(H-1,y+2)])[None,:]
    barcols=set()
    for b in [row['prefix'],*row['bars']]:
        for x in range(int(b)-3,int(b)+3):barcols.add(x)
    # Stems: thin vertical runs at least 2.4 spaces long.
    stems=[];runs=[]
    for x in range(int(row['prefix'])+2,W):
        if x in barcols:continue
        col=ink[:,x];ys=np.flatnonzero(col)  # stems run straight through the staff lines
        if len(ys)<2.4*d:continue
        splits=np.flatnonzero(np.diff(ys)>1)
        for seg in np.split(ys,splits+1):
            if len(seg)>=2.4*d:runs.append((x,int(seg[0]),int(seg[-1])))
    runs.sort()
    for x,y0,y1 in runs:
        if stems and x-stems[-1]['x1']<=1 and min(y1,stems[-1]['y1'])-max(y0,stems[-1]['y0'])>d:
            s=stems[-1];s['x1']=x;s['y0']=min(s['y0'],y0);s['y1']=max(s['y1'],y1)
        else:stems.append(dict(x0=x,x1=x,y0=y0,y1=y1))
    stems=[s for s in stems if s['x1']-s['x0']<=max(3,.3*d)]
    nostem=clean.copy()
    for s in stems:nostem[s['y0']:s['y1']+1,max(0,s['x0']-1):s['x1']+2]=False  # with its anti-aliased edge
    # Back across each staff line wherever ink sits directly above and below it in the
    # same column: x heads and parentheses crossing a line stay whole, while a head
    # merely touching a line, or its parentheses, are not joined through the line.
    for y in staff_y:
        both=nostem[max(0,y-2)]&nostem[min(H-1,y+2)]
        nostem[max(0,y-1):y+2]|=both[None,:]&ink[max(0,y-1):y+2]
    clean=nostem|clean
    labels,n=ndimage.label(nostem,structure=np.ones((3,3)))
    objs=ndimage.find_objects(labels)
    heads=[];marks=[];beams=[];others=[]
    for i,sl in enumerate(objs,1):
        ys,xs=sl;h=ys.stop-ys.start;w=xs.stop-xs.start
        if xs.start<row['prefix']:continue
        part=labels[sl]==i;area=int(part.sum());fill=area/max(1,w*h);cy=(ys.start+ys.stop)/2;cx=(xs.start+xs.stop)/2
        thick=float(np.median(part.sum(0)[part.sum(0)>0])) if area else 0
        step=step_of(lines,cy)
        if .5*d<=w<=2.0*d and .3*d<=h<=1.2*d and (cy<lines[0]-1.2*d or cy>lines[4]+1.2*d) and fill<.6 and h>=3 and w>=3 and not any(s['x0']-1<=x<=s['x1']+1 and s['y0']<=cy<=s['y1'] for s in stems for x in (xs.start,xs.stop-1)):
            # An accent ">" points right: inked right middle, open left middle, arms at the left corners.
            if part[h//3:h-h//3,-2:].any() and not part[h//3:h-h//3,:max(1,w//4)].any() and part[:2,:w//2].any() and part[-2:,:w//2].any():
                marks.append(dict(type='accent',x=cx,y=cy));continue
        if w>=1.6*d and thick<=.8*d:beams.append(dict(x0=xs.start,x1=xs.stop,y0=ys.start,y1=ys.stop,thick=thick));continue
        if .3*d<=w<=1.0*d and .3*d<=h<=1.1*d and cy<a-.3*d and abs(w-h)<=.35*d:
            hole=ndimage.binary_fill_holes(part)&~part  # a ring encloses white
            if hole.sum()>=max(1,.04*d*d):marks.append(dict(type='open',x=cx,y=cy));continue
        if .55*d<=w<=1.9*d and .45*d<=h<=1.5*d:
            q=[part[:h//2,:w//2].any(),part[:h//2,w//2:].any(),part[h//2:,:w//2].any(),part[h//2:,w//2:].any()]
            centre=part[h//3:2*h//3+1,w//3:2*w//3+1].mean() if h>=3 and w>=3 else 1
            # An x has empty edge middles (between its arms); a filled head does not.
            mids=[part[0,w//3:w-w//3].mean(),part[-1,w//3:w-w//3].mean(),part[h//3:h-h//3,0].mean(),part[h//3:h-h//3,-1].mean()]
            core=part[h//3:h-h//3+1,w//3:w-w//3+1].mean()>.5
            # On a line, the line itself fills the side middles: then top and bottom decide.
            xlike=core and (sum(m<.34 for m in mids)>=3 or (step%2==0 and 0<=step<=8 and mids[0]<.34 and mids[1]<.34))
            # Heads between two lines lose a row to each line; beam stubs (thin) only occur outside the staff.
            inside=lines[0]-.3*d<=cy<=lines[4]+.3*d
            if fill>=.55 and (.5 if inside else .65)*d<=h<=1.25*d and not xlike:
                heads.append(dict(x=cx,y=cy,step=step,kind='filled',small=w<.78*d and h<.75*d,w=w,h=h));continue
            if all(q) and (fill<.55 or xlike) and h>=.7*d:
                # A circled x (crash) encloses white between circle and arms; a plain x does not.
                holes=int((ndimage.binary_fill_holes(part)&~part).sum())
                heads.append(dict(x=cx,y=cy,step=step,kind='crash' if holes>=.06*d*d else 'x',small=False,w=w,h=h));continue
        if (w<=.45*d or (w<=.7*d and fill<=.5)) and .7*d<=h<=2.2*d:marks.append(dict(type='paren',x=cx,y=cy,x0=xs.start,x1=xs.stop));continue
        if .15*d<=w<=.6*d and .15*d<=h<=.6*d and fill>=.45 and abs(w-h)<=.3*d:marks.append(dict(type='dot',x=cx,y=cy));continue
        others.append(dict(x=cx,y=cy,w=w,h=h,fill=fill,top=ys.start,bottom=ys.stop))
    # A tuplet number ("3") printed just outside a beam looks like a small head;
    # a real head hangs inside the beam (between the beam and the staff).
    def outside_beam(hd):
        for b in beams:
            if b['x0']-.3*d<=hd['x']<=b['x1']+.3*d:
                if hd['y']<b['y0'] and b['y0']-hd['y']<=2*d and hd['y']<lines[0]-1.2*d:return True
                if hd['y']>b['y1'] and hd['y']-b['y1']<=2*d and hd['y']>lines[4]+1.2*d:return True
        return False
    tuplets=[hd for hd in heads if outside_beam(hd)]
    heads=[hd for hd in heads if hd not in tuplets]
    marks+=[dict(type='tuplet',x=hd['x'],y=hd['y']) for hd in tuplets]
    # Beam count per stem: thick strokes touching the stem's free end.
    for s in stems:
        sx=(s['x0']+s['x1'])/2;near=[hd for hd in heads if abs(hd['x']-sx)<=1.1*d and s['y0']-.8*d<=hd['y']<=s['y1']+.8*d]
        if not near and not s.get('recovered'):
            # A head touching a neighbour (a rest, a dot) is not a separate shape: look for
            # a solid head-sized blob right at the stem's head end in the image itself.
            mid=lines[2];up_=abs(s['y1']-mid)<abs(s['y0']-mid);end=s['y1'] if up_ else s['y0']
            x0=int(s['x0']-1.35*d) if up_ else int(s['x1']+1);x1=x0+int(1.25*d);bh=int(.75*d);best=(0,None)
            for yc in range(int(end-.7*d),int(end+.7*d)+1):
                box=ink[max(0,yc-bh//2):yc+bh//2+1,max(0,x0):min(W,x1)]
                if box.size and box.mean()>best[0]:best=(box.mean(),yc)
            if best[0]>=.62:
                hd=dict(x=(x0+x1)/2,y=best[1],step=step_of(lines,best[1]),kind='filled',small=False,w=x1-x0,h=bh,recovered=True)
                heads.append(hd);near=[hd];s['recovered']=True
        if not near:s['up']=None;s['beams']=0;s['heads']=[];continue
        # Heads sit at the end nearer the middle of the staff; the far tip carries beams
        # or flags, which can look like x heads below or above the staff.
        mid=lines[2];up=abs(s['y1']-mid)<abs(s['y0']-mid);tip=s['y0'] if up else s['y1']
        near=[hd for hd in near if not ((hd['y']<lines[0]-.5*d or hd['y']>lines[4]+.5*d) and abs(hd['y']-(s['y1'] if up else s['y0']))>1.2*d and abs(hd['y']-tip)<=1.9*d)]
        if not near:s['up']=None;s['beams']=0;s['heads']=[];continue
        s['up']=bool(up);s['heads']=near
        end=s['y0'] if up else s['y1'];col=[]
        for dx in (-int(.5*d),int(.5*d)):
            x=int(sx+dx)
            if not 0<=x<W:continue
            # From a little beyond the stem end: the run along the stem stops at the
            # gap under the outer beam, so the outer beam lies past the end.
            span=nostem[max(0,end-int(1.2*d)):end+int(2.2*d),x] if up else nostem[max(0,end-int(2.2*d)):end+int(1.2*d),x][::-1]
            base=max(0,end-int(1.2*d)) if up else max(0,end-int(2.2*d));n=0
            for r in (np.split(np.flatnonzero(span),np.flatnonzero(np.diff(np.flatnonzero(span))>1)+1) if span.any() else []):
                if len(r)<max(2,.25*d):continue
                yy=base+int(r[len(r)//2]) if up else base+len(span)-1-int(r[len(r)//2])
                # a beam runs sideways for at least a space; heads, flags and marks do not
                seg=nostem[max(0,yy-1):yy+2,max(0,x-int(.3*d)):min(W,x+int(.3*d)+1)].any(0)  # a partial beam is about a space long
                # beams are about half a space thick; at video resolution two can merge into one band
                if seg.size and seg.mean()>=.85:n+=1+int(len(r)>.85*d)+int(len(r)>1.6*d)
            col.append(n)
        s['beams']=min(3,max(col) if col else 0)
        if s['beams']==0 and any(b['x0']-.6*d<=sx<=b['x1']+.6*d and min(abs(b['y0']-tip),abs(b['y1']-tip))<=1.2*d for b in beams):
            s['beams']=1  # a beam touches its tip: at least an eighth
        # Tremolo (roll): short thick strokes across the stem between notehead and beams.
        mid0,mid1=(s['y0']+int(.9*d),s['y1']-int(1.3*d)) if up else (s['y0']+int(1.3*d),s['y1']-int(.9*d))
        if mid1-mid0>d:
            band=clean[mid0:mid1,max(0,int(sx-.7*d)):int(sx+.7*d)];rows=band.sum(1)>=max(3,.8*d)
            # a beam continues far to the side; a tremolo stroke does not
            far=clean[mid0:mid1,[min(W-1,int(sx+1.4*d)),max(0,int(sx-1.4*d))]].any(1);rows&=~far
            strokes=0
            for r in (np.split(np.flatnonzero(rows),np.flatnonzero(np.diff(np.flatnonzero(rows))>1)+1) if rows.any() else []):
                if len(r)<2 or len(r)>.8*d:continue
                # a tremolo slash is slanted: its left end is lower than its right end
                xs0=np.flatnonzero(band[r[0]]);xs1=np.flatnonzero(band[r[-1]])
                if len(xs0) and len(xs1) and xs0.mean()-xs1.mean()>=.15*d:strokes+=1
            s['tremolo']=strokes if strokes>=2 or 'z' in '' else 0
    # Every played note has a stem; rests and stray marks that look like heads do not.
    attached={id(hd) for s in stems for hd in s.get('heads') or []}
    others+=[dict(x=hd['x'],y=hd['y'],w=hd['w'],h=hd['h'],fill=.6,top=hd['y']-hd['h']/2,bottom=hd['y']+hd['h']/2) for hd in heads if id(hd) not in attached]
    heads=[hd for hd in heads if id(hd) in attached]
    rests=find_rests(others,stems,marks,lines,d)
    for hd in heads:hd['drum']=drum_of(hd['step'],hd['kind'])
    # An augmentation dot sits just right of a head, at about its height.
    for s in stems:
        s['dotted']=any(m['type']=='dot' and .3*d<=m['x']-hd['x']<=1.9*d and abs(m['y']-hd['y'])<=.75*d for hd in s.get('heads') or [] for m in marks)
    # Ghost notes: a filled head with parentheses on both sides.
    for hd in heads:
        left=[m for m in marks if m['type']=='paren' and 0<hd['x']-m['x']<=1.5*d and abs(m['y']-hd['y'])<=.6*d]
        right=[m for m in marks if m['type']=='paren' and 0<m['x']-hd['x']<=1.5*d and abs(m['y']-hd['y'])<=.6*d]
        hd['ghost']=bool(left and right)
    return dict(heads=heads,stems=stems,beams=beams,marks=marks,rests=rests,space=d,lines=lines)

# ---------- text on the rows (time signature, triplets, feel) ----------
def ocr_rows(job,rows):
    """Local Vision OCR with positions over every row image, a few processes at once."""
    work=Path(job)/'difficulty_ocr';shutil.rmtree(work,ignore_errors=True);ids=[r['id'] for r in rows]
    n=max(1,min(4,os.cpu_count() or 2));chunks=[ids[k::n] for k in range(n) if ids[k::n]];procs=[]
    root=Path(__file__).resolve().parent
    for k,chunk in enumerate(chunks):
        sub=work/f'c{k}';sub.mkdir(parents=True)
        for rid in chunk:os.link(Path(job)/'rows'/f'{rid}.png',sub/f'{rid}.png')
        procs.append((subprocess.Popen(['/usr/bin/osascript','-l','JavaScript',str(root/'ocr_boxes.js'),str(sub),str(sub/'out.json')],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL),sub))
    out={}
    for proc,sub in procs:
        try:proc.wait(timeout=120)
        except subprocess.TimeoutExpired:proc.kill()
        try:
            import json;out.update(json.loads((sub/'out.json').read_text()))
        except (OSError,ValueError):pass
    shutil.rmtree(work,ignore_errors=True);return out

def time_signature(row,rec,words):
    """Digits written on the staff inside the first row's clef area ("4 4", "12 8")."""
    lines=rec['lines'];top,bottom=lines[0]-2,lines[4]+2
    digits=[w for w in words if re.fullmatch(r'\d{1,2}',w['text'].strip()) and w['x']<row['prefix']+row['space'] and top<=w['y']+w['h']/2<=bottom]
    digits.sort(key=lambda w:w['y'])
    if len(digits)>=2:
        n,u=int(digits[0]['text']),int(digits[-1]['text'])
        if n in range(1,17) and u in (2,4,8,16):return n,u
    joined=[w for w in words if re.fullmatch(r'(\d{1,2})\s*/?\s*(2|4|8|16)',w['text'].strip()) and w['x']<row['prefix']+row['space']]
    if joined:
        m=re.fullmatch(r'(\d{1,2})\s*/?\s*(2|4|8|16)',joined[0]['text'].strip());return int(m.group(1)),int(m.group(2))
    return 4,4

FEEL_WORDS={'swing':'Swing','shuffle':'Shuffle','funk':'Funk','half time':'Half-time','half-time':'Half-time','latin':'Latin','bossa':'Bossa Nova','reggae':'Reggae','jazz':'Jazz','blast':'Blast beat'}

# ---------- measures ----------
def segment_bounds(row):
    left=row['prefix'];out=[]
    for b in row['bars']:out.append((left,b));left=b
    return out

def row_spans(row):
    spans=[1]*len(row['bars'])
    for rest in row.get('rests') or []:
        for i,(lo,hi) in enumerate(segment_bounds(row)):
            if lo<rest['x']<=hi and rest.get('count'):spans[i]=int(rest['count'])
    return spans

def measures_of(rows,recs,words):
    out=[]
    for row in rows:
        rec=recs[row['id']];d=rec['space'];num=row['start'];texts=words.get(row['id'],[])
        for (lo,hi),span in zip(segment_bounds(row),row_spans(row)):
            if span>1:out.append(dict(number=num,rest=span));num+=span;continue
            heads=[h for h in rec['heads'] if lo<h['x']<=hi]
            stems=[s for s in rec['stems'] if lo<s['x0']<=hi and s['heads']]
            marks=[m for m in rec['marks'] if lo<m['x']<=hi];rests=[r for r in rec.get('rests') or [] if lo<r['x']<=hi]
            # Simultaneous notes share an x position.
            onsets=[]
            for h in sorted(heads,key=lambda h:h['x']):
                if h['small']:continue
                if onsets and h['x']-onsets[-1]['x']<=.6*d:onsets[-1]['drums'].add(h['drum']);onsets[-1]['heads'].append(h)
                else:onsets.append(dict(x=h['x'],drums={h['drum']},heads=[h]))
            # A flam: a small head just before a main note on the same drum (snare or tom).
            flams=[h for h in heads if h['small'] and h['kind']=='filled' and 3<=h['step']<=7 and any(0<o['x']-h['x']<=1.8*d and any(abs(x['step']-h['step'])<=1 and x['drum'] in ('snare','tom','floor_tom') for x in o['heads']) for o in onsets)]
            triplets=[w for w in texts if w['text'].strip() in ('3','6') and w['h']<=1.6*d and lo<w['x']+w['w']/2<=hi and (w['y']+w['h']<rec['lines'][0]-.5*d or w['y']>rec['lines'][4]+.5*d)]
            triplets+=[x for x in marks if x['type']=='tuplet']
            out.append(dict(number=num,onsets=onsets,stems=stems,marks=marks,rests=rests,flams=flams,triplets=len(triplets),
                            hand_beams=max([s['beams'] for s in stems if s.get('up')]+[0]),foot_beams=max([s['beams'] for s in stems if s.get('up') is False]+[0]),
                            tremolo=sum(1 for s in stems if s.get('tremolo')),width=hi-lo,d=d,lo=lo,hi=hi,lines=rec['lines']))
            num+=1
    return out

def analyse(job,rows,tempo):
    """Everything the rating needs, measured on the extracted rows."""
    recs={r['id']:recognise(Image.open(Path(job)/'rows'/f"{r['id']}.png"),r) for r in rows}
    words=ocr_rows(job,rows)
    beats,unit=time_signature(rows[0],recs[rows[0]['id']],words.get(rows[0]['id'],[]))
    feel=sorted({v for w in [x for ws in words.values() for x in ws] for k,v in FEEL_WORDS.items() if k in w['text'].lower()})
    ms=measures_of(rows,recs,words);played=[m for m in ms if 'onsets' in m and m['onsets']]
    quarters=beats*4/unit
    # Bars in the written metre first; a bar that only fits another length (a metre
    # change, 3/4 inside a 4/4 song) counts only if a neighbouring bar has that length too.
    alt={}
    for m in played:
        m['parsed']=False
        if not place_onsets(m,quarters,m['lines'],m['lo'],m['hi']):
            alt[m['number']]=[L for L in (3,2,2.5,3.5,1.5,5,6,7,4.5,4) if L!=quarters and place_onsets(m,L,m['lines'],m['lo'],m['hi'],commit=False)]
    for m in played:
        for L in alt.get(m['number'],[]):
            if L in alt.get(m['number']-1,[]) or L in alt.get(m['number']+1,[]):
                place_onsets(m,L,m['lines'],m['lo'],m['hi']);break
    return dict(beats=beats,unit=unit,tempo=tempo,feel_words=feel,measures=ms,played=played)

# ---------- rating ----------
CYMBALS={'hihat','ride','crash'}
LEVELS=[(2.5,'入门','★'),(4.5,'初级','★★'),(6.5,'中级','★★★'),(8.3,'进阶','★★★★'),(99,'高级','★★★★★')]
DRUM_CN={'kick':'底鼓','snare':'军鼓','tom':'通鼓','floor_tom':'落地通鼓','hihat':'踩镲','ride':'叮叮镲','crash':'吊镲','hihat_foot':'左脚踩镲'}

def clip(v,lo=1.0,hi=10.0):return float(max(lo,min(hi,v)))
def interp(v,xs,ys):return float(np.interp(v,xs,ys))

def spans_text(nums,limit=8):
    """[3,4,5,9] -> '3–5、9'"""
    nums=sorted(set(nums));out=[];i=0
    while i<len(nums):
        j=i
        while j+1<len(nums) and nums[j+1]==nums[j]+1:j+=1
        out.append(f'{nums[i]}' if i==j else f'{nums[i]}–{nums[j]}');i=j+1
    return '、'.join(out[:limit])+('等' if len(out)>limit else '')

def rate(an):
    """Scores 1–10 per factor, the overall level, techniques with their measures and practice advice."""
    P=an['played'];N=max(1,len(P));tempo=float(an['tempo'] or 0) or 100.0;tempo_known=bool(an['tempo'])
    quarters=an['beats']*4/an['unit'];bps=tempo/60
    def hands(o):return [x for x in o['drums'] if x in HANDS]
    rates=[];hand_beam_levels=collections.Counter();foot16=[];fills=[];ghost_m=[];accent_m=[];open_m=[];flam_m=[];roll_m=[];hhfoot_m=[];trip_m=[];crash_m=[]
    kick_total=kick_free=0;multi=0;onset_total=0;toms_used=set();fill_rates=[];fill32=False;signatures=collections.Counter()
    for m in P:
        ons=m['onsets'];hand_ons=[o for o in ons if hands(o)];rates.append(len(hand_ons)/quarters*bps)
        hand_beam_levels[m['hand_beams']]+=1
        if m['foot_beams']>=2 and sum('kick' in o['drums'] for o in ons)>=3:foot16.append(m['number'])
        cym=[o for o in ons if o['drums']&CYMBALS];toms=[h for o in ons for h in o['heads'] if h['drum'] in ('tom','floor_tom')]
        snare=[o for o in ons if 'snare' in o['drums']]
        if len(toms)>=3 or (len(cym)<=1 and len(hand_ons)>=2*quarters) or (len(snare)>=6 and len(cym)<=1 and m['hand_beams']>=2):
            fills.append(m['number']);fill_rates.append(len(hand_ons)/quarters*bps);toms_used|={h['drum'] for h in toms};fill32|=m['hand_beams']>=3
        if any(h.get('ghost') for o in ons for h in o['heads']):ghost_m.append(m['number'])
        if any(x['type']=='accent' for x in m['marks']):accent_m.append(m['number'])
        if any(x['type']=='open' for x in m['marks']):open_m.append(m['number'])
        if m['flams']:flam_m.append(m['number'])
        if m['tremolo']:roll_m.append(m['number'])
        if any('hihat_foot' in o['drums'] for o in ons):hhfoot_m.append(m['number'])
        if m['triplets']:trip_m.append(m['number'])
        if any('crash' in o['drums'] for o in ons):crash_m.append(m['number'])
        for o in ons:
            onset_total+=1;limbs=min(2,len(hands(o)))+len(o['drums']&FEET);multi+=limbs>=3
            if 'kick' in o['drums']:
                kick_total+=1
                if cym and not (o['drums']&CYMBALS):kick_free+=1  # a kick between the cymbal notes
        signatures[(m['hand_beams'],tuple(tuple(sorted(o['drums'])) for o in ons))]+=1
    rates=np.array(rates) if rates else np.array([0.0])
    sustained=float(np.percentile(rates,75));sub={0:1,1:2,2:4,3:8}
    burst=max([bps*sub[k] for k,c in hand_beam_levels.items() if c>=max(2,.05*N)]+[0])
    speed_val=max(sustained,.75*burst)
    p16=sum(c for k,c in hand_beam_levels.items() if k>=2)/N;p32=hand_beam_levels.get(3,0)/N
    trip=len(trip_m)/N;odd=(an['beats'],an['unit']) not in {(4,4),(2,4),(3,4),(6,8),(12,8),(2,2)}
    variety=len(signatures)/N;indep=kick_free/max(1,kick_total);multi_share=multi/max(1,onset_total)
    scores=dict(
        speed=interp(speed_val,[1.5,3,4.5,6,7.5,9,11,13],[1,2,3.5,5,6.5,7.5,8.8,10]),
        rhythm=clip(1+4*p16+2.5*min(1,p32*5)+2*min(1,trip*3)+1.5*odd+2*min(1,variety*1.5)),
        coordination=clip(1+4*min(1,indep*1.6)+2.5*min(1,len(foot16)/N*3)+1.5*min(1,len(hhfoot_m)/N*3)+1.5*min(1,len(ghost_m)/N*2)+1.5*min(1,multi_share*3)),
        fills=clip(1+3*min(1,len(fills)/10)+3*clip((max(fill_rates or [0])-3)/7,0,1)+1.5*(len(toms_used)>=2)+1.5*fill32),
    )
    tech=[]  # (name, measures, explanation, practice)
    def add(name,ms,minimum,why,how):
        if len(ms)>=minimum:tech.append(dict(name=name,measures=ms,where=spans_text(ms),why=why,how=how))
    add('鬼音（Ghost note）',ghost_m,2,'括号里的军鼓轻音，Funk/R&B 律动的灵魂，要和重音拉开很大的音量差。','左手手腕放低，鼓棒离鼓面 2–3 厘米轻点；先单独练"重音 + 鬼音"交替，再放进律动里。')
    add('重音（Accent）',accent_m,3,'标“>”的音要明显更响。','用“高抬手打重音、低抬手打轻音”的方式练，保持节拍不被重音带快。')
    add('开镲（Open hi-hat）',open_m,3,'标“o”的踩镲要松开左脚让镲片发声，下一个音再踩合。','先慢速练“开—合”两个动作，注意左脚踩合的时间点准确，开镲长度不要拖。')
    add('装饰音（Flam）',flam_m,2,'主音前面带一个小音符，两只手几乎同时落下但先后分明。','一只手高位打主音、另一只手低位打装饰音，两音间隔越近越好但不能同时。')
    add('滚奏（Roll）',roll_m,2,'符干上的斜线或 z 表示连续滚奏。','先练双跳（每只手两下）均匀，再逐步加速连成滚奏，听起来要连贯无断点。')
    add('底鼓十六分连踩',foot16,2,'底鼓出现十六分音符的连续踩点，对右脚速度和控制要求高。','先用脚跟抬起的方式慢练两连踩，保证两下音量一致，再配合手上节奏。')
    add('左脚踩镲（Hi-hat pedal）',hhfoot_m,3,'谱线下方的 × 是用左脚踩响踩镲。','先让左脚单独稳定踩拍子，再加入手和右脚，四肢分开练再合并。')
    add('通鼓过门',[m for m in fills if m in set(fills)],3,'过门里在通鼓之间移动。','把过门单独拿出来慢练，记住每个音在哪个鼓上，再连接前后一小节练进出。')
    add('三连音 / Shuffle',trip_m,2,'谱上标“3”的地方是三连音，要均分成三份。','数“1-2-3”练三连音，不要变成“八分 + 两个十六分”。')
    scores['technique']=clip(1+1.4*len(tech))
    overall=round(.3*scores['speed']+.2*scores['rhythm']+.25*scores['coordination']+.15*scores['fills']+.1*scores['technique'],1)
    level,stars=next((n,s) for lim,n,s in LEVELS if overall<=lim)
    if an['feel_words']:feel='、'.join(an['feel_words'])
    elif trip>=.3:feel='三连音 / Shuffle 律动'
    elif len(ghost_m)/N>=.15 and p16>=.3:feel='Funk（十六分 + 鬼音）'
    elif p16>=.5:feel='十六分音符律动'
    else:feel='八分音符律动（直拍）'
    # The groove: the most common hand pattern among non-fill measures.
    groove=[m for m in P if m['number'] not in set(fills)] or P
    cym=collections.Counter(d for m in groove for o in m['onsets'] for d in o['drums'] if d in ('hihat','ride'))
    main_cym=DRUM_CN[cym.most_common(1)[0][0]] if cym else '镲片'
    sub_cn={0:'四分',1:'八分',2:'十六分',3:'三十二分'}[collections.Counter(m['hand_beams'] for m in groove).most_common(1)[0][0]]
    tips=[]
    if tempo_known:
        tips.append(f"原速每分钟 {int(tempo)} 拍：先把节拍器调到 {max(40,int(round(tempo*.6/5)*5))} 练熟，再到 {int(round(tempo*.8/5)*5)}，最后上原速。")
    else:tips.append('谱上没有标速度：先用慢速节拍器练熟，再逐步加快。')
    tips.append(f"主要律动是{main_cym}{sub_cn}音符：先只练手（{main_cym} + 军鼓），稳定后再加底鼓。")
    if indep>=.25:tips.append('底鼓有不少落在镲片之间的独立踩点：先把手上节奏练到不用想，再慢速把底鼓一个个放进去，数出每个音在第几拍。')
    if fills:tips.append(f"过门在第 {spans_text(fills)} 小节：单独拿出来慢练，再连同前后一小节练，保证进出过门不抢拍不拖拍。")
    if p16>=.3 and tempo>=110:tips.append('十六分音符较多且速度快：右手可以考虑双手交替打踩镲，或先练单手十六分的耐力。')
    tips+= [t['how'] for t in tech]
    return dict(overall=overall,level=level,stars=stars,scores={k:round(v,1) for k,v in scores.items()},
                feel=feel,tempo=int(tempo) if tempo_known else None,time_signature=f"{an['beats']}/{an['unit']}",
                measures=len(an['measures']),played=len(P),
                facts=dict(hand_speed=round(speed_val,1),sustained=round(sustained,1),burst=round(burst,1),share16=round(p16,2),share32=round(p32,2),
                           kick_independence=round(indep,2),multi_limb=round(multi_share,2),fills=fills,toms=sorted(DRUM_CN[t] for t in toms_used),
                           crash=len(crash_m),variety=round(variety,2)),
                groove=f"{main_cym}{sub_cn}音符",techniques=tech,tips=tips)

# ---------- the explanation document ----------
FACTORS=[('speed','速度'),('rhythm','节奏型'),('coordination','协调与独立'),('fills','加花（过门）'),('technique','技巧')]

def factor_notes(r):
    f=r['facts'];t=f"每分钟 {r['tempo']} 拍" if r['tempo'] else '未标速度'
    return dict(
        speed=f"{t}；手上最快约每秒 {f['hand_speed']} 下，多数小节约每秒 {f['sustained']} 下。",
        rhythm=f"{round(f['share16']*100)}% 的小节有十六分音符"+(f"，{round(f['share32']*100)}% 有三十二分音符" if f['share32'] else '')+f"；律动：{r['feel']}；拍号 {r['time_signature']}。",
        coordination=f"{round(f['kick_independence']*100)}% 的底鼓落在镲片之间（需要手脚独立）；{round(f['multi_limb']*100)}% 的音需要三只以上手脚同时配合。",
        fills=(f"共 {len(f['fills'])} 个小节有过门（第 {spans_text(f['fills'],10)} 小节）"+(f"，用到{'、'.join(f['toms'])}" if f['toms'] else '')+'。') if f['fills'] else '基本没有过门，以稳定律动为主。',
        technique=('用到：'+'、'.join(x['name'].split('（')[0] for x in r['techniques'])+'。') if r['techniques'] else '没有发现特别的技巧记号。')

def write_document(path,title,artist,r,k=None):
    """教学定位说明 PDF: the stage, every required skill with its stage and bars,
    the prerequisites, how to practise, what the teacher should check, and the ladder."""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Table,TableStyle,KeepTogether
    from reportlab.lib.styles import ParagraphStyle
    import engine
    pdfmetrics.registerFont(TTFont('ScoreChinese',engine.FONT,subfontIndex=0))
    st=lambda size,**kw:ParagraphStyle('s',**{'fontName':'ScoreChinese','fontSize':size,'leading':size*1.5,'wordWrap':'CJK',**kw})
    H1,H2,BODY,SMALL,CELL=st(17,spaceAfter=2),st(12.5,spaceBefore=10,spaceAfter=4),st(9.8),st(8.3,textColor=colors.HexColor('#666666')),st(8.6)
    esc=lambda t:str(t).replace('&','&amp;').replace('<','&lt;').replace('>','&gt;').replace('♩','每分钟拍数 ')
    k=k or dict(stage=1,stage_name=STAGES[1],items=[],coverage=dict(exact=0,played=0,inferred=0))
    cov=k['coverage'];pct=round(100*cov['exact']/max(1,cov['played']))
    doc=SimpleDocTemplate(str(path),pagesize=A4,leftMargin=15*mm,rightMargin=15*mm,topMargin=14*mm,bottomMargin=14*mm,title=f'{title} 教学定位说明')
    story=[Paragraph(esc(f'《{title}》教学定位与能力要求'),H1)]
    if artist:story.append(Paragraph(esc(artist),SMALL))
    story+=[Spacer(1,5),Paragraph(f"建议教学阶段：<font size=20>第 {k['stage']} 阶段</font>　<font size=13>{esc(k['stage_name'])}</font>",st(12,leading=26)),
            Paragraph(esc(f"参考难度 {r['overall']}/10（{r['level']}）· 速度 {('每分钟 '+str(r['tempo'])+' 拍') if r['tempo'] else '未标'} · 拍号 {r['time_signature']} · 共 {r['measures']} 小节 · {r['feel']}"),BODY),
            Paragraph(esc(f"识别可信度：{cov['played']} 个有音符的小节中，{cov['exact']} 个（{pct}%）的每个音都精确定位到了拍子上；节奏型只根据这些小节判断。"+('精确定位的小节不到六成，建议老师对照原谱核对下面的“需要老师确认”。' if pct<60 else '')),SMALL if pct>=60 else st(9,textColor=colors.HexColor('#b04020')))]
    q=r.get('rsl')
    if q:
        gl=lambda g:'Debut（预备级）' if g<=0 else f"{g} 级"
        story.append(Paragraph('对照 Rockschool（RSL）考级',H2))
        story.append(Paragraph(f"综合判断：约等于 RSL <font size=15>{esc(gl(q['grade']))}</font> 考试曲的难度",st(11,leading=22)))
        story.append(Paragraph(esc(f"按六个方面分别对照 RSL 2018、2024 两版 189 首考试曲打分，再综合；速度按 每分钟 {round(q['tempo'])} 拍 计算。本曲读出 {q['read']} 个有音符的小节"+(f"，另有 {q['unread']} 个没能读准" if q['unread'] else '')+'。'),SMALL))
        rows=[[Paragraph(x,CELL) for x in ('方面','相当于','本曲的情况（括号里是同级考试曲的典型值）')]]
        for d,x in q['dims'].items():
            items='；'.join(f"{n} {v}"+(f"（{t}）" if t else '') for n,v,t in q['detail'][d]) or '没有用到'
            rows.append([Paragraph(esc(d),CELL),Paragraph(esc(gl(round(x))),CELL),Paragraph(esc(items),CELL)])
        t3=Table(rows,colWidths=[22*mm,22*mm,136*mm]);t3.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eef1ed')),('VALIGN',(0,0),(-1,-1),'TOP'),('GRID',(0,0),(-1,-1),.35,colors.HexColor('#cccccc'))]))
        story.append(t3)
    focus=[it for it in k['items'] if it['focus']]
    story.append(Paragraph(f"本曲重点：第 {k['stage']} 阶段的能力（学生第一次接触时要重点练）",H2))
    for it in focus:story.append(Paragraph(esc(f"★ {it['name']}"+(f"　— 第 {spans_text(it['measures'],14)} 小节" if it['measures'] else '')+(f"（{it['detail']}）" if it.get('detail') and it['cat']=='速度' else '')),BODY))
    story.append(Paragraph('能力要求清单（本曲用到的全部能力）',H2))
    rows=[[Paragraph(x,CELL) for x in ('类别','具体要求','阶段','出现在第几小节')]]
    for it in k['items']:
        rows.append([Paragraph(esc(it['cat']),CELL),Paragraph(esc(('★ ' if it['focus'] else '')+it['name']+('（偶尔出现，可简化）' if it.get('occasional') else '')),CELL),Paragraph(str(it['stage']),CELL),Paragraph(esc(spans_text(it['measures'],40) or '—'),CELL)])
    table=Table(rows,colWidths=[20*mm,78*mm,12*mm,70*mm],repeatRows=1)
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eef1ed')),('VALIGN',(0,0),(-1,-1),'TOP'),
                               ('GRID',(0,0),(-1,-1),.35,colors.HexColor('#cccccc')),('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
    story.append(table)
    pre=collections.defaultdict(list)
    for it in k['items']:
        if not it['focus'] and not it.get('occasional') and it['stage']<k['stage']:pre[it['stage']].append(it['name'])
    occasional=[it for it in k['items'] if it.get('occasional')]
    story.append(Paragraph('学这首之前必须先掌握（前置能力）',H2))
    if pre:
        for sg in sorted(pre):story.append(Paragraph(esc(f"第 {sg} 阶段（{STAGES[sg]}）："+'；'.join(dict.fromkeys(pre[sg]))+'。'),BODY))
    else:story.append(Paragraph('没有更低阶段的前置要求。',BODY))
    if occasional:
        story.append(Paragraph('偶尔出现的内容（可以先简化，不影响阶段判断）',H2))
        for it in occasional:story.append(Paragraph(esc(f"· {it['name']}（第 {it['stage']} 阶段）— 只在第 {spans_text(it['measures'])} 小节"),BODY))
    if r['techniques']:
        story.append(Paragraph('技巧说明与练法',H2))
        for t in r['techniques']:
            story.append(KeepTogether([Paragraph(f"<b>{esc(t['name'])}</b>　<font size=8.3 color='#666666'>第 {esc(spans_text(t['measures'],20))} 小节</font>",BODY),
                                       Paragraph(esc(t['why']),BODY),Paragraph(esc('练法：'+t['how']),BODY),Spacer(1,3)]))
    story.append(Paragraph('练习步骤',H2))
    steps=[]
    if focus:steps.append('先把“本曲重点”里的每一项单独拿出来练：只练出现它的那几个小节，慢速、数拍，直到不用想。')
    steps+=list(dict.fromkeys(r['tips']))
    for i,tip in enumerate(steps,1):story.append(Paragraph(esc(f'{i}. {tip}'),BODY))
    story.append(Paragraph('需要老师确认',H2))
    checks=[]
    if cov['played']-cov['exact']:checks.append(f"有 {cov['played']-cov['exact']} 个小节没能精确定位每个音（视频清晰度不够或记号重叠），这些小节的节奏型没有计入，请对照原谱看一眼是否有更难的节奏："+(f"第 {spans_text(cov.get('unparsed') or [],60)} 小节。" if cov.get('unparsed') else ''))
    checks.append('滚奏（符干上的斜线或 z）、装饰音这类很小的记号可能漏报；拍号读不出时按 4/4 处理。')
    if not r['tempo']:checks.append('谱上没有读到速度，速度相关的要求没有给出具体数值。')
    for c in checks:story.append(Paragraph(esc('· '+c),BODY))
    story.append(Paragraph('附：阶段划分标准',H2))
    ladder=[[Paragraph(x,CELL) for x in ('阶段','名称','包含的能力')]]+[[Paragraph(str(n),CELL),Paragraph(STAGES[n],CELL),Paragraph(esc(STAGE_TEXT[n]),CELL)] for n in STAGES]
    t2=Table(ladder,colWidths=[12*mm,30*mm,138*mm]);t2.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#eef1ed')),('VALIGN',(0,0),(-1,-1),'TOP'),('GRID',(0,0),(-1,-1),.35,colors.HexColor('#cccccc'))]))
    story+=[t2,Spacer(1,8),Paragraph('本说明由鼓谱工坊根据谱面在本机自动分析生成，没有调用任何在线模型。阶段为鼓谱工坊自定的教学阶梯（见上表），不对应任何考级标准；以原谱为准。',SMALL)]
    doc.build(story)
    return path

def make(job,rows,title,artist,tempo):
    """Rate the song and write its 难度说明 PDF next to the score. Returns
    (filename, summary) or (None, None); a failure here never blocks the score."""
    import engine,re as _re,traceback
    try:
        bpm=int(float(tempo)) if str(tempo or '').strip() and 20<=float(tempo)<=400 else None
        an=analyse(job,rows,bpm);r=rate(an);k=skills(an,r)
        r['rsl']=None  # Private calibration data is not distributed.
        name=_re.sub(r'[\\/:*?"<>|\s]+','_',str(title or '鼓谱'))[:60]+'_教学定位说明.pdf'
        write_document(Path(job)/name,title or '鼓谱',artist or '',r,k)
        engine.save_json(Path(job)/'difficulty.json',dict(rating=r,skills=dict(k,items=[dict(i,measures=list(i['measures'])) for i in k['items']])))
        return name,dict(overall=r['overall'],level=r['level'],stars=r['stars'],scores=r['scores'],feel=r['feel'],stage=k['stage'],stage_name=k['stage_name'],
                         focus=[i['name'] for i in k['items'] if i['focus']],coverage=k['coverage'],techniques=[t['name'].split('（')[0] for t in r['techniques']],
                         rsl=(r.get('rsl') or {}).get('grade'))
    except Exception:
        traceback.print_exc();return None,None

# ---------- where each note falls in the bar ----------
def voice_times(stems,marks,quarters,d,lines,up,rests=()):
    """Onset times (in quarter notes) of one voice from its stems' durations (beams halve,
    a dot adds half, a tuplet number takes 2/3) and its rests. Valid only when the voice
    fills the bar exactly, and only when the reading is unambiguous."""
    import itertools
    seq=sorted([s for s in stems if s.get('up') is up],key=lambda s:s['x0'])
    if not seq:return None
    side=[m for m in marks if m['type']=='tuplet' and ((m['y']<lines[0]) if up else (m['y']>lines[4]))]
    rs=[r for r in rests if r['voice'] in (up,None)]
    def stem_dur(s,b,dot):
        dur=1.0/(2**b)*(1.5 if dot else 1)
        if side and min(abs(m['x']-(s['x0']+s['x1'])/2) for m in side)<=2.6*d:dur*=2/3
        return dur
    elems=sorted([('s',(s['x0']+s['x1'])/2,i) for i,s in enumerate(seq)]+[('r',r['x'],j) for j,r in enumerate(rs)],key=lambda e:e[1])
    # a rest near the middle line may belong to the other voice (duration 0 here)
    opts=[[quarters if v=='bar' else v for v in r['options']]+([0.0] if r['voice'] is None else []) for r in rs]
    combos=list(itertools.islice(itertools.product(*opts),256)) if opts else [()]
    def solve(plan):
        out=[]
        for c in combos:
            if abs(sum(plan)+sum(c)-quarters)>1e-6:continue
            t=0.0;times=[]
            for kind,_,i in elems:
                if kind=='s':times.append(round(t,6));t+=plan[i]
                else:t+=c[i]
            out.append((tuple(times),tuple(plan)))
        return out
    base=[stem_dur(s,s['beams'],s.get('dotted')) for s in seq]
    sols=solve(base)
    if not sols:
        # One misread stem (a beam or a dot) is common at video resolution.
        for i,s in enumerate(seq):
            for b in {max(0,s['beams']-1),min(3,s['beams']+1),s['beams']}:
                for dot in (False,True):
                    if (b,dot)==(s['beams'],bool(s.get('dotted'))):continue
                    alt=list(base);alt[i]=stem_dur(s,b,dot);sols+=solve(alt)
    if not sols or len({t for t,_ in sols})!=1:return None  # no reading, or several that disagree
    times,plan=sols[0]
    return [(float(np.mean([hd['x'] for hd in s['heads']])),t,dur) for s,t,dur in zip(seq,times,plan)]

def spacing_ok(anchors,hi,d,limit=1.8):
    """Engravers give longer notes more room. A reading whose gaps disagree with its
    durations (a bar that only adds up by coincidence) is not trusted."""
    if len(anchors)<3:return True
    xs=[x for x,_,_ in anchors]+[hi-.8*d]
    ratios=[(xs[i+1]-xs[i])/(dur**.6) for i,(_,_,dur) in enumerate(anchors) if xs[i+1]-xs[i]>.5*d]
    return len(ratios)<2 or max(ratios)/max(1e-6,min(ratios))<=limit

def place_onsets(m,quarters,lines,lo,hi,commit=True):
    """Give every onset of the measure its beat position, using a voice whose durations
    add up to the bar as the ruler and snapping to the 16th (or triplet) grid.
    Returns True when every onset lands on the grid."""
    d=m['d'];best=None
    # Rests only when the notes alone do not explain the bar: a misread rest must not spoil a clear bar.
    for rests in ([],m.get('rests') or []):
        for up in (True,False):
            a=voice_times(m['stems'],m['marks'],quarters,d,lines,up,rests)
            if a and not spacing_ok(a,hi,d):a=None
            if a and (best is None or len(a)>len(best)):best=a
        if best:break
    inferred=False
    if not best:
        for up in (True,False):
            a=infer_voice(m['stems'],m['marks'],quarters,d,lines,up,hi)
            if a and (best is None or len(a)>len(best)):best=a;inferred=True
    if not best:return False
    # the other voice may rest, but it can never be longer than the bar
    for up in (True,False):
        seq=[s for s in m['stems'] if s.get('up') is up]
        if sum(1.0/(2**s['beams'])*(1.5 if s.get('dotted') else 1) for s in seq)>quarters*1.5+1e-6:return False
    xs=[min(lo,best[0][0]-1)]+[x for x,_,_ in best]+[hi];ts=[0.0]+[t for _,t,_ in best]+[float(quarters)]
    triplet=any(abs(dur*3-round(dur*3))<1e-6 and abs(dur*2-round(dur*2))>1e-6 for _,_,dur in best)
    fine=min(dur for _,_,dur in best)
    grids=[.25]+([1/3,1/6] if triplet else [])+([.125] if fine<=.125+1e-9 else [])
    placed=[]
    for o in m['onsets']:
        t=float(np.interp(o['x'],xs,ts));cands=[(abs(t-round(t/g)*g)/g,round(t/g)*g,g) for g in grids]
        err,snap,g=min(cands,key=lambda c:(c[0],-c[2]))
        if err>.34 or not 0<=snap<quarters:return False
        placed.append((round(snap,4),g))
    if commit:
        for o,(t,g) in zip(m['onsets'],placed):o['t']=t;o['grid']=g
        m['parsed']=True;m['quarters']=quarters;m['inferred']=inferred
    return True

DP_DURS=(.125,.25,.375,.5,.75,1.0,1.5,2.0)

def infer_voice(stems,marks,quarters,d,lines,up,hi):
    """When beams and dots do not add up: choose each note's duration so the bar adds up,
    staying as close as possible to the beams read and to the spacing (longer notes get
    more room). Returns anchors, or None when the best reading still disagrees a lot."""
    seq=sorted([s for s in stems if s.get('up') is up],key=lambda s:s['x0'])
    if len(seq)<2:return None
    side=[m for m in marks if m['type']=='tuplet' and ((m['y']<lines[0]) if up else (m['y']>lines[4]))]
    if side:return None  # tuplets: only the exact reading
    xs=[float(np.mean([hd['x'] for hd in s['heads']])) for s in seq]
    gaps=[xs[i+1]-xs[i] for i in range(len(xs)-1)]+[max(d,hi-xs[-1]-.8*d)]
    prior=[1.0/(2**s['beams'])*(1.5 if s.get('dotted') else 1) for s in seq]
    f=lambda v:v**.6
    k=float(np.median([g/f(p) for g,p in zip(gaps,prior)]))
    unit=.125;total=int(round(quarters/unit))
    INF=1e9;best=[[INF]*(total+1) for _ in range(len(seq)+1)];back=[[None]*(total+1) for _ in range(len(seq)+1)];best[0][0]=0
    for i in range(len(seq)):
        for t in range(total+1):
            if best[i][t]>=INF:continue
            for v in DP_DURS:
                u=int(round(v/unit))
                if t+u>total:continue
                c=best[i][t]+1.2*abs(math.log2(v)-math.log2(prior[i]))+3*(gaps[i]/k-f(v))**2/max(f(v),.3)
                if c<best[i+1][t+u]:best[i+1][t+u]=c;back[i+1][t+u]=(t,v)
    if best[len(seq)][total]>=INF:return None
    plan=[];t=total
    for i in range(len(seq),0,-1):pt,v=back[i][t];plan.append(v);t=pt
    plan.reverse()
    changed=sum(abs(v-p)>1e-6 for v,p in zip(plan,prior))
    if changed>max(1,len(seq)//4) or best[len(seq)][total]>.6*len(seq):return None
    out=[];t=0.0
    for x,v in zip(xs,plan):out.append((x,t,v));t+=v
    return out

# ---------- the skills a score requires, on a stage ladder ----------
STAGES={1:'基础律动',2:'八分音符变化',3:'十六分音符入门',4:'附点与切分',5:'动态与三连音',6:'进阶律动',7:'高速与三十二分',8:'高级'}
STAGE_TEXT={
 1:'四分、八分音符；踩镲八分 + 军鼓 2、4 拍 + 底鼓 1、3 拍的基本节奏；吊镲起拍；速度一般不超过 ♩=90。',
 2:'底鼓落在八分反拍（&）；八分音符开镲；四分、八分音符过门；手上八分音符每秒约 4 下以内。',
 3:'前八后十六、前十六后八、四个十六分；十六分音符过门（双手交替）；在军鼓与通鼓之间移动；踩镲十六分（慢速）。',
 4:'附点八分 + 十六分、十六分 + 附点八分、小切分；底鼓落在十六分反拍（e、a）；底鼓十六分两连踩；左脚踩镲。',
 5:'鬼音、重音的音量控制；八分三连音与 Shuffle；十六分位置的开镲；三连音过门。',
 6:'军鼓落在十六分反拍的切分律动（Funk）；装饰音 Flam；六连音；手脚线性组合。',
 7:'三十二分音符；滚奏；底鼓三连踩及以上；手上每秒 9 下以上的持续速度。',
 8:'极高速度（手每秒 12 下以上）、复杂变拍等专业曲目。'}

CELL16={(0,):('四分音符',1),(0,2):('八分音符',1),(2,):('八分反拍（&）',2),(0,1,2,3):('四个十六分',3),(0,2,3):('前八后十六',3),
        (0,1,2):('前十六后八',3),(0,3):('附点八分 + 十六分',4),(0,1):('十六分 + 附点八分',4),(0,1,3):('小切分（十六-八-十六）',4),
        (2,3):('反拍两个十六分（& a）',4),(1,2,3):('休止十六分起（e & a）',4),(1,3):('十六分反拍（e、a）',4),(1,):('十六分反拍 e',4),
        (3,):('十六分反拍 a',4),(1,2):('e & 两个十六分',4),(0,1,3):('小切分（十六-八-十六）',4),(0,2,3):('前八后十六',3)}
CELL3={(0,1,2):('八分三连音',5),(0,2):('三连音 Shuffle（前长后短）',5),(0,1):('三连音前两个',5),(2,):('三连音最后一个',5),(1,2):('三连音后两个',5)}

def beat_cells(times,quarters):
    """{beat index: positions within the beat} on the 16th or triplet grid."""
    cells=collections.defaultdict(set)
    for t in times:
        b=int(t+1e-6);f=t-b
        if abs(f*4-round(f*4))<1e-3:cells[b].add(('16',int(round(f*4))))
        elif abs(f*3-round(f*3))<1e-3:cells[b].add(('3',int(round(f*3))))
        else:cells[b].add(('32',int(round(f*8))))
    # the downbeat belongs to both grids: in a triplet beat it is the first triplet note
    for b,pos in cells.items():
        if any(k=='3' for k,_ in pos) and ('16',0) in pos:pos.discard(('16',0));pos.add(('3',0))
    return cells

def cell_name(pos):
    kinds={k for k,_ in pos};ps=tuple(sorted(p for _,p in pos))
    if kinds=={'16'}:return CELL16.get(ps,('十六分组合 '+'/'.join('1e&a'[p] for p in ps),4))
    if kinds=={'3'}:return CELL3.get(ps,('三连音组合',5))
    if '32' in kinds:return ('三十二分音符',7)
    if kinds=={'16','3'}:return ('三连音与十六分混合',6)
    return ('复杂节奏',6)

def regular_runs(ts):
    """[(interval, number of notes)] for each run of equally spaced notes (2+ notes)."""
    ts=sorted(set(round(t,4) for t in ts));out=[];i=0
    while i<len(ts)-1:
        g=ts[i+1]-ts[i];j=i+1
        while j+1<len(ts) and abs(ts[j+1]-ts[j]-g)<1e-3:j+=1
        out.append((g,j-i+1));i=j
    return out

def rate_stage(rate,steps):
    return next((s for lim,s in steps if rate<=lim),8)

def skills(an,r):
    """Every skill the score requires, each with its stage, the exact requirement and the
    bars where it occurs. Rhythms come only from bars whose timing was read exactly."""
    tempo=r['tempo'];bps=(tempo or 100)/60;exact=[m for m in an['played'] if m.get('parsed') and not m.get('inferred')]
    fills=set(r['facts']['fills']);items={}
    def add(cat,name,stage,num,detail='',focus_key=None):
        k=(cat,name);it=items.setdefault(k,dict(cat=cat,name=name,stage=stage,detail=detail,measures=set()))
        it['measures'].add(num);it['stage']=max(it['stage'],stage)
        if detail:it['detail']=detail
    role=lambda o,names:bool(o['drums']&names)
    runs={'右手镲片':[],'右脚':[],'双手过门':[]};funk=set()
    for m in exact:
        q=m['quarters'];ons=sorted(m['onsets'],key=lambda o:o['t']);n=m['number']
        groups={'镲片':[o['t'] for o in ons if role(o,CYMBALS)],'军鼓':[o['t'] for o in ons if 'snare' in o['drums']],'底鼓':[o['t'] for o in ons if 'kick' in o['drums']]}
        target='过门' if n in fills else None
        for g,ts in groups.items():
            if target and g!='底鼓':continue
            for b,pos in beat_cells(ts,q).items():
                name,st=cell_name(pos)
                if g=='军鼓' and name in ('四分音符',):continue  # a plain backbeat is stage 1, listed below
                add('节奏型',f'{g}：{name}',st,n)
        if target:
            hts=[o['t'] for o in ons if o['drums']&HANDS]
            for b,pos in beat_cells(hts,q).items():
                name,st=cell_name(pos);add('节奏型',f'过门：{name}',max(st,2 if name in ('四分音符','八分音符') else st),n)
        # where the snare and kick fall
        for t in groups['军鼓']:
            f=round(t%1,3)
            if f in (.25,.75):
                # inside the groove (not the last beat, not a fill) it is a funk-style syncopation;
                # on the last beat it is a pickup into the next bar
                if n not in fills and int(t)<q-1 and groups['镲片']:
                    # with sixteenth cymbals or ghost notes the hands must be far more independent
                    dense=any(len(p)>=4 for p in beat_cells(groups['镲片'],q).values()) or any(h.get('ghost') for o in ons for h in o['heads'])
                    funk.add((n,dense))
                else:add('四肢独立','军鼓十六分反拍接入（乐句结尾 / 加花）',4,n)
            elif f==.5 and n not in fills:add('四肢独立','军鼓落在八分反拍',3,n)
        cym=set(round(t,3) for t in groups['镲片'])
        for t in groups['底鼓']:
            f=round(t%1,3)
            if f in (.25,.75):add('四肢独立','底鼓落在十六分反拍（e、a）'+('，手上同时打镲片' if cym else ''),4,n)
            elif f==.5:add('四肢独立','底鼓落在八分反拍（&）',2,n)
            if cym and round(t,3) not in cym and f not in (0,):pass
        hand_ts=sorted(o['t'] for o in ons if o['drums']&HANDS)
        runs['右手镲片'].append((n,regular_runs(groups['镲片'])))
        runs['右脚'].append((n,regular_runs(groups['底鼓'])))
        if n in fills:runs['双手过门'].append((n,regular_runs(hand_ts)))
    groove=[m for m in exact if m['number'] not in fills]
    if funk:
        enough=lambda ms:len(ms)>=max(3,.10*len(groove))
        dense_ms={n for n,dense in funk if dense}
        for n,dense in funk:
            if dense and enough(dense_ms):add('四肢独立','Funk 律动：军鼓十六分切分，同时有鬼音或十六分镲片',6,n)
            elif enough({x for x,_ in funk}):add('四肢独立','律动中军鼓落在十六分反拍',4,n)
            else:add('四肢独立','军鼓十六分反拍接入（乐句结尾 / 加花）',4,n)
    # speeds: the fastest regular run of each limb, sustained (4+ notes) or short (2-3 notes)
    SUB={.5:'八分',1/3:'三连音',.25:'十六分',1/6:'六连音',.125:'三十二分'}
    STEPS={'右手镲片':([(2.2,1),(3.6,2),(4.8,3),(6,4),(7,5),(8,6),(9.5,7)],1.5),
           '双手过门':([(2.5,1),(4,2),(6,3),(8,4),(10,5),(12,6),(14,7)],1.5),
           '右脚':([(2,1),(3,2),(4,3),(5,4),(6.5,5),(8,6),(10,7)],2.0)}
    if tempo:
        for limb,(steps,relax) in STEPS.items():
            seen={}
            for n,ts in runs[limb]:
                for g,length in ts:
                    key=(round(g,4),length>=4);seen.setdefault(key,set()).add(n)
            for (g,sustained),ms in sorted(seen.items()):
                if g not in {round(k,4) for k in SUB} or len(ms)<2:continue
                rate=bps/g;name=SUB[min(SUB,key=lambda k:abs(k-g))]
                st=rate_stage(rate if sustained else max(0,rate-relax),steps)
                if g>=.5 and limb!='右脚':continue  # eighth notes are covered by the rhythm list
                label=f"{limb}：{'持续' if sustained else '短促'}{name}音符（{'连续 4 个以上' if sustained else '两三个一组'}），♩={tempo}，每秒 {rate:.1f} 下"
                for n in ms:add('速度',label,st,n,'速度较快时可以考虑双手交替打镲片' if limb=='右手镲片' and sustained and rate>6.5 else '')
    # techniques and dynamics (bars from the whole score)
    for t in r['techniques']:
        st={'鬼音':5,'重音':5,'开镲':3,'装饰音':6,'滚奏':7,'底鼓十六分连踩':4,'左脚踩镲':4,'通鼓过门':3,'三连音':5}
        key=next((k for k in st if t['name'].startswith(k)),None)
        if key and key!='底鼓十六分连踩':
            for n in t['measures']:add('技巧与动态',t['name'],st[key],n,t['why'])
    if r['facts']['crash']:add('技巧与动态','吊镲（重音点缀）',1,0)
    out=[]
    for it in items.values():
        ms=sorted(x for x in it['measures'] if x)
        if it['cat']!='速度' and len(ms)<2:continue  # a single bar is too little evidence
        it['measures']=ms;out.append(it)
    order={'速度':0,'节奏型':1,'四肢独立':2,'技巧与动态':3}
    out.sort(key=lambda it:(order[it['cat']],it['stage'],it['name']))
    # Something in only a couple of bars can be simplified for a student; it is listed
    # but does not set the stage. Speeds count from two bars on.
    played=len(an['played'])
    for it in out:it['occasional']=it['cat']!='速度' and len(it['measures'])<max(3,.05*played)
    stage=max([it['stage'] for it in out if not it['occasional']]+[1])
    for it in out:it['focus']=it['stage']==stage and not it['occasional']
    coverage=dict(exact=len(exact),played=len(an['played']),inferred=sum(1 for m in an['played'] if m.get('inferred')),unparsed=[m['number'] for m in an['played'] if not m.get('parsed') or m.get('inferred')])
    return dict(stage=stage,stage_name=STAGES[stage],items=out,coverage=coverage)
