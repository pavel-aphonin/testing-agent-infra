"""Isolated Markov API load benchmark. Run inside the disposable container."""
import asyncio, os, base64, time, sys, uuid, json, hashlib, io, math, secrets, statistics
from collections import Counter, defaultdict
from urllib.parse import urlsplit
from types import SimpleNamespace
if (urlsplit(os.getenv("DATABASE_URL", "")).hostname != "markov-perf-db"
        or urlsplit(os.getenv("REDIS_URL", "")).hostname != "markov-perf-cache"):
    raise RuntimeError("Use the isolated Docker network only")
from PIL import Image,ImageDraw
import httpx
from sqlalchemy import select,text
from app.main import app
from app.models.user import User
from app.models.workspace import Workspace,WorkspaceMember
from app.models.runner_node import RunnerNode
from app.models.device_config import DeviceConfig
from app.models.role import Role
from app.db import async_session_maker
from app.auth.users import get_jwt_strategy
from local_demo import preview, ReportBatch

COUNT=int(sys.argv[1])
SCALE=float(sys.argv[2])
LABEL=sys.argv[3]
access=[]
dur=defaultdict(list)
traffic=Counter()
errors=[]
prefix=uuid.uuid4().hex[:8]
frames=[]
raw=[]
batches=[]
original=0
for i in range(15):
    im=Image.new("RGB",(1170,2532),"#f4f5fb")
    dr=ImageDraw.Draw(im)
    for j in range(9):
        y=170+j*245
        dr.rounded_rectangle([60,y,1110,y+210],35,fill="#ffffff")
        dr.ellipse([90,y+30,220,y+160],fill=("#215afa" if i%2 else "#9d4733"))
        dr.text((250,y+58),f"Demo Store    {i}    Item {j}",fill="#112143",font_size=49)
        dr.text((250,y+125),f"Price   {i*j+72}",fill="#4577b3",font_size=32)
    bio=io.BytesIO()
    im.save(bio, format="PNG")
    original+=bio.tell()
    raw.append(base64.b64encode(bio.getvalue()).decode())
    frames.append(preview(raw[-1]))
assert all(frames)
async def prepare():
    # Replay the exact wire representation from the agent. Generate once so
    # that simulated Macs do not compete with the backend for CPU time.
    def capture(request):
        batches.append(json.loads(request.content))
        return httpx.Response(202)
    async with httpx.AsyncClient(transport=httpx.MockTransport(capture)) as transport:
        batch=ReportBatch(SimpleNamespace(_base_url="http://mock",_client=transport,_headers={}),"sample",RuntimeError)
        for j in range(30):
            ev=[dict(type="edge_discovered",step_idx=j+1,action_type="tap",source_screen_hash=f"s{j%15}",target_screen_hash=f"s{(j+1)%15}",action_details={'x':45,'y':106}),
                dict(type="stats_update",step_idx=j+1,stats={"total_steps":j+1,"total_screens":min(j+1,15)})]
            if j<15:
                ev.insert(0,dict(type="screen_discovered",step_idx=j,screen_id_hash=f"s{j}",screen_name=f"Page {j}",
                               screenshot_b64=raw[j],is_new=True,elements_json=[{"label":f"Item {k}","type":"Button","x":10,"y":k*50} for k in range(10)]))
            edge=ev[-2]
            edge.update(screenshot_before_b64=raw[j%15], screenshot_after_b64=raw[(j+1)%15])
            for event in ev:
                await batch.add(event)
            # Trigger the end of each idle window without sleeping 4s here.
            await batch.close()
        assert len(batches)==30

async def seed():
    async with async_session_maker() as db:
        role=await db.scalar(select(Role).where(Role.code=="tester"))
        admin=await db.scalar(select(User).where(User.is_superuser))
        device=DeviceConfig(platform='ios',device_type="iPhone",device_identifier="iPhone",os_version="26",os_identifier="iOS-26",created_by_user_id=admin.id)
        db.add(device)
        for i in range(COUNT):
            code=f"bench-{prefix}-{i}"
            user=User(id=uuid.uuid4(),email=code+"@example.org",hashed_password="!",role_id=role.id,is_active=True,is_verified=True,must_change_password=False)
            ws=Workspace(id=uuid.uuid4(),name=code,code=code,created_by_user_id=user.id)
            secret='mkv_live_'+secrets.token_hex(24)
            node=RunnerNode(id=uuid.uuid4(),workspace_id=ws.id,created_by_id=user.id,name=code,token_prefix=secret[:12],token_hash=hashlib.sha256(secret.encode()).hexdigest())
            db.add(user)
            await db.flush()
            db.add(ws)
            await db.flush()
            db.add_all([WorkspaceMember(workspace_id=ws.id,user_id=user.id,role="owner"),node])
            token=await get_jwt_strategy().write_token(user)
            access.append((str(ws.id),str(node.id),token,secret))
        await db.commit()
        return str(device.id)

def cpu():
    return sum(map(int,open("/proc/1/stat").read().split()[13:15]))/os.sysconf("SC_CLK_TCK")

