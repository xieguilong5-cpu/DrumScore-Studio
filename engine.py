"""Local score-image extraction. No LLM clients, model keys, or remote OCR."""
from __future__ import annotations
import collections, concurrent.futures, functools, hashlib, json, math, os, re, shutil, subprocess, time
from pathlib import Path
from urllib.parse import urlparse
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps
from reportlab.pdfgen import canvas
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parent
FFMPEG = shutil.which('ffmpeg') or str(Path.home()/'.local/bin/ffmpeg')
FONT = '/System/Library/Fonts/STHeiti Light.ttc'
NUMBER_FONT = '/System/Library/Fonts/Supplemental/Times New Roman.ttf'

WORKERS=max(2,min(8,(os.cpu_count() or 4)-2))

@functools.lru_cache(maxsize=256)  # a whole video's frames: steps revisit them; cleared after each batch video
def _decoded(path,stamp):return Image.open(path).convert('RGB')
def load_frame(job,name):
    """Each video frame is decoded once and shared (read-only) by every step."""
    path=Path(job)/'frames'/name;st=path.stat()
    return _decoded(str(path),(st.st_mtime_ns,st.st_size))

def parallel(fn,items):
    items=list(items)
    if len(items)<2:return [fn(x) for x in items]
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:return list(pool.map(fn,items))

class ScoreError(Exception): pass
class Cancelled(ScoreError): pass

def save_json(path, value):
    path = Path(path); tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2)); tmp.replace(path)

def read_json(path): return json.loads(Path(path).read_text())

def run(command, timeout=120):
    try:
        p = subprocess.run(command, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired: raise ScoreError('处理超时。请重试，或导入已下载的视频。')
    if p.returncode:
        text = p.stderr.decode(errors='replace')
        raise ScoreError('媒体处理失败：'+text[-250:].replace('\n', ' '))
    return p.stdout

def curl(url, destination=None, timeout=35, headers=()):
    command = ['/usr/bin/curl','-L','--fail','--silent','--show-error','--max-time',str(timeout),'--proto','=https','--proto-redir','=https']
    for h in headers: command += ['-H',h]
    if destination: command += ['-o',str(destination)]
    return run(command+[url], timeout=timeout+5)

class MediaTransferError(ScoreError):
    def __init__(self,message,code=None,http_status=None):
        super().__init__(message);self.code=code;self.http_status=http_status

def _transfer_media(url,partial,headers,expected,progress,min_speed=1024,speed_time=25):
    """One resumable transfer; cancellation leaves the partial file intact. Below
    min_speed bytes/s for speed_time seconds curl gives up, so a slow mirror can be left."""
    command=['/usr/bin/curl','-L','--fail','--silent','--show-error','--continue-at','-','--connect-timeout','15','--max-time','90','--speed-time',str(speed_time),'--speed-limit',str(min_speed),'--proto','=https','--proto-redir','=https','--write-out','%{http_code}']
    for header in headers:command+=['-H',header]
    command+=['-o',str(partial),url]
    process=subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE);started=time.monotonic()
    try:
        while process.poll() is None:
            size=partial.stat().st_size if partial.exists() else 0
            suffix=f' / {expected/1_000_000:.1f} MB' if expected else ' MB'
            progress(9+int(5*min(1,size/max(1,expected))),f'下载视频 {size/1_000_000:.1f}'+suffix+'，中断后可继续')
            if time.monotonic()-started>96:raise MediaTransferError('下载节点响应超时',28)
            time.sleep(.4)
        output,error=process.communicate();status=output.decode(errors='replace').strip()
        if process.returncode:raise MediaTransferError(error.decode(errors='replace').strip()[-700:] or '下载连接中断',process.returncode,status)
        return status
    except BaseException:
        if process.poll() is None:process.kill();process.communicate()
        raise

def validate_download(path):
    # FFmpeg otherwise may return exit 0 for a partially downloaded MP4 with a
    # readable index. Read every packet (without decoding: that cost as much CPU
    # as reading the score) and make read errors fatal; a truncated file fails.
    run([FFMPEG,'-v','error','-xerror','-i',str(path),'-map','0:v:0','-map','0:a?','-c','copy','-f','null','-'],180)

def download_media(job,urls,expected,headers,progress):
    if not urls:raise ScoreError('未获取到可用的视频下载节点。')
    job=Path(job);partial=job/'source.mp4.part';complete=job/'source.mp4';expected=max(0,int(expected or 0));attempts=[]
    if complete.exists():
        if (not expected or complete.stat().st_size==expected):
            try:validate_download(complete);return complete
            except ScoreError:pass
        # Migrate interrupted files created by older versions, keeping bytes.
        if not partial.exists():complete.replace(partial)
    transient={5,6,7,18,28,35,52,55,56,92}
    # With several mirrors, first insist on a usable speed (a slow mirror is left after
    # 12 s and the next one resumes the same file); after one round, accept any speed.
    picky=len(urls) if len(urls)>1 else 0
    for attempt in range(8):
        url=urls[attempt%len(urls)];before=partial.stat().st_size if partial.exists() else 0
        if expected and before>expected:
            partial.replace(job/f'source.invalid-{time.time_ns()}.part');before=0
        speed=dict(min_speed=150_000,speed_time=12) if attempt<picky else {}
        try:
            if not (expected and before==expected):status=_transfer_media(url,partial,headers,expected,progress,**speed)
            else:status='cached'
            size=partial.stat().st_size if partial.exists() else 0
            if expected and size!=expected:raise MediaTransferError(f'视频未下载完整（{size}/{expected} 字节）',18,status)
            progress(14,'校验完整视频，确认没有中途截断');validate_download(partial)
            partial.replace(complete);attempts.append(dict(attempt=attempt+1,host=urlparse(url).hostname,resumed_from=before,bytes=size,http_status=status,success=True));save_json(job/'download-audit.json',dict(expected_bytes=expected,verified=True,attempts=attempts));return complete
        except MediaTransferError as error:
            attempts.append(dict(attempt=attempt+1,host=urlparse(url).hostname,resumed_from=before,bytes=partial.stat().st_size if partial.exists() else 0,http_status=error.http_status,curl_code=error.code,error=str(error)))
            save_json(job/'download-audit.json',dict(expected_bytes=expected,verified=False,attempts=attempts))
            if error.code==33 and partial.exists():partial.replace(job/f'source.no-range-{time.time_ns()}.part')
            elif error.code not in transient and len(urls)==1:break
            progress(9,'连接中断，保留已下载部分并继续尝试')
        except Cancelled:raise
        except ScoreError as error:
            # A corrupt complete object must never masquerade as a valid input.
            attempts.append(dict(attempt=attempt+1,host=urlparse(url).hostname,resumed_from=before,error=str(error),validation_failed=True));save_json(job/'download-audit.json',dict(expected_bytes=expected,verified=False,attempts=attempts))
            if partial.exists():partial.replace(job/f'source.invalid-{time.time_ns()}.part')
            progress(9,'下载文件校验失败，保留诊断文件并重新获取')
    size=partial.stat().st_size if partial.exists() else 0
    raise ScoreError(f'视频连接中断，已保留 {size/1_000_000:.1f} MB。点击“继续下载”可从已下载处重试，无需重新粘贴链接。')

def download_bilibili(text, job, progress, headers=(), fetch=None):
    match=re.search(r'https://(?:b23\.tv|(?:www\.|m\.)?bilibili\.com)/[^\s<>]+',text)
    if not match:
        bv=re.search(r'BV[0-9A-Za-z]{10}',text)
        if not bv: raise ScoreError('请粘贴 B 站视频链接、分享文字或 BV 号。')
        url='https://www.bilibili.com/video/'+bv.group()
    else: url=match.group().rstrip('。，）)')
    if urlparse(url).hostname=='b23.tv':
        resolved=run(['/usr/bin/curl','-sS','-L','-o','/dev/null','-w','%{url_effective}','--max-time','30','--proto','=https','--proto-redir','=https',url],35).decode()
        if urlparse(resolved).hostname not in {'www.bilibili.com','m.bilibili.com','bilibili.com'}:
            raise ScoreError('短链接没有跳转到 B 站视频。请粘贴完整视频链接。')
        url=resolved
    bv=re.search(r'BV[0-9A-Za-z]{10}',url)
    if not bv: raise ScoreError('无法找到视频 BV 号。请使用完整视频链接。')
    bvid=bv.group();progress(3,'读取视频信息')
    try: response=fetch('https://api.bilibili.com/x/web-interface/view?bvid='+bvid) if fetch else json.loads(curl('https://api.bilibili.com/x/web-interface/view?bvid='+bvid,headers=headers))
    except (json.JSONDecodeError, ScoreError): raise ScoreError('暂时无法读取 B 站视频，请重试或导入本地视频。')
    if response.get('code')!=0: raise ScoreError('B 站未提供这个视频。请检查链接或导入本地视频。')
    data=response['data'];pages=data.get('pages') or []
    part_match=re.search(r'[?&]p=(\d+)',url);part=int(part_match.group(1)) if part_match else 1
    if not 1<=part<=len(pages): raise ScoreError('视频分 P 不存在。')
    cid=pages[part-1]['cid']
    source_url=f'https://www.bilibili.com/video/{bvid}/?p={part}'
    info={'url':source_url,'title':data['title'],'bvid':bvid,'cid':cid,'part':part}
    save_json(job/'source-info.json',info)
    progress(6,'获取清晰视频')
    api=f'https://api.bilibili.com/x/player/playurl?bvid={bvid}&cid={cid}&qn=80&fnval=0&platform=html5&high_quality=1'
    try: streams=fetch(api,f'https://www.bilibili.com/video/{bvid}/') if fetch else json.loads(curl(api,headers=headers))
    except (ScoreError,json.JSONDecodeError): raise ScoreError('无法获取视频文件。请下载视频后直接导入。')
    d=streams.get('data') or {};links=d.get('durl') or []
    if streams.get('code') or len(links)!=1: raise ScoreError('此视频暂不支持直接下载，请改为导入本地视频。')
    urls=[]
    for u in [links[0]['url']]+(links[0].get('backup_url') or []):
        if urlparse(u).scheme=='http': u='https://'+u[7:]
        host=urlparse(u).hostname or ''
        if host.endswith('.bilivideo.com') or host.endswith('.bilivideo.cn') or (host.startswith('upos-') and host.endswith('.akamaized.net')):urls.append(u)  # official overseas mirror
    if not urls:raise ScoreError('未获取到可用的视频下载节点。')
    info.update(quality=d.get('quality'),expected_bytes=links[0].get('size'),duration_ms=links[0].get('length'));save_json(job/'source-info.json',info)
    progress(9,'下载视频，可稍后取消')
    source=download_media(job,urls,links[0].get('size'),[f'Referer: https://www.bilibili.com/video/{bvid}/','User-Agent: Mozilla/5.0'],progress)
    return source,data['title'],source_url

def clusters(values, distance=2):
    if len(values)>32:  # staff search calls this some 25,000 times per video on long runs
        v=np.asarray(values);ints=v.astype(np.int64)
        cut=np.flatnonzero(v[1:]-ints[:-1]>distance)+1
        return [part.tolist() for part in np.split(ints,cut)]
    out=[]
    for x in values:
        if not out or x-out[-1][-1]>distance: out.append([int(x)])
        else: out[-1].append(int(x))
    return out

def detect_staves(im):
    a=chan_min(im.convert('RGB'));h,w=a.shape; dark=a<195
    x0=int(w*.025);x1=int(w*.965)
    counts=dark[:,x0:x1].sum(1);span=x1-x0
    # Section endings often occupy only half a video frame. Use their local
    # shared staff span below instead of requiring almost a full-width line.
    minimum=max(80,int(w*.18))
    lines=[int(round(np.mean(g))) for g in clusters(np.where(counts>minimum)[0])]
    if len(lines)<4:return []
    wide_lines=[int(round(np.mean(g))) for g in clusters(np.where(counts>span*.72)[0])]
    # Full-width staff lines remain the reliable spacing reference; the lower
    # threshold also sees note beams, whose gaps must not redefine staff size.
    reference=wide_lines if len(wide_lines)>=4 else lines
    diffs=np.diff(reference);small=diffs[(diffs>=4)&(diffs<=min(28,h*.035))]
    if len(small)<3:return []
    # Anti-aliased 2 px lines make 9.0 px spacing measure as 10, 8, 10, 8; a
    # mode would pick 10 and reject every staff. Average the consistent gaps.
    med=float(np.median(small));d=float(np.mean(small[np.abs(small-med)<=.3*med]))
    candidates=[]
    # Low-threshold clusters can merge a staff line with nearby beams (428 -> 430);
    # full-width lines are exact seeds.
    for line in sorted(set(lines)|set(wide_lines)):
        for k in range(5):
            top=int(round(line-k*d))
            if top<4 or top+4*d>=h-3:continue
            actual=[];strength=[]
            for j in range(5):
                target=round(top+j*d);near=range(max(0,target-1),min(h,target+2))
                y=max(near,key=lambda z:counts[z]);actual.append(y);strength.append(counts[y]/span)
            common=np.where(dark[actual].sum(0)>=3)[0]
            spans=clusters(common,max(2,round(d)))
            if not spans:continue
            shared=max(spans,key=len);left=shared[0];right=shared[-1]+1
            if right-left<minimum:continue
            local=[float(dark[v,left:right].mean()) for v in actual]
            if sum(x>.70 for x in local)<4 or min(local)<.26:continue
            score=sum(local)-.02*sum(abs((actual[j]-actual[0])-j*d) for j in range(5))
            candidates.append((score,actual[0],float(np.mean(np.diff(actual))),left,right))
    chosen=[]
    for score,y,space,left,right in sorted(candidates,reverse=True):
        if any(abs(y-s['y'])<5*d for s in chosen):continue
        chosen.append({'y':y,'space':space,'staff_left':left,'staff_right':right})
    return sorted(chosen,key=lambda x:x['y'])

INSTRUMENTS={'drums':'鼓','guitar':'吉他','bass':'贝斯'}
TAB_LINES={'guitar':6,'bass':4}
def thin_lines(v,step=18,narrow=False):
    """Pixels of 1-4 px wide lines (1-3 px when `narrow`): darker than both
    sides by `step`. Staff and tab lines, barlines and stems respond; thick
    watermark strokes and beams do not."""
    P=np.pad(v,3,mode='edge')
    if narrow:
        up=P[1:-5,3:-3];dn=P[5:-1,3:-3];lf=P[3:-3,1:-5];rt=P[3:-3,5:-1]
    else:
        up=np.maximum(P[1:-5,3:-3],P[0:-6,3:-3]);dn=np.maximum(P[5:-1,3:-3],P[6:,3:-3])
        lf=np.maximum(P[3:-3,1:-5],P[3:-3,0:-6]);rt=np.maximum(P[3:-3,5:-1],P[3:-3,6:])
    return np.minimum(up,dn)-v>=step,np.minimum(lf,rt)-v>=step

def chan_min(a):
    """Darkest channel of an RGB array: a.min(2), an order of magnitude faster."""
    a=np.asarray(a);return np.minimum(np.minimum(a[...,0],a[...,1]),a[...,2])

def dilate_cross(m):
    """ndimage.binary_dilation(m) (3x3 cross, one step) by shifted ORs: same pixels, faster."""
    out=m.copy();out[1:]|=m[:-1];out[:-1]|=m[1:];out[:,1:]|=m[:,:-1];out[:,:-1]|=m[:,1:];return out

def chan_max(a):
    a=np.asarray(a);return np.maximum(np.maximum(a[...,0],a[...,1]),a[...,2])

def notation_value(v):
    """Keep dark ink, its anti-aliased edge and thin lines; everything else
    becomes white. This removes watermarks and playback highlight boxes (both
    broad, uniform areas) while staff lines stay, even where they are as light
    as the watermark or run through a highlight."""
    from scipy import ndimage
    # Only horizontal thin lines are kept when light: staff and tab lines can be
    # pale, but barlines and stems always have a dark core. A light vertical
    # line through the system is the playback cursor and is dropped.
    v=np.asarray(v).astype(np.int16);hl,_=thin_lines(v);ink=v<140
    keep=ink|hl|(dilate_cross(ink)&(v<235))
    return np.where(keep,v,255)

def ink_value(rgb):
    """Min-channel brightness without highlight boxes and watermarks."""
    return notation_value(chan_min(rgb)).astype(np.uint8)

