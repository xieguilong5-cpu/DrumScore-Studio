#!/usr/bin/env python3
from __future__ import annotations
import argparse, copy, html, json, mimetypes, os, re, secrets, shutil, subprocess, threading, time, traceback, urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import engine, batch, youtube_login, bili_login, autoquit
bili_login.ON_SIGNED_IN=batch.signed_in_again
ROOT=Path(__file__).resolve().parent;JOBS=ROOT/'data/jobs';JOBS.mkdir(parents=True,exist_ok=True)
TOKEN=secrets.token_urlsafe(32);LOCK=threading.RLock();PROCESSING=threading.Lock();CANCELS={}

class APIError(Exception):
    def __init__(self,message,status=400):self.message=message;self.status=status

def job_path(jid):
    if not re.fullmatch(r'[a-z0-9-]{4,64}',jid):raise APIError('任务编号无效。',404)
    path=JOBS/jid
    if not (path/'state.json').exists():raise APIError('找不到这个任务。',404)
    return path

def get_state(jid):return engine.read_json(job_path(jid)/'state.json')

def put_state(path,state):
    state['updated']=time.time();state['revision']=state.get('revision',0)+1
    engine.save_json(path/'state.json',state)

def summary(state):
    return {k:state.get(k) for k in ['id','title','status','progress','message','updated','created','revision','pdf','audit_summary','source_url','error','kind','instrument']}

def instrument_of(value):
    value=str(value or 'drums')
    if value not in engine.INSTRUMENTS:raise APIError('请选择鼓、吉他或贝斯。')
    return value

def new_job(title=None,instrument='drums'):
    title=title or {'guitar':'新吉他谱','bass':'新贝斯谱'}.get(instrument,'新鼓谱')
    jid=secrets.token_hex(8);path=JOBS/jid;path.mkdir()
    state=dict(id=jid,title=title,status='queued',progress=0,message='准备处理',created=time.time(),revision=0,rows=[],options={},instrument=instrument)
    put_state(path,state);return jid,path

AUDIT_KEYS=['pages','measures','systems','last_system','embedded_images_verified','model_api_calls','pdf_sha256']
def finish(jid,path,rows,progress,message_prefix=''):
    """Read title/artist/tempo, verify automatically, and export when every check passes."""
    with LOCK:state=get_state(jid)
    result=engine.auto_finish(path,rows,state['title'],state.get('source_url',''),progress)
    report=result['verification'];audit=result['audit']
    with LOCK:state=get_state(jid)
    state.update(rows=rows,metadata=result['metadata'],verification=report,options=result['options'],check=engine.validation(rows),pdf=None,previews=[],error=None)
    if audit:
        state.update(difficulty=result.get('difficulty'),difficulty_doc=result.get('difficulty_doc'))
        state.update(status='ready',progress=100,pdf=result['filename'],previews=audit.get('preview_files',[]),preview_error=audit.get('preview_error'),audit_summary={k:audit[k] for k in AUDIT_KEYS},message=message_prefix+f"自动校验通过：{audit['measures']} 小节，{audit['pages']} 页 A4")
    else:
        state.update(status='review',progress=100,message=message_prefix+f"自动校验发现 {len(report['failures'])} 处问题，未导出："+'；'.join(x['message'] for x in report['failures'][:3]))
    with LOCK:put_state(path,state)

def analyze(jid,source=None,url=None):
    path=job_path(jid);cancel=CANCELS.setdefault(jid,threading.Event())
    def progress(n,message):
        if cancel.is_set():raise engine.Cancelled('任务已取消，可以重新导入。')
        with LOCK:
            state=get_state(jid);state.update(status='processing',progress=n,message=message)
            if (path/'source-info.json').exists():
                info=engine.read_json(path/'source-info.json');state.update(title=info['title'],source_url=info['url'])
            put_state(path,state)
    try:
        with PROCESSING:
            progress(1,'准备读取视频')
            if url:
                if re.search(r'bilibili\.com|b23\.tv|\bBV[0-9A-Za-z]{10}\b',url) or not re.search(r'https?://',url):source,title,source_url=engine.download_bilibili(url,path,progress)
                else:source,title,source_url=batch.fetch_video(url,path,lambda m:progress(5,m),cancel.is_set)
                with LOCK:
                    state=get_state(jid);state.update(title=title,source_url=source_url);put_state(path,state)
            rows=engine.detect_video(path,source,progress,get_state(jid).get('instrument','drums'))
            finish(jid,path,rows,progress)
    except Exception as e:
        traceback.print_exc()
        with LOCK:
            state=get_state(jid);state.update(status='cancelled' if isinstance(e,engine.Cancelled) else 'error',error=str(e),message=str(e));put_state(path,state)