async def run(i,dev,client,start):
    ws,node,user,worker=access[i]
    async def req(kind,path,auth,body=None):
        t=time.monotonic()
        r=await client.request("GET" if body is None else "POST","/api/"+path,
                   headers={"Authorization":"Bearer "+auth,"Accept-Encoding":"identity"},json=body)
        dur[kind].append((time.monotonic()-t)*1000)
        traffic['sent']+=len(r.request.content)
        traffic['received']+=len(r.content)
        if r.status_code>=300:
            raise RuntimeError((kind,r.status_code,r.text[:160]))
        return r
    async def at(sec):
        await asyncio.sleep(max(0,start+(sec+i/COUNT*4)/SCALE-time.monotonic()))
    await at(0)
    internal='internal/runs/'
    await req("pair",internal+'heartbeat',worker,{})
    ref="local:"+node+":"+uuid.uuid4().hex
    r=(await req('create','runs/v2',user,dict(app_file_id=ref,local_bundle_id='org.example.store',
         local_platform='ios',workspace_id=ws,device_config_id=dev,mode='mc',max_steps=30,test_data_ids=[]))).json()
    rid=r["id"]
    c=(await req('claim',internal+'claim',worker,dict(supported_modes=['deterministic'],local_demo_v1=True,local_demo_only=True))).json()
    assert c and c['app_file_path']==ref and c['run_id']==rid
    path=internal+rid+'/events'
    results="runs/"+rid+"/results"
    for j in range(30):
        await at(10*j+1)
        if j%3==0:
            await req("heartbeat",internal+"heartbeat",worker,{"profile_mode":"core_only"})
        await req("events",path,worker,batches[j])
        if j == 2 and os.getenv("TEST_REPLAY"):
            duplicate = await req("retry", path, worker, batches[j])
            assert duplicate.json()["duplicate"] is True
        if j%2==0:
            await req('progress',results,user)
    await at(300)
    await req("finish",path,worker,dict(sequence=31,events=[dict(type='status_change',new_status='completed',step_idx=30)]))
    report=(await req("results",results,user)).json()
    assert report["run"]["status"]=="completed" and len(report["screens"])==15 and len(report["edges"])==30
    for j in range(3):
        img=await req("preview",f"runs/{rid}/screens/s{j}/screenshot",user)
        assert img.content==base64.b64decode(frames[j])
    return rid

async def main():
    await prepare()
    dev=await seed()
    print(f"start {COUNT} x{SCALE}",flush=True)
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8000",trust_env=False,timeout=45,limits=httpx.Limits(max_connections=150,max_keepalive_connections=120,keepalive_expiry=2)) as client:
        start=time.monotonic()
        before=cpu()
        tasks=await asyncio.gather(*(run(i,dev,client,start) for i in range(COUNT)),return_exceptions=True)
        wall=time.monotonic()-start
        used=cpu()-before
        failures=[f"user {i}: {type(t).__name__} {t!r}" for i,t in enumerate(tasks) if isinstance(t,BaseException)]
    async with async_session_maker() as db:
        data=(await db.execute(text("""select count(*),coalesce(sum(octet_length(jpeg)),0)
             from demo_previews join runs on run_id=runs.id join workspaces w on workspace_id=w.id
             where w.code like :prefix"""),{'prefix':'bench-'+prefix+'-%'})).one()
    def stats(v):
        v=sorted(v)
        return {"calls":len(v),"p50":round(statistics.median(v),2),"p95":round(v[math.ceil(.95*len(v))-1],2),"p99":round(v[math.ceil(.99*len(v))-1],2),"max":round(v[-1],2)}
    assert failures or data[0] == 15*COUNT
    report=dict(users=COUNT,scale=SCALE,elapsed=round(wall,2),success=COUNT-len(failures),errors=failures[:4],cpu_seconds=round(used,3),traffic=traffic,previews=data[0],preview_bytes=int(data[1]),raw_per_run=original,overall=stats(sum(dur.values(),[])),requests={k:stats(v) for k,v in dur.items()},sum_http_seconds=round(sum(sum(v) for v in dur.values())/1000,3))
    print(json.dumps({k:v for k,v in report.items() if k!="requests"}),flush=True)
    open('/bench/'+LABEL+'.json','w').write(json.dumps(report,indent=2))
    if failures:sys.exit(1)
async def check_quota():
    from datetime import datetime, timezone
    from app.services.local_demo import period, reserve
    from app.models.run import Run
    dev = await seed()
    ws, node, token, _ = access[0]
    headers = {"Authorization": "Bearer " + token}
    async with httpx.AsyncClient(base_url="http://127.0.0.1:8000/api/runs/", trust_env=False,
                                 timeout=45, headers=headers) as client:
        async def create(device):
            payload = dict(app_file_id=f"local:{node}:{uuid.uuid4().hex}",
                           local_bundle_id="org.example.store", local_platform="ios",
                           workspace_id=ws, device_config_id=device, mode="mc", max_steps=30)
            return await client.post("v2", json=payload)

        assert (await create(str(uuid.uuid4()))).status_code == 400
        async with async_session_maker() as db:
            user_id = await db.scalar(select(RunnerNode.created_by_id).where(RunnerNode.id==uuid.UUID(node)))
            await reserve(db, user_id)
            await db.rollback()
        assert (await client.get("demo/quota")).json()["remaining"] == 5
        replies = await asyncio.gather(*(create(dev) for _ in range(12)))
        counts = Counter(r.status_code for r in replies)
        assert counts == {201: 5, 429: 7}, counts
        assert all("retry-after" in r.headers for r in replies if r.status_code == 429)
        assert (await client.get("demo/quota")).json()["remaining"] == 0
        async with async_session_maker() as db:
            await db.execute(text("DELETE FROM runs WHERE user_id=:uid"), {"uid":user_id})
            await db.commit()
        assert (await create(dev)).status_code == 429
        other = await client.get("demo/quota",headers={"Authorization":"Bearer "+access[1][2]})
        assert other.json()["remaining"] == 5
        assert str(period(datetime(2026,12,31,23,59,tzinfo=timezone.utc))[1]) == "2027-01-01"
        assert str(period(datetime(2028,2,29,tzinfo=timezone.utc))[1]) == "2028-03-01"
        print("PASS 12 parallel creates: 5 accepted, 7 limited; rollback, deletion, second user, UTC reset")


asyncio.run(check_quota() if LABEL == "quota" else main())