def detect_systems(im,instrument):
    """Guitar/bass page layouts (Guitar Pro, MuseScore): find every group of
    evenly spaced long lines (5-line staff, 6-line or 4-line tablature), split
    side-by-side pages into columns, and join staves that the system bracket
    connects. Only systems containing the chosen instrument's tablature count."""
    v=chan_min(im).astype(np.int16);h,w=v.shape;dark=thin_lines(v,narrow=True)[0];vert=thin_lines(v)[1]|(v<140)
    minimum=max(60,int(w*.12));gap=max(16,int(w*.035));segs=[]
    for y in np.flatnonzero(dark.sum(1)>=minimum):
        xs=np.flatnonzero(dark[y]);cut=np.flatnonzero(np.diff(xs)>gap)
        for a,b in zip(np.r_[xs[0],xs[cut+1]],np.r_[xs[cut],xs[-1]]):
            if b-a>=minimum and dark[y,a:b+1].mean()>=.4:segs.append((int(y),int(a),int(b)))
    raw=[]
    for y,a,b in segs:
        for L in reversed(raw[-16:]):
            if y-L[1]<=1 and min(b,L[3])-max(a,L[2])>.6*min(b-a,L[3]-L[2]):L[1]=y;L[2]=min(L[2],a);L[3]=max(L[3],b);break
        else:raw.append([y,y,a,b])
    # Pieces of one line split by a digit gap on one raster row: join them.
    merged=[]
    for L in sorted(raw,key=lambda L:(L[0],L[2])):
        for M in merged:
            if L[0]<=M[1]+1 and M[0]<=L[1]+1 and L[2]<=M[3]+gap and M[2]<=L[3]+gap:M[0]=min(M[0],L[0]);M[1]=max(M[1],L[1]);M[2]=min(M[2],L[2]);M[3]=max(M[3],L[3]);break
        else:merged.append(list(L))
    thick=max(3,round(h/360))
    lines=[dict(y=(L[0]+L[1])/2,x0=L[2],x1=L[3]) for L in merged if L[1]-L[0]+1<=thick]
    # Columns (side-by-side pages) by horizontal overlap; a line broken at its
    # start by dense notes still overlaps the rest of its staff.
    cols=[]
    for L in sorted(lines,key=lambda L:L['x1']-L['x0'],reverse=True):
        for c in cols:
            if min(L['x1'],c['x1'])-max(L['x0'],c['x0'])>.5*(L['x1']-L['x0']):c['lines'].append(L);break
        else:cols.append(dict(x0=L['x0'],x1=L['x1'],lines=[L]))
    for c in cols:
        # Pieces of one staff line split by notes sitting on it (same height,
        # same column) are one line, however wide the gap.
        joined=[]
        for L in sorted(c['lines'],key=lambda L:L['y']):
            if joined and L['y']-joined[-1]['y']<=1.5:J=joined[-1];J['x0']=min(J['x0'],L['x0']);J['x1']=max(J['x1'],L['x1']);J['y']=(J['y']+L['y'])/2
            else:joined.append(dict(L))
        c['lines']=joined
    need=TAB_LINES[instrument];found=[]
    for c in cols:
        staves=[];run=[]
        def flush():
            if 4<=len(run)<=6:
                ys=[L['y'] for L in run];staves.append(dict(y=ys[0],bottom=ys[-1],n=len(run),space=(ys[-1]-ys[0])/(len(run)-1),x0=float(np.median([L['x0'] for L in run])),x1=float(np.median([L['x1'] for L in run]))))  # median: one line touched by a label must not move the staff
        for L in sorted(c['lines'],key=lambda L:L['y']):
            if run:
                g=L['y']-run[-1]['y'];s=(run[-1]['y']-run[0]['y'])/(len(run)-1) if len(run)>1 else None
                ok=(3<=g<=h*.045) if s is None else abs(g-s)<=max(1.5,.18*s)
                if ok and min(L['x1'],run[0]['x1'])-max(L['x0'],run[0]['x0'])>.5*min(L['x1']-L['x0'],run[0]['x1']-run[0]['x0']):run.append(L);continue
                flush()
            run=[L]
        flush()
        def edge(lo,hi,x0,d):
            # The system's left line: lines of an indented first system are broken
            # by "TAB" and the time signature, so look well to the left; a rotated
            # instrument name ("od guit.") further left is not the line.
            xs=[x for x in range(max(0,int(x0-8*d)),min(w,int(x0+6*d))) if hi>lo and vert[lo:hi,x].mean()>=.9]
            return xs[-1] if xs else None
        systems=[]
        for st in staves:
            st['left']=edge(int(st['y'])+1,int(st['bottom']),st['x0'],st['space'])
            prev=systems[-1][-1] if systems else None
            if prev is not None and abs((prev['left'] or prev['x0'])-(st['left'] or st['x0']))<=max(4,.01*w)+8*st['space'] and st['y']-prev['bottom']<=10*max(st['space'],prev['space']):
                link=edge(int(prev['bottom'])+2,int(st['y'])-1,min(prev['x0'],st['x0']),max(prev['space'],st['space']))
                if link is not None:systems[-1].append(st);st['left']=prev['left']=min(x for x in (link,prev['left'],st['left']) if x is not None);continue
            systems.append([st])
        for sys in systems:
            ns=[st['n'] for st in sys]
            if need not in ns or any(n not in (5,need) for n in ns):continue
            top=sys[0];d=float(top['space']);y=int(round(top['y']))
            left=min([st['x0'] for st in sys]+[st['left'] for st in sys if st.get('left') is not None])
            found.append(dict(y=y,space=d,staff_left=int(left),staff_right=int(max(st['x1'] for st in sys))+1,
                              extent=int(round(sys[-1]['bottom']-top['y'])),staves=[[int(round(st['y']-top['y'])),st['n'],float(st['space'])] for st in sys]))
    return sorted(found,key=lambda c:(c['staff_left']//max(1,int(.25*w)),c['y']))

def tab_label(im,c):
    """Measure number printed above the first bar of a Guitar Pro style system:
    the leftmost digit-sized text on the lowest text line above the top staff.
    Section names (主歌), tempo marks, vibrato lines and clefs are left out."""
    from scipy import ndimage
    d=c['space'];y=c['y'];x=c['staff_left']
    box=(max(0,int(x-d)),max(0,int(y-4.5*d)),min(im.width,int(x+12*d)),max(1,int(y)-1))
    gray=chan_min(im.crop(box))
    # Lighter pixels only count within 3 px of a dark stroke, so a watermark
    # touching a digit cannot merge with it; tiny 720p digits keep their grey edges.
    core=gray<185;ink=core|(ndimage.binary_dilation(core,iterations=3)&(gray<228))
    lab,n=ndimage.label(ink,structure=np.ones((3,3)));parts=[]
    for i,sl in enumerate(ndimage.find_objects(lab),1):
        if sl is None:continue
        hh=sl[0].stop-sl[0].start;ww=sl[1].stop-sl[1].start
        if not (.45*d<=hh<=1.5*d and ww<=2.2*d):continue          # not digit-sized (section names are ~1.9 d)
        if sl[0].stop>=ink.shape[0]-1 and hh>1.1*d:continue          # a clef rising out of the staff
        parts.append((sl,i))
    if not parts:return Image.new('L',(64,48),255)
    low=max(sl[0].stop for sl,_ in parts);band=sorted([t for t in parts if t[0][0].stop>=low-.6*d],key=lambda t:t[0][1].start)
    chosen=[band[0]];right=band[0][0][1].stop
    for sl,i in band[1:]:
        if sl[1].start-right>.7*d:break
        chosen.append((sl,i));right=max(right,sl[1].stop)
    mask=np.isin(lab,[i for _,i in chosen]);ys,xs=np.where(mask);keep=ndimage.binary_dilation(mask)
    glyph=Image.fromarray(np.where(keep,gray,255).astype('uint8')[max(0,ys.min()-1):ys.max()+2,max(0,xs.min()-1):xs.max()+2])
    # Vision reads a lone small digit reliably only from a tight, padded crop.
    scale=40/glyph.height;glyph=glyph.resize((max(1,round(glyph.width*scale)),40),Image.Resampling.LANCZOS)
    canvas=Image.new('L',(glyph.width+48,88),255);canvas.paste(glyph,(24,24));return canvas

def six_or_nine(g):
    """6 has its loop at the bottom, 9 at the top, whichever way Vision reads the pair.
    Rows crossing the loop meet two strokes; the tail is one stroke. (An enclosed-hole
    test fails on small digits whose loop is not quite closed.)"""
    b=np.asarray(g)>.5;h=b.shape[0]
    two=[y for y in range(h) if len(clusters(list(np.flatnonzero(b[y])),1))>=2]
    if len(two)<max(3,h//5):return None
    centre=float(np.mean(two))/h
    return '6' if centre>.55 else '9' if centre<.45 else None

def fix_69(text,gs):
    """Correct every 6 or 9 in a reading by the position of the digit's loop."""
    if not text or len(text)!=len(gs) or not any(ch in '69' for ch in text):return text
    return ''.join((six_or_nine(g) or ch) if ch in '69' else ch for ch,g in zip(text,gs))

def glyphs(label):
    a=np.asarray(label.convert('L'))<155
    ys,xs=np.where(a)
    if not len(xs):return []
    a=a[ys.min():ys.max()+1,:]
    groups=clusters(np.where(a.sum(0)>0)[0],1)
    result=[]
    for g in groups:
        block=a[:,g[0]:g[-1]+1]; yy,xx=np.where(block)
        if len(xx)<3:continue
        block=block[yy.min():yy.max()+1,:]
        if block.shape[0]<3:continue
        im=Image.fromarray((block*255).astype('uint8')).resize((16,24))
        result.append(np.asarray(im)/255.)
    return result

def frame_rgb(job,name):return load_frame(job,name)

def read_labels(job, candidates):
    labels=job/'labels';labels.mkdir(exist_ok=True)
    for c in candidates:
        if not (labels/(c['id']+'.png')).exists():
            if c.get('instrument','drums')=='drums':save_label(job,load_frame(job,c['frame']),c)
            else:tab_label(load_frame(job,c['frame']),c).save(labels/(c['id']+'.png'))
    try:ocr=ocr_folder_parallel(labels,[c['id'] for c in candidates],job/'ocr.json')
    except (ScoreError,OSError,ValueError):ocr={}
    # Labels Vision left empty: read them again tiled ("1" -> "1 1 1").
    # Every reading of the variants that untiles must agree.
    tiles=job/'labels_tiled';shutil.rmtree(tiles,ignore_errors=True);tiles.mkdir();missing=[]
    for c in candidates:
        if not ocr.get(c['id'],'').strip() and c.get('instrument','drums')=='drums':
            im=load_frame(job,c['frame']);crop=im.crop(label_box(im,c))
            for k,(scale,pad) in enumerate(TILE_VARIANTS):
                img=tile_label(crop,scale,pad)
                if img is None:break
                img.save(tiles/f"{c['id']}__{k}.png");missing.append(f"{c['id']}__{k}")
    if missing:
        try:tiled=ocr_folder_parallel(tiles,missing,job/'ocr_tiled.json')
        except (ScoreError,OSError,ValueError):tiled={}
        reads=collections.defaultdict(set)
        for name in missing:
            text=untile(tiled.get(name,'').replace('I','1').replace('l','1'))
            if text.isdigit():reads[name.rsplit('__',1)[0]].add(text)
        for cid,texts in reads.items():
            if len(texts)==1:ocr[cid]=texts.pop()
    templates=collections.defaultdict(list); parts={}
    for c in candidates:
        name=c['id'];gs=glyphs(Image.open(labels/(name+'.png')));parts[name]=gs
        text=ocr.get(name,'').replace('I','1').replace('l','1').strip()
        # "Intro 5": a section mark printed above the number; the number is read last.
        if text and not text.isdigit():text=next((t for t in reversed(text.split()) if t.isdigit()),text)
        if text.startswith('0'):text=''  # no measure number starts with 0 ("60" read upside down as "09")
        text=fix_69(text,gs)  # before the templates learn from it: Vision reads 66 as 99
        c['label_text']=text
        if text.isdigit() and 1<=int(text)<=9999 and len(text)==len(gs) and len(text)>1:
            for ch,g in zip(text,gs):
                if len(templates[ch])<80:templates[ch].append(g)
    keys=sorted(templates);bank=np.stack([v for k in keys for v in templates[k]]) if keys else None
    owner=np.array([i for i,k in enumerate(keys) for _ in templates[k]])
    for c in candidates:
        text=c['label_text']; gs=parts[c['id']];recognized='';distances=[]
        for g in gs:
            if bank is None:break
            diff=np.abs(bank-g).mean((1,2));best=np.full(len(keys),np.inf);np.minimum.at(best,owner,diff)
            i=int(np.argmin(best));recognized+=keys[i];distances.append(float(best[i]))
        vision=text if text.isdigit() and 1<=int(text)<=9999 else None
        recognized=fix_69(recognized,gs)
        template=recognized if recognized and len(recognized)==len(gs) and max(distances)<.20 else None
        c['readings']=dict(vision=vision,template=template)
        if template and vision and template!=vision:
            if len(template)!=len(vision):
                # A thin "0" can split into two glyph blocks (70 -> 700), but Vision also
                # merges a doubled digit (11 -> 1). Settled below by a tiled re-read.
                c['number']=int(vision);c['ocr_confidence']=.75;c['length_conflict']=[vision,template]
            else:
                # Same length, different digits (6/9, 2/9): never let one reader silently win.
                c['number']=None;c['ocr_confidence']=0;c['ocr_conflict']=[int(vision),int(template)]
        elif template:
            c['number']=int(template);c['ocr_confidence']=round(1-max(distances),3)
        elif vision:
            c['number']=int(vision);c['ocr_confidence']=.8
        else:c['number']=None;c['ocr_confidence']=0
    # Readings whose two readers disagree on the number of digits: read the label again
    # tiled at three sizes; a unanimous answer wins, otherwise the number is left open
    # for the continuity check rather than guessed.
    conflicts=[c for c in candidates if c.get('length_conflict') and c.get('instrument','drums')=='drums']
    if conflicts:
        folder=job/'labels_conflict';shutil.rmtree(folder,ignore_errors=True);folder.mkdir();names=[]
        for c in conflicts:
            im=load_frame(job,c['frame']);crop=im.crop(label_box(im,c))
            for k,(scale,pad) in enumerate(TILE_VARIANTS):
                img=tile_label(crop,scale,pad)
                if img is not None:img.save(folder/f"{c['id']}__{k}.png");names.append(f"{c['id']}__{k}")
        try:tiled=ocr_folder_parallel(folder,names,job/'ocr_conflict.json') if names else {}
        except (ScoreError,OSError,ValueError):tiled={}
        for c in conflicts:
            reads={untile(tiled.get(f"{c['id']}__{k}",'').replace('I','1').replace('l','1')) for k in range(len(TILE_VARIANTS))}-{''}
            reads={fix_69(r,parts[c['id']]) for r in reads if r.isdigit() and not r.startswith('0')}
            if len(reads)==1:c['number']=int(reads.pop());c['ocr_confidence']=.85
            elif c['length_conflict'][1] in reads and c['length_conflict'][0] not in reads:c['number']=int(c['length_conflict'][1]);c['ocr_confidence']=.8
            elif not (c['length_conflict'][0] in reads and c['length_conflict'][1] not in reads):c['number']=None;c['ocr_confidence']=0
    # MuseScore omits the first measure number. Only the earliest visible system may supply it.
    earliest=min((c['frame_index'] for c in candidates),default=0)
    first=[c for c in candidates if c['frame_index']==earliest]
    if first:
        anchor=min(first,key=lambda x:(x.get('staff_left',0)//200 if x.get('instrument','drums')!='drums' else 0,x['y']))
        if anchor['number'] is None and not parts[anchor['id']]:
            anchor['number']=1;anchor['ocr_confidence']=.8
            # Copy that blank-number row only while it remains the uppermost score row.
            for c in candidates:
                if c['frame_index']<8 and c['number'] is None and not parts[c['id']]:
                    peers=[p for p in candidates if p['frame_index']==c['frame_index']]
                    if c is min(peers,key=lambda p:(p.get('staff_left',0)//200 if p.get('instrument','drums')!='drums' else 0,p['y'])):c['number']=1;c['ocr_confidence']=.7

def reach_right(im,left,right,y,upper,d):
    """A box or word over the last barline ("结尾solo", "X6") can run past the staff's end:
    the crop's right edge moves out to take it whole (at most 12 spaces), never for a mark
    that merely starts beyond the edge."""
    from scipy import ndimage
    x1=min(im.width,right+int(12*d))
    if x1<=right:return right
    zone=np.asarray(im.convert('L').crop((left,max(0,y-upper),x1,max(1,y-int(.3*d)))))<150
    lab,_=ndimage.label(zone,np.ones((3,3)));edge=right-left-1;out=right
    for k,sl in enumerate(ndimage.find_objects(lab),1):
        if sl[1].start<edge<sl[1].stop-1 and sl[0].stop-sl[0].start>=.5*d and (lab[sl][:,edge-sl[1].start]==k).any():out=max(out,left+sl[1].stop+2)
    return min(out,x1)

def row_material(job, candidate):
    im=load_frame(job,candidate['frame']);d=candidate['space'];y=candidate['y'];h,w=im.height,im.width
    left=max(0,int(candidate['staff_left']-1.8*d));right=min(w,int(candidate['staff_right']+.7*d))
    E=candidate.get('extent');tab=E is not None
    if not tab:right=reach_right(im,left,right,y,min(int(math.ceil(11*d)),y),d)
    upper=min(int(math.ceil(11*d)),y);lower=min(int(math.ceil((E+8*d) if tab else 12*d)),h-y)
    raw=im.crop((left,y-upper,right,y+lower));a=np.asarray(raw);counts=((ink_value(a) if tab else chan_min(a))<190).sum(1)
    def gap(lo,hi,ideal):
        possible=[i for i in range(max(1,upper+int(lo*d)),min(len(counts)-1,upper+int(hi*d))) if counts[i]==0 and counts[i-1]==0 and counts[i+1]==0]
        if possible and tab:
            # Guitar Pro tab spacing is wide, so "about 7 spaces away" can land in
            # the neighbouring system. Cut in the middle of the widest blank band:
            # the gap between systems is wider than gaps between one system's marks.
            runs=clusters(possible,1);near=upper if lo<0 else upper+E
            best=max(runs,key=lambda r:(len(r),-min(abs(r[0]-near),abs(r[-1]-near))))
            return best[len(best)//2]-upper,False
        if possible:return min(possible,key=lambda i:abs(i-(upper+ideal*d)))-upper,False
        # Adjacent systems can overlap in height. A low-ink cut is only a review proposal.
        possible=range(max(1,upper+int(lo*d)),min(len(counts)-1,upper+int(hi*d)))
        if not possible and (tab or (lo>0 and candidate.get('at_edge'))):
            # Guitar Pro pages put the first system right under the frame edge, and a
            # jumping page can leave a drum row at the bottom edge: cut at the edge;
            # flag it only if ink actually touches that edge.
            edge=0 if lo<0 else len(counts)-1
            return edge-upper,bool(counts[edge])
        if not possible:raise ScoreError('谱行位于画面边缘，无法保留完整符号。')
        z=min(possible,key=lambda i:counts[i]*8+abs(i-(upper+ideal*d)))
        return z-upper,True
    # a drum row image holds 8 spaces above the staff: a cut above that would not be made
    top,bad_top=gap(-10 if tab else -7.9,-3.8,-7.1);bottom,bad_bottom=gap(*((E/d+1,E/d+7,E/d+3.6) if tab else (5,11,7.6)))
    # Use a constant staff anchor in all crops, scaled only during page layout.
    # The image must hold the whole allowed crop range: up to 11d above the
    # system (top cuts reach -10d) and, for tablature with rhythm stems below
    # it, up to 8d below. Drums keep their original geometry.
    anchor=int(round((11 if tab else 8)*d));height=int(round((E+19*d) if tab else 17*d))
    def build(top,bottom):
        out=Image.new('RGB',(right-left,height),'white');out.paste(raw.crop((0,upper+top,raw.width,upper+bottom)),(0,anchor+top))
        return clean_gray(np.asarray(out))
    clean=build(top,bottom)
    # Marks of the next system (accents, tuplets) can sit inside the lower cut.
    # Content of this staff is contiguous below it; anything after the first
    # blank line belongs to the next row, so cut there automatically.
    # Drums: marks of the next row can sit just under the staff. Tablature has
    # its own rhythm stems there after a small gap, so it is not trimmed.
    trimmed=None if tab else below_staff_cut(clean,anchor,d,E)
    if trimmed is not None and trimmed<bottom:bottom=trimmed;bad_bottom=False;clean=build(top,bottom)
    source=clean_gray(a);top_cleaned=False
    if bad_top and cut_crosses_glyph(source,upper+top):
        # No straight cut separates this row from the one above (its stems reach
        # into our marks). Cut higher and erase only strokes entering from the top edge.
        higher=max(top-int(round(1.5*d)),-int(10.5*d),-upper,-anchor)
        candidate_clean=erase_from_edge(build(higher,bottom),anchor+higher)
        if not erase_touches_staff(candidate_clean,clean,anchor,d,E):top,clean,top_cleaned=higher,candidate_clean,True;bad_top=False
    bottom_cleaned=False
    if bad_bottom and not tab and cut_crosses_glyph(source,upper+bottom):
        # The next row's marks (open hi-hat "o", accents, beams) reach up into our cut:
        # keep the cut and erase only strokes entering from the bottom edge. Our own
        # stems are joined to heads on the staff, so erasing them is refused below.
        candidate_clean=erase_from_edge(clean,anchor+bottom-2)
        if not erase_touches_staff(candidate_clean,clean,anchor,d,E):clean,bottom_cleaned=candidate_clean,True;bad_bottom=False
    owned=False
    if not tab and ((bad_top and cut_crosses_glyph(source,upper+top)) or (bad_bottom and cut_crosses_glyph(source,upper+bottom))):
        # Rows packed so tightly that no blank line separates them: give each stroke to
        # the staff it starts nearer to, cut just past our own strokes and erase the
        # neighbours' strokes that fall inside the cut.
        split=owned_cut(im,left,right,y,d,top,bottom,upper,lower)
        if split:
            new_top,new_bottom,theirs,moved_top,moved_bottom=split
            usual=height;height=max(height,anchor+new_bottom+2)  # our own low marks may need a taller image
            candidate_clean=build(new_top,new_bottom);v=np.asarray(candidate_clean).copy()
            ys,xs=np.nonzero(theirs);rows_=anchor+(ys-y)
            keep=(rows_>=0)&(rows_<v.shape[0]);v[rows_[keep],xs[keep]]=255
            candidate_clean=Image.fromarray(v)
            if not erase_touches_staff(candidate_clean,build(new_top,new_bottom),anchor,d,E):
                top,bottom,clean=new_top,new_bottom,candidate_clean;owned=True
                # an edge that was moved is checked on the cleaned image; the other keeps its check
                top_cleaned=top_cleaned or moved_top;bottom_cleaned=bottom_cleaned or moved_bottom
                bad_top=bad_top and not moved_top;bad_bottom=bad_bottom and not moved_bottom
            else:height=usual
    if bad_top and not cut_crosses_glyph(source,upper+top):bad_top=False
    if bad_bottom and not cut_crosses_glyph(source,upper+bottom):bad_bottom=False
    if tab:
        ai=a.astype(int);blue=((chan_max(ai)-chan_min(ai))>25)&(chan_min(ai)>110)  # any light highlight (Guitar Pro uses yellow)
    else:blue=(a[:,:,2].astype(int)-a[:,:,0]>25)&(a[:,:,2].astype(int)-a[:,:,1]>5)
    active=int(blue[upper+top:upper+bottom].sum())
    # A red playback cursor (line with a triangle) prints as ink; frames without it are preferred.
    ai=a.astype(int);red=int(((ai[:,:,0]-ai[:,:,1]>80)&(ai[:,:,0]-ai[:,:,2]>80))[upper+top:upper+bottom].sum())
    issues=[]
    if active>max(170,int(d*d*2)) and not tab:issues.append('可能有播放光标，请切换候选帧')
    if candidate['ocr_confidence']<.65:issues.append('小节编号识别不确定')
    foreign=0;settled=None;unsure=False
    if not tab and SETTLE:
        # the check looks far enough to see the neighbouring staves themselves (rows are
        # often more than 11 spaces apart): both rows then share the marks between them
        # by the same rule, so a mark one row gives away is one the other row takes
        up2=min(int(math.ceil(19*d)),y);low2=min(int(math.ceil(19*d)),h-y)
        wide=clean_gray(np.asarray(im.crop((left,y-up2,right,y+low2))))
        settled=settle_gaps(np.asarray(wide),up2,lower,anchor,d,top,bottom)
        if settled=='unsure':settled=None;unsure=True
        else:unsure=False
        if settled:
            before=np.asarray(clean)<150;old_top,old_bottom=top,bottom
            top,bottom,theirs,erased_top,erased_bottom,mine=settled
            # change the image made so far only where the cuts moved: what earlier steps
            # erased there stays erased, except strokes this check finds to be ours (an
            # earlier step may have erased half of one)
            height=max(height,anchor+bottom+2);fresh=np.asarray(build(top,bottom));v=np.full_like(fresh,255)
            prev=np.asarray(clean);v[:min(prev.shape[0],v.shape[0])]=prev[:v.shape[0]]
            if top<old_top:v[anchor+top:anchor+old_top]=fresh[anchor+top:anchor+old_top]
            if top>old_top:v[:anchor+top]=255
            if bottom>old_bottom:v[anchor+old_bottom:anchor+bottom]=fresh[anchor+old_bottom:anchor+bottom]
            if bottom<old_bottom:v[anchor+bottom:]=255
            mine=dilate_cross(mine)
            ys,xs=np.nonzero(mine);rr=anchor+(ys-up2);k=(rr>=anchor+top)&(rr<min(v.shape[0],anchor+bottom));v[rr[k],xs[k]]=fresh[rr[k],xs[k]]
            ys,xs=np.nonzero(theirs);rr=anchor+(ys-up2);k=(rr>=0)&(rr<v.shape[0]);v[rr[k],xs[k]]=255;clean=Image.fromarray(v)
            top_cleaned=top_cleaned or erased_top;bottom_cleaned=bottom_cleaned or erased_bottom;owned=True
            bad_top=bad_bottom=False;foreign=int(erased_top)
            # a neighbour's mark the cut runs through is shown whole in the neighbour's
            # image: its piece at our edge (not reaching our staff) goes
            from scipy import ndimage as _nd
            v=np.asarray(clean).copy();ink=v<200;lab_,_n=_nd.label(ink,structure=np.ones((3,3)))
            e_top,e_bot=max(0,anchor+top),min(v.shape[0],anchor+bottom)-1
            src=np.asarray(wide)
            def runs_on(row,sl_):  # the frame has ink just past our edge, beside this stroke: the cut runs through it
                return 0<=row<src.shape[0] and bool((src[row,max(0,sl_[1].start-1):sl_[1].stop+1]<150).any())
            for k_,sl_ in enumerate(_nd.find_objects(lab_),1):
                if sl_ is None:continue
                # a mark of ours ending right above the cut (the cut is put 2 pixels past
                # our marks) is whole: only a stroke the cut really runs through goes
                at_edge=(sl_[0].start<=e_top+1 and runs_on(up2+top-1,sl_)) or (sl_[0].stop-1>=e_bot-1 and runs_on(up2+bottom,sl_))
                if at_edge and (sl_[0].stop<=anchor-round(.5*d) or sl_[0].start>=anchor+round(4.5*d)):v[sl_][lab_[sl_]==k_]=255
            clean=Image.fromarray(v);top_cleaned=bottom_cleaned=True  # the edges are judged on this cleaned image
            after=np.asarray(clean)<150;h_=min(before.shape[0],after.shape[0])
            settled=bool((before[:h_]!=after[:h_]).sum()>4 or after[h_:].any())  # only a change of ink counts
    if bad_top or bad_bottom:issues.insert(0,'相邻谱行靠近，请核对上下裁切线')
    if not tab and unsure:issues.append('两行之间的三连音记号归属不确定，请核对')
    if tab:prefix=max(clef_prefix(clean,anchor+o,sp,candidate['staff_left']-left) for o,n,sp in candidate['staves'])
    if tab:prefix=max(clef_prefix(clean,anchor+o,sp,candidate['staff_left']-left) for o,n,sp in candidate['staves'])
    else:prefix=clef_prefix(clean,anchor,d,candidate['staff_left']-left)
    meta=dict(left=left,right=right,top=top,bottom=bottom,anchor=anchor,height=height,context_anchor=upper,prefix=prefix,blue_pixels=active,red_pixels=red,issues=issues,top_cleaned=top_cleaned,bottom_cleaned=bottom_cleaned,owned=owned,foreign_brackets=foreign,settled=bool(settled))
    if tab:meta.update(extent=E,staves=candidate['staves'],instrument=candidate['instrument'])
    return clean,raw,meta

def tuplet_hooks(lab,objs,d):
    """Tuplet bracket halves among labelled strokes: 'up' when the hooks rise from the
    line (the bracket hangs under a staff, "⌊3⌋"), 'down' when they hang from it
    ("⌈3⌉", over a staff). The number between two halves takes their direction."""
    from scipy import ndimage
    hook={}
    for i,sl in enumerate(objs,1):
        part=lab[sl]==i;h,w=part.shape
        if not (w>=1.1*d and h<=1.6*d):continue
        # a bracket half is a thin open stroke: not a closed text frame, not a digit
        if part.mean()>=.25 or (ndimage.binary_fill_holes(part)&~part).sum()>=2:continue
        # its line is one thin stroke in every column of the middle (an x notehead with a
        # broken stem has two crossing strokes there)
        def one_thin(col):
            ys=np.flatnonzero(part[:,col]);return len(ys)>0 and ys[-1]-ys[0]<max(3,.3*d) and len(ys)==ys[-1]-ys[0]+1
        mid=range(int(.3*w),int(.7*w)+1)
        if not all(one_thin(c) for c in mid):continue
        # and runs one way, flat or slanted (the top of an x notehead is a V)
        cy=[float(np.flatnonzero(part[:,c]).mean()) for c in mid]
        if not (all(cy[k]>=max(cy[:k])-1 for k in range(1,len(cy))) or all(cy[k]<=min(cy[:k])+1 for k in range(1,len(cy)))):continue
        def run(cols,rows):
            best=n=0
            for y in rows:
                n=n+1 if part[y,cols].any() else 0;best=max(best,n)
            return best
        # the line's height at each end (a bracket over a rising run of notes slants):
        # just inside the end, where the hook does not reach
        up=down=0
        a_,b_=max(4,int(.2*w)),max(6,int(.35*w))  # past a thick hook, short of the number
        for cols,inner in ((slice(0,2),slice(a_,b_)),(slice(w-2,w),slice(w-b_,w-a_))):
            ys=np.flatnonzero(part[:,inner].any(1))
            if not len(ys):continue
            top_,bot_=int(ys.min()),int(ys.max())
            up=max(up,run(cols,range(top_-1,-1,-1)));down=max(down,run(cols,range(bot_+1,h)))
        if up>=.35*d and down<.25*d:hook[i]='up'
        elif down>=.35*d and up<.25*d:hook[i]='down'
    halves=dict(hook)
    for i,sl in enumerate(objs,1):
        if i in hook or max(sl[0].stop-sl[0].start,sl[1].stop-sl[1].start)>1.6*d:continue
        mid=(sl[0].start+sl[0].stop)/2;dy=lambda j:abs(mid-(objs[j-1][0].start+objs[j-1][0].stop)/2)
        level=[j for j in halves if dy(j)<=1.2*d]
        left=sorted((sl[1].start-objs[j-1][1].stop+dy(j),j) for j in level if 0<=sl[1].start-objs[j-1][1].stop<=2*d)
        right=sorted((objs[j-1][1].start-sl[1].stop+dy(j),j) for j in level if 0<=objs[j-1][1].start-sl[1].stop<=2*d)
        if left and right and halves[left[0][1]]==halves[right[0][1]]:hook[i]=halves[left[0][1]]
    return hook

def gap_owners(a,lo,hi,d,edge,neighbour=True,detail=False):
    """Owner of every stroke between our staff and a neighbour: True ours, False the
    neighbour's, None unsure. Drum notation: free marks (o, accents, text, tuplet
    brackets that open downwards) stand above the staff they belong to; under a staff
    hang its stems and beams, tuplet brackets that open upwards and a tuplet number
    right under its beam. Kept cautious: under our staff everything within a staff
    space of our strokes stays ours (a beam or flag the video broke off its stem);
    above it only what clearly hangs from the staff above is theirs.
    With the staff above in view, the strokes above ours are shared out by the rule
    for marks under that staff (seen from there), so the two rows never both drop or
    both keep a mark; what that staff only claims by nearness stays undecided."""
    from scipy import ndimage
    if edge=='top' and neighbour:
        lab,objs,below,sure,beside=gap_owners(a,lo,hi,d,'bottom',True,True)
        def minor(i):  # a piece of ledger line or a dot right beside its notes, a stem hanging
            sl=objs[i-1];h,w=sl[0].stop-sl[0].start,sl[1].stop-sl[1].start  # right under that staff
            return ((h<=2 or (max(h,w)<=.5*d and i in beside)) and sl[0].start-lo<hi-sl[0].stop) or (sl[0].start-lo<=.75*d and h>=1.5*d and w<=1.6*d)
        return lab,objs,{i:(None if o is None else True if not o else False if i in sure or minor(i) else None) for i,o in below.items()}
    region=np.zeros_like(a);region[lo:hi]=a[lo:hi]
    lab,n=ndimage.label(region,structure=np.ones((3,3)));objs=ndimage.find_objects(lab)
    hook=tuplet_hooks(lab,objs,d);owner={}
    reach=max(1,int(round(.25*d)))  # a stroke starting this close to the staff line hangs from it
    joined=[i for i,sl in enumerate(objs,1) if sl[0].start<=lo+reach] if (edge=='bottom' or neighbour) else []
    # under our staff, strokes standing on the staff below are that row's (both: unsure)
    other=set(i for i,sl in enumerate(objs,1) if sl[0].stop>=hi-reach) if (edge=='bottom' and neighbour) else set()
    # strokes within 2 pixels and within a staff space of those (taxicab distance: the
    # same as dilating step by step, in one pass)
    touch_ids=near_ids=beside_ids=set()
    if joined:
        dist=ndimage.distance_transform_cdt(~np.isin(lab,joined),metric='taxicab')
        touch_ids=set(np.unique(lab[(dist<=2)&(lab>0)]).tolist());near_ids=set(np.unique(lab[(dist<=max(2,int(round(d))))&(lab>0)]).tolist())
        beside_ids=set(np.unique(lab[(dist<=max(3,int(round(.6*d))))&(lab>0)]).tolist())  # an augmentation dot or a ledger line's piece
    def close(i):
        # all but touching, or a beam or flag piece within a space (the video broke it off)
        if i in touch_ids:return True
        if i not in near_ids:return False
        part=lab[objs[i-1]]==i;h,w=part.shape
        return part.mean()>=.5 or h>=1.2*w
    def ring(i):  # an "o" (open hi-hat): it stands above the staff it belongs to
        sl=objs[i-1];part=lab[sl]==i
        return max(part.shape)<=1.3*d and (ndimage.binary_fill_holes(part)&~part).sum()>=2
    def over_other(i):  # a tuplet number right over a beam that stands on the staff below
        sl=objs[i-1]
        if max(sl[0].stop-sl[0].start,sl[1].stop-sl[1].start)>1.6*d or ring(i):return False
        return any(0<=objs[j-1][0].start-sl[0].stop<=.8*d and objs[j-1][1].start<=sl[1].start and sl[1].stop<=objs[j-1][1].stop and objs[j-1][1].stop-objs[j-1][1].start>=1.5*d for j in other)
    for i,sl in enumerate(objs,1):
        if edge=='bottom' and i in other:owner[i]=None if i in joined else False
        elif edge=='bottom':owner[i]=i in joined or (close(i) and not ring(i) and (i in touch_ids or not over_other(i))) or hook.get(i)=='up'
        elif i in joined or hook.get(i)=='up':owner[i]=False
        elif i in near_ids:owner[i]=None  # next to the strokes of the staff above: not decided
        else:owner[i]=True
    ruled=set()
    if edge=='bottom':
        hung=[objs[i-1] for i in joined]
        # a solid beam whose two ends line up with stems hanging from our staff is the
        # beam of those stems, even where the video shows the stems faintly
        for i,sl in enumerate(objs,1):
            if i in other or i in joined:continue
            part=lab[sl]==i;h,w=part.shape
            if not (part.mean()>=.6 and w>=1.5*d and h<=1.2*d) or sl[0].stop>=hi-1:continue  # not one cut by the picture's edge
            ends=lambda x:[hs for hs in hung if hs[1].start-2<=x<=hs[1].stop+1 and 0<=sl[0].start-hs[0].stop<=2.5*d]
            if ends(sl[1].start) and ends(sl[1].stop-1):owner[i]=True;ruled.add(i)
        for i,sl in enumerate(objs,1):
            if i in other or i in joined or max(sl[0].stop-sl[0].start,sl[1].stop-sl[1].start)>1.6*d:continue
            part=lab[sl]==i
            if (ndimage.binary_fill_holes(part)&~part).sum()>=2:continue  # an "o" stands above its staff
            h,w=part.shape
            if .7*w<=h<=1.4*w and part[h//2-1:h//2+2].any(0).mean()>=.8 and part[:,w//2-1:w//2+2].any(1).mean()>=.8:continue  # a "+" (closed hi-hat) stands above its staff too
            if any(0<=sl[0].start-h[0].stop<=.8*d and h[1].start<=sl[1].start and sl[1].stop<=h[1].stop and h[1].stop-h[1].start>=1.5*d for h in hung):
                if over_other(i) and i not in touch_ids:owner[i]=None  # right under our beam and right over theirs
                else:owner[i]=True;ruled.add(i)
        # a mark of ours by nearness or rule (not hanging from the staff) with a mark that
        # is not ours beside it at its height may be part of the next row's text (a tempo
        # "♩ = 53"): undecided
        for i,sl in enumerate(objs,1):
            if not owner[i] or i in joined or i in touch_ids or max(sl[0].stop-sl[0].start,sl[1].stop-sl[1].start)>2*d:continue
            hh=sl[0].stop-sl[0].start;text=lambda o:(o[0].stop-o[0].start)>=.8*hh and max(o[0].stop-o[0].start,o[1].stop-o[1].start)<=2.5*d  # a glyph as tall: a digit or a note sign, not an accent
            if any(owner[j] is False and j not in other and not ring(j) and text(objs[j-1]) and objs[j-1][0].start<sl[0].stop and sl[0].start<objs[j-1][0].stop and max(objs[j-1][1].start-sl[1].stop,sl[1].start-objs[j-1][1].stop)<=2.5*d for j in owner if j!=i):
                owner[i]=None;ruled.discard(i)
    # ours by rule, not by mere nearness: hanging from the staff, touching what hangs, an
    # upward bracket, a beam on our stems, a tuplet number under our beam
    sure=set(i for i in owner if owner[i] and (i in joined or i in touch_ids or hook.get(i)=='up' or i in ruled))
    big=lambda sl:max(sl[0].stop-sl[0].start,sl[1].stop-sl[1].start)
    for i,sl in enumerate(objs,1):  # the foot of a "3" printed in two pieces goes with it
        if big(sl)>.5*d:continue
        nb=[j for j,o in enumerate(objs,1) if j!=i and big(o)>big(sl) and o[0].start-3<=sl[0].stop and sl[0].start<=o[0].stop+3 and o[1].start-3<=sl[1].stop and sl[1].start<=o[1].stop+3]
        if nb:
            free=[j for j in nb if j not in joined and j not in other]  # a glyph of its own, not a staff's strokes
            j=free[0] if len(free)==1 else max(nb,key=lambda j:big(objs[j-1]));owner[i]=owner[j]
            if j in sure:sure.add(i)
            else:sure.discard(i)
    return (lab,objs,owner,sure,beside_ids) if detail else (lab,objs,owner)

def split_group(lab,objs,owner,lo,d):
    """True when one tuplet group (bracket halves and number side by side at one
    height) was given to two rows: the convention did not decide it."""
    from scipy import ndimage
    loose=[i for i,sl in enumerate(objs,1) if sl[0].start>lo+max(1,int(round(.25*d)))]
    def kind(i):
        sl=objs[i-1];part=lab[sl]==i;h,w=part.shape
        if (ndimage.binary_fill_holes(part)&~part).sum()>=2 or part.mean()>=.5:return False
        return (w>=1.1*d and h<=1.6*d) or (h<=1.4*d and w<=d and h>=.5*d)
    cand=[i for i in loose if kind(i)];group={i:i for i in cand}
    def root(i):
        while group[i]!=i:i=group[i]
        return i
    for i in cand:
        for j in cand:
            if i<j:
                a_,b_=objs[i-1],objs[j-1];mid=lambda s:(s[0].start+s[0].stop)/2
                gap=max(a_[1].start-b_[1].stop,b_[1].start-a_[1].stop)
                if abs(mid(a_)-mid(b_))<=.6*d and gap<=1.2*d:group[root(j)]=root(i)
    sides=collections.defaultdict(set)
    for i in cand:sides[root(i)].add(owner[i])
    members=collections.Counter(root(i) for i in cand)
    return any(len(v)>1 and members[k]>=2 for k,v in sides.items())

def gap_keep(a,lo,hi,d,edge,neighbour=True):
    """Strokes between our staff and a neighbour's: True kept, False the neighbour's
    (erased). Only the neighbour's notes are taken out: a stroke standing on its staff
    (stem, notehead, beam on those stems), one touching such a stroke, and a broken-off
    piece of one close to them and not to ours (a flag or beam piece, a stem, a ledger
    line, a dot beside a note). Every free mark between the rows (tuplet numbers and
    brackets, o, +, accents, text) is kept, also when it is the neighbour's: a mark shown
    in both rows is better than one lost. A stroke touching both rows' notes is kept."""
    from scipy import ndimage
    region=np.zeros_like(a);region[lo:hi]=a[lo:hi]
    lab,n=ndimage.label(region,structure=np.ones((3,3)));objs=ndimage.find_objects(lab)
    reach=max(1,int(round(.25*d)))
    at_lo=[i for i,sl in enumerate(objs,1) if sl[0].start<=lo+reach];at_hi=[i for i,sl in enumerate(objs,1) if sl[0].stop>=hi-reach]
    # above our staff with the staff above out of view, nothing is known to be the neighbour's
    theirs0,ours0=(at_lo if neighbour else [],at_hi) if edge=='top' else (at_hi,at_lo)
    def within(ids,r):
        if not ids:return set()
        dist=ndimage.distance_transform_cdt(~np.isin(lab,ids),metric='taxicab')
        return set(np.unique(lab[(dist<=r)&(lab>0)]).tolist())
    t2,o2=within(theirs0,2),within(ours0,2)
    r6=max(3,int(round(.6*d)));r1=max(2,int(round(d)))
    t6,o6,t1,o1=within(theirs0,r6),within(ours0,r6),within(theirs0,r1),within(ours0,r1)
    keep={}
    for i,sl in enumerate(objs,1):
        part=lab[sl]==i;h,w=part.shape
        if i in o2:keep[i]=True;continue  # ours, or touching ours
        if i in t2:keep[i]=False;continue  # theirs, or touching theirs
        ring=max(h,w)<=1.3*d and (ndimage.binary_fill_holes(part)&~part).sum()>=2
        piece=h<=2 or max(h,w)<=.5*d  # a ledger line's piece, a dot
        solid=part.mean()>=.5 and not ring  # a beam or flag piece, a notehead
        stem=w<=.3*d and h>=1.2*d
        keep[i]=not ((piece and i in t6 and i not in o6) or ((solid or stem) and i in t1 and i not in o1))
        # under our staff, what stands at the very start of the row below (its measure
        # number, a box beside it) is that row's label: its own image shows it
        if edge=='bottom' and sl[1].stop<=int(3.3*d) and i not in o2:keep[i]=False
    return lab,objs,keep

def settle_gaps(a,y,lower,anchor,d,top,bottom):
    """Check the crop of a drum row stroke by stroke (a: grey frame strip, our top
    staff line at row y). When the crop holds a neighbour's stroke or leaves out one of
    ours, return the corrected (top, bottom, mask of the neighbours' strokes to erase,
    erased above, erased below); None when the crop is right."""
    from scipy import ndimage
    gray=a;a=gray<150;H,W=a.shape;long=[];light=gray<220  # staff lines are thin grey strokes
    for r in np.flatnonzero(light.mean(1)>=.2):
        if max((len(g) for g in clusters(np.flatnonzero(light[r]),1)),default=0)>=.25*W:long.append(r)
    # staff lines are long lines a space apart, at least three in a run (a staff cut
    # by the edge of the picture shows only some; a short final system counts); a long
    # beam or a hairpin is not one
    centers=[(g[0]+g[-1])/2 for g in clusters(long,1)];staff_c=set()
    faint=np.flatnonzero(light.mean(1)>=.2).tolist();weak=[(g[0]+g[-1])/2 for g in clusters(faint,1)]
    for c in centers:
        run=[c]
        while True:
            nxt=[x for x in centers if abs(x-(run[-1]+d))<=2]
            if not nxt:break
            run.append(nxt[0])
        # a line crowded with noteheads has no long unbroken stretch, but it is still
        # one of the staff's five: without it the staff would seem to end too early
        while len(run)>=3 and len(run)<5:
            dn=[x for x in weak if abs(x-(run[-1]+d))<=2];up=[x for x in weak if abs(x-(run[0]-d))<=2]
            if abs(run[0]-y)<=2:up=[]  # our top line is our staff's first: the ledger lines of the crashes above are no sixth line
            if dn:run.append(dn[0])
            elif up:run.insert(0,up[0])
            else:break
        if len(run)>=3:staff_c.update(run)
    lines=[r for r in faint if any(abs(r-c)<=1.5 for c in staff_c)]
    theirs=np.zeros_like(a);mine=np.zeros_like(a);new_top,new_bottom=top,bottom;change=False;erased=[False,False]
    for edge in ('top','bottom'):
        if edge=='bottom':
            # with no staff in view the check keeps to the row's own reach (a title or
            # a text line further off is no neighbour)
            nb=[l for l in lines if l>y+6*d];lo=int(y+4*d)+2;hi=(int(nb[0])-1) if nb else min(H,y+lower)
        else:
            nb=[l for l in lines if l<y-2*d];hi=int(y)-1;lo=(int(nb[-1])+2) if nb else max(0,y-int(math.ceil(11*d)))
        if hi-lo<2:continue
        lab,objs,keep=gap_keep(a,lo,hi,d,edge,bool(nb))
        if not objs:continue
        ours=[objs[i-1] for i in keep if keep[i]];cut=y+(bottom if edge=='bottom' else top)
        # a kept mark nearer our staff must be in the image; one nearer the neighbour's is
        # in it when it fits, else left to the neighbour's image (which keeps it too)
        mid=lambda sl:(sl[0].start+sl[0].stop)/2
        near_us=lambda sl:(mid(sl)-lo<hi-mid(sl)) if edge=='bottom' else (hi-mid(sl)<mid(sl)-lo)
        must=[sl for sl in ours if near_us(sl) or not nb];opt=[i for i in keep if keep[i] and not (near_us(objs[i-1]) or not nb)]
        if edge=='bottom':
            want=max([sl[0].stop+2 for sl in must]+[sl[0].stop+2 for sl in (objs[i-1] for i in opt) if sl[0].stop+2-y<=lower],default=cut) if ours else lo
            floor_=max([sl[0].stop+2 for sl in must],default=lo)
            while any(objs[i-1][0].start<want<objs[i-1][0].stop for i in opt) and want>floor_:
                want=max(floor_,min(objs[i-1][0].start for i in opt if objs[i-1][0].start<want<objs[i-1][0].stop)-1)  # not through an optional mark, never through one of ours
            if want>H-1 or want-y>lower:want=cut  # no room below: keep the cut, still erase theirs inside it
            cutoff=[i for i in opt if objs[i-1][0].start<want<objs[i-1][0].stop]  # the neighbour shows these
            inside=[i for i in keep if (not keep[i] or i in cutoff) and objs[i-1][0].start<want]
            if want!=cut and (want>cut or any(objs[i-1][0].start<cut for i in keep if not keep[i])) or inside:
                new_bottom=want-y;change=True
        else:
            want=min([sl[0].start-2 for sl in must]+[sl[0].start-2 for sl in (objs[i-1] for i in opt) if anchor+(sl[0].start-2-y)>=0],default=cut) if ours else hi
            ceil_=min([sl[0].start-2 for sl in must],default=hi)
            while any(objs[i-1][0].start<want<objs[i-1][0].stop for i in opt) and want<ceil_:
                want=min(ceil_,max(objs[i-1][0].stop for i in opt if objs[i-1][0].start<want<objs[i-1][0].stop)+1)
            if want<0 or anchor+(want-y)<0:want=cut  # no room above: keep the cut, still erase theirs inside it
            if not nb and want<=cut:
                # the staff above is out of view: what is cut off there is not known to be ours,
                # but small marks whole in view near our staff (an "o", a "3", an accent) are
                # kept (if they are the row above's, both rows show them)
                want=cut
                # (a tempo or style box such as "Shuffle" over the first row is kept the same way)
                marks=[sl for sl in ours if sl[0].start>lo and sl[0].start>=y-8*d and sl[0].stop-sl[0].start<=(3*d if sl[1].stop-sl[1].start>3*d else 2*d)]
                if marks:want=min(cut,min(sl[0].start for sl in marks)-2)
                while want<cut:
                    # what reaches out of view above is cut as before (the edge cleanup drops its tail)
                    cross=[sl for sl in ours if sl[0].start<want<sl[0].stop and sl[0].start>lo]
                    if not cross:break
                    if anchor+(min(sl[0].start for sl in cross)-2-y)<0:want=cut;break
                    want=min(sl[0].start for sl in cross)-2
                if anchor+(want-y)<0:want=cut
            cutoff=[i for i in opt if objs[i-1][0].start<want<objs[i-1][0].stop]
            inside=[i for i in keep if (not keep[i] or i in cutoff) and objs[i-1][0].stop>want]
            if want!=cut and (want<cut or any(objs[i-1][0].stop>cut for i in keep if not keep[i])) or inside:
                new_top=want-y;change=True
        if nb:  # only with the neighbour in view is a stroke known to be ours (to restore it)
            m=np.isin(lab,[i for i in keep if keep[i]]);m[:lo]=False;m[hi:]=False;mine|=m
        if inside:
            m=ndimage.binary_dilation(np.isin(lab,inside),iterations=2);m[:lo]=False;m[hi:]=False
            theirs|=m;erased[edge=='bottom']=True
    if not change:return None
    return new_top,new_bottom,theirs,erased[0],erased[1],mine

HWDECODE=False  # decode frames on the Mac's media engine (saves CPU; pixels differ slightly)
SETTLE=True  # check crops stroke by stroke (switched off only to measure what it changes)
OWNED_NEAREST=False  # review mode: a mark halfway between rows goes to the row below it
def owned_cut(im,left,right,y,d,top,bottom,upper,lower):
    """Crop limits for a drum row whose neighbours leave no blank line between them.
    Strokes between two staves belong to the staff they start nearer to (our stems and
    lower tuplet brackets hang from ours; the next row's "o" marks and crashes stand
    above its staff). Returns (top, bottom, mask of the neighbours' strokes) relative
    to the frame, or None when the neighbouring staff cannot be seen."""
    from scipy import ndimage
    a=np.asarray(im.crop((left,0,right,im.height)).convert('L'))<150;H,W=a.shape
    lines=np.flatnonzero(a.mean(1)>=.6)
    below=[l for l in lines if l>y+6*d];above=[l for l in lines if l<y-2*d]
    new_top,new_bottom=top,bottom;theirs=np.zeros_like(a)
    def attached_side(sl,lo,hi):
        if sl[0].stop-sl[0].start>1.3*d or sl[1].stop-sl[1].start>2*d:return None
        cols=a[:,max(0,sl[1].start-int(d/2)):min(W,sl[1].stop+int(d/2))].any(1);t,b=sl[0].start,sl[0].stop
        up=[r for r in range(lo,t) if cols[r]];down=[r for r in range(b,hi+1) if cols[r]]
        gap_up=t-up[-1] if up else 99*d;gap_down=down[0]-b if down else 99*d
        if gap_down<=2.5*d and gap_down*2<=gap_up:return 'down'
        if gap_up<=2.5*d and gap_up*2<=gap_down:return 'up'
        return None
    def split(lo,hi,ours_near_top):
        # lo/hi: the facing lines of the two staves. A stroke belongs to the staff its
        # nearest end is closer to.
        nonlocal theirs
        if hi-lo<2:return None
        region=np.zeros_like(a);region[lo:hi]=a[lo:hi]
        lab,n=ndimage.label(region,structure=np.ones((3,3)));objs=ndimage.find_objects(lab);owner={}
        # Drum notation fixes some placements: an open hi-hat "o" stands above the staff
        # it belongs to; a tuplet bracket opens towards its notes ("⌊3⌋" hangs under the
        # staff above, "⌐3¬" stands over the staff below). 'up' = the staff above.
        for i,sl in enumerate(objs,1):
            part=lab[sl]==i;h,w=part.shape
            if h<=1.3*d and w<=1.3*d and (ndimage.binary_fill_holes(part)&~part).sum()>=2:owner[i]='down'
            elif w>=d and h<=1.6*d:  # a tuplet bracket, or one half of it beside its number
                bar=int(np.argmax(part.sum(1)));ends=np.concatenate([part[:,:2],part[:,-2:]],1).any(1)
                hooks_up,hooks_down=ends[:bar].sum(),ends[bar+1:].sum()
                if hooks_up>hooks_down+1:owner[i]='up'
                elif hooks_down>hooks_up+1:owner[i]='down'
        for i,sl in enumerate(objs,1):  # a tuplet number follows the bracket around it
            if i in owner:continue
            mid=(sl[0].start+sl[0].stop)/2;level=[(j,o) for j,o in owner.items() if abs(mid-(objs[j-1][0].start+objs[j-1][0].stop)/2)<=1.2*d]
            for j,o in level:
                bj=objs[j-1]
                if bj[1].start<=sl[1].start and sl[1].stop<=bj[1].stop:owner[i]=o;break
            else:
                # or the two halves the number splits it into, both opening the same way
                left=[o for j,o in level if 0<=sl[1].start-objs[j-1][1].stop<=2*d];right=[o for j,o in level if 0<=objs[j-1][1].start-sl[1].stop<=2*d]
                if left and right and set(left)==set(right) and len(set(left))==1:owner[i]=left[0]
        ours=[];decided={}
        for i,sl in enumerate(objs,1):
            t,b=sl[0].start,sl[0].stop
            if i in owner:mine=(owner[i]=='up')==ours_near_top
            else:
                to_ours,to_theirs=((t-lo),(hi-b)) if ours_near_top else ((hi-b),(t-lo))
                if abs(to_ours-to_theirs)>=1.5*d:mine=to_ours<to_theirs
                else:
                    # Halfway between the staves: a small mark (tuplet "3", accent, open
                    # "o", dot) sits right on the beam, stem or head it belongs to.
                    # Erasing a mark of our own would silently lose it: when it is not
                    # clearly nearer one side's strokes, give up and let the checks speak.
                    side=attached_side(sl,lo,hi)
                    # review mode: an unclear mark goes to the staff below it (accents, "o",
                    # tempo and text stand above a staff; below one only brackets, handled above)
                    if side is None and OWNED_NEAREST:side='down'
                    if side is None:return None
                    mine=(side=='up')==ours_near_top
            decided[i]=mine
        # The letters of one word ("splash") go together: a word split between the two
        # rows would leave half of it behind. Mixed words take the side of the whole word.
        small=[i for i,sl in enumerate(objs,1) if sl[0].stop-sl[0].start<=1.6*d and sl[1].stop-sl[1].start<=1.6*d]
        word={i:i for i in small}
        def root(i):
            while word[i]!=i:i=word[i]
            return i
        for i in small:
            for j in small:
                si,sj=objs[i-1],objs[j-1]
                if i<j and min(si[0].stop,sj[0].stop)-max(si[0].start,sj[0].start)>=.5*min(si[0].stop-si[0].start,sj[0].stop-sj[0].start) and max(si[1].start,sj[1].start)-min(si[1].stop,sj[1].stop)<=.5*d:word[root(j)]=root(i)
        groups=collections.defaultdict(list)
        for i in small:groups[root(i)].append(i)
        for members in groups.values():
            if len(members)<3 or len({decided[i] for i in members})==1:continue
            t=min(objs[i-1][0].start for i in members);b=max(objs[i-1][0].stop for i in members)
            to_ours,to_theirs=((t-lo),(hi-b)) if ours_near_top else ((hi-b),(t-lo))
            if abs(to_ours-to_theirs)<1.5*d:return None
            for i in members:decided[i]=to_ours<to_theirs
        for i,sl in enumerate(objs,1):
            if decided[i]:ours.append((sl[0].start,sl[0].stop))
            else:theirs|=ndimage.binary_dilation(lab==i,iterations=2)  # with its grey edge
        return ours
    # The row image holds 8 spaces above the top line and 9 below it: a row whose own
    # strokes need more is left to the ordinary checks rather than squeezed.
    room_top,room_bottom=-int(round(8*d))+2,int(round(19*d))-int(round(8*d))-2  # rows may grow 2 spaces taller
    if bottom is not None and below and below[0]-(y+4*d)<=12*d:
        ours=split(int(y+4*d)+2,int(below[0])-1,True)
        if ours is None:return None
        new_bottom=int(max(b for _,b in ours)+2-y) if ours else bottom
        if new_bottom>min(room_bottom,lower):return None
    if above and y-above[-1]<=12*d:
        ours=split(int(above[-1])+2,int(y)-1,False)
        if ours is None:return None
        new_top=int(min(t for t,_ in ours)-2-y) if ours else top
        if new_top<max(room_top,-upper):return None
    if not theirs.any():return None
    # An edge counts as cleaned when neighbours' strokes were erased there, even if
    # the cut line itself did not move: the raw frame still has them across it.
    erased=np.flatnonzero(theirs.any(1))
    return new_top,new_bottom,theirs,new_top!=top or bool((erased<y).any()),new_bottom!=bottom or bool((erased>y+4*d).any())

def clean_gray(rgb):
    """Grayscale score image without playback highlight or watermark; coloured
    noteheads under the cursor stay dark."""
    v=notation_value(chan_min(rgb)).astype(float)
    return Image.fromarray(np.clip((v-25)*255/200,0,255).astype('uint8'))

def below_staff_cut(clean,anchor,d,extent=None):
    a=np.asarray(clean)<150;cnt=a.sum(1);start=int(round(anchor+(4*d if extent is None else extent)))+2
    blank=next((y for y in range(start,len(cnt)) if cnt[y]==0),None)
    if blank is None or not cnt[blank:].sum():return None
    return blank-anchor

def cut_crosses_glyph(gray,y,d=None):
    """True when ink continues across the cut between source rows y-1 and y.
    With d: at the frame edge the video itself cuts the system, so stems that
    run off the frame (thin vertical strokes) are accepted; anything wider is not."""
    a=np.asarray(gray)<150
    if y<=0 or y>=a.shape[0]:return False
    cross=a[y-1]&a[y]
    if d and (y<=3 or a.shape[0]-y<=3) and cross.sum():
        return any(len(g)>max(3,round(.3*d)) for g in clusters(np.where(cross)[0],1))
    return bool(cross.sum()>=2)

def erase_from_edge(clean,y):
    """White out every connected stroke that touches image row y (the top cut)."""
    from scipy import ndimage
    v=np.asarray(clean).copy();ink=v<200;labels,_=ndimage.label(ink,structure=np.ones((3,3)))
    touching=set(np.unique(labels[y:y+2][ink[y:y+2]]))-{0}
    if touching:v[ndimage.binary_dilation(np.isin(labels,list(touching)),iterations=2)&(v>=150)|np.isin(labels,list(touching))]=255
    return Image.fromarray(v)

def erase_touches_staff(after,before,anchor,d,extent=None):
    """Safety check: erasing must not remove anything from the staff itself."""
    a=np.asarray(after)<150;b=np.asarray(before)<150;lo=int(anchor-.5*d);hi=int(anchor+(4.5*d if extent is None else extent+.5*d))
    return bool((b[lo:hi]&~a[lo:hi]).sum()>0)

def edge_ink(clean,y):
    return bool((np.asarray(clean)[y:y+2]<150).sum()>=2)

def edge_cut(clean,source,ci,si):
    """True when the row image's edge row ci runs through a stroke: ink there that the
    frame (same columns) continues past the cut, in its row si just outside. A mark of
    ours that ends at the edge is whole."""
    c=np.asarray(clean)<150;s=np.asarray(source)<150
    if not(0<=ci<c.shape[0] and 0<=si<s.shape[0]):return edge_ink(clean,max(0,min(ci,c.shape[0]-2)))
    w=min(c.shape[1],s.shape[1]);out=s[si,:w].copy();out[1:]|=s[si,:w-1];out[:-1]|=s[si,1:w]
    return bool((c[ci,:w]&out).sum()>=2)

def frame_gray(job,row):
    im=load_frame(job,row['frame'])
    return clean_gray(np.asarray(im.crop((row['left'],0,row['right'],im.height))))

def barline_width(clean,anchor,d,x):
    a=np.asarray(clean)<150;cov=a[int(anchor)+2:int(anchor+4*d)-1].mean(0);run=0
    # Barlines are found with a lighter threshold, so x can be the anti-aliased
    # column just right of the dark core.
    for _ in range(2):
        if 0<x<len(cov) and cov[x]<.9:x-=1
    while x-run>0 and x-run<len(cov) and cov[x-run]>=.9:run+=1
    return run

def final_barline(clean,anchor,d,x,factor=.35,normal=None):
    """True for a thin+thick final barline ending at x. With `normal` (the
    width of ordinary barlines) the end stroke must be clearly thicker."""
    run=barline_width(clean,anchor,d,x)
    if normal:return run>=max(3,1.8*normal)
    return run>=max(3,factor*d)

def double_barline(clean,anchor,d,x):
    """True for a thin double barline || ending at x: another full-height thin
    stroke just before the last one. Many transcribers end a piece with it."""
    a=np.asarray(clean.convert('L'))<150;top=int(round(anchor))+1;bottom=int(round(anchor+4*d))
    if bottom<=top+2:return False
    full=[c for c in range(max(0,int(x-1.6*d)),min(a.shape[1],int(x)+2)) if a[top:bottom,c].mean()>=.9]
    strokes=clusters(full,1)
    if not (len(strokes)==2 and all(len(g)<=max(2,round(.35*d)) for g in strokes) and 2<=strokes[1][0]-strokes[0][-1]<=.8*d and strokes[1][-1]>=int(x)-1):return False
    # barlines stop at the outer staff lines; a stem standing next to one does not
    above=a[max(0,int(anchor-1.2*d)):max(0,int(anchor-.3*d))];below=a[int(anchor+4.3*d):int(anchor+5.2*d)]
    return not any(part[:,g[0]:g[-1]+1].any() for g in strokes for part in (above,below))

def clef_prefix(clean,anchor,d,staff_start):
    """End of the clef. A fixed width cut printed time signatures in half, so a
    meter change became unreadable; the signature now stays with its measure."""
    fallback=int(round(staff_start+4.3*d))
    a=np.asarray(clean.convert('L'))<150;mask=np.zeros(a.shape[0],bool);mask[int(anchor)+1:int(anchor+4*d)]=True
    for k in range(5):
        y=int(round(anchor+k*d));mask[max(0,y-1):y+2]=False
    cols=a[mask].sum(0);ink=[x for x in range(int(staff_start),min(a.shape[1],int(staff_start+6*d))) if cols[x]>=2]
    if not ink:return fallback
    clef=clusters(ink,max(2,round(.7*d)))[0]
    if clef[-1]-staff_start>3.5*d or clef[-1]-clef[0]<.4*d:return fallback
    after=[x for x in ink if x>clef[-1]]
    gap=(after[0]-clef[-1]) if after else d
    return int(clef[-1]+max(2,min(round(.6*d),gap//2)))

def barlines(im,anchor,d,prefix,staves=None):
    # Guitar Pro barlines have a black core; its playback cursor is a light line
    # (about 185) through the whole system, so systems use a darker threshold.
    a=np.asarray(im)<(150 if staves else 180);h,w=a.shape;top=int(anchor)
    if staves:
        # A barline must cross every staff of the system (staff and tablature);
        # stems, digits and a playback cursor line do not.
        bottom=int(round(anchor+staves[-1][0]+(staves[-1][1]-1)*staves[-1][2]))
        cores=[list(range(int(anchor+o)+2,min(h,int(round(anchor+o+(n-1)*sp))-1))) for o,n,sp in staves]
    else:
        bottom=int(round(anchor+4*d));cores=[list(range(top+2,min(h,bottom-1)))]
    xs=[]
    for x in range(max(prefix+3,1),w-1):
        # The vertical strokes of a stacked 4/4 time signature can cover 90%
        # of the staff height. A barline is continuous (allow one raster gap).
        if any(a[rows,x].mean()<.90 or int((~a[rows,x]).sum())>(3 if not staves and a[rows,x].mean()>=.94 else 1) for rows in cores):continue
        # A scanned print may break a barline for two or three pixels; accept such a
        # column only with clear space beside it inside the staff (a stem has its head
        # or flag there, a time signature its other strokes).
        if not staves and int((~a[cores[0],x]).sum())>1 and not clear_beside(a,x,top,bottom,d):continue
        # Single staff: a stem leaving the staff is not a barline. Guitar Pro prints
        # each measure number right at its barline, and crossing every staff of
        # the system already rules stems out, so the check is skipped there.
        # Only a stroke that runs on past the outer line counts: a tie arching over the
        # barline, a crash head or an "o" beside it is not part of it.
        if not staves and (leaves_staff(a,x,top,bottom,d) or beside_head(a,x,top,bottom,d)):continue
        xs.append(x)
    found=[int(g[-1]) for g in clusters(xs,max(3,round(.7*d)))]
    # No measure is narrower than a few staff spaces. A stroke just after a barline
    # is a mid-row time signature (3/4 after a multirest); at the row end it is the
    # thick half of a final double barline, which belongs to the last measure.
    out=[]
    for i,x in enumerate(found):
        if x-prefix<4.5*d:continue  # a time-signature stroke or start repeat |: right after the clef
        if out and x-out[-1]<2.5*d:
            if i==len(found)-1:out[-1]=x
            continue
        out.append(x)
    return out

def clear_beside(a,x,top,bottom,d):
    """Only staff lines next to column x between the outer lines (within 0.6 space on each side)."""
    h,w=a.shape;sp=(bottom-top)/4;band=np.ones(h,bool);band[:top+2]=False;band[bottom-1:]=False
    for k in range(5):
        y=int(round(top+k*sp));band[max(0,y-2):y+3]=False
    for lo,hi in ((x-int(.6*d),x-2),(x+3,x+int(.6*d)+1)):
        lo,hi=max(0,lo),min(w,hi)
        if hi>lo and a[band][:,lo:hi].mean()>.04:return False
    return True

def leaves_staff(a,x,top,bottom,d):
    """True when the stroke in column x runs on beyond the top or bottom staff line
    (a stem), not when other ink merely touches the line there (a tie, a notehead)."""
    h=a.shape[0];reach=int(round(.5*d))
    def run(ys):
        n=0
        for y in ys:
            if not (0<=y<h) or not a[y,max(0,x-1):x+2].any():break
            n+=1
        return n
    return run(range(top-1,top-1-2*reach,-1))>=reach or run(range(bottom+1,bottom+1+2*reach))>=reach

def beside_head(a,x,top,bottom,d):
    """True when a filled notehead or a beam touches the stroke at the top or bottom
    staff line: a stem running exactly from line to line (a beamed note on the bottom
    line), not a barline, which has only the staff line beside its ends. A beam ending
    a pixel short of a barline does not touch it; a thick final barline has ink beside
    it all the way down, not at one end only."""
    h,wd=a.shape;core=slice(top+2,max(top+3,bottom-1));l,r=x,x
    while l>0 and a[core,l-1].mean()>=.9:l-=1
    while r<wd-1 and a[core,r+1].mean()>=.9:r+=1
    w=int(round(.8*d));mid=int(round(top+2*d))
    for c0,c1,lo,hi in ((l-1,l-2,max(0,l-1-w),l),(r+1,r+2,r+1,min(wd,r+1+w))):
        if c1<0 or c1>=wd or hi<=lo:continue
        if a[max(0,mid-int(.45*d)):mid+int(.45*d)+1,lo:hi].mean()>=.3:continue
        for y in (top,bottom):
            b=slice(max(0,int(y-.45*d)),int(y+.45*d)+1)
            if a[b,c0].mean()>=.4 and a[b,c1].mean()>=.4 and a[b,lo:hi].mean()>=.45:return True
    return False

def close_system(bars,c,meta):
    """Every system ends with a barline where its lines end. A logo or cursor
    over that corner can hide it; the line end itself marks it."""
    end=int(c['staff_right'])-meta['left']-1
    if not bars or end-bars[-1]>2.5*c['space']:return bars+[end]
    return bars

def multirest_segments(im,anchor,d,prefix,bars):
    """Return segment indexes holding a multi-measure rest: a thick bar on the
    middle staff line in an otherwise empty measure."""
    a=np.asarray(im)<120;h,w=a.shape;found=[];left=prefix
    lines=[int(round(anchor+k*d)) for k in range(5)]
    for i,b in enumerate(bars):
        x0=int(left+.8*d);x1=int(b-.8*d);left=b
        if x1-x0<5*d:continue
        y0=int(anchor+.5*d);y1=int(anchor+3.5*d);band=a[y0:y1,x0:x1].mean(1)
        runs=clusters([y for y,v in enumerate(band) if v>.6],1)
        thick=[r for r in runs if len(r)>=max(3,round(.35*d))]
        if not thick:continue
        bar=max(thick,key=len);centre=y0+(bar[0]+bar[-1])/2
        if abs(centre-(anchor+2*d))>.8*d:continue
        # Only the bar's own span is checked for emptiness: in the first bar of a piece
        # the time signature stands before it, inside the same segment.
        cols=a[y0+bar[0]:y0+bar[-1]+1,x0:x1].mean(0)>.8
        spans=clusters(list(np.flatnonzero(cols)),2)
        if spans:
            longest=max(spans,key=len)
            if len(longest)>=3*d:x0,x1=x0+int(longest[0]+.3*d),x0+int(longest[-1]-.3*d)
        mask=np.ones(h,bool)
        for y in lines:mask[max(0,y-1):y+2]=False
        mask[y0+bar[0]-2:y0+bar[-1]+3]=False
        inner=a[int(anchor-.2*d):int(anchor+4.2*d),x0:x1][mask[int(anchor-.2*d):int(anchor+4.2*d)]]
        if inner.size and inner.mean()<.02:found.append(i)
    return found

def segment_bounds(row):
    left=row['prefix'];out=[]
    for b in row['bars']:out.append((left,b));left=b
    return out

def repeat_dots(im,anchor,d,x0,x1):
    """The two dots of a repeat sign in this column range: small round blobs in the
    2nd and 3rd staff spaces, one above the other."""
    from scipy import ndimage
    x0=max(0,int(x0));x1=min(im.width,int(x1));top=int(anchor-.5*d)
    if x1-x0<2:return False
    a=np.asarray(im.crop((x0,top,x1,int(anchor+4.5*d))))<128
    # A dot sits mid-space touching nothing; rests, multirest ends and noteheads
    # reach a staff line and join its (large) component.
    lab,_=ndimage.label(a);upper=[];lower=[]
    for sl in ndimage.find_objects(lab):
        h=sl[0].stop-sl[0].start;w=sl[1].stop-sl[1].start
        if not (.25*d<=h<=.8*d and .25*d<=w<=.8*d):continue  # noteheads, stems, rests and digits are larger
        y=((sl[0].start+sl[0].stop)/2+top-anchor)/d;x=(sl[1].start+sl[1].stop)/2
        if 1.2<=y<=1.8:upper.append(x)
        elif 2.2<=y<=2.8:lower.append(x)
    return any(abs(u-l)<=.4*d for u in upper for l in lower)

def find_repeats(im,row):
    """Measures (indexes in the row) that open |: or close :| a repeat."""
    d=row['space'];a=row['anchor'];bars=row['bars'];starts=[];ends=[]
    if bars and repeat_dots(im,a,d,row['prefix'],min(row['prefix']+7*d,bars[0]-d)):starts.append(0)
    for k,x in enumerate(bars):
        if repeat_dots(im,a,d,x-3*d,x-.3*d):ends.append(k)
        if k+1<len(bars) and repeat_dots(im,a,d,x+.3*d,min(x+3*d,bars[k+1]-d)):starts.append(k+1)
    return dict(start=starts,end=ends)

def mark_repeats(job,rows):
    for r in rows:
        if 'repeats' not in r and (Path(job)/'rows'/f"{r['id']}.png").exists():r['repeats']=find_repeats(Image.open(Path(job)/'rows'/f"{r['id']}.png").convert('L'),r)

def rest_choices(rest):
    """Counts a multirest may carry: what was read in any frame, with 6 and 9
    swapped (Vision confuses the bold digit upside down); empty when nothing was read."""
    texts=[str(rest['count'])] if rest.get('count') else list(rest.get('ocr_text') or [])
    out=set()
    for t in texts:
        t=t.replace('L','7')  # Vision reads the bold 7 as L
        for v in (t,t.translate(str.maketrans('69','96'))):
            if v.isdigit() and 2<=int(v)<=999:out.add(int(v))
    return sorted(out)

def other_rest_reading(row,exists):
    """The one other reading of a row's multirest counts after which a row with the
    following number exists; None when there is none or more than one."""
    import itertools
    rests=row.get('rests') or [];choices=[rest_choices(x) for x in rests]
    if not rests or not all(choices):return None
    current=[x.get('count') for x in rests];found=[]
    for combo in itertools.product(*choices):
        if list(combo)==current:continue
        for x,v in zip(rests,combo):x['count']=v
        if exists(row['start']+sum(row_spans(row))):found.append(list(combo))
        for x,v in zip(rests,current):x['count']=v
    return found[0] if len(found)==1 else None

def same_music(job,a,b):
    """Two row pictures of the same system (one read under a misread number)."""
    try:x,y=[np.asarray(Image.open(Path(job)/'rows'/f"{r['id']}.png").convert('L').resize((400,60)))<150 for r in (a,b)]
    except OSError:return False
    return (x&y).sum()/max(1,(x|y).sum())>=.6

def settle_numbers_by_time(rows,job=None):
    """A row read under a confusable number (66 as 99, 48 as 49) sits in the video
    between the rows its true number belongs between. When the rows just before and
    just after it in time both agree with one plausible reading, that reading is taken."""
    if len(rows)<3 or not all('first_seen' in r for r in rows):return
    by_time=sorted(rows,key=lambda r:(r['first_seen'],r.get('y',0)))
    for k in range(1,len(by_time)):
        r=by_time[k];p=by_time[k-1];n=by_time[k+1] if k+1<len(by_time) else None
        want=p['start']+sum(row_spans(p))
        if r['start']==want:continue  # it follows the row before it: a real row, kept
        # only where the video order is clear (rows of one page appear together), and
        # only for a number that follows no row at all
        if not (p['first_seen']<r['first_seen'] and (n is None or r['first_seen']<n['first_seen'])):continue
        if any(o is not r and o['start']+sum(row_spans(o))==r['start'] and o['first_seen']<=r['first_seen'] for o in rows):continue
        # the same system read twice: one copy under a confusable number (66 / 99)
        near=[o for o in rows if o is not r and abs(o['first_seen']-r['first_seen'])<=15]
        twin=next((o for o in near if o['start']!=r['start'] and plausible_misread(r['start'],o['start']) and len(o['bars'])==len(r['bars'])),None)
        if twin is not None and job is not None and same_music(job,r,twin):
            rows.remove(r);return settle_numbers_by_time(rows,job)
        if not plausible_misread(r['start'],want):continue
        if any(o is not r and o['start']==want for o in rows):continue
        if n is not None and n['start']!=want+sum(row_spans(r)):continue
        r.setdefault('ocr_start',r['start']);r.setdefault('issues',[]).append(f'小节编号识别为 {r["start"]}，按前后连续性改为 {want}，请对照原图核对')
        r['start']=want
    rows.sort(key=lambda r:r['start'])

def settle_missing_bars(job,rows):
    """A row one measure short of a next number that the row after confirms, with a stretch
    too wide for one measure: the video draws no barline there, or something covers it. The
    measures are counted with a cut in the blank nearest the stretch's middle (the row keeps
    the video's picture), or at the staff's end when the last measure lost its barline."""
    from scipy import ndimage
    for i,r in enumerate(rows[:-1]):
        if r.get('rests') or r.get('extent') is not None or len(r['bars'])<2:continue
        nxt=rows[i+1]
        if nxt['start']-r['start']-sum(row_spans(r))!=1:continue
        if i+2<len(rows) and nxt['start']+sum(row_spans(nxt))!=rows[i+2]['start']:continue
        im=np.asarray(Image.open(Path(job)/'rows'/f"{r['id']}.png").convert('L'));d=r['space'];a=r['anchor'];w=im.shape[1]
        lines=(im[int(a):int(a+4*d)+1]<170).mean(1)
        ends=np.where((im[int(a):int(a+4*d)+1]<170).sum(0)>=4)[0];staff_end=int(ends[-1]) if len(ends) else w-1
        edges=[r['prefix']]+r['bars'];seg=[(b-a_) for a_,b in zip(edges,edges[1:])];usual=float(np.median(seg))
        if staff_end-r['bars'][-1]>=.5*usual:
            r['bars']=r['bars']+[staff_end];r.setdefault('issues',[]).append('这一行少一条小节线（被遮挡），按前后连续性改为补在谱表末尾');continue
        k=int(np.argmax(seg))
        if seg[k]<1.6*sorted(seg)[len(seg)//2 if len(seg)>2 else 0]:continue
        lo,hi=edges[k],edges[k+1];ink=im<150;band=ink[max(0,int(a-4*d)):int(a+8*d)].copy()
        for y in range(5):band[int(round(4*d+y*d))-1:int(round(4*d+y*d))+2]=False
        free=~band.any(0);xs=[x for x in range(int(lo+.3*(hi-lo)),int(hi-.3*(hi-lo))) if free[x]]
        if not xs:continue
        runs=np.split(np.array(xs),np.where(np.diff(xs)>1)[0]+1);best=min(runs,key=lambda q:abs(q.mean()-(lo+hi)/2)-2*len(q));x=int(best.mean())
        r['bars']=sorted(r['bars']+[x]);r.setdefault('issues',[]).append('这一行少一条小节线（视频没画），按前后连续性改为按空白处计数')

def settle_rest_counts(rows):
    """Multirest counts that disagree with the numbering are settled by it: the
    next row's number (itself confirmed by the row after) leaves one way to read
    the counts — a 6 taken for a 9, one of two readings, or one count left unread."""
    import itertools
    for i,r in enumerate(rows[:-1]):
        rests=r.get('rests') or []
        if not rests or (r.get('repeats') or {}).get('end'):continue
        nxt=rows[i+1]
        if r['start']+sum(row_spans(r))==nxt['start']:continue
        if i+2<len(rows) and nxt['start']+sum(row_spans(nxt))!=rows[i+2]['start']:continue  # the next number is unconfirmed
        bounds=segment_bounds(r);held=[k for k,(lo,hi) in enumerate(bounds) if any(lo<x['x']<=hi for x in rests)]
        if len(held)!=len(rests):continue
        need=nxt['start']-r['start']-(len(r['bars'])-len(rests))
        choices=[rest_choices(x) for x in rests];free=[k for k,c in enumerate(choices) if not c]
        if len(free)>1:continue
        found=[]
        for combo in itertools.product(*[c or [None] for c in choices]):
            known=sum(v for v in combo if v);left=need-known
            if free and 2<=left<=999:found.append([v if v else left for v in combo])
            elif not free and left==0:found.append(list(combo))
        # two counts swapped (9, 6 or 6, 9) give the same sum: the row's numbers hold either way
        if len(found)!=1 and not(len(found)==2 and sorted(found[0])==sorted(found[1])):continue
        for x,v in zip(rests,found[0]):
            if x.get('count')!=v:x.update(count=v,source='numbering');r.setdefault('issues',[]).append(f'多小节休止数按下一行编号推断为 {v}')

def row_spans(row):
    """Measures represented by each segment. Unknown multirest counts stay 1 so
    continuity checks flag them instead of guessing."""
    spans=[1]*len(row['bars'])
    for rest in row.get('rests') or []:
        for i,(lo,hi) in enumerate(segment_bounds(row)):
            if lo<rest['x']<=hi and rest.get('count'):spans[i]=int(rest['count'])
    return spans

def untile(text):
    """The glyphs of a label tiled three times ("888", "14 14 14") back to one copy."""
    parts=str(text).split()
    if len(parts)==3 and len(set(parts))==1:return parts[0]
    flat=''.join(parts);n=len(flat)//3
    return flat[:n] if n and flat==flat[:n]*3 else ''

TILE_VARIANTS=((4,30),(3,20),(5,40))  # (scale, padding): Vision reads some sizes and not others

def tile_label(label,scale=4,pad=30):
    """Vision often skips a lone small number on blank paper; the same glyphs
    cropped tight from the frame and tiled three times read as a word."""
    g=label.convert('L');a=np.asarray(g)<155
    lines=clusters(np.where(a.any(1))[0],1)
    if not lines:return None
    # The number is the line of text nearest the staff; a section mark ("Intro") sits above it.
    y0,y1=lines[-1][0],lines[-1][-1];xs=np.where(a[y0:y1+1].any(0))[0]
    tight=g.crop((max(0,int(xs.min())-1),max(0,int(y0)-1),int(xs.max())+2,int(y1)+2))
    big=tight.resize((tight.width*scale,tight.height*scale),Image.Resampling.LANCZOS)
    gap=int(big.width*.8)+10;tile=Image.new('L',(big.width*3+gap*2,big.height),255)
    for n in range(3):tile.paste(big,(n*(big.width+gap),0))
    return ImageOps.expand(tile,pad,fill=255)

@functools.lru_cache(maxsize=1)
def digit_templates():
    """0-9 in a few bold serif faces like the ones scores print multirest counts in."""
    out=[];F='/System/Library/Fonts/Supplemental/'
    for path,index in ((F+'Times New Roman Bold.ttf',0),(F+'Georgia Bold.ttf',0),(F+'Bodoni 72.ttc',1),(F+'Baskerville.ttc',0)):
        try:font=ImageFont.truetype(path,80,index=index)
        except OSError:continue
        for digit in '0123456789':
            im=Image.new('L',(120,120),255);ImageDraw.Draw(im).text((20,10),digit,fill=0,font=font);g=glyphs(im)
            if len(g)==1:out.append((digit,g[0]))
    return out

def loop_digit(g):
    """6, 9 or 0 by the enclosed hole: low in a 6, high in a 9, tall in a 0. Bold
    serif 9s end in a ball that the stroke count of six_or_nine takes for a loop."""
    from scipy import ndimage
    b=np.asarray(g)>.5;hole=ndimage.binary_fill_holes(b)&~b
    if hole.sum()<2:return None
    ys=np.where(hole.any(1))[0];h=b.shape[0];top,bottom=ys.min()/h,(ys.max()+1)/h
    if bottom-top>.5:return '0'
    centre=(top+bottom)/2
    return '6' if centre>.55 else '9' if centre<.45 else None

def template_digits(label):
    """A number read by matching each glyph to the digit templates; 6, 9 and 0 are
    told apart by where the loop is. A candidate only: Vision readings come first."""
    text=''
    for g in glyphs(label):
        if not digit_templates():return ''
        digit=min(digit_templates(),key=lambda t:float(np.abs(t[1]-g).mean()))[0]
        if digit in '069':digit=loop_digit(g) or six_or_nine(g) or digit
        text+=digit
    return text

def read_rest_counts(job,row,clean,segments):
    """Read the printed count above each multirest with local Vision OCR."""
    folder=job/'rest_labels'/row['id']
    if folder.exists():shutil.rmtree(folder)
    folder.mkdir(parents=True);d=row['space'];a=row['anchor'];bounds=segment_bounds(row);rests=[]
    for i in segments:
        lo,hi=bounds[i];crop=clean.convert('L').crop((int(lo+.5*d),max(0,int(a-4.5*d)),int(hi-.5*d),int(a-.2*d)))
        rests.append(dict(x=int((lo+hi)/2),count=None,source='ocr'))
        ink=np.asarray(crop)<160
        if not ink.any():continue
        # The count is the text line nearest the staff, centred over the bar; a tempo
        # mark or a text box above it must not join the reading ("16" + "♩=185").
        line=clusters(np.flatnonzero(ink.any(1)),max(1,int(.3*d)))[-1]
        band=ink[line[0]:line[-1]+1];cols=clusters(np.flatnonzero(band.any(0)),max(2,int(.6*d)))
        mid=crop.width/2;word=min(cols,key=lambda g:abs((g[0]+g[-1])/2-mid))
        tight=crop.crop((word[0],line[0],word[-1]+1,line[-1]+1))
        # Vision often skips a lone digit (a bold "8" is never read alone). Read a
        # tight padded crop, and the same glyphs tiled three times ("888") which
        # Vision reads as a word; every reading must agree.
        for k,(scale,pad) in enumerate([(3,20),(4,60)]):
            big=tight.resize((tight.width*scale,tight.height*scale),Image.Resampling.LANCZOS)
            ImageOps.expand(big,pad,fill=255).save(folder/f'{i:02d}_{k}.png')
            gap=int(big.width*.6);tile=Image.new('L',(big.width*3+gap*2,big.height),255)
            for n in range(3):tile.paste(big,(n*(big.width+gap),0))
            ImageOps.expand(tile,40,fill=255).save(folder/f'{i:02d}_t{k}.png')
    if not segments:return []
    target=folder/'ocr.json'
    try:run(['/usr/bin/osascript','-l','JavaScript',str(ROOT/'ocr.js'),str(folder),str(target)],60);ocr=read_json(target)
    except (ScoreError,ValueError,OSError):ocr={}
    for i,rest in zip(segments,rests):
        reads={re.sub(r'\s','',str(ocr.get(f'{i:02d}_{k}',''))) for k in range(2)}|{untile(ocr.get(f'{i:02d}_t{k}','')) for k in range(2)}
        reads-={''}
        if len(reads)==1 and next(iter(reads)).isdigit() and 2<=int(next(iter(reads)))<=999:rest['count']=int(next(iter(reads)))
        else:
            # Unread or disagreeing: the template reading joins as one more candidate,
            # which the numbering must confirm (settle_rest_counts).
            label=folder/f'{i:02d}_0.png';guess=template_digits(Image.open(label)) if label.exists() else ''
            if reads or guess:rest['ocr_text']=sorted(reads|({guess} if guess else set()))
    return rests

def detect_video(job,source,progress,instrument='drums',step=3,edges=False):
    info=run([FFMPEG,'-hide_banner','-i',str(source),'-f','null','-t','0','-'],60)
    # ffmpeg reports metadata on stderr, so decode a sampled sequence directly.
    frames=job/'frames';frames.mkdir(exist_ok=True)
    progress(15,'抽取视频中的谱面')
    run([FFMPEG,'-v','error',*(['-hwaccel','videotoolbox'] if HWDECODE else []),'-i',str(source),'-vf',f"fps=1/{step},scale='min(1920,iw)':-2",'-frames:v','2400','-compression_level','1',str(frames/'frame_%05d.png'),'-y'],240*max(1,3//step))  # same pixels, light compression
    candidates=find_candidates(job,progress,instrument,step,edges)
    progress(45,'使用 Mac 本地文字识别读取小节编号')
    return rows_from_candidates(job,candidates,progress)

def find_candidates(job,progress,instrument='drums',step=3,edges=False):
    files=sorted((job/'frames').glob('frame_*.png'));labels=job/'labels'
    if labels.exists():shutil.rmtree(labels)
    labels.mkdir()
    def one(item):
        i,f=item;im=load_frame(job,f.name);h=im.height;found=[]
        if instrument=='drums':
            for s in detect_staves(im):
                # A scrolling score can show a system right at the top or bottom edge;
                # notes cut by the edge are caught by the crop checks in auto_verify.
                # A page that jumps can show a row only at the bottom edge, its stems cut:
                # on a closer look (edges) it is kept while its five lines are whole (the
                # crop checks accept a cut stem); it never replaces a row seen whole.
                if s['y']<2*s['space'] or s['y']+(4.15 if edges else 6)*s['space']>=h:continue
                c=dict(s,id=f'{f.stem}_{s["y"]}',frame=f.name,frame_index=i,time=step/2+i*step,at_edge=s['y']+6*s['space']>=h)
                save_label(job,im,c);found.append(c)
        else:
            for s in detect_systems(im,instrument):
                # Guitar Pro pages start a system just under the frame edge; its
                # number needs only about one staff space above the top line.
                if s['y']<s['space'] or s['y']+s['extent']+3*s['space']>=h:continue
                c=dict(s,id=f'{f.stem}_{s["staff_left"]}_{s["y"]}',frame=f.name,frame_index=i,time=step/2+i*step,instrument=instrument)
                tab_label(im,c).save(labels/(c['id']+'.png'));found.append(c)
        return found
    candidates=[];batch=max(WORKERS*4,16)
    for start in range(0,len(files),batch):
        progress(20+int(22*start/max(len(files),1)),f'定位谱行 {start+1}/{len(files)}')
        for found in parallel(one,list(enumerate(files))[start:start+batch]):candidates+=found
    if instrument!='drums' and candidates:
        # Every system of one video has the same layout. Partial detections
        # (a staff line hidden by the cursor, a staff cut by the frame edge)
        # differ from it and are dropped.
        sig=lambda c:tuple(n for _,n,_ in c['staves'])
        common=collections.Counter(sig(c) for c in candidates).most_common(1)[0][0]
        same=[c for c in candidates if sig(c)==common]
        ref=[float(np.median([c['staves'][k][2] for c in same])) for k in range(len(common))]
        offs=[float(np.median([c['staves'][k][0] for c in same])) for k in range(len(common))]
        extent=int(round(float(np.median([c['extent'] for c in same]))))
        kept=[]
        for c in candidates:
            if sig(c)==common:
                if all(abs(st[2]-r)<=.1*r for st,r in zip(c['staves'],ref)):kept.append(c)
                continue
            # One line of a staff missed (a triplet bracket or slide on it):
            # same staves, same spacing, a line short. Restore it from the layout.
            if len(c['staves'])!=len(common) or any(n>cn or n<cn-1 or abs(sp-r)>.1*r for (_,n,sp),cn,r in zip(c['staves'],common,ref)):continue
            # The gap between staves varies with content (triplet brackets push them
            # apart), so the missing line is found in the image: above or below.
            v=chan_min(load_frame(job,c['frame']));H=v.shape[0]
            x0,x1=int(c['staff_left']),int(c['staff_right'])
            def trace(y):
                y=int(round(y))
                return float((v[max(0,y-1):min(H,y+2),x0:x1].min(0)<215).mean()) if 0<=y<H else 0.
            tops=[c['y']+o for o,_,_ in c['staves']];fixed=list(tops);ok=True
            for k,((_,n,sp),cn) in enumerate(zip(c['staves'],common)):
                if n<cn:
                    below,above=trace(tops[k]+n*sp),trace(tops[k]-sp)
                    if max(below,above)<.3:ok=False
                    fixed[k]=tops[k] if below>=above else tops[k]-sp
            if not ok:continue
            y=int(round(fixed[0]));last=len(common)-1
            c.update(y=y,extent=int(round(fixed[last]+(common[last]-1)*c['staves'][last][2]-y)),staves=[[int(round(fixed[k]-y)),common[k],c['staves'][k][2]] for k in range(len(common))],repaired=True)
            c['id']=f"{c['frame'][:-4]}_{c['staff_left']}_{y}";kept.append(c)
        candidates=kept
    if not candidates:
        if instrument=='drums':raise ScoreError('未找到完整的五线谱行。请使用谱面更清晰、占画面更大的视频。')
        kind='六线谱' if instrument=='guitar' else '四线谱'
        raise ScoreError(f'没有找到{INSTRUMENTS[instrument]}{kind}的整页谱面。请确认乐器选得对；目前支持翻页式动态谱（Guitar Pro、MuseScore 页面），不支持底部横向滚动的单行谱。')
    return candidates

def label_box(im,c):
    d=c['space'];y=c['y'];x=c['staff_left']
    # Down to just above the top staff line: some engravers set the number close to it.
    return (max(0,int(x-1.7*d)),max(0,int(y-4.6*d)),min(im.width,int(x+4.1*d)),int(y-.55*d))

def blank_boxes(label):
    """White out boxed text beside a measure number ("X4", "A1", "间奏"): OCR reads
    it together with the number (5 + X4 -> 7, 6 + A1 -> 19)."""
    from scipy import ndimage
    g=label.convert('L');a=np.asarray(g)<180;h=a.shape[0];out=np.asarray(g).copy()  # 180: light rounded corners
    lab,_=ndimage.label(a)
    for sl in ndimage.find_objects(lab):
        bh,bw=sl[0].stop-sl[0].start,sl[1].stop-sl[1].start
        if bh<.35*h or bw<.5*bh:continue
        part=a[sl];border=(part[0].mean()+part[-1].mean()+part[:,0].mean()+part[:,-1].mean())/4
        if border>=.6 and part.mean()<.5:out[sl]=255  # a frame: dark edges, light inside
    return Image.fromarray(out)

def row_head(target,pre,anchor,d):
    """What stands above the staff at the start of a row (left of its first measure) in
    the video: a repeat count "X3", a rehearsal box, text. The video's own measure number
    (just above the staff, outside any box) is taken out: the score prints its own.
    Returns (image, whether anything is left)."""
    from scipy import ndimage
    if pre<=0:return Image.new('L',(1,max(1,anchor-round(.5*d))),255),False
    top=np.asarray(target.crop((0,0,pre,anchor-round(.5*d)))).copy();a=top<180
    lab,_=ndimage.label(a,structure=np.ones((3,3)));objs=ndimage.find_objects(lab);framed=np.zeros_like(a);zone=anchor-round(4.6*d)
    # frames are looked for past the prefix too (a box over the opening barline is cut
    # there) and in lighter ink with small breaks closed: a thin video frame is faint and
    # broken, and the "X" of its "X3" must not be taken for the number
    wide=np.asarray(target.crop((0,0,min(target.width,pre+round(6*d)),anchor-round(.5*d))))
    fl,_=ndimage.label(ndimage.binary_closing(wide<215,np.ones((3,3))),structure=np.ones((3,3)))
    for parts,lab_ in ((objs,lab),(ndimage.find_objects(fl),fl)):
        for k,sl in enumerate(parts,1):
            part=lab_[sl]==k;bh,bw=part.shape
            if sl[1].start<pre and bh>=.9*d and bw>=.9*d and (part[0].mean()+part[-1].mean()+part[:,0].mean()+part[:,-1].mean())/4>=.6 and part.mean()<.5:framed[sl[0],sl[1].start:min(pre,sl[1].stop)]=True
    gone=np.zeros_like(a)
    for i,sl in enumerate(objs,1):
        # a mark running on past the prefix into the first measure (a repeat box "X3" over
        # the opening barline) is not the video's measure number
        if sl[0].start>=zone and not framed[sl].all() and sl[1].stop<a.shape[1]-1:gone[sl]|=lab[sl]==i
    top[ndimage.binary_dilation(gone,iterations=2)&~framed]=255  # with its light anti-aliased edge
    return Image.fromarray(top),bool((top<180).any())

def save_label(job,im,c):
    blank_boxes(im.crop(label_box(im,c)).resize((212,132))).save(job/'labels'/(c['id']+'.png'))

def ocr_folder_parallel(folder,names,target):
    """Run local Vision OCR once per distinct image, split across processes."""
    by_hash=collections.defaultdict(list)
    for n in names:by_hash[hashlib.sha1((folder/(n+'.png')).read_bytes()).hexdigest()].append(n)
    unique=[v[0] for v in by_hash.values()];work=folder.parent/(folder.name+'_ocr')
    if work.exists():shutil.rmtree(work)
    chunks=[unique[k::WORKERS] for k in range(WORKERS) if unique[k::WORKERS]];procs=[]
    for k,chunk in enumerate(chunks):
        sub=work/f'c{k}';sub.mkdir(parents=True)
        for n in chunk:os.link(folder/(n+'.png'),sub/(n+'.png'))
        procs.append((subprocess.Popen(['/usr/bin/osascript','-l','JavaScript',str(ROOT/'ocr.js'),str(sub),str(sub/'out.json')],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE),sub))
    result={}
    for proc,sub in procs:
        try:proc.wait(timeout=240)
        except subprocess.TimeoutExpired:proc.kill()
        if (sub/'out.json').exists():result.update(read_json(sub/'out.json'))
    shutil.rmtree(work,ignore_errors=True)
    out={n:result.get(v[0],'') for v in by_hash.values() for n in v}
    save_json(target,out);return out

REVIEW_KEYS=['start','frame','y','top','bottom','left','right','prefix','bars']
def redetect(job,old_rows,progress,instrument='drums'):
    """Rebuild rows from frames already on disk with the current rules. A
    confirmed row keeps its mark only if the rebuilt row is the identical crop."""
    if not sorted((job/'frames').glob('frame_*.png')):raise ScoreError('这个任务没有保存视频画面，请重新导入视频。')
    names=['rows','context','rest_labels','labels','labels_tiled','labels_conflict','candidates.json','numbering.json','ocr.json','ocr_tiled.json','ocr_conflict.json'];backup=job/'.before-redetect'
    if backup.exists():shutil.rmtree(backup)
    backup.mkdir()
    for name in names:
        if (job/name).exists():shutil.move(str(job/name),str(backup/name))
    try:
        candidates=find_candidates(job,progress,instrument);progress(45,'使用 Mac 本地文字识别读取小节编号')
        rows=rows_from_candidates(job,candidates,progress)
    except BaseException:
        for name in names:
            if (job/name).exists():shutil.rmtree(job/name) if (job/name).is_dir() else (job/name).unlink()
            if (backup/name).exists():shutil.move(str(backup/name),str(job/name))
        raise
    confirmed=[r for r in old_rows if r.get('reviewed')];kept=0
    for r in rows:
        same=next((o for o in confirmed if all(o.get(k)==r.get(k) for k in REVIEW_KEYS) and row_spans(o)==row_spans(r) and not r['issues']),None)
        if same is not None:r['reviewed']=True;kept+=1
    return rows,kept

def _thumb(clean,meta,d):
    a=meta['anchor'];im=clean.convert('L').crop((int(meta['prefix']),int(a-3*d),clean.width,int(a+7*d))).resize((400,40),Image.Resampling.BOX)
    return (np.asarray(im)<200).astype(float)

def _distance(x,y):return float(np.abs(x-y).mean())/max(1e-6,(x.mean()+y.mean())/2)

def build_row(job,rowid,number,cands):
    """Pick the clearest frame of one physical row. Frames that disagree with the
    group's consensus image (page-turn blends, another row with a misread number)
    are only used when nothing better exists."""
    choices=[]
    for c in sorted(cands,key=lambda c:c['frame_index']):
        try:clean,raw,meta=row_material(job,c)
        except ScoreError:
            if len(cands)>1:continue  # this frame cuts the system; others may not
            raise
        choices.append([c,clean,raw,meta,_thumb(clean,meta,c['space'])])
    if not choices:raise ScoreError('谱行位于画面边缘，无法保留完整符号。')
    if len(choices)>=3:
        total=[sum(_distance(x[4],y[4]) for y in choices) for x in choices];medoid=choices[int(np.argmin(total))][4]
        far=[_distance(x[4],medoid) for x in choices];limit=max(.5,2.5*float(np.median(far)))
    else:far=[0]*len(choices);limit=1
    agree={};extra={}
    if choices[0][3].get('staves'):
        # A page does not move: the true barlines are the same in every frame.
        # Frames where a title overlay or logo hides one are not used. Highlight is ranked relative to the
        # group because a cream page background is itself slightly tinted.
        counts=collections.Counter()
        for x in choices:
            c,clean,raw,meta,_=x;x.append(len(close_system(barlines(clean,meta['anchor'],c['space'],meta['prefix'],meta['staves']),c,meta)));counts[x[-1]]+=1
        # Overlays hide barlines but never add one (the cursor line is too light
        # to count), so the highest count that two frames agree on is the truth.
        agreed=[n for n in counts if counts[n]>=2]
        best=max(agreed) if agreed else max(counts);low=min(x[3]['blue_pixels'] for x in choices)
        for x in choices:agree[id(x[0])]=x[5]==best;extra[id(x[0])]=x[3]['blue_pixels']-low>max(2000,20*x[0]['space']**2)
    elif len(choices)>=2:
        # a logo over the row's end hides the staff there: such a frame is not used, and the
        # whole ones set the picture even when most frames show the row under the logo
        whole=max(x[1].width for x in choices);good=[x for x in choices if x[1].width>=whole-2*x[0]['space']]
        for x in choices:agree[id(x[0])]=any(x is g for g in good)
        if len(good)>=3 and len(good)<len(choices):
            medoid=good[int(np.argmin([sum(_distance(x[4],y[4]) for y in good) for x in good]))][4]
            far=[_distance(x[4],medoid) for x in choices];limit=max(.5,2.5*float(np.median([_distance(x[4],medoid) for x in good])))
    def key(item):
        (c,clean,raw,meta,_,*rest),dist=item
        if meta.get('staves'):
            return (dist>limit,not agree[id(c)],len(meta['issues']),extra[id(c)],abs(c['y']/load_frame(job,c['frame']).height-.48),-c['ocr_confidence'])
        return (dist>limit,not agree.get(id(c),True),len(meta['issues']),meta['blue_pixels']>150,meta.get('red_pixels',0)>20,abs(c['y']/load_frame(job,c['frame']).height-.48),-c['ocr_confidence'])
    (c,clean,raw,meta,_,*_rest),_=min(zip(choices,far),key=key)
    clean.save(job/'rows'/f'{rowid}.png');raw.save(job/'context'/f'{rowid}.png')
    bounds=barlines(clean,meta['anchor'],c['space'],meta['prefix'],meta.get('staves'))
    if meta.get('staves'):bounds=close_system(bounds,c,meta)
    row=dict(meta,id=rowid,start=number,space=c['space'],frame=c['frame'],time=c['time'],y=c['y'],bars=bounds,reviewed=False,first_seen=min(p['time'] for p in cands),last_seen=max(p['time'] for p in cands),
             outlier_frames=[x[0]['id'] for x,dist in zip(choices,far) if dist>limit],
             alternatives=[dict(id=p['id'],frame=p['frame'],y=p['y'],space=p['space'],staff_left=p['staff_left'],staff_right=p['staff_right'],time=p['time'],ocr_confidence=p['ocr_confidence'],**{k:p[k] for k in ('extent','staves','instrument') if k in p}) for p in sorted(cands,key=lambda p:abs(p['time']-c['time']))[:16]])
    row['rests']=[] if meta.get('staves') else read_rest_counts(job,row,clean,multirest_segments(clean,meta['anchor'],c['space'],meta['prefix'],bounds))
    return row

CONFUSABLE={frozenset(p) for p in ['69','68','38','56','08','17','35','89']}
def upside_down(text):
    """A number as read rotated half a turn ('' when a digit has no rotated form)."""
    turn={'0':'0','1':'1','6':'9','8':'8','9':'6'}
    return ''.join(turn[c] for c in reversed(text)) if text and all(c in turn for c in text) else ''

def plausible_misread(read,expected):
    """True when a printed number `expected` could have been OCR-read as `read`."""
    a,b=str(read),str(expected)
    if a==b:return False
    if upside_down(a)==b:return True  # read rotated half a turn: 119 -> 611, 109 -> 601
    if len(a)==len(b):
        diff=[frozenset((x,y)) for x,y in zip(a,b) if x!=y]
        return all(d in CONFUSABLE for d in diff)
    longer,shorter=(a,b) if len(a)>len(b) else (b,a)
    # Split glyphs add a "0" or repeat a neighbouring digit (70 -> 700, 301 -> 3001);
    # a stray "1" after the number is common on the last page (61 -> 611).
    if longer==shorter+'1':return True
    return len(longer)==len(shorter)+1 and any(longer[:i]+longer[i+1:]==shorter and (longer[i]=='0' or longer[i] in longer[max(0,i-1):i]+longer[i+1:i+2]) for i in range(len(longer)))

def reconcile_numbers(job,rows,pool):
    """Walk measure continuity from bar 1. Fill a gap with a row whose number is a
    plausible misreading (66 read as 99), infer an unread multirest count from the
    next row, and drop leftover rows that merely repeat a placed row under a
    misread number. Every inferred value is flagged for human review."""
    log=[];by={r['start']:r for r in rows};used=set();chain=[]
    if 1 not in by:
        # The first system usually prints no number: the row inferred from the one
        # below it in the same frame starts the piece.
        first=next((p for p in pool if p['start']==1),None)
        if first is not None:rows.append(first);by[1]=first;log.append(dict(row=first['id'],action='first_row_inferred'))
    cur=by.get(1) or (min(rows,key=lambda r:r['start']) if rows else None)
    def unused(r):return r['id'] not in used
    def seen(r):return {(a['frame'],a['y']) for a in r.get('alternatives') or []}|({(r['frame'],r['y'])} if 'frame' in r else set())
    def last(r):return r.get('last_seen',r['first_seen'])
    def twin_of(r):
        # The same physical row read under two confusable numbers (66 / 99): seen over
        # overlapping times, and never on screen together at two different heights.
        # A row the next unused row follows from is real (188, then 194, 198, 202).
        after=by.get(r['start']+sum(row_spans(r)))
        if after is not None and after is not r and unused(after) and after['first_seen']>=r['first_seen']:return None
        for c in chain:
            if not plausible_misread(r['start'],c['start']):continue
            overlap=r['first_seen']<=last(c)+9 and c['first_seen']<=last(r)+9
            frames_c={f:y for f,y in seen(c)}
            together=any(f in frames_c and abs(frames_c[f]-y)>2*r.get('space',10) for f,y in seen(r))
            if (overlap or abs(c['first_seen']-r['first_seen'])<=15) and not together:return c
        return None
    repeat_from=1
    while cur is not None:
        chain.append(cur);used.add(cur['id'])
        spans=row_spans(cur);expected=cur['start']+sum(spans)
        # After :| a score may number the measures as played; then the row that
        # follows is the one with the played number, and nothing is missing.
        mark_repeats(job,[cur]);written,played,from_w,from_p=numbers_after(cur,spans,repeat_from)
        repeat_from=from_w
        later=[r for r in rows if unused(r) and r['start']>=expected and r['first_seen']>=cur['first_seen']-9 and twin_of(r) is None]
        # An unread multirest counts 1 for now, so the row "after" it proves nothing (a small
        # 25 read as 2): the row shown with it on the same page gives the count.
        unread=[x for x in cur.get('rests') or [] if not x.get('count')]
        # (a row with no readable number, placed from the row below it, counts as well;
        # a single count read wrongly leads to no row and is settled the same way)
        if not unread and len(cur.get('rests') or [])==1 and (by.get(expected) is None or not unused(by[expected])):unread=list(cur['rests'])
        beside=[r for r in rows+pool if unused(r) and r['start']>cur['start'] and abs(r['first_seen']-cur['first_seen'])<=9]
        if len(unread)==1 and beside:
            following=min(beside,key=lambda r:r['start']);base=sum(row_spans(cur))-(unread[0].get('count') or 1);count=following['start']-cur['start']-base
            if 2<=count<=999:
                unread[0].update(count=count,source='sequence');cur['issues'].append(f'多小节休止的小节数未读出，按下一行编号推断为 {count}，请核对')
                log.append(dict(row=cur['id'],action='rest_count_from_page',count=count))
                if following not in rows:rows.append(following);by[following['start']]=following
                cur=following;continue
        nxt=by.get(expected) if by.get(expected) is not None and unused(by[expected]) else None
        try:ended=bool(cur['bars']) and final_barline(Image.open(job/'rows'/f"{cur['id']}.png").convert('L'),cur['anchor'],cur['space'],cur['bars'][-1],.35,None)
        except (OSError,KeyError):ended=False
        # The same number on another row (66 read as 99): the one shown after this row is next.
        timely=[p for p in pool if unused(p) and p['start']==expected and p['first_seen']>=cur['first_seen']-9]
        if timely and nxt is not None and nxt['first_seen']<cur['first_seen']-9:
            nxt=min(timely,key=lambda p:p['first_seen']);rows.append(nxt);by[expected]=nxt;log.append(dict(row=nxt['id'],action='later_copy_of_number',start=expected))
        if nxt is None:
            # A multirest 6 read as 9 must not renumber a correctly read row: if
            # exactly one reading of the counts leads to a row that exists, take it.
            fixed=other_rest_reading(cur,lambda n:by.get(n) is not None and unused(by[n]))
            if fixed is not None:
                for x,v in zip(cur['rests'],fixed):
                    if x.get('count')!=v:x.update(count=v,source='numbering');cur['issues'].append(f'多小节休止数按下一行编号推断为 {v}')
                log.append(dict(row=cur['id'],action='rest_count_from_numbering',counts=fixed));cur=by[cur['start']+sum(row_spans(cur))];continue
            unknown=[x for x in cur.get('rests') or [] if not x.get('count')]
            if len(unknown)==1 and later:
                following=min(later,key=lambda r:r['start']);count=following['start']-cur['start']-(sum(row_spans(cur))-1)  # other segments, known rests included
                if 2<=count<=999:
                    unknown[0].update(count=count,source='sequence');cur['issues'].append(f'多小节休止的小节数未读出，按下一行编号推断为 {count}，请核对')
                    log.append(dict(row=cur['id'],action='rest_count_from_sequence',count=count));cur=following;continue
            # One barline short (the video draws none, or something covers it): the row one
            # number on follows, and nothing else is bent to fill the gap.
            one_on=by.get(expected+1)
            if one_on is not None and unused(one_on) and not cur.get('rests') and cur['first_seen']-9<=one_on['first_seen'] and not ended:
                log.append(dict(row=cur['id'],action='one_barline_short',next=expected+1));cur=one_on;continue
            hi=min((r['first_seen'] for r in later),default=1e9)+9
            options=[r for r in rows if unused(r) and plausible_misread(r['start'],expected) and cur['first_seen']-9<=r['first_seen']<=hi]
            options+=[p for p in pool if unused(p) and (p['start']==expected or plausible_misread(p['start'],expected)) and cur['first_seen']-9<=p['first_seen']<=hi]
            if ended:options=[r for r in options if r['start']==expected]  # the piece ends here: no number is bent to go on
            # A row that exactly fills the gap up to a row that exists, in the right place in
            # time, is the missing row whatever its number was read as (64 as 68).
            if not options and not ended:
                fits=[r for r in rows+pool if unused(r) and r['start']!=expected and (r.get('bars') or r.get('rests'))
                      and by.get(expected+sum(row_spans(r))) is not None and by[expected+sum(row_spans(r))] is not r and unused(by[expected+sum(row_spans(r))])
                      and cur['first_seen']-9<=r['first_seen']<=by[expected+sum(row_spans(r))]['first_seen']
                      and by.get(r['start']+sum(row_spans(r))) is None]  # a row its own number leads on from is real
                if len({r['start'] for r in fits})==1:options=fits[:1]
            if options:
                nxt=min(options,key=lambda r:(r['start']!=expected,abs(r['first_seen']-cur['first_seen'])))
                if nxt not in rows:rows.append(nxt)
                if nxt['start']!=expected:
                    nxt['ocr_start']=nxt['start'];nxt['issues'].append(f'小节编号识别为 {nxt["start"]}，按前后连续性改为 {expected}，请对照原图核对')
                    log.append(dict(row=nxt['id'],action='renumbered',read=nxt['start'],start=expected))
                else:
                    nxt['issues'].append('这一行只在少数画面中读到编号，请对照原图核对');log.append(dict(row=nxt['id'],action='single_frame_row',start=expected))
                nxt['start']=expected;by[expected]=nxt
            else:nxt=min(later,key=lambda r:r['start']) if later and not ended else None
        cur=nxt
    def picture(r):
        im=Image.open(job/'rows'/f"{r['id']}.png").convert('L');d=r['space'];a=r['anchor']
        im=im.crop((int(r['prefix']),int(a-3*d),im.width,int(a+r['extent']+3*d))).resize((400,60),Image.Resampling.BOX)
        return (np.asarray(im)<200).astype(float)
    pictures={}
    def copy_of(r):
        # Guitar Pro rows only: a leftover row whose picture matches a placed
        # row is that row under a misread number (73 read as 775).
        if r.get('extent') is None:return None
        mine=picture(r)
        for c in chain:
            if c.get('extent') is None:continue
            if c['id'] not in pictures:pictures[c['id']]=picture(c)
            if _distance(mine,pictures[c['id']])<.25:return c
        return None
    kept=[]
    for r in rows:
        if r['id'] in used:kept.append(r);continue
        twin=twin_of(r) or copy_of(r)
        if twin is not None:log.append(dict(row=r['id'],action='dropped_duplicate',read=r['start'],same_as=twin['start'],frame=r.get('frame')));continue
        # A row starting inside a placed row whose end the next placed row confirms has a
        # misread number (a small "25" as 2) when that row holds a multirest, where no row
        # can begin, or when it is a placed row's picture again; another row is kept to be seen.
        host=next((c for c,n in zip(chain,chain[1:]) if c['start']<r['start']<n['start'] and c['start']+sum(row_spans(c))==n['start']),None)
        if host is not None and (host.get('rests') or any(same_music(job,r,c) for c in chain)):log.append(dict(row=r['id'],action='dropped_inside_row',read=r['start'],inside=host['start'],frame=r.get('frame')));continue
        # A number already placed, on a placed row's picture: the row read wrongly elsewhere.
        if any(c['start']==r['start'] for c in chain) and any(same_music(job,r,c) for c in chain):log.append(dict(row=r['id'],action='dropped_same_number',read=r['start'],frame=r.get('frame')));continue
        # Past the end of the chain, a placed row's picture under a number nothing leads to
        # (66 as 99, 61 as 71); the check of the final barline still judges where the chain ends.
        if chain and r['start']>chain[-1]['start'] and any(same_music(job,r,c) for c in chain):log.append(dict(row=r['id'],action='dropped_past_end',read=r['start'],frame=r.get('frame')));continue
        kept.append(r)
    kept.sort(key=lambda r:r['start'])
    save_json(job/'numbering.json',dict(model_api_calls=0,actions=log))
    return kept

def different_rows(job,cs,gap=15,same=.75):
    """Candidates of one number split where the video shows different music: stretches
    apart in time whose pictures disagree, largest first. Drum staves only."""
    cs=sorted(cs,key=lambda c:c.get('time',0))
    if len(cs)<2 or any(c.get('extent') is not None for c in cs):return [cs]
    runs=[[cs[0]]]
    for c in cs[1:]:
        if c.get('time',0)-runs[-1][-1].get('time',0)>gap:runs.append([c])
        else:runs[-1].append(c)
    if len(runs)<2:return [cs]
    def picture(c):
        d=c['space'];im=load_frame(job,c['frame']).convert('L');box=(int(c['staff_left']),max(0,int(c['y']-3*d)),int(c['staff_right']),min(im.height,int(c['y']+7*d)))
        return np.asarray(im.crop(box).resize((400,60)))<150
    pics=[picture(r[len(r)//2]) for r in runs];parts=[]
    for r,p in zip(runs,pics):
        for q in parts:
            if (q[1]&p).sum()/max(1,(q[1]|p).sum())>=same:q[0].extend(r);break
        else:parts.append([list(r),p])
    return sorted([q[0] for q in parts],key=len,reverse=True)

def rows_from_candidates(job,candidates,progress):
    read_labels(job,candidates);save_json(job/'candidates.json',candidates)
    groups=collections.defaultdict(list)
    for c in candidates:
        if c.get('number') is not None:groups[c['number']].append(c)
    # A row cut by the frame edge only stands in for one never seen whole.
    for n,cs in list(groups.items()):
        whole=[c for c in cs if not c.get('at_edge')]
        if whole:groups[n]=whole
    # One number on two different rows far apart in time (66 read as 99 long before the
    # real 99): the larger stays, the other is kept for the numbering to place.
    others=[]
    for n,cs in list(groups.items()):
        parts=different_rows(job,cs)
        if len(parts)>1:groups[n]=parts[0];others+=[(n,p) for p in parts[1:]]
    stable={n:cs for n,cs in groups.items() if len(cs)>=2 or n==1}
    if not stable:raise ScoreError('无法稳定读取小节编号。请使用左侧带小节编号的视频。')
    progress(65,'选择清晰帧，并检查小节线')
    rows=[];(job/'rows').mkdir(exist_ok=True);(job/'context').mkdir(exist_ok=True)
    def try_row(rowid,number,cands):
        # A system that every frame cuts at the edge is left out; the continuity
        # check then reports the gap instead of the whole job failing.
        try:return build_row(job,rowid,number,cands)
        except ScoreError:return None
    rows=[r for r in parallel(lambda item:try_row(f'r{item[0]:03d}',item[1],stable[item[1]]),list(enumerate(sorted(stable)))) if r is not None]
    if not rows:raise ScoreError('谱行位于画面边缘，无法保留完整符号。')
    # Rows seen in a single frame, or only with conflicting readings, are gap-fill material.
    extra=len(stable);jobs=[]  # ids already used, skipped rows included
    for n,cs in [(n,cs) for n,cs in groups.items() if n not in stable]+others:jobs.append((n,cs))
    for c in [c for c in candidates if c.get('ocr_conflict')]:
        for n in c['ocr_conflict']:jobs.append((n,[c]))
    pool=[r for r in parallel(lambda item:try_row(f'r{extra+item[0]:03d}',item[1][0],item[1][1]),list(enumerate(jobs))) if r is not None]
    extra+=len(jobs)
    if True:
        # Pages and scrolling scores read top to bottom. A system whose number cannot
        # be read (outro animation, title overlay, no printed "1", a rehearsal box
        # beside it) takes its number from the neighbouring system in the same frame;
        # such rows only fill gaps in the numbering.
        span={r['start']:sum(row_spans(r)) for r in rows}  # a multirest counts all its measures
        rested={r['start'] for r in rows if r.get('rests')}
        guess=collections.defaultdict(list);frames=collections.defaultdict(list)
        for c in candidates:frames[c['frame']].append(c)
        # A static page keeps a system at the same place in neighbouring frames:
        # an unreadable number is taken from the same position next door when the
        # two pictures agree (a page turn puts different music in that place).
        from scipy import ndimage
        def notes(c):
            im=load_frame(job,c['frame']);d=c['space']
            box=(int(c['staff_left']),max(0,int(c['y']-d)),int(c['staff_right']),min(im.height,int(c['y']+c.get('extent',4*d)+d)))  # drum staves carry no extent
            v=chan_min(im.crop(box)).astype(np.int16);hl,_=thin_lines(v)
            return (v<120)&~ndimage.binary_dilation(hl)
        def kept(known,unknown):
            # Share of the clean frame's notation still present in the other one.
            # Overlays (outro logo, particles) add ink but keep the notes: ~0.99;
            # a different row at that place keeps 0.4-0.7.
            A=notes(known);B=ndimage.binary_dilation(notes(unknown),iterations=2)
            h=min(A.shape[0],B.shape[0]);w=min(A.shape[1],B.shape[1]);A=A[:h,:w];B=B[:h,:w]
            return float((A&B).sum()/max(1,A.sum()))
        by_index=collections.defaultdict(list)
        for c in candidates:by_index[c['frame_index']].append(c)
        for order in (sorted(by_index),sorted(by_index,reverse=True)):
            for f in order:
                for c in by_index[f]:
                    if c.get('number') is not None:continue
                    for g in (f-1,f+1,f-2,f+2):
                        twin=next((o for o in by_index.get(g,[]) if o.get('number') is not None and o.get('number_source')!='guess' and abs(o['y']-c['y'])<=3 and abs(o['staff_left']-c['staff_left'])<=3),None)
                        if twin is not None and kept(twin,c)>=.93:
                            c['number']=twin['number'];c['ocr_confidence']=.6;c['number_source']='tracked';break
        made=[];tried=set();known=lambda o:o.get('number') if o.get('number') is not None else o.get('placed')
        for _ in range(8):  # a row placed by its neighbour places the next one (boxes beside rows 1, 3, 7)
            guess=collections.defaultdict(list)
            for cs in frames.values():
                cs.sort(key=lambda c:(c['staff_left']//200,c['y']))
                for i,c in enumerate(cs):
                    if known(c) is not None:continue
                    prev=cs[i-1] if i>0 and cs[i-1]['staff_left']//200==c['staff_left']//200 else None
                    nxt=cs[i+1] if i+1<len(cs) and cs[i+1]['staff_left']//200==c['staff_left']//200 else None
                    # a multirest count above may be misread: the number below decides then
                    if prev is not None and known(prev) in span and not(known(prev) in rested and nxt is not None and known(nxt) in span):guess[('after',known(prev)+span[known(prev)])].append(c)
                    elif nxt is not None and known(nxt) in span:guess[('before',known(nxt))].append(c)
            fresh=[]
            for (how,n),cs in guess.items():
                if (how,n) in tried:continue
                tried.add((how,n))
                try:row=build_row(job,f'r{extra+len(made)+len(fresh):03d}',n,cs)
                except ScoreError:continue
                if how=='before':
                    row['start']=n-sum(row_spans(row))  # multirests count all their measures
                    # The piece's first system with one unread multirest (the playback cursor
                    # tints an intro rest at the start): it is bar 1, and the rest fills up to n.
                    unknown=[x for x in row.get('rests') or [] if not x.get('count')]
                    if row['start']<1 and len(row.get('rests') or [])==1:unknown=list(row['rests'])  # a count too large to fit (a 6 read as 9)
                    if row['start']!=1 and len(unknown)==1 and 1 not in span and (min(c['frame_index'] for c in cs)<=2 or n==min(span)):
                        count=n-1-(sum(row_spans(row))-(unknown[0].get('count') or 1))
                        if 2<=count<=999:
                            unknown[0].update(count=count,source='numbering');row['start']=1
                            row['issues'].append(f'多小节休止的小节数未读出，按下一行编号推断为 {count}，请核对')
                if row['start']<1 or row['start'] in span:continue  # a number read but never built (cut by the edge) does not block
                row['issues'].append('这一行的小节编号看不清，按同一画面中相邻谱行推断，请对照原图核对');fresh.append(row)
                for c in cs:c['placed']=row['start']
                span[row['start']]=sum(row_spans(row))
            if not fresh:break
            made+=fresh
        pool+=made
    progress(85,'按小节连续性核对编号')
    rows=reconcile_numbers(job,rows,pool)
    progress(88,'检查小节连续性和首尾范围')
    return rows

def _norm(text):
    import unicodedata
    text=unicodedata.normalize('NFKD',str(text or ''))
    return ''.join(ch.lower() for ch in text if ch.isalnum() and not unicodedata.combining(ch))

def parse_header(items,width):
    """Title (largest centred line), artist (next centred line below) and the
    printed tempo (♩ = N) from Vision OCR boxes of the area above the first staff."""
    tempo=None
    for it in items:
        m=re.search(r'=\s*(\d{2,3})\b',it['text'])
        if m and 20<=int(m.group(1))<=400:tempo=int(m.group(1))
    centred=[it for it in items if abs(it['x']+it['w']/2-width/2)<.12*width and '=' not in it['text'] and it['text'].strip()]
    if not centred:return dict(title=None,artist=None,tempo=tempo)
    title=max(centred,key=lambda it:it['h']);below=[it for it in centred if it['y']>title['y']+title['h']*.5]
    artist=min(below,key=lambda it:it['y']) if below else None
    return dict(title=title['text'].strip(),artist=artist['text'].strip() if artist else None,tempo=tempo)

def header_block(im,x0,top,items,width):
    """The score's heading as the video prints it: everything above the first row
    (title, artist, other lines, kana the text reader missed) plus the tempo with any
    style box beside it ("Shuffle"), which the row images leave out. Within the first
    row's own reach (8 staff spaces) only that tempo group is taken; the row's o, 3,
    accents and sticking stay with the row. Left out: the arranger's credit at the right
    margin, the watermark in the top corner, page frame lines and marks the crop cuts.
    Returns the image, its left edge from the row images' left edge (frame pixels) and
    the words read; None when there is no heading."""
    from scipy import ndimage
    d=top['space'];reach=top['y']-8*d;y1=max(1,int(top['y']-1.2*d))  # down to the staff: a tempo may sit low
    corner=[b for b in items if b['x']>.6*width and b['x']+b['w']>.85*width and '=' not in b['text']]
    words=[b for b in items if b not in corner and re.search(r'[^\so0O3°。.,·•\-~^]',b['text']) and len(b['text'].strip())>=2]
    if not words:return None
    # the tempo as read: the box holding "=" (or, misread, words over the staff's start)
    tempo_words=[b for b in words if '=' in b['text'] or (b['y']+b['h']>reach and b['x']-x0<top['staff_left']+2*d)]
    a=np.asarray(im.convert('L').crop((x0,0,x0+width,y1))).copy();ink=a<185  # a thin grey ♩ too
    for b in corner:ink[max(0,int(b['y'])-4):int(b['y']+2.5*b['h']),max(0,int(b['x'])-4):]=False
    lab,n=ndimage.label(ink,np.ones((3,3)));keep=np.zeros(ink.shape,bool);first=min(b['y'] for b in words)
    near=[];start=top['staff_left']-x0
    for k,sl in enumerate(ndimage.find_objects(lab),1):
        h,w=sl[0].stop-sl[0].start,sl[1].stop-sl[1].start;cx,cy=(sl[1].start+sl[1].stop)/2,(sl[0].start+sl[0].stop)/2
        if (h>max(12*d,.5*ink.shape[0]) and w<.5*d) or (w>.9*width and h<.5*d):continue  # page frame lines (not a tall l)
        if sl[0].stop>=y1-1:continue                                    # cut by the crop
        if cx>.7*width and sl[0].stop<min(first,.12*im.height):continue  # watermark in the top corner
        if sl[0].stop>reach:near.append((k,sl,cy,h));continue
        keep[sl]|=lab[sl]==k
    # Within the row's reach only the tempo group: what the text reader saw as the tempo,
    # or (too small to read) the marks starting over the staff's start, with whatever
    # follows on that line without a gap (a style box).
    group=[x for x in near if any(sl[1].start<g['x']+g['w'] and sl[1].stop>g['x'] and g['y']<=x[2]<=g['y']+g['h'] for g in tempo_words for sl in [x[1]])
           or (start-d<=x[1][1].start<=start+3*d and x[1][0].stop<top['y']-3*d and x[3]<4*d)]
    grown=True
    while group and grown:
        grown=False;lo,hi=min(x[1][0].start for x in group)-d,max(x[1][0].stop for x in group)+.3*d  # the group's line
        for x in near:
            if x in group or not lo<=x[2]<=hi or x[3]>=4*d:continue
            if any(x[1][1].start-g[1][1].stop<1.5*d and g[1][1].start-x[1][1].stop<1.5*d for g in group):group.append(x);grown=True
    if group:  # nothing hanging below the tempo line (an o of the row under a style box)
        tall=max(x[3] for x in group);floor=max(x[1][0].stop for x in group if x[3]>=.5*tall)
        group=[x for x in group if x[1][0].start<floor-1]
    for k,sl,_,_ in group:keep[sl]|=lab[sl]==k
    if not keep.any():return None
    keep=ndimage.binary_dilation(keep,iterations=1);ys,xs=np.nonzero(keep)
    t,btm,l,r=max(0,ys.min()-3),ys.max()+4,max(0,xs.min()-3),xs.max()+4
    out=np.where(keep,a,255)[t:btm,l:r].astype(np.uint8);out[out>200]=255  # the video's off-white page, not a grey box
    return Image.fromarray(out),x0+l-(top['staff_left']-1.8*d),[b['text'] for b in words]

def credit_mark(im,x0,items,width):
    """The arranger's credit (陈老师) as printed at the heading's right margin, as an ink
    mask, to find it again where it was cut into the first row; None when there is none."""
    words=[b for b in items if b['x']>.6*width and b['x']+b['w']>.85*width and '=' not in b['text']
           and b['y']>.12*im.height and len(re.findall(r'[A-Za-z\u4e00-\u9fff]',b['text']))>=2]
    if not words:return None
    b=max(words,key=lambda b:b['y'])  # the one nearest the staff
    pad=max(2,int(.3*b['h']))
    t=np.asarray(im.convert('L').crop((x0+int(b['x'])-pad,max(0,int(b['y'])-pad),x0+int(b['x']+b['w'])+pad,int(b['y']+b['h'])+pad)))<150
    return t if t.sum()>20 else None

def erase_credit(img,t,least=.65):
    """Take the credit out of a row image: the best place for it at any size from 0.6 to
    2.2 times the heading's (rows may be scaled); within that box every stroke lying wholly
    inside goes with its light edge, strokes running out of it (notes, staff lines) stay.
    Returns the new image, or None when the credit is not there."""
    from scipy import ndimage
    from scipy.signal import fftconvolve
    a=(np.asarray(img.convert('L'))<150).astype(np.float32);best=(0,None,None);mask=Image.fromarray((t*255).astype(np.uint8))
    for f in [x/20 for x in range(12,45)]:
        T=(np.asarray(mask.resize((max(2,round(t.shape[1]*f)),max(2,round(t.shape[0]*f))),Image.BILINEAR))>127).astype(np.float32)
        th,tw=T.shape
        if T.sum()<10 or th>a.shape[0]+th:continue
        P=np.zeros((a.shape[0]+2*th,a.shape[1]+2*tw),np.float32);P[th:th+a.shape[0],tw:tw+a.shape[1]]=a  # it may run off the edge
        num=fftconvolve(P,T[::-1,::-1],mode='valid');cnt=fftconvolve(P,np.ones_like(T),mode='valid')
        sc=np.nan_to_num(num/(np.sqrt(np.clip(cnt,0,None)*T.sum())+1e-6));sc[cnt<.3*T.sum()]=0
        i=np.unravel_index(np.argmax(sc),sc.shape)
        if sc[i]>best[0]:best=(float(sc[i]),(int(i[0])-th,int(i[1])-tw),T.shape)
    if best[0]<least:return None
    (y,x),(th,tw)=best[1],best[2];g=np.asarray(img.convert('L')).copy();py,px=int(.5*th),int(.25*th)
    y0,x0,y1,x1=max(0,y-py),max(0,x-px),min(g.shape[0],y+th+py),min(g.shape[1],x+tw+px)
    lab,_=ndimage.label(g<150,np.ones((3,3)));gone=np.zeros(g.shape,bool);stay=np.zeros(g.shape,bool)
    for k,sl in enumerate(ndimage.find_objects(lab),1):
        if sl is None or not(sl[0].start<y1 and sl[0].stop>y0 and sl[1].start<x1 and sl[1].stop>x0):continue
        if sl[0].start>=y0 and sl[0].stop<=y1 and sl[1].start>=x0 and sl[1].stop<=x1:gone[sl]|=lab[sl]==k
        else:stay[sl]|=lab[sl]==k
    box=np.zeros(g.shape,bool);box[y0:y1,x0:x1]=True
    g[(ndimage.binary_dilation(gone,iterations=3)|box)&~ndimage.binary_dilation(stay,iterations=2)]=255
    return Image.fromarray(g).convert(img.mode)

def read_metadata(job,candidates,source_title=None):
    """Read title, artist and tempo from the opening frames with local Vision OCR,
    require the same reading in every frame, and cross-check against the video title."""
    folder=job/'meta'
    if folder.exists():shutil.rmtree(folder)
    folder.mkdir();shots=[];frames=[]
    for index in sorted({c['frame_index'] for c in candidates}):
        tab=any(c.get('instrument','drums')!='drums' for c in candidates)
        top=min((c for c in candidates if c['frame_index']==index),key=lambda c:(c['staff_left']//200 if tab else 0,c['y']))
        if top['y']<14*top['space']:continue  # header scrolled away
        im=load_frame(job,top['frame'])
        # Side-by-side pages: the title is centred on its own page, not the frame.
        x0,x1=(max(0,int(top['staff_left']-2*top['space'])),min(im.width,int(top['staff_right']+2*top['space']))) if tab else (0,im.width)
        im.crop((x0,0,x1,int(top['y']-4.8*top['space']))).save(folder/f'{index:05d}.png')
        shots.append(x1-x0);frames.append((im,x0,top))
        if len(shots)==3:break
    readings=[]
    if shots:
        try:
            run(['/usr/bin/osascript','-l','JavaScript',str(ROOT/'ocr_boxes.js'),str(folder),str(folder/'ocr.json')],90)
            ocr=read_json(folder/'ocr.json');readings=[parse_header(v,w) for (k,v),w in zip(sorted(ocr.items()),shots)]
        except (ScoreError,ValueError,OSError):readings=[]
    if readings:
        # The first page carries the heading as the picture it is, so nothing on it is
        # lost or misread; the text read is kept for file names and later pages.
        head=header_block(*frames[0],sorted(ocr.items())[0][1],shots[0])
        if head:head[0].save(folder/'header.png');save_json(folder/'header.json',dict(left=head[1],text=head[2]))
        credit=credit_mark(frames[0][0],frames[0][1],sorted(ocr.items())[0][1],shots[0])
        if credit is not None:Image.fromarray(credit).save(folder/'credit.png')
    meta={};checks={}
    for key in ['title','artist','tempo']:
        values=[r[key] for r in readings if r.get(key)]
        best=collections.Counter(values).most_common(1)[0][0] if values else None
        meta[key]=best;checks[key]='consistent' if values and values.count(best)==len(readings) else ('partial' if values else 'missing')
    if source_title:
        main=re.split(r'[【\[（(]',source_title)[0].strip();brackets=re.findall(r'【([^】]+)】',source_title)
        if meta['title'] and (_norm(meta['title']).startswith(_norm(main)) or _norm(main).startswith(_norm(meta['title']))):
            checks['title']='matches_video'
            if _norm(meta['title'])==_norm(main) and meta['title']!=main:meta['title']=main  # keep the video's spelling (NO BATIDÃO)
        elif not meta['title'] and main:meta['title']=main;checks['title']='from_video'
        for b in brackets:
            if meta['artist'] and _norm(b)==_norm(meta['artist']):meta['artist']=b.strip();checks['artist']='matches_video'
        # A misread (kana dropped, a letter lost) would print wrong on later pages and in
        # file names: the uploader's own spelling of the title and artist is used instead.
        named=re.sub(r'\s*(动态)?鼓谱\s*$','',re.sub(r'【[^】]*】','',source_title)).strip()
        if checks.get('title')!='matches_video' and named and meta['title']:meta['title']=named;checks['title']='from_video'
        n=_norm;fits=lambda b:n(b) and n(meta['artist'] or '') and (n(b) in n(meta['artist']) or n(meta['artist']) in n(b))  # 'G.E.M.邓紫棋' for 【邓紫棋】 is right
        if brackets and checks.get('artist')!='matches_video' and not any(fits(b) for b in brackets):meta['artist']=brackets[0].strip();checks['artist']='from_video'
    meta['checks']=checks;meta['model_api_calls']=0
    save_json(job/'metadata.json',meta)
    return meta

INFO_ISSUES=('结尾是双纵线','可能有播放光标','小节编号识别不确定','按前后连续性改为','按下一行编号推断','只在少数画面中读到编号','按同一画面中相邻谱行推断')
def auto_verify(job,rows):
    """Machine verification that replaces manual row review. A row passes when
    numbering is continuous on both sides, no glyph is cut by a crop edge, and
    no ink of a neighbouring system remains; the piece must start at bar 1 and
    end on a final barline."""
    mark_repeats(job,rows);settle_numbers_by_time(rows,job);settle_rest_counts(rows);settle_missing_bars(job,rows)
    check=validation(rows);failures=[dict(row=x['row'],message=x['message']) for x in check['issues']]
    for r in rows:
        # A row the user compared with the source and confirmed is not second-
        # guessed row by row; continuity, bar 1 and the final barline still apply.
        if r.get('confirmed'):continue
        clean=Image.open(job/'rows'/f"{r['id']}.png").convert('L')
        source=frame_gray(job,r)
        # the row image starts `anchor` above the staff: a cut set higher is really made there
        top=max(r['top'],-int(r['anchor']))
        top_bad=(edge_cut(clean,source,r['anchor']+top,r['y']+top-1) if r.get('top_cleaned') else cut_crosses_glyph(source,r['y']+top))
        top_bad=top_bad and not (not r.get('top_cleaned') and not cut_crosses_glyph(source,r['y']+top,r['space']))
        bottom_bad=edge_cut(clean,source,r['anchor']+r['bottom']-1,r['y']+r['bottom']) if r.get('bottom_cleaned') else cut_crosses_glyph(source,r['y']+r['bottom'],r['space'])
        if top_bad or bottom_bad:failures.append(dict(row=r['id'],message=f"第 {r['start']} 小节起的谱行裁切线穿过符号"))
        elif r.get('extent') is None and not r.get('owned') and below_staff_cut(clean,r['anchor'],r['space']) is not None:failures.append(dict(row=r['id'],message=f"第 {r['start']} 小节起的谱行下方混入下一行的记号"))
        for issue in r.get('issues') or []:
            if not any(k in issue for k in INFO_ISSUES) and '相邻谱行靠近' not in issue:failures.append(dict(row=r['id'],message=issue))
    if rows and not rows[-1].get('confirmed') and any('按同一画面中相邻谱行推断' in i for i in rows[-1].get('issues') or []) and not (rows[-1]['bars'] and final_barline(Image.open(job/'rows'/f"{rows[-1]['id']}.png").convert('L'),rows[-1]['anchor'],rows[-1]['space'],rows[-1]['bars'][-1],.35,None)):
        # Nothing after the last row confirms its measure count (a final barline does).
        failures.append(dict(row=rows[-1]['id'],message=f"最后一行（第 {rows[-1]['start']} 小节起）的编号被视频结尾的画面遮挡，请核对小节线后确认"))
    if rows:
        last=rows[-1];clean=Image.open(job/'rows'/f"{last['id']}.png").convert('L')
        # Tablature spacing is about 1.5x a staff's; its thick stroke is not.
        normal=None
        if last.get('extent') is not None:
            widths=[]
            for r in rows[-4:]:
                im=clean if r is last else Image.open(job/'rows'/f"{r['id']}.png").convert('L')
                widths+=[barline_width(im,r['anchor'],r['space'],b) for b in (r['bars'][:-1] if r is last else r['bars'][:-1])]
            normal=float(np.median(widths)) if widths else None
        if not last['bars']:pass  # no barline found: validation already reports this row
        elif last.get('end_confirmed'):pass  # a reviewer saw the video end with this row
        elif not final_barline(clean,last['anchor'],last['space'],last['bars'][-1],.35,normal):
            # a thin double barline also ends a piece in many transcriptions
            if double_barline(clean,last['anchor'],last['space'],last['bars'][-1]):last.setdefault('issues',[]).append('结尾是双纵线（不是终止线），请核对视频是否完整') if not any('双纵线' in i for i in last.get('issues') or []) else None
            else:failures.append(dict(row=last['id'],message='最后一行没有终止线，视频结尾可能缺谱'))
    else:failures.append(dict(row='',message='没有提取到谱行'))
    passed=not failures
    # Passing marks every row checked; a failure keeps rows the user confirmed.
    for r in rows:r['reviewed']=passed or bool(r.get('confirmed'))
    report=dict(passed=passed,failures=failures,measures=check['measures'],rows=len(rows),inferred=[r['start'] for r in rows if any(any(k in i for k in INFO_ISSUES[3:]) for i in r.get('issues') or [])],model_api_calls=0)
    save_json(job/'verification.json',report)
    return report

def numbers_after(r,spans,repeat_from):
    """Where the next row's numbering continues: (written, performed, and where an
    open repeat begins in each). Some scores number the measures as written, others
    as played, counting a repeated passage again."""
    reps=r.get('repeats') or {};starts=set(reps.get('start') or []);ends=set(reps.get('end') or [])
    written=played=r['start'];from_w=from_p=repeat_from
    for m,span in enumerate(spans):
        if m in starts:from_w,from_p=written,played
        written+=span;played+=span
        if m in ends:played+=played-from_p;from_w,from_p=written,played
    return written,played,from_w,from_p

def validation(rows):
    problems=[];measure_count=0;repeat_from=rows[0]['start'] if rows else 1
    for i,r in enumerate(rows):
        rs=[]
        if not r['bars']:rs.append('未找到小节线，请点击原图补齐')
        if any(b<=r['prefix'] or b>=r['right']-r['left'] for b in r['bars']):rs.append('小节线超出有效谱面')
        if r['bars']!=sorted(set(r['bars'])):rs.append('小节线顺序有误')
        spans=row_spans(r);span=sum(spans);r['measure_span']=span
        if any(not x.get('count') for x in r.get('rests') or []):rs.append('多小节休止的小节数未确定，请在下方填写')
        written,played,from_w,from_p=numbers_after(r,spans,repeat_from)
        follows=rows[i+1]['start'] if i+1<len(rows) else None
        repeat_from=from_p if follows==played!=written else from_w
        # Only the written count: a gap after :| has always turned out to be a row that
        # was misread or missed (5 beside an "X3" box), never numbering as played.
        if follows is not None and follows!=written:
            rest=f"（含 {sum(v for v in spans if v>1)} 小节休止）" if span!=len(r['bars']) else ''
            rs.append(f"本行识别为 {span} 小节{rest}，但下一行从 {rows[i+1]['start']} 开始")
        measure_count+=span
        problems += [dict(row=r['id'],message=m) for m in rs]
        r['structural_issues']=rs
    if rows and rows[0]['start']!=1:problems.append(dict(row=rows[0]['id'],message='第一行不是第 1 小节，请确认起始范围'))
    return dict(measures=measure_count,source_rows=len(rows),pending=sum(not r.get('reviewed') for r in rows),issues=problems,attention=sum(bool(r.get('issues') or r.get('structural_issues')) and not r.get('reviewed') for r in rows))

def update_row(job,row,changes):
    frame=frame_rgb(job,row['frame']);d=row['space'];y=row['y']
    for k in ['top','bottom','prefix','start','left','right']:
        if k in changes:row[k]=int(changes[k])
    if not (0<=row['left']<row['right']<=frame.width):raise ScoreError('左右裁切范围无效。')
    E=row.get('extent',4*d)
    if not (-11*d<=row['top']<-1*d and E<row['bottom']<=E+8*d):raise ScoreError('上下裁切必须保留完整的谱行。')
    if y+row['top']<0 or y+row['bottom']>frame.height:raise ScoreError('裁切超出了视频画面。')
    if not 0<=row['prefix']<row['right']-row['left']:raise ScoreError('谱号前缀范围无效。')
    if not 1<=row['start']<=9999:raise ScoreError('起始小节编号必须大于 0。')
    if 'bars' in changes:
        values=changes['bars']
        if not isinstance(values,list) or len(values)>32:raise ScoreError('小节线列表无效。')
        row['bars']=sorted(set(int(v) for v in values))
    if any(v<=row['prefix'] or v>=row['right']-row['left'] for v in row['bars']):raise ScoreError('小节线必须位于谱面内。')
    if 'rests' in changes:
        values=changes['rests'];bounds=segment_bounds(row);rests=[]
        if not isinstance(values,list) or len(values)>len(bounds):raise ScoreError('多小节休止设置无效。')
        for item in values:
            segment=int(item['segment']);count=int(item['count'])
            if not 1<=segment<=len(bounds):raise ScoreError(f'第 {segment} 格不存在，本行只有 {len(bounds)} 格。')
            if not 2<=count<=999:raise ScoreError('多小节休止的小节数应在 2–999 之间。')
            lo,hi=bounds[segment-1];same=next((x for x in row.get('rests') or [] if lo<x['x']<=hi and x.get('count')==count),None)
            rests.append(dict(same) if same else dict(x=int((lo+hi)/2),count=count,source='manual'))
        if len({r['x'] for r in rests})!=len(rests):raise ScoreError('同一格只能填写一个多小节休止。')
        row['rests']=rests
    out=Image.new('RGB',(row['right']-row['left'],row['height']),'white')
    piece=frame.crop((row['left'],y+row['top'],row['right'],y+row['bottom']))
    offset=row['anchor']+row['top']
    if offset<0 or offset+piece.height>out.height:raise ScoreError('裁切范围过高。请选择距离相邻谱行较远的候选帧。')
    out.paste(piece,(0,offset));clean_gray(np.asarray(out)).save(job/'rows'/f"{row['id']}.png")
    row['reviewed']=bool(changes.get('reviewed',False));row['confirmed']=row['reviewed']
    return row

def choose_alternative(job,row,index):
    alternatives=row['alternatives'];c=alternatives[index];clean,raw,meta=row_material(job,c)
    row.update(meta);row.update({k:c[k] for k in ['frame','time','y','space']});row['reviewed']=False
    row['bars']=barlines(clean,meta['anchor'],c['space'],meta['prefix'],meta.get('staves'))
    if meta.get('staves'):row['bars']=close_system(row['bars'],c,meta)
    clean.save(job/'rows'/f"{row['id']}.png");raw.save(job/'context'/f"{row['id']}.png")
    row['rests']=[] if meta.get('staves') else read_rest_counts(job,row,clean,multirest_segments(clean,meta['anchor'],c['space'],meta['prefix'],row['bars']))
    return row

def open_rings(g,y0,y1,d):
    """Small open circles ("o", open hi-hat) whose middle lies between y0 and y1."""
    from scipy import ndimage
    lab,_=ndimage.label(g<160,np.ones((3,3)));out=[]
    for k,sl in enumerate(ndimage.find_objects(lab),1):
        h,w=sl[0].stop-sl[0].start,sl[1].stop-sl[1].start;cy=(sl[0].start+sl[0].stop)/2
        if not(y0<=cy<=y1 and .3*d<=h<=1.2*d and .3*d<=w<=1.2*d and .55<=w/h<=1.8):continue
        part=lab[sl]==k
        if ndimage.binary_fill_holes(part).sum()>=1.25*part.sum():out.append(dict(x=(sl[1].start+sl[1].stop)/2,y=cy,sl=sl,k=k))
    return out,lab

def _stroke(lab,k,d):
    """Component k is a long stroke (hairpin, arrow, bracket), not a letter."""
    from scipy import ndimage
    sl=ndimage.find_objects((lab==k).astype(np.int32))[0];h,w=sl[0].stop-sl[0].start,sl[1].stop-sl[1].start
    return max(h,w)>=1.8*d and max(h,w)>=2*min(h,w)

def drop_next_rows_o(g,below,d,lines,below_lines):
    """The gap between two rows of the video holds the lower row's "o" marks once; both
    rows took them. Drum music writes o above the staff, so a lone o well under this row
    is the next video row's. Regrouping (four measures a row) puts that row in this
    printed row or the next few, so the o go when those rows show at least as many o
    above their staff. An o next to other writing ("Solo", "o3") stays; one beside only
    other o or long strokes (a hairpin, an arrow, a bracket) is still a lone o.
    Returns the image and what went."""
    from scipy import ndimage
    low,lab=open_rings(g,lines[4]+3.5*d,g.shape[0],d)
    ink=g<160;lone=[];rings={o['k'] for o in low}
    for o in low:
        sl=o['sl'];y0,y1=max(0,int(sl[0].start-.2*d)),int(sl[0].stop+.2*d);x0,x1=max(0,int(sl[1].start-.7*d)),int(sl[1].stop+.7*d)
        own=np.zeros(g.shape,bool);own[sl]=lab[sl]==o['k']
        near=ink[y0:y1,x0:x1]&~ndimage.binary_dilation(own,iterations=1)[y0:y1,x0:x1]
        if not near.any():lone.append(o);continue
        others=set(np.unique(lab[y0:y1,x0:x1][near]))-{0}
        if all(k in rings or _stroke(lab,k,d) for k in others):lone.append(o)
    if not lone:return g,[]
    above=sum(len(open_rings(n,0,nl[0]-.5*d,d)[0]) for n,nl in zip([g]+list(below),[lines]+list(below_lines)))
    if above<len(lone):return g,[]
    mask=np.zeros(g.shape,bool)
    for o in lone:mask[o['sl']]|=lab[o['sl']]==o['k']
    out=g.copy();out[ndimage.binary_dilation(mask,iterations=2)&~ndimage.binary_dilation(ink&~mask,iterations=1)]=255
    return out,[(round(o['x']),round(o['y'])) for o in lone]

def _hook_up(m):
    """A bracket arm whose hook rises from its line ("└", "┘"): it opens upward, to the notes
    of the row above it."""
    ys,xs=np.where(m)
    if not len(ys):return False
    h,w=ys.max()-ys.min()+1,xs.max()-xs.min()+1
    if w<1.5*h or h<3:return False
    rows=np.bincount(ys-ys.min());line=int(rows.argmax())
    return rows[:max(0,line-1)].sum()>rows[line+2:].sum() and rows[:max(0,line-1)].sum()>=2

def _small_marks(g,lines,d,where):
    """Small marks deep under the staff (where='low') or over it ('top'), with how far each
    stands from the row's other ink over its columns ('up' under, 'down' over)."""
    from scipy import ndimage
    ink=g<128;lab,_=ndimage.label(ink,np.ones((3,3)));out=[]
    for k,sl in enumerate(ndimage.find_objects(lab),1):
        if sl is None:continue
        h,w=sl[0].stop-sl[0].start,sl[1].stop-sl[1].start
        if (where=='low' and sl[0].start<=lines[4]+3.5*d) or (where=='top' and sl[0].stop>=lines[0]-.5*d) or h>2*d or w>8*d:continue
        n=int((lab[sl]==k).sum())
        if n>=4:out.append(dict(k=k,sl=sl,x=sl[1].start,w=w,h=h,n=n,cy=(sl[0].start+sl[0].stop)/2,hook=where=='low' and _hook_up(lab[sl]==k)))
    notes=ink&~np.isin(lab,[o['k'] for o in out])
    for o in out:
        cols=notes[:,max(0,o['x']-int(.5*d)):o['x']+o['w']+int(.5*d)]
        if where=='low':ys=np.where(cols[:o['sl'][0].start].any(1))[0];o['up']=o['sl'][0].start-(ys[-1] if len(ys) else -10**4)
        else:ys=np.where(cols[o['sl'][0].stop:].any(1))[0];o['down']=ys[0] if len(ys) else 10**4
    return out,lab

def drop_next_rows_marks(gs,lines,d):
    """The gap between two video rows holds the lower row's marks over its staff (accents,
    "3", "6", tuplet brackets, "+") once; both rows took them, so they hang again deep under
    the upper row. Regrouping puts the lower video row in one of the next four printed rows.
    A mark under a row goes when the same mark (size and ink) stands over one of them, with at
    least one more beside it at the same sideways shift and at the song's (or that pair's
    own) gap between rows; once a layer is shown to be the next row's, the like marks at its
    height go too. A mark within two staff spaces of this row's notes, or a bracket opening
    upward, is this row's and stays; marks lying close together go together or not at all.
    Returns the rows and how many marks went."""
    from scipy import ndimage
    near_=lambda a,t:not a['hook'] and a['up']>=2*d and t['down']+.5*d<a['up']
    like=lambda a,b,tol=.3:abs(a['w']-b['w'])<=tol*d+1 and abs(a['h']-b['h'])<=tol*d+1 and min(a['n'],b['n'])>=.75*max(a['n'],b['n'])
    def count(ii,low):  # pieces overlapping sideways are one mark ("6" in two pieces)
        n=0;end=-1e9
        for a,b in sorted((low[i]['x'],low[i]['x']+low[i]['w']) for i in ii):
            if a>end+.2*d:n+=1;end=b
            else:end=max(end,b)
        return n
    lows=[_small_marks(g,lines,d,'low') for g in gs];tops=[_small_marks(g,lines,d,'top')[0] for g in gs];cand=[]
    for r,(low,_) in enumerate(lows):
        for top in tops[r+1:r+5]:
            pairs=[(i,round(t['x']-a['x']),a['cy']-t['cy']) for i,a in enumerate(low) for t in top if like(a,t) and near_(a,t)];best={}
            for s0 in {s for _,s,_ in pairs}:
                hit={}
                for i,s,dy in pairs:
                    if abs(s-s0)<=.4*d:hit.setdefault(i,(s,dy))
                if len(hit)>len(best):best=hit
            if count(best,low)<2:continue
            # a widened or narrowed row drifts: each mark takes its nearest settled neighbour's shift
            grew=True
            while grew:
                grew=False
                for i,a in enumerate(low):
                    if i in best:continue
                    j=min(best,key=lambda j:abs(low[j]['x']-a['x']))
                    if abs(low[j]['x']-a['x'])>12*d:continue
                    t=next((t for t in top if abs(t['x']-(a['x']+best[j][0]))<=.5*d and like(a,t,.5) and near_(a,t)),None)
                    if t:best[i]=(t['x']-a['x'],a['cy']-t['cy']);grew=True
            cand.append((r,{i:dy for i,(s,dy) in best.items()}))
    if not cand:return list(gs),0
    sure=[dy for r,b in cand if len(b)>=3 for dy in b.values()] or [dy for r,b in cand for dy in b.values()];G=float(np.median(sure))
    okset={}
    for r,b in cand:
        ok=[i for i,dy in b.items() if abs(dy-G)<=.6*d]
        if count(ok,lows[r][0])<2:ok=[]
        gm=float(np.median(list(b.values())));own=[i for i,dy in b.items() if abs(dy-gm)<=.6*d]
        if count(own,lows[r][0])>=3 and len(own)>len(ok) and abs(gm-G)<=3*d:ok=own  # rows of a video are not evenly spaced
        if ok:okset.setdefault(r,set()).update(ok)
    out=list(gs);total=0
    for r,ok in okset.items():
        low,lab=lows[r];cy=float(np.median([low[i]['cy'] for i in ok]))
        ok|={i for i,a in enumerate(low) if abs(a['cy']-cy)<=.6*d and any(like(a,t) and near_(a,t) for x in tops[r+1:r+5] for t in x)}
        g=np.asarray(gs[r]).copy();region=np.zeros(g.shape,bool);region[int(lines[4]+3.5*d):]=True
        cl,_=ndimage.label(ndimage.binary_dilation(g<128,iterations=max(3,int(.8*d)))&region,np.ones((3,3)))
        sizes=ndimage.sum(np.ones(g.shape),lab,range(lab.max()+1));kids={}
        for kk in set(np.unique(lab[(g<128)&region]))-{0}:
            if sizes[kk]>=4:
                for q in set(np.unique(cl[lab==kk]))-{0}:kids.setdefault(q,set()).add(kk)
        okk={low[i]['k'] for i in ok};keep={q for q,ks in kids.items() if not ks<=okk}
        other=np.asarray(gs[r])<128;gone=0
        for i in ok:
            a=low[i];m=np.zeros(g.shape,bool);m[a['sl']]=lab[a['sl']]==a['k']
            if set(np.unique(cl[m]))&keep or (g[m]>=128).all():continue
            g[ndimage.binary_dilation(m,iterations=3)&~ndimage.binary_dilation(other&~ndimage.binary_dilation(m,iterations=1),iterations=1)]=255;gone+=1
            zone=ndimage.binary_dilation(m,iterations=max(3,int(.6*d)))  # specks it leaves close by
            for kk in set(np.unique(lab[zone&(np.asarray(gs[r])<150)]))-{0,a['k']}:
                mm=lab==kk
                if mm.sum()<4 and not(mm&~zone).any():g[ndimage.binary_dilation(mm,iterations=2)&zone]=255
        if gone:out[r]=g;total+=gone
    return out,total

def _arm(m,up=True):
    """A tuplet bracket arm: a thin line (it may slant a little) along its whole width with a
    hook at one end rising above it (up=True, "└" "┘") or falling below it. Not an accent ">"."""
    m=m if up else m[::-1];h,w=m.shape
    if w<1.2*h or h<3 or w<6 or m.any(0).mean()<.9:return False
    cols=m.any(0);bottom=np.array([np.where(m[:,x])[0].max() if cols[x] else -1 for x in range(w)]);top=np.array([np.where(m[:,x])[0].min() if cols[x] else h for x in range(w)])
    e=max(1,w//6);mid=slice(e,w-e)
    if np.ptp(bottom[mid])>max(3,.3*h) or (m[:,mid].sum(0)>3).any():return False
    return bool(min(top[:e].min(),top[-e:].min())<=float(np.median(bottom[mid]))-max(2,.4*h))

def _upper_brackets(g,lines,d,where):
    """Tuplet brackets opening upward ("└3┘") with their figure, over the staff (where='top')
    or under it ('low'): masks of groups holding nothing else (no note, no o, no bracket
    opening down, no figure with a hole)."""
    from scipy import ndimage
    ink=g<128;lab,_=ndimage.label(ink,np.ones((3,3)));zone=np.zeros(g.shape,bool)
    if where=='top':zone[:max(0,int(lines[0]-d))]=True
    else:zone[int(lines[4]+d):]=True
    small={};arms=set();down=set()
    for k,sl in enumerate(ndimage.find_objects(lab),1):
        if sl is None or sl[0].stop-sl[0].start>2*d or sl[1].stop-sl[1].start>10*d or not zone[sl][lab[sl]==k].all():continue
        m=lab[sl]==k;small[k]=sl
        if m.shape[1]>=1.2*d:
            if _arm(m):arms.add(k)
            if _arm(m,False):down.add(k)
    if not arms:return []
    cl,_=ndimage.label(ndimage.binary_dilation(np.isin(lab,list(small)),np.ones((3,3)),iterations=max(2,int(.6*d)))&zone,np.ones((3,3)));out=[]
    holed=lambda k:ndimage.binary_fill_holes(lab[small[k]]==k).sum()>=1.25*(lab[small[k]]==k).sum()
    for c in set(np.unique(cl[np.isin(lab,list(arms))]))-{0}:
        ks=set(np.unique(lab[(cl==c)&ink]))-{0}
        if not ks<=set(small) or ks&down or any(holed(k) for k in ks-arms):continue
        figures=0;end=-1e9
        for a,b in sorted((small[k][1].start,small[k][1].stop) for k in ks-arms):  # a figure in pieces is one
            if a>end+.6*d:figures+=1
            end=max(end,b)
        if figures<=len(ks&arms):out.append(np.isin(lab,list(ks)))
    return out

def drop_previous_rows_brackets(gs,lines,d):
    """The mirror of drop_next_rows_marks: the upper video row's foot tuplets ("└3┘" under its
    staff) stand again over the lower row. A bracket over a staff opens down to its notes, so
    one opening up is the upper row's; it goes with its figure when the four rows before show
    at least as many under their staff. Returns the rows and how many went."""
    from scipy import ndimage
    lows=[len(_upper_brackets(np.asarray(g),lines,d,'low')) for g in gs];out=list(gs);total=0
    for r,g in enumerate(gs):
        tops=_upper_brackets(np.asarray(g),lines,d,'top')
        if not tops or sum(lows[max(0,r-4):r])<len(tops):continue
        g=np.asarray(g).copy();other=g<128
        for m in tops:g[ndimage.binary_dilation(m,iterations=2)&~ndimage.binary_dilation(other&~m,iterations=1)]=255
        out[r]=g;total+=len(tops)
    return out,total

def repeatable_runs(g,lines):
    """Runs of columns equal to their right neighbour where the staff runs (staff lines,
    beams, rest bars, empty space): repeating or dropping one changes no symbol's shape."""
    a=g.astype(np.int16);same=np.abs(a[:,1:]-a[:,:-1]).max(0)<=24
    # where the staff runs: most of its lines show (on faint videos one may fade out)
    onstaff=(np.stack([g[max(0,int(np.floor(y))-1):int(np.ceil(y))+2].min(0) for y in lines])<200).sum(0)>=3
    # only thin horizontal strokes: inside a note head the middle columns repeat too
    dark=np.vstack([np.zeros((1,g.shape[1]),bool),g<160,np.zeros((1,g.shape[1]),bool)]).astype(np.int8)
    edges=np.diff(dark,axis=0);thin=np.ones(g.shape[1],bool)
    for x in np.where(same&onstaff[:-1])[0]:
        s_=np.where(edges[:,x]==1)[0];e_=np.where(edges[:,x]==-1)[0]
        thin[x]=len(s_)==0 or (e_-s_).max()<=.75*(lines[4]-lines[0])/4
    # a long stretch of equal columns is a rest bar or a beam, never a note head: it may
    # be thick (a multi-measure rest's bar)
    flat=same&onstaff[:-1]&onstaff[1:];xs=np.where(flat)[0];d=(lines[4]-lines[0])/4
    for run in (np.split(xs,np.where(np.diff(xs)>1)[0]+1) if len(xs) else []):
        if len(run)>=2*d:thin[run]=True;thin[run+1]=True
    ok=np.zeros(g.shape[1],bool);ok[:-1]=flat&thin[:-1]&thin[1:];xs=np.where(ok)[0]
    return np.split(xs,np.where(np.diff(xs)>1)[0]+1) if len(xs) else []

def _shares(total,weights):
    share=total*weights/weights.sum();k=np.floor(share).astype(int)
    for i in np.argsort(-(share-k))[:total-k.sum()]:k[i]+=1
    return k

def spread_row(g,width,lines):
    """Widen a row to `width` pixels by repeating repeatable columns, each run in proportion
    to its length; None when there is nowhere to add."""
    runs=repeatable_runs(g,lines)
    if not runs:return None
    pos={int(r[len(r)//2]):int(n) for r,n in zip(runs,_shares(width-g.shape[1],np.array([len(r) for r in runs],float))) if n}
    idx=[x for x in range(g.shape[1]) for _ in range(1+pos.get(x,0))]
    return g[:,idx]

def squeeze_row(g,width,lines):
    """Narrow an over-wide row toward `width` by dropping repeatable columns, keeping at least
    40% of every run (long rest bars give most); the result may still be wider."""
    runs=repeatable_runs(g,lines)
    room=np.array([max(0,len(r)-max(2,math.ceil(.4*len(r)))) for r in runs]);need=min(g.shape[1]-width,int(room.sum()))
    if need<=0:return g
    drop=np.zeros(g.shape[1],bool)
    for r,n in zip(runs,_shares(need,room.astype(float))):
        if n:lo=len(r)//2-n//2;drop[r[lo:lo+n]]=True
    return g[:,~drop]

def rows_of_measures(n,starts,pres,full,tight):
    """Four measures a row, and a new row wherever a video row's start carries a mark (in
    `starts`). A row that would stay wider than the usual four-measure row even with its
    spacing narrowed as far as it goes (`tight` widths; None for tablature, which is not
    narrowed) takes one measure fewer instead of being printed small."""
    def plain(limit):
        groups=[];g=[]
        for k in range(n):
            if g and (len(g)==4 or k in starts or (limit and pres[g[0]]+sum(tight[j] for j in g+[k])>limit)):groups.append(g);g=[]
            g.append(k)
        return groups+[g]
    four=[pres[g[0]]+sum(full[k] for k in g) for g in plain(None) if len(g)==4]
    return plain(float(np.median(four)) if four and tight is not None else None)

def edge_marks(target,left,right,anchor,d):
    """Writing above the staff that crosses a measure's left or right edge (a repeat count
    "X3" over a barline, "结尾solo" past the last one): the parts outside the measure, as
    (left part, right part) images the height of the space above the staff, or None."""
    from scipy import ndimage
    h=anchor-round(.3*d);g=np.asarray(target.crop((0,0,target.width,h)));a=g<180
    lab,_=ndimage.label(a,np.ones((3,3)));reach=round(12*d);parts=[]
    for lo,hi,edge in ((max(0,left-reach),left,left),(right,min(g.shape[1],right+reach),right)):
        mask=np.zeros(a.shape,bool)
        if 0<edge<g.shape[1]:
            for k,sl in enumerate(ndimage.find_objects(lab),1):
                if sl[1].start<edge<sl[1].stop and sl[0].stop-sl[0].start>=.5*d:mask[sl]|=lab[sl]==k
        mask=ndimage.binary_dilation(mask,iterations=1)[:,lo:hi]
        if not mask.any():parts.append(None);continue
        xs=np.where(mask.any(0))[0];x0,x1=(0,xs.max()+1) if edge==right else (xs.min(),hi-lo)  # from the edge outward
        part=np.where(mask,g[:,lo:hi],255)[:,x0:x1].astype(np.uint8)
        parts.append(Image.fromarray(part))
    return tuple(parts)

def export_pdf(job,state,options):
    rows=state['rows'];mark_repeats(job,rows);check=validation(rows);unchecked=options.get('unchecked')
    # unchecked: the person asked for the score anyway; it is filed apart and says so
    if check['issues'] and not unchecked:raise ScoreError('小节连续性尚未通过，请先修正标记的行。')
    report=auto_verify(job,rows)
    if not report['passed'] and not unchecked:raise ScoreError('自动校验未通过：'+'；'.join(x['message'] for x in report['failures'][:3]))
    measures=[];records=[];d=float(np.median([r['space'] for r in rows]))
    # Drums: one staff (anchor 8, height 17 spaces). Guitar/bass rows carry more
    # room above and below; all rows share the largest anchor and depth.
    tabrows=[r for r in rows if r.get('extent') is not None]
    anchor=max([round(8*d)]+[round(r['anchor']*d/r['space']) for r in tabrows])
    height=max([round(17*d)]+[anchor+round((r['height']-r['anchor'])*d/r['space']) for r in tabrows+[r for r in rows if r['height']>round(17*r['space'])+1]])  # a tightly packed drum row may be taller
    running=1  # unchecked scores are numbered in order: their own numbers did not add up
    heads={}  # first measure of a video row -> what stands above the staff at its start
    edges=[]  # per measure: writing above the staff crossing its left / right edge
    for r in rows:
        im=Image.open(job/'rows'/f"{r['id']}.png").convert('L')
        # Normalize each score to one staff size before combining measures.
        ratio=d/r['space']
        scaled=im.resize((round(im.width*ratio),round(im.height*ratio)),Image.Resampling.LANCZOS) if abs(ratio-1)>.001 else im
        target=Image.new('L',(scaled.width,height),255);target.paste(scaled,(0,anchor-round(r['anchor']*ratio)))
        left=0 if r['start']==1 else round(r['prefix']*ratio);number=running if unchecked else r['start']
        if r['start']!=1 or unchecked:heads[len(measures)]=row_head(target,round(r['prefix']*ratio),anchor,d)
        for b,span in zip(r['bars'],row_spans(r)):
            right=round((b+1)*ratio);piece=target.crop((left,0,right,height))
            # A multirest stays one printed measure that covers `span` bar numbers.
            records.append(dict(number=number,last_number=number+span-1,row=r['id'],source_time=r['time'],source_frame=r['frame'],source_box=[left,right],pixel_sha256=hashlib.sha256(piece.tobytes()).hexdigest()))
            measures.append((number,piece,target,r,ratio,span));edges.append(edge_marks(target,left,right,anchor,d));left=right;number+=span
        running=number
    covered=[n for v in measures for n in range(v[0],v[0]+v[5])]
    # From bar 1, always rising; a jump only where a repeated passage is numbered
    # again as played (validation above allows exactly that).
    assert covered and covered[0]==1 and all(b>a for a,b in zip(covered,covered[1:]))
    systems=[];number_font=ImageFont.truetype(NUMBER_FONT,max(10,round(1.65*d)))
    # four measures a row; a row of the video whose start carries a mark above the staff
    # (a repeat count "X3", a rehearsal box, text) also starts one here, so the mark is shown
    pres=[0 if v[0]==1 else round(v[3]['prefix']*v[4]) for v in measures];full=[v[1].width for v in measures]
    tight=None if tabrows else [w-sum(max(0,len(r)-max(2,math.ceil(.4*len(r)))) for r in repeatable_runs(np.asarray(v[1]),[anchor+i*d for i in range(5)])) for w,v in zip(full,measures)]
    groups=rows_of_measures(len(measures),{k for k in range(len(measures)) if heads.get(k,(None,False))[1]},pres,full,tight)
    for ks in groups:
        group=[measures[k] for k in ks];first=group[0];pre=0 if first[0]==1 else round(first[3]['prefix']*first[4]);width=pre+sum(x[1].width for x in group)
        out=Image.new('L',(width,height),255)
        reach=round(4.7*d) if first[3].get('extent') is None else round(first[3]['extent']*first[4]+.7*d)
        if pre:out.paste(first[2].crop((0,anchor-round(.5*d),pre,anchor+reach)),(0,anchor-round(.5*d)))
        if pre and ks[0] in heads:out.paste(heads[ks[0]][0].crop((0,0,min(pre,heads[ks[0]][0].width),anchor-round(.5*d))),(0,0))
        x=pre;at=[]
        for num,im,_,r,ratio,_span in group:
            out.paste(im,(x,0));assert out.crop((x,0,x+im.width,height)).tobytes()==im.tobytes();at.append(x);x+=im.width
        # a mark crossing a barline is whole when the measures beside it are the video's
        # neighbours; where the row breaks differently from the video, its other part is put back
        for j,k in enumerate(ks):
            lp,rp=edges[k];im=measures[k][1]
            if rp is not None and not(j+1<len(ks) and ks[j+1]==k+1 and measures[k+1][3] is measures[k][3]):
                need=at[j]+im.width+rp.width-out.width
                if need>0:wide=Image.new('L',(out.width+need,height),255);wide.paste(out,(0,0));out=wide
                box=(at[j]+im.width,0,at[j]+im.width+rp.width,rp.height);out.paste(ImageChops.darker(out.crop(box),rp),box[:2])
            if lp is not None and at[j]>0 and not(j and ks[j-1]==k-1 and measures[k-1][3] is measures[k][3]):
                x0=max(0,at[j]-lp.width);part=lp.crop((lp.width-(at[j]-x0),0,lp.width,lp.height))
                box=(x0,0,at[j],lp.height);out.paste(ImageChops.darker(out.crop(box),part),box[:2])
        ImageDraw.Draw(out).text((max(1,round(.45*d)),anchor-round(3.95*d)),str(first[0]),fill=0,font=number_font)
        if tabrows:
            # Guitar/bass row images carry wide crop margins; printed opaque, the
            # next system's white margin would cover this one. Trim to the ink.
            ys=np.where(np.asarray(out)<190)[0];pad=round(.6*d)
            out=out.crop((0,max(0,int(ys.min())-pad),out.width,min(out.height,int(ys.max())+pad+1)))
        systems.append((first[0],out,[n for v in group for n in range(v[0],v[0]+v[5])]))
    credit=job/'meta'/'credit.png'
    if credit.exists():
        # the arranger's credit sits by the first rows when the page starts; it is not the score's
        t=np.asarray(Image.open(credit))>0
        for i in range(min(2,len(systems))):
            clean=erase_credit(systems[i][1],t)
            if clean is not None:systems[i]=(systems[i][0],clean,systems[i][2])
    lines=[anchor+i*d for i in range(5)]
    if not tabrows:
        for i in range(len(systems)-1):
            out,gone=drop_next_rows_o(np.asarray(systems[i][1]),[np.asarray(x[1]) for x in systems[i+1:i+5]],d,lines,[lines]*4)
            if gone:systems[i]=(systems[i][0],Image.fromarray(out),systems[i][2])
        rows_=[np.asarray(x[1]) for x in systems];out,gone=drop_next_rows_marks(rows_,lines,d)
        if gone:systems=[(s,im if g is a else Image.fromarray(g),q) for (s,im,q),a,g in zip(systems,rows_,out)]
        rows_=[np.asarray(x[1]) for x in systems];out,gone=drop_previous_rows_brackets(rows_,lines,d)
        if gone:systems=[(s,im if g is a else Image.fromarray(g),q) for (s,im,q),a,g in zip(systems,rows_,out)]
    if tabrows:height=max(im.height for _,im,_ in systems)
    pdfmetrics.registerFont(TTFont('ScoreChinese',FONT,subfontIndex=0))
    title=str(options.get('title') or state['title'])[:100];artist=str(options.get('artist') or '')[:100]
    margin=float(options.get('margin',10));density=options.get('density','compact')
    if not 7<=margin<=22:raise ScoreError('页边距应在 7–22 mm 之间。')
    pagew,pageh=A4;left=margin*72/25.4;available=pagew-2*left
    nominal=float(np.median([im.width for _,im,_ in systems if im.width>80*d])) if any(im.width>80*d for _,im,_ in systems) else max(im.width for _,im,_ in systems)
    base=available/nominal
    if not tabrows:
        # every row reaches the right margin like the full ones: spacing (never symbols) is
        # widened, and an over-wide row is narrowed instead of printed small; a short last
        # row stays as it is
        for i,(start,im,seq) in enumerate(systems):
            g=np.asarray(im);w=g.shape[1]
            if w>nominal:g=squeeze_row(g,round(nominal),lines)
            elif w<nominal-2 and (i<len(systems)-1 or w/nominal>=.75):g=spread_row(g,round(nominal),lines)
            if g is not None and g.shape[1]!=w:systems[i]=(start,Image.fromarray(g),seq)
    cap=12 if density=='compact' else 10
    # Drum rows are 17 staff spaces tall; staff+tablature systems are taller,
    # so fewer of them fit a page. Retry with one fewer row if ink would touch.
    if tabrows:
        # Rows per page from the printed ink height (the row images carry empty
        # crop margins); the ink-collision check below still guards spacing.
        inkh=float(np.median([np.ptp(np.where(np.asarray(im)<190)[0]) for _,im,_ in systems]))
        cap=max(2,min(cap,int((pageh-34-left)/(inkh*base+10))))
    for attempt in range(cap):
        try:
            firstcap=cap-1
            remaining=len(systems);counts=[]
            if remaining<=firstcap:counts=[remaining]
            else:
                pagecount=1+math.ceil((remaining-firstcap)/cap)
                # Balance the pages; avoid a nearly empty final sheet.
                q,rem=divmod(remaining,pagecount);counts=[q+(i<rem) for i in range(pagecount)]
                if counts[0]>firstcap:counts[0]-=1;counts[-1]+=1
            kind={'guitar':'吉他谱','bass':'贝斯谱'}.get(state.get('instrument'),'鼓谱')
            name=''.join(ch for ch in title if ch not in '/\\:\0').strip()[:80] or kind
            target=job/(name+f'_A4{kind}.pdf');temp=job/'export.tmp.pdf';c=canvas.Canvas(str(temp),pagesize=A4,pageCompression=1)
            c.setTitle(title);c.setAuthor(artist);c.setSubject('原视频谱面提取；每行四小节；'+str(state.get('source_url','')))
            layout=[];idx=0
            for p,count in enumerate(counts,1):
                if p==1:
                    head=job/'meta'/'header.png';head_info=read_json(job/'meta'/'header.json') if head.exists() else None
                    if head_info:
                        # the heading as the video prints it, at the score's scale
                        him=Image.open(head);hw,hh=min(available,him.width*base),min(available,him.width*base)*him.height/him.width
                        hx=max(left,min(pagew-left-hw,left+head_info['left']*base))
                        c.drawImage(ImageReader(him),hx,pageh-24-hh,width=hw,height=hh);top=min(pageh-94,pageh-24-hh-8)
                    else:
                        c.setFont('ScoreChinese',22);c.drawCentredString(pagew/2,pageh-40,title)
                        c.setFont('ScoreChinese',10);c.drawCentredString(pagew/2,pageh-59,artist)
                        top=pageh-94
                        tempo=options.get('tempo','')
                        if str(tempo).isdigit() and 20<=int(tempo)<=400:
                            c.saveState();c.translate(left+6,pageh-79);c.setFillColorRGB(0,0,0);c.ellipse(0,0,4.5,3.3,stroke=0,fill=1);c.setLineWidth(.7);c.line(4.1,1.5,4.1,12);c.setFont('Times-Roman',10);c.drawString(10,0,f'= {int(tempo)}');c.restoreState()
                else:
                    c.setFont('ScoreChinese',9);c.drawString(left,pageh-19,title);c.drawRightString(pagew-left,pageh-19,artist);top=pageh-34
                endtop=left+height*base+12
                pitch=min((top-endtop)/max(1,count-1),height*base+13) if count>1 else 0
                previous=None
                for j,(start,im,seq) in enumerate(systems[idx:idx+count]):
                    scale=min(base,available/im.width);ytop=top-j*pitch;dh=im.height*scale;dw=im.width*scale
                    ys,xs=np.where(np.asarray(im)<190);inktop=ytop-int(ys.min())*scale;inkbottom=ytop-int(ys.max())*scale
                    if inkbottom<left-1:raise ScoreError('当前行距过小，请选择舒适排版或减小页边距。')
                    if previous is not None and previous-inktop<4:raise ScoreError('谱行过于拥挤，请选择舒适排版。')
                    c.drawImage(ImageReader(im),left,ytop-dh,width=dw,height=dh)
                    layout.append(dict(page=p,start=start,measures=seq,size=list(im.size),sha256=hashlib.sha256(im.tobytes()).hexdigest(),source_rows=sorted({x['row'] for x in records if x['number'] in seq})))
                    previous=inkbottom
                c.setFont('Times-Roman',8);c.drawCentredString(pagew/2,16,f'{p} / {len(counts)}');c.showPage();idx+=count
            c.save()
            break
        except ScoreError as e:
            if '拥挤' not in str(e) or cap<=2:raise  # fewer rows per page, more room between them
            cap-=1
    # Independently read the PDF and require every embedded system image to be pixel-identical.
    reader=PdfReader(str(temp))
    for p,page in enumerate(reader.pages,1):
        images=[x.image.convert('L') for x in page.images]
        for item in [x for x in layout if x['page']==p]:
            if not any(list(im.size)==item['size'] and hashlib.sha256(im.tobytes()).hexdigest()==item['sha256'] for im in images):
                temp.unlink(missing_ok=True);raise ScoreError('PDF 图像校验未通过，请重新导出。')
    temp.replace(target)
    audit=dict(pages=len(counts),measures=len(covered),printed_measures=len(measures),multirests=[dict(start=v[0],end=v[0]+v[5]-1,row=v[3]['id']) for v in measures if v[5]>1],systems=len(systems),measures_per_system=4,last_system=systems[-1][2],embedded_images_verified=len(systems),model_api_calls=0,pdf_sha256=hashlib.sha256(target.read_bytes()).hexdigest(),provenance=records,layout=layout)
    try:
        previews=json.loads(run(['/usr/bin/osascript','-l','JavaScript',str(ROOT/'preview.js'),str(target),str(job/'preview')],60))
        if len(previews)!=len(counts):raise ScoreError('预览页数不一致')
        for name in previews:
            im=Image.open(job/name).convert('RGB')
            if im.width<200 or max(hi-lo for lo,hi in im.getextrema())<50:raise ScoreError('预览图像为空')
        audit['preview_files']=previews
    except (ScoreError,ValueError,OSError) as e:
        audit['preview_files']=[];audit['preview_error']='预览暂不可用，可下载 PDF 查看。'
    save_json(job/'audit.json',audit)
    return target.name,audit


def settle_gap_marks(job,rows):
    """The gap between two video rows holds the lower row's marks over its staff (o, accents,
    "3", "┌3┐", beams of high notes). Where each row's crop stops depends on the blank lines
    it finds, so such a mark can land in both rows, or in the upper row alone. A frame showing
    both rows gives their distance, so every mark under the upper row has one exact place in
    the lower row's image: a mark away from the upper row's notes that is there too is printed
    twice and leaves the upper row; a small one the lower row lacks, standing nearer to the lower
    row's notes, moves there. Brackets opening upward and marks within two spaces of the
    upper row's notes are the upper row's; hairpins and writing stay where they are; the
    upper row's brackets found over the lower staff go back the same way.
    Returns how many marks left the upper row and how many of them moved."""
    from scipy import ndimage
    gone=moved=0
    order=[r for r in sorted(rows,key=lambda r:r['start']) if not r.get('staves') and r.get('extent') is None]
    for U,L in zip(order,order[1:]):
        d=float(U['space'])
        if abs(float(L['space'])-d)>.05*d or U['start']+sum(row_spans(U))!=L['start']:continue
        at={p['frame']:p['y'] for p in L.get('alternatives') or []}
        gaps=[at[p['frame']]-p['y'] for p in U.get('alternatives') or [] if p['frame'] in at]
        if not gaps:continue
        G=int(round(float(np.median(gaps))))
        if not 7*d<=G<=30*d:continue
        pu,pl=job/'rows'/f"{U['id']}.png",job/'rows'/f"{L['id']}.png"
        gu=np.asarray(Image.open(pu).convert('L')).copy();gl=np.asarray(Image.open(pl).convert('L')).copy()
        an=int(U['anchor']);an2=int(L['anchor']);dx=int(U['left'])-int(L['left']);dy=an2-an-G;lim=an+4*d+2.4*d
        # inside each image's own crop, clear of its edges: a mark put on an edge would be cut by it
        ltop=an2+max(int(L.get('top',-an2)),-an2)+3;ubottom=an+int(U.get('bottom',10**4))-3
        ink=gu<200;lab,_=ndimage.label(ink,np.ones((3,3)));keep=np.zeros(ink.shape,bool)
        for k,sl in enumerate(ndimage.find_objects(lab),1):
            if sl is not None and sl[0].start>=lim and ((lab[sl]==k).sum()>=6 or gu[sl].min()<=150):keep[sl]|=lab[sl]==k
        notes=ink&~keep
        lower=gl<200;cl,n=ndimage.label(ndimage.binary_dilation(keep,iterations=max(2,int(.3*d))),np.ones((3,3)))
        groups=[]
        for sl in ndimage.find_objects(cl):
            ys,xs=np.where(keep[sl])
            if not len(ys):continue
            y0,y1,x0,x1=sl[0].start+int(ys.min()),sl[0].start+int(ys.max())+1,sl[1].start+int(xs.min()),sl[1].start+int(xs.max())+1
            m=keep[y0:y1,x0:x1];h,w=m.shape;line=int(m.sum(1).argmax());up=m[:max(0,line-1)].sum();dn=m[line+2:].sum()
            groups.append(dict(y0=y0,y1=y1,x0=x0,x1=x1,m=m,w=w,h=h,hook=w>=.8*h and w>=.4*d and m[line].sum()>=.5*w and up>dn and up>=2 and float(np.median(m.sum(0)))<.3*d,
                               down=w>=.8*h and w>=.4*d and m[line].sum()>=.5*w and dn>up and dn>=2))  # a beam is thick, an arm a thin line
        own=[g for g in groups if g['hook']];grew=True
        while grew:  # the digit and the other arm of a bracket under this row
            grew=False
            for g in groups:
                if g in own:continue
                if not g['down'] and any(abs(g['y0']+g['y1']-o['y0']-o['y1'])/2<=.8*d and g['x0']-o['x1']<=2.2*d and o['x0']-g['x1']<=2.2*d for o in own):own.append(g);grew=True
        changed=False
        def place(g):
            """Where a mark falls in the lower image: None when off it or on its staff."""
            t=(g['y0']+dy,g['y1']+dy,g['x0']+dx,g['x1']+dx)
            return None if t[0]<ltop or t[2]<0 or t[3]>lower.shape[1] or t[1]>an2 else t
        for g in groups:
            t=place(g);g['go']=None
            if t is None:continue
            near=ndimage.binary_dilation(lower[t[0]:t[1],t[2]:t[3]],iterations=2);g['same']=(g['m']&near).sum()>=.7*g['m'].sum()
            if g in own:continue
            cols=notes[:g['y0'],max(0,g['x0']-int(.5*d)):g['x1']+int(.5*d)];ys=np.where(cols.any(1))[0];dU=g['y0']-int(ys[-1]) if len(ys) else 10**4
            if dU<2*d:continue
            g['far']=True
            if g['same']:g['go']='drop'
            elif g['w']<=3*d and g['h']<=2.2*d and not lower[max(0,t[0]-2):t[1]+2,max(0,t[2]-2):t[3]+2].any():
                below=lower[t[1]:an2,max(0,t[2]-int(.5*d)):t[3]+int(.5*d)];ys=np.where(below.any(1))[0]
                if (int(ys[0]) if len(ys) else an2-t[1])<=dU+d:g['go']='move'
        # marks standing close together on one level go together or not at all
        seen=set()
        for i,g in enumerate(groups):
            if i in seen:continue
            team=[i];seen.add(i)
            for j in team:
                for k,o in enumerate(groups):
                    if k not in seen and abs(o['y0']+o['y1']-groups[j]['y0']-groups[j]['y1'])/2<=.8*d and o['x0']-groups[j]['x1']<=1.2*d and groups[j]['x0']-o['x1']<=1.2*d:team.append(k);seen.add(k)
            members=[groups[k] for k in team]
            if any(x['down'] for x in members) and not any(x in own or place(x) is None for x in members) and sum(bool(x.get('same')) for x in members)>=.6*len(members):
                for x in members:  # a bracket opening downward is over the notes below it, however near this row's stems
                    x['far']=True;x['go']=x['go'] or ('drop' if x.get('same') else None)
            if sum(bool(x['go']) for x in members)>=.6*len(members) and all(x['go'] or x.get('far') for x in members):
                for x in members:  # a run of brackets the lower row shows most of: the rest are its too
                    if not x['go']:
                        t=place(x);x['go']='drop' if lower[max(0,t[0]-2):t[1]+2,max(0,t[2]-2):t[3]+2].any() else 'move'
            else:
                for x in members:x['go']=None
        for g in groups:
            y0,y1,x0,x1,m=g['y0'],g['y1'],g['x0'],g['x1'],g['m']
            if not g['go']:continue
            if g['go']=='move':
                ty0,ty1,tx0,tx1=place(g)
                gl[ty0:ty1,tx0:tx1]=np.minimum(gl[ty0:ty1,tx0:tx1],np.where(m,gu[y0:y1,x0:x1],255));lower[ty0:ty1,tx0:tx1]|=m;moved+=1
            mask=np.zeros(ink.shape,bool);mask[y0:y1,x0:x1]=m
            others=ink&~mask
            gu[ndimage.binary_dilation(mask,iterations=2)&~ndimage.binary_dilation(others,iterations=1)]=255;gone+=1;changed=True
        # the other way: the upper row's brackets ("└3┘" opens upward, to its notes) over the lower
        # staff. Printed twice, they leave the lower row; only there, they go back up. A bracket
        # and its digit move whole; a piece touching anything else leaves the group where it is.
        top=gl<200;tl,_=ndimage.label(top,np.ones((3,3)));pieces=[]
        for k,sl in enumerate(ndimage.find_objects(tl),1):
            if sl is None or sl[0].stop>an2-.4*d or sl[1].stop-sl[1].start>8*d or sl[0].stop-sl[0].start>2.2*d:continue
            m=tl[sl]==k
            if m.sum()<6:continue
            h,w=m.shape;line=int(m.sum(1).argmax());up=m[:max(0,line-1)].sum();dn=m[line+2:].sum();arm=w>=.8*h and w>=.4*d and m[line].sum()>=.5*w and float(np.median(m.sum(0)))<.3*d
            pieces.append(dict(k=k,y0=sl[0].start,y1=sl[0].stop,x0=sl[1].start,x1=sl[1].stop,m=m,hook=arm and up>dn and up>=2,down=arm and dn>up and dn>=2))
        seen=set()
        for i,q in enumerate(pieces):
            if i in seen or not q['hook']:continue
            team=[i];seen.add(i)
            for j in team:
                for k,o in enumerate(pieces):
                    if k not in seen and not o['down'] and abs(o['y0']+o['y1']-pieces[j]['y0']-pieces[j]['y1'])/2<=.8*d and o['x0']-pieces[j]['x1']<=1.2*d and pieces[j]['x0']-o['x1']<=1.2*d:team.append(k);seen.add(k)
            members=[pieces[k] for k in team];go=[]
            for o in members:
                y0,y1,x0,x1=o['y0']-dy,o['y1']-dy,o['x0']-dx,o['x1']-dx
                if y0<lim-d or y1>min(ink.shape[0],ubottom) or x0<0 or x1>ink.shape[1]:go=None;break
                near=ndimage.binary_dilation(ink[y0:y1,x0:x1],iterations=2);go.append((o,y0,y1,x0,x1,(o['m']&near).sum()>=.7*o['m'].sum()))
            if not go or sum(x[5] for x in go)<.6*len(go):
                if not go or any(ink[max(0,x[1]-2):x[2]+2,max(0,x[3]-2):x[4]+2].any() for x in go):continue
            for o,y0,y1,x0,x1,same in go:
                if not same and not ink[y0:y1,x0:x1].any():
                    gu[y0:y1,x0:x1]=np.minimum(gu[y0:y1,x0:x1],np.where(o['m'],gl[o['y0']:o['y1'],o['x0']:o['x1']],255));moved+=1
                mask=tl==o['k'];gl[ndimage.binary_dilation(mask,iterations=2)&~ndimage.binary_dilation(top&~mask,iterations=1)]=255;gone+=1;changed=True
        if changed:
            Image.fromarray(gu).save(pu);Image.fromarray(gl).save(pl)
    return gone,moved

def auto_finish(job,rows,fallback_title,source_url='',progress=lambda n,m:None):
    """Shared end of the pipeline for single imports and batches: read title,
    artist and tempo, verify automatically, export the PDF when every check passes."""
    progress(92,'识别歌名、艺人与速度')
    info=read_json(job/'source-info.json') if (job/'source-info.json').exists() else {}
    meta=read_metadata(job,read_json(job/'candidates.json'),info.get('title'))
    progress(95,'自动校验小节、裁切与首尾')
    gap_marks=settle_gap_marks(job,rows)
    report=auto_verify(job,rows)
    options=dict(title=meta.get('title') or fallback_title,artist=meta.get('artist') or '',tempo=str(meta.get('tempo') or ''),density='compact',margin=10)
    result=dict(metadata=meta,verification=report,options=options,filename=None,audit=None,gap_marks=gap_marks)
    if report['passed']:
        progress(97,'排版 PDF 并校验每一行图像')
        result['filename'],result['audit']=export_pdf(job,dict(title=fallback_title,rows=rows,source_url=source_url),options)
        progress(99,'评估难度并写难度说明')
        import difficulty
        result['difficulty_doc'],result['difficulty']=difficulty.make(job,rows,options['title'],options['artist'],options['tempo'])
    return result
