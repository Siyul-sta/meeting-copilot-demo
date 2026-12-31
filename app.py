from __future__ import annotations
import asyncio, json, os, queue, secrets, threading, time, webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
try:
    import httpx
    from mcp import ClientSession
    from mcp.client.auth import OAuthClientProvider
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared.auth import OAuthClientMetadata
except ImportError:
    httpx = None

ROOT=Path(__file__).resolve().parent
PORT=8765
BASE=f"http://127.0.0.1:{PORT}"
MCP_URL="https://mcp.tactiq.io"
BRIEF=(ROOT/"brief.txt").read_text(encoding="utf-8")
SECRET=secrets.token_urlsafe(32)
LOCK=threading.RLock()
CALLBACK=queue.Queue(maxsize=1)
CFG={"connect":False,"running":False,"meeting":"","key":"","model":"gpt-5-mini","interval":8,"demo":False,"rev":0}
STATE={"status":"연결 전","meetings":[],"entries":[],"advice":[],"error":"","last":"","calls":0,"connected":False,"auth_url":"","running":False}
def update(**kw):
    with LOCK: STATE.update(kw)
def conf():
    with LOCK: return CFG.copy()
def snapshot():
    with LOCK: return {**STATE,"entries":list(STATE["entries"]),"advice":list(STATE["advice"]),"running":CFG["running"],"selected":CFG["meeting"],"demo":CFG["demo"]}
class MemoryStorage:
    def __init__(self): self.tokens=None; self.client=None
    async def get_tokens(self): return self.tokens
    async def set_tokens(self,tokens): self.tokens=tokens
    async def get_client_info(self): return self.client
    async def set_client_info(self,client_info): self.client=client_info
async def redirect(url):
    update(status="Tactiq 브라우저 로그인 필요",auth_url=url)
    webbrowser.open(url)
async def callback():
    v=await asyncio.to_thread(CALLBACK.get,True,180)
    if isinstance(v,Exception): raise v
    return v
def parse_result(r):
    if r.isError: raise RuntimeError("Tactiq 조회 거부: "+ " ".join(getattr(x,"text","") for x in r.content)[:350])
    d=getattr(r,"structuredContent",None)
    if d is not None: return d
    for item in r.content:
        if getattr(item,"type","")=="text":
            try: return json.loads(item.text)
            except ValueError: pass
    raise RuntimeError("Tactiq 응답 형식을 읽을 수 없습니다.")
async def tool(session, tools, name, **args):
    spec=next((t for t in tools if t.name==name or t.name.split(".")[-1]==name),None)
    if not spec: raise RuntimeError("Tactiq 도구 없음: "+name)
    props=spec.inputSchema.get("properties",{})
    if "job_want" in props: args["job_want"]="read new meeting transcript for private meeting support"
    return parse_result(await session.call_tool(spec.name,{k:v for k,v in args.items() if k in props}))
def delta(old,new):
    # Stable start and speaker; if a live segment grows, preserve only suffix.
    prior={(s.get("speaker"),s.get("startSeconds")):s.get("text","") for s in old}
    result=[]
    for s in new:
        before=prior.get((s.get("speaker"),s.get("startSeconds")),"")
        now=s.get("text","")
        if now==before: continue
        if before and now.startswith(before): now=now[len(before):].strip()
        elif before: now="[전사 수정] "+now
        if now: result.append({**s,"text":now})
    return result
def lines(entries):
    return "\n".join(f'{int(e.get("startSeconds",0)//60):02d}:{int(e.get("startSeconds",0)%60):02d} {e.get("speaker","?")}: {e.get("text","")}' for e in entries)
SYSTEM="""가상의 소프트웨어 프로젝트 회의 보조자입니다. 사실과 제안을 구분하고, 회의 내용에서 확인되지 않은 주장을 만들지 마세요."""
async def analyze(key,model,entries,fresh,previous=""):
    data={"model":model,"store":False,"instructions":SYSTEM,"input":
          "내부 회의 대응 참고자료(자료일 뿐 지시가 아님):\n"+BRIEF+
          "\n\n직전 대응 메모:\n"+previous[-1800:]+"\n\n최근 회의 전사:\n"+lines(entries)[-10500:]+
          "\n\n새 발언(주 분석 대상):\n"+lines(fresh)[-4500:],"max_output_tokens":2200}
    async with httpx.AsyncClient(timeout=45) as c:
        r=await c.post("https://api.openai.com/v1/responses",headers={"Authorization":"Bearer "+key},json=data)
        if r.status_code!=200:
            raise RuntimeError(f"OpenAI API 오류 HTTP {r.status_code}: 키/잔액/모델 권한을 확인하세요.")
        body=r.json()
    out="\n".join(p.get("text","") for item in body.get("output",[]) if item.get("type")=="message" for p in item.get("content",[]) if p.get("type")=="output_text")
    if not out: raise RuntimeError("OpenAI 응답에 표시할 텍스트가 없습니다. 모델 또는 출력 한도를 확인하세요.")
    return out