def redetect_job(jid):
    path=job_path(jid);cancel=CANCELS.setdefault(jid,threading.Event())
    def progress(n,message):
        if cancel.is_set():raise engine.Cancelled('已取消重新整理，原来的谱行保持不变。')
        with LOCK:
            state=get_state(jid);state.update(status='processing',progress=n,message=message);put_state(path,state)
    with LOCK:old=copy.deepcopy(get_state(jid))
    try:
        with PROCESSING:
            progress(5,'按新版规则重新整理已保存的画面')
            rows,kept=engine.redetect(path,old['rows'],progress,old.get('instrument','drums'))
            finish(jid,path,rows,progress,'已按新版规则重新整理。')
    except Exception as e:
        traceback.print_exc()
        with LOCK:
            state=get_state(jid);state.update(status=old['status'],progress=100,rows=old['rows'],message=f'重新整理未完成：{e}。原来的谱行保持不变。');put_state(path,state)

class Handler(BaseHTTPRequestHandler):
    server_version='ScoreWorkshop/2.0'
    def log_message(self,format,*args):pass
    def send_bytes(self,data,typ='application/json; charset=utf-8',code=200,headers=None):
        self.send_response(code);self.send_header('Content-Type',typ);self.send_header('Content-Length',str(len(data)));self.send_header('X-Content-Type-Options','nosniff');self.send_header('X-Frame-Options','SAMEORIGIN');self.send_header('Cache-Control','no-store');self.send_header('Referrer-Policy','no-referrer')
        for k,v in (headers or {}).items():self.send_header(k,v)
        self.end_headers()
        try:self.wfile.write(data)
        except (BrokenPipeError,ConnectionResetError):pass
    def send_media(self,target):
        size=target.stat().st_size;start=0;end=size-1;status=200
        header=self.headers.get('Range','')
        if header:
            match=re.fullmatch(r'bytes=(\d*)-(\d*)',header)
            if not match or not any(match.groups()):return self.send_bytes(b'',code=416,headers={'Content-Range':f'bytes */{size}'})
            if match.group(1):start=int(match.group(1));end=min(end,int(match.group(2))) if match.group(2) else end
            else:start=max(0,size-int(match.group(2)))
            if start>=size or end<start:return self.send_bytes(b'',code=416,headers={'Content-Range':f'bytes */{size}'})
            status=206
        self.send_response(status);self.send_header('Content-Type',mimetypes.guess_type(target.name)[0] or 'application/octet-stream');self.send_header('Content-Length',str(end-start+1));self.send_header('Accept-Ranges','bytes');self.send_header('X-Content-Type-Options','nosniff');self.send_header('Cache-Control','no-store')
        if status==206:self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
        self.end_headers()
        try:
            with target.open('rb') as f:
                f.seek(start);left=end-start+1
                while left:
                    data=f.read(min(left,262144))
                    if not data:break
                    self.wfile.write(data);left-=len(data)
        except (BrokenPipeError,ConnectionResetError):pass
    def json(self,value,code=200):self.send_bytes(json.dumps(value,ensure_ascii=False).encode(),code=code)
    def request_json(self):
        n=int(self.headers.get('Content-Length','0'))
        if n>1024*1024:raise APIError('请求内容过大。',413)
        try:return json.loads(self.rfile.read(n))
        except (ValueError,UnicodeError):raise APIError('请求格式无效。')
    def check_host(self):
        if self.headers.get('Host') not in {f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}'}:raise APIError('仅接受本机访问。',403)
    def auth(self):
        self.check_host()
        if self.headers.get('X-App-Token')!=TOKEN:raise APIError('页面已过期，请刷新后重试。',403)
        origin=self.headers.get('Origin')
        if origin and origin not in {f'http://127.0.0.1:{self.server.server_port}',f'http://localhost:{self.server.server_port}'}:raise APIError('仅接受本机页面操作。',403)
    def do_GET(self):self.handle_request(False)
    def do_POST(self):self.handle_request(True)
    def do_PUT(self):self.handle_request(True)
    def handle_request(self,mutating):
        try:
            self.check_host()
            if self.path.startswith('/api/page/'):
                # the page's "still open" / "closed" signals; the closing one is a beacon,
                # which cannot carry headers, so the token comes in the query
                p=urllib.parse.urlparse(self.path);q=urllib.parse.parse_qs(p.query)
                if not mutating or q.get('t',[''])[0]!=TOKEN:raise APIError('页面已过期，请刷新后重试。',403)
                if p.path=='/api/page/beat':autoquit.beat(q.get('id',[''])[0][:40])
                elif p.path=='/api/page/bye':autoquit.bye(q.get('id',[''])[0][:40])
                else:raise APIError('找不到这个操作。',404)
                return self.json({'ok':True})
            if mutating:self.auth()
            parsed=urllib.parse.urlparse(self.path);parts=[urllib.parse.unquote(p) for p in parsed.path.strip('/').split('/')];query=urllib.parse.parse_qs(parsed.query)
            if not mutating:
                if parsed.path=='/api/health':return self.json({'app':'鼓谱工坊','version':'2.0.0-nc','instance':__import__('hashlib').sha256(str(ROOT).encode()).hexdigest(),'model_api_calls':0})
                if parsed.path=='/api/youtube-login':return self.json(youtube_login.status())
                if parsed.path=='/api/bili-login':return self.json(bili_login.status())
                if parsed.path=='/bili-login-qr.png':
                    if not bili_login.QR.exists():raise APIError('二维码已过期。',404)
                    return self.send_bytes(bili_login.QR.read_bytes(),'image/png',headers={'Cache-Control':'no-store'})
                if parsed.path=='/api/batches':
                    with batch.LOCK:return self.json(sorted([batch.summary(engine.read_json(p)) for p in batch.BATCHES.glob('*/state.json')] if batch.BATCHES.exists() else [],key=lambda s:s.get('updated',0),reverse=True))
                if len(parts)==3 and parts[:2]==['api','batches']:
                    with batch.LOCK:return self.json(batch.load(parts[2]))
                if len(parts)>=3 and parts[0]=='batch-files':
                    state=batch.load(parts[1]);folder=Path(state.get('output_dir') or '/nonexistent').resolve();target=(folder/'/'.join(parts[2:])).resolve()
                    # the batch folder or one of its stage folders, nothing else
                    if not target.is_relative_to(folder) or len(target.relative_to(folder).parts)>2 or not target.is_file() or target.suffix.lower() not in {'.pdf','.csv','.txt'}:raise APIError('找不到文件。',404)
                    return self.send_bytes(target.read_bytes(),{'.pdf':'application/pdf','.csv':'text/csv; charset=utf-8','.txt':'text/plain; charset=utf-8'}[target.suffix.lower()],headers={'Content-Disposition':"inline; filename*=UTF-8''"+urllib.parse.quote(target.name)})
                if parsed.path=='/api/jobs':
                    with LOCK:
                        states=[]
                        for p in JOBS.glob('*/state.json'):
                            try:
                                state=engine.read_json(p)
                                if state.get('kind')!='audio':states.append(summary(state))
                            except (ValueError,OSError):pass
                    return self.json(sorted(states,key=lambda s:s.get('updated',0),reverse=True))
                if len(parts)==3 and parts[:2]==['api','jobs']:
                    with LOCK:
                        state=get_state(parts[2])
                        if state.get('kind')=='audio':raise APIError('音乐转鼓谱功能已移除。',410)
                        if state.get('rows'):engine.mark_repeats(job_path(parts[2]),state['rows'])
                        state['check']=engine.validation(state['rows']) if state.get('rows') else None
                        state['video_retry_available']=state.get('status') in {'error','cancelled'} and bool(state.get('source_input') or state.get('source_url') or state.get('source_filename'))
                        partial=job_path(parts[2])/'source.mp4.part';state['downloaded_bytes']=partial.stat().st_size if partial.exists() else 0
                    return self.json(state)
                if len(parts)>=3 and parts[0]=='assets':
                    path=job_path(parts[1]);rel=Path(*parts[2:]);target=(path/rel).resolve()
                    if not target.is_relative_to(path.resolve()) or not target.is_file():raise APIError('找不到文件。',404)
                    if get_state(parts[1]).get('recognition_rejected') and target.suffix.lower() in {'.pdf','.mp4','.mid','.musicxml'}:
                        raise APIError('这份识别结果已确认错误，成品下载已停用；原音频、原始预测与校验记录仍可查看。',422)
                    if target.suffix.lower() not in {'.png','.jpg','.pdf','.mp4','.mov','.json','.wav','.m4a','.mp3','.flac','.mid','.musicxml','.svg'}:raise APIError('不支持的文件类型。',404)
                    if target.suffix.lower() in {'.mp4','.mov','.wav','.m4a','.mp3','.flac'}:return self.send_media(target)
                    headers={}
                    if target.suffix.lower()=='.pdf':headers['Content-Disposition']="inline; filename*=UTF-8''"+urllib.parse.quote(target.name)
                    return self.send_bytes(target.read_bytes(),mimetypes.guess_type(target.name)[0] or 'application/octet-stream',headers=headers)
                name='index.html' if parsed.path=='/' else parsed.path.lstrip('/')
                if name not in {'index.html','app.js','batch.js','style.css'}:raise APIError('页面不存在。',404)
                target=ROOT/'static'/name;data=target.read_bytes()
                if name=='index.html':data=data.replace(b'__APP_TOKEN__',TOKEN.encode())
                return self.send_bytes(data,mimetypes.guess_type(target.name)[0]+'; charset=utf-8')
            if parsed.path=='/api/batches':
                data=self.request_json();limit=data.get('limit')
                limit=int(limit) if str(limit or '').isdigit() and int(limit)>0 else None
                return self.json(batch.summary(batch.create(data.get('source',''),limit,bool(data.get('only_scores',True)),bool(data.get('use_browser_cookies',False)))),202)
            if parsed.path=='/api/youtube-login':
                try:return self.json(youtube_login.open_login())
                except OSError as e:raise APIError(str(e))
            if parsed.path=='/api/bili-login':
                try:return self.json(bili_login.start())
                except (OSError,ValueError,KeyError,subprocess.SubprocessError) as e:raise APIError(f'B 站登录二维码获取失败：{e}')
            if parsed.path=='/api/bili-logout':return self.json(bili_login.logout())
            if len(parts)==4 and parts[:2]==['api','batches']:
                if parts[3]=='open':
                    state=batch.load(parts[2]);folder=Path(state.get('output_dir') or '')
                    if not folder.is_dir():raise APIError('还没有生成文件夹。',404)
                    subprocess.Popen(['/usr/bin/open',str(folder)]);return self.json({'ok':True})
                if parts[3] not in {'pause','resume','retry','regrade','cookies-on','cookies-off'}:raise APIError('找不到这个操作。',404)
                return self.json(batch.summary(batch.control(parts[2],parts[3])))
            if parsed.path=='/api/import-url':
                data=self.request_json();url=str(data.get('url','')).strip();instrument=instrument_of(data.get('instrument'))
                if not url:raise APIError('请先粘贴视频链接。')
                jid,path=new_job(instrument=instrument);state=get_state(jid);state['source_input']=url;put_state(path,state);threading.Thread(target=analyze,args=(jid,),kwargs={'url':url},daemon=True).start();return self.json({'id':jid},202)
            if parsed.path=='/api/upload':
                length=int(self.headers.get('Content-Length','0'))
                if length<=0 or length>1024**3:raise APIError('请选择小于 1 GB 的视频。',413)
                name=urllib.parse.unquote(self.headers.get('X-Filename','video.mp4'));ext=Path(name).suffix.lower();instrument=instrument_of(self.headers.get('X-Instrument'))
                if ext not in {'.mp4','.mov','.mkv','.webm','.m4v','.avi'}:raise APIError('请选择 MP4、MOV、MKV、WEBM、M4V 或 AVI 视频。')
                jid,path=new_job(Path(name).stem,instrument);source=path/('source'+ext)
                remain=length
                with source.open('wb') as f:
                    while remain:
                        block=self.rfile.read(min(1024*1024,remain))
                        if not block:source.unlink(missing_ok=True);raise APIError('上传中断，请重新选择视频。')
                        f.write(block);remain-=len(block)
                state=get_state(jid);state['source_filename']=source.name;put_state(path,state);threading.Thread(target=analyze,args=(jid,source),daemon=True).start();return self.json({'id':jid},202)
            if len(parts)>=4 and parts[:2]==['api','jobs']:
                jid=parts[2];path=job_path(jid);action=parts[3];data=self.request_json()
                with LOCK:
                    state=get_state(jid)
                    if state.get('kind')=='audio':raise APIError('音乐转鼓谱功能已移除。',410)
                    if action=='cancel':
                        CANCELS.setdefault(jid,threading.Event()).set();state.update(cancel_requested=True,message='已请求取消，当前媒体操作结束后停止');put_state(path,state);return self.json({'ok':True})
                    if action=='retry-import':
                        if state['status'] not in {'error','cancelled'}:raise APIError('这个视频当前不能重试。',409)
                        if data.get('revision')!=state['revision']:raise APIError('任务已更新，请刷新后重试。',409)
                        url=state.get('source_input') or state.get('source_url');source=None
                        if not url:
                            filename=Path(str(state.get('source_filename',''))).name;source=path/filename if filename else None
                            if source is None or not source.is_file():raise APIError('没有保留原链接或输入文件，请重新导入。')
                        CANCELS.setdefault(jid,threading.Event()).clear();state.update(status='queued',progress=0,message='继续处理这个视频，保留已下载部分',error=None,cancel_requested=False);put_state(path,state)
                        threading.Thread(target=analyze,args=(jid,),kwargs={'url':url,'source':source},daemon=True).start();return self.json(state,202)
                    if state['status'] not in {'review','ready'}:raise APIError('请等待提取完成。',409)
                    if action=='redetect':
                        if data.get('revision')!=state.get('revision'):raise APIError('内容已更新，请刷新任务再操作。',409)
                        CANCELS.setdefault(jid,threading.Event()).clear();state.update(status='queued',progress=0,message='准备按新版规则重新整理');put_state(path,state)
                        threading.Thread(target=redetect_job,args=(jid,),daemon=True).start();return self.json(state,202)
                    if data.get('revision')!=state.get('revision'):raise APIError('内容已更新，请刷新任务再保存。',409)
                    if action=='rows' and len(parts)==5:
                        row=next((r for r in state['rows'] if r['id']==parts[4]),None)
                        if row is None:raise APIError('谱行不存在。',404)
                        newrow=copy.deepcopy(row)
                        if 'alternative' in data:
                            index=int(data['alternative'])
                            if not 0<=index<len(row['alternatives']):raise APIError('候选帧不存在。')
                            engine.choose_alternative(path,newrow,index)
                        else:engine.update_row(path,newrow,data)
                        newrow.pop('repeats',None)  # bars may have moved: read the repeat signs again
                        row.clear();row.update(newrow)
                        # Re-run the automatic checks so the page shows what is still open.
                        state['verification']=engine.auto_verify(path,state['rows'])
                        state['pdf']=None;state['previews']=[];state['status']='review';state['check']=engine.validation(state['rows']);put_state(path,state);return self.json(state)
                    if action=='review-clear':
                        for r in state['rows']:
                            if not r.get('issues') and not r.get('structural_issues'):r['reviewed']=True
                        state['check']=engine.validation(state['rows']);state['pdf']=None;state['previews']=[];state['status']='review';put_state(path,state);return self.json(state)
                    if action=='export':
                        options=dict(density='compact',margin=10);options.update({k:v for k,v in (data.get('options') or {}).items() if k in {'title','artist','tempo'}})
                        filename,audit=engine.export_pdf(path,state,options)
                        import difficulty
                        doc,rating=difficulty.make(path,state['rows'],options.get('title') or state.get('title'),options.get('artist',''),options.get('tempo',''))
                        state.update(difficulty=rating,difficulty_doc=doc)
                        state.update(status='ready',pdf=filename,options=options,verification=engine.read_json(path/'verification.json'),previews=audit.get('preview_files',[]),preview_error=audit.get('preview_error'),audit_summary={k:audit[k] for k in AUDIT_KEYS},message=f"自动校验通过：{audit['measures']} 小节，{audit['pages']} 页 A4");put_state(path,state);return self.json(state)
            raise APIError('找不到这个操作。',404)
        except APIError as e:self.json({'error':e.message},e.status)
        except engine.ScoreError as e:self.json({'error':str(e)},422)
        except (ValueError,KeyError,TypeError) as e:self.json({'error':'输入内容无效，请检查后重试。'},400)
        except Exception:
            traceback.print_exc();self.json({'error':'处理失败，请重试。原视频和已保存的核对结果仍保留。'},500)

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--port',type=int,default=52868);parser.add_argument('--open',action='store_true');args=parser.parse_args()
    try:server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    except OSError:
        import urllib.request
        try:
            body=json.loads(urllib.request.urlopen(f'http://127.0.0.1:{args.port}/api/health',timeout=2).read())
            if body.get('app')=='鼓谱工坊':
                if args.open:webbrowser.open(f'http://127.0.0.1:{args.port}')
                return
        except Exception:pass
        raise SystemExit(f'端口 {args.port} 已被其他软件使用，请使用 --port 选择其他端口。')
    for p in JOBS.glob('*/state.json'):
        state=engine.read_json(p)
        if state.get('kind')!='audio' and state['status'] in {'queued','processing'}:
            state.update(status='error',error='上次处理被中断，请重新导入。');put_state(p.parent,state)
    batch.resume_all()
    # quit once the last page is closed, but never in the middle of a video or a batch
    autoquit.start(lambda:PROCESSING.locked() or bool(batch.WORKERS),ROOT)
    url=f'http://127.0.0.1:{server.server_port}';print(url,flush=True)
    if args.open:threading.Timer(.5,lambda:webbrowser.open(url)).start()
    try:server.serve_forever()
    except KeyboardInterrupt:pass
    finally:server.server_close()
if __name__=='__main__':main()
