#!/usr/bin/env python3
"""Start 鼓谱工坊 from the packaged app: reuse a running copy, otherwise start the
server on the first free port from 52868 and open it in the browser."""
import json, socket, subprocess, sys, time, urllib.request, webbrowser
from pathlib import Path
ROOT=Path(__file__).resolve().parent;DATA=ROOT/'data';DATA.mkdir(exist_ok=True)
PORT_FILE=DATA/'port.txt';CHROME=Path('/Applications/Google Chrome.app')
NOPROXY=urllib.request.build_opener(urllib.request.ProxyHandler({}))  # a system proxy must not intercept 127.0.0.1

def healthy(port):
    try:
        with NOPROXY.open(f'http://127.0.0.1:{port}/api/health',timeout=1) as r:b=json.load(r);return b.get('app')=='鼓谱工坊' and b.get('instance')==__import__('hashlib').sha256(str(ROOT).encode()).hexdigest()
    except Exception:return False

def free(port):
    with socket.socket() as s:
        try:s.bind(('127.0.0.1',port));return True
        except OSError:return False

def alert(text):
    subprocess.run(['/usr/bin/osascript','-e',f'display dialog {json.dumps(text)} with title "鼓谱工坊" buttons {{"好"}} default button 1 with icon caution'],capture_output=True)

def main():
    last=int(PORT_FILE.read_text()) if PORT_FILE.exists() and PORT_FILE.read_text().strip().isdigit() else 52868
    port=next((p for p in [last,*range(52868,52968)] if healthy(p)),None)
    if port is None:
        port=next((p for p in [last,*range(52868,52968)] if free(p)),None)
        if port is None:alert('找不到可用的端口（52868–52967 都被占用）。请重启电脑后再试。');sys.exit(1)
        log=(DATA/'server.log').open('ab')
        subprocess.Popen([sys.executable,str(ROOT/'server.py'),'--port',str(port)],cwd=ROOT,stdout=log,stderr=log,stdin=subprocess.DEVNULL,start_new_session=True)
        for _ in range(150):
            if healthy(port):break
            time.sleep(.2)
        else:
            alert('鼓谱工坊没能启动。\n\n请检查本地日志，分享前请隐去个人信息：\n'+str(DATA/'server.log'));sys.exit(1)
        PORT_FILE.write_text(str(port))
    url=f'http://127.0.0.1:{port}'
    if '--no-open' not in sys.argv:
        if not CHROME.exists() or subprocess.call(['/usr/bin/open','-a',str(CHROME),url])!=0:
            webbrowser.open(url)
            flag=DATA/'chrome-warned'
            if not CHROME.exists() and not flag.exists():
                flag.write_text('1')
                alert('没有找到 Google Chrome。\n\n本地视频、B 站、YouTube 可以正常使用；抖音、小红书、快手等平台的视频需要 Chrome 才能下载。\n\n需要时请到 google.cn/chrome 安装，装好后重新打开鼓谱工坊。')
    print(url)

if __name__=='__main__':main()