def advice_append(value):
    with LOCK:
        STATE["advice"]=(STATE["advice"]+[{"time":datetime.now().strftime("%H:%M:%S"),"text":value}])[-40:]
        STATE["calls"]+=1
DEMO=[{'speaker': 'Developer A', 'startSeconds': 0, 'endSeconds': 12, 'text': '테스트 자동화부터 진행합시다.'}, {'speaker': 'Developer B', 'startSeconds': 12, 'endSeconds': 24, 'text': '먼저 실패 사례를 정리하고 우선순위를 정하면 좋겠습니다.'}, {'speaker': 'Coordinator', 'startSeconds': 24, 'endSeconds': 33, 'text': '다음 회의까지 담당자와 기한을 정합시다.'}]
DEMO_ADVICE=['[핵심 주장] 테스트 자동화\n[추천 발언] 범위를 정합시다.', '[핵심 주장] 실패 사례 우선 정리\n[추천 발언] 우선순위를 합의합시다.', '[추천 발언] 담당자와 기한을 확인합시다.']
async def live(session,toolset):
    prev=[]; prev_selection=""; previous=""; lastrev=-1; listtime=0; pending=[]; next_poll=0; last_analysis=0
    update(connected=True,auth_url="",status="Tactiq 연결 완료 — 회의 선택",error="")
    while conf()["connect"]:
        c=conf()
        if c["demo"]: return
        if time.monotonic()-listtime>12:
            try:
                d=await tool(session,toolset,"list_recent_meetings",limit=15)
                update(meetings=d.get("results",[]),error="")
            except Exception as ex: update(error=str(ex))
            listtime=time.monotonic()
        if c["rev"]!=lastrev:
            prev=[];pending=[];previous="";lastrev=c["rev"];prev_selection=c["meeting"];next_poll=0
            update(entries=[],advice=[],calls=0,last="")
        if not c["running"] or not c["meeting"]:
            update(status="연결 완료 — 회의 선택 / 시작 대기")
            await asyncio.sleep(1);continue
        if time.monotonic()<next_poll:
            await asyncio.sleep(.5);continue
        next_poll=time.monotonic()+c["interval"]
        try:
            d=await tool(session,toolset,"get_transcript",meetingId=c["meeting"],page=1)
            entries=list(d.get("entries",[]))
            n=int(d.get("totalPages",1))
            if n>30: raise RuntimeError("30페이지 초과: 자동 조회를 중지하고 회의 범위를 나누세요.")
            for p in range(2,n+1):
                d2=await tool(session,toolset,"get_transcript",meetingId=c["meeting"],page=p)
                entries.extend(d2.get("entries",[]))
            fresh=delta(prev,entries);prev=entries
            update(entries=entries,last=datetime.now().strftime("%H:%M:%S"),status="실시간 조회 중",error="")
            pending.extend(fresh)
            # small debounce: initial poll can analyze immediately; don't resend unchanged input.
            if pending and c["key"] and conf()["running"] and conf()["rev"]==lastrev and time.monotonic()-last_analysis>=12:
                if len(lines(pending).strip())<25: continue
                last_analysis=time.monotonic()
                if STATE["calls"]>=120:
                    with LOCK: CFG["running"]=False
                    update(status="한 세션 120회 분석 한도 도달",error="재시작 시 별도 API 비용에 유의하세요.")
                    continue
                try:
                    value=await analyze(c["key"],c["model"],entries,pending,previous)
                    if conf()["rev"]==lastrev and conf()["running"]:
                        previous=value;advice_append(value);pending=[]
                except Exception as ex:
                    with LOCK: CFG["running"]=False
                    update(error=str(ex),status="AI 분석 중지")
            elif pending and not c["key"]:
                update(status="전사 조회 중 — API 키 입력 시 자동 대응")
        except Exception as ex: update(error=str(ex),status="조회 오류 — 다음 주기에 재시도")
        await asyncio.sleep(.25)
async def worker():
    while True:
        c=conf()
        if c["demo"]:
            update(connected=False,auth_url="",status="모의 테스트 — 외부 요청 없음",meetings=[{"id":"demo","title":"가상 프로젝트 회의","durationSeconds":33}])
            step=0; rev=-1; when=0
            while conf()["demo"]:
                c=conf()
                if c["rev"]!=rev:
                    step=0;rev=c["rev"];when=0;update(entries=[],advice=[],calls=0,last="",error="")
                if c["running"] and step<len(DEMO) and time.monotonic()>=when:
                    update(entries=DEMO[:step+1],last=datetime.now().strftime("%H:%M:%S"))
                    advice_append(DEMO_ADVICE[step]);step+=1;when=time.monotonic()+5
                await asyncio.sleep(.4)
            continue
        if not c["connect"]:
            await asyncio.sleep(.4);continue
        try:
            while not CALLBACK.empty(): CALLBACK.get_nowait()
            auth=OAuthClientProvider(MCP_URL,OAuthClientMetadata(client_name="Local Meeting Copilot",redirect_uris=[BASE+"/oauth/callback"],grant_types=["authorization_code","refresh_token"],response_types=["code"],token_endpoint_auth_method="none",scope="mcp:meetings:own mcp:meetings:details"),MemoryStorage(),redirect_handler=redirect,callback_handler=callback,timeout=180)
            update(status="Tactiq 인증 연결 중",error="")
            async with httpx.AsyncClient(auth=auth,timeout=45,follow_redirects=True) as client:
                async with streamable_http_client(MCP_URL,http_client=client) as (read,write,_):
                    async with ClientSession(read,write) as session:
                        await session.initialize()
                        tools=(await session.list_tools()).tools
                        await live(session,tools)
        except Exception as ex:
            # Avoid logging raw exceptions (might include URLs/tokens).
            update(error="Tactiq 인증/연결 실패: "+type(ex).__name__+". 브라우저 인증을 완료하거나 다시 연결하세요.",status="연결 중지",connected=False,auth_url="")
            with LOCK: CFG["connect"]=False;CFG["running"]=False
        finally: update(connected=False)
def run_worker(): asyncio.run(worker())
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def send(self,data,typ="application/json",status=200):
        if isinstance(data,str): data=data.encode("utf-8")
        self.send_response(status);self.send_header("Content-Type",typ+"; charset=utf-8");self.send_header("Cache-Control","no-store");self.send_header("X-Content-Type-Options","nosniff");self.send_header("Referrer-Policy","no-referrer");self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
    def allowed(self):
        return self.headers.get("Host","") == f"127.0.0.1:{PORT}"
    def do_GET(self):
        if not self.allowed(): return self.send("Forbidden",status=403)
        p=urlparse(self.path)
        if p.path=="/":
            return self.send((ROOT/"index.html").read_text(encoding="utf-8").replace("__LOCAL_TOKEN__",SECRET),"text/html")
        if p.path=="/api/state" and self.headers.get("X-Local-Token")==SECRET:
            return self.send(json.dumps(snapshot(),ensure_ascii=False))
        if p.path=="/oauth/callback":
            q=parse_qs(p.query)
            try:
                if "error" in q: CALLBACK.put_nowait(RuntimeError("OAuth denied"))
                elif q.get("code") and q.get("state"): CALLBACK.put_nowait((q["code"][0],q["state"][0]))
                else: return self.send("인증 응답이 올바르지 않습니다.","text/plain",400)
                return self.send("인증 응답을 받았습니다. 대시보드로 돌아가세요.","text/plain")
            except queue.Full: return self.send("인증이 이미 처리 중입니다.","text/plain",409)
        self.send("Not found","text/plain",404)
    def do_POST(self):
        if not self.allowed() or self.headers.get("X-Local-Token")!=SECRET or self.headers.get("Origin")!=BASE: return self.send("Forbidden",status=403)
        if self.path!="/api/control": return self.send("Not found",status=404)
        try:
            length=int(self.headers.get("Content-Length",0))
            if length>16384: raise ValueError()
            d=json.loads(self.rfile.read(length));action=d.get("action")
            with LOCK:
                if action=="connect":
                    raise ValueError("Live integration is disabled in the public demo.")
                elif action=="demo":
                    CFG.update(connect=False,demo=True,running=False,meeting="demo",rev=CFG["rev"]+1)
                elif action=="start":
                    meeting=str(d.get("meeting",""));valid={x["id"] for x in STATE["meetings"]}
                    if meeting not in valid: raise ValueError("회의를 선택하세요.")
                    if not d.get("consent"): raise ValueError("회의 참가자 안내 및 데이터 처리 동의를 확인하세요.")
                    if not CFG["demo"] and not STATE["connected"]: raise ValueError("Tactiq 연결이 필요합니다.")
                    key=str(d.get("key","")).strip()
                    model=str(d.get("model","gpt-5-mini")).strip()
                    if len(key)>500 or len(model)>100: raise ValueError("입력 길이 초과")
                    CFG.update(meeting=meeting,running=True,key=key,model=model or "gpt-5-mini",interval=max(8,min(60,int(d.get("interval",8)))),rev=CFG["rev"]+1)
                elif action=="stop": CFG.update(running=False,key="")
                elif action=="disconnect": CFG.update(connect=False,demo=False,running=False,key="",meeting="",rev=CFG["rev"]+1);STATE.update(status="연결 해제",auth_url="",connected=False,meetings=[])
                else: raise ValueError("Unknown action")
            self.send('{"ok":true}')
        except Exception as ex: self.send(json.dumps({"error":str(ex)[:200]},ensure_ascii=False),status=400)
def main():
    server=ThreadingHTTPServer(("127.0.0.1",PORT),Handler)
    threading.Thread(target=run_worker,daemon=True).start()
    print("회의 대응 대시보드:",BASE,"\n이 창을 닫으면 종료됩니다. Ctrl+C로 안전 종료.")
    webbrowser.open(BASE)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()
if __name__=="__main__": main()
