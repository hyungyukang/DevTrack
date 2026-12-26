#!/usr/bin/env python3
import sys,os,json,time
a=sys.argv[1:]; F=os.environ["FAKE_DIR"]
if "--list-models" in a: print("muse: noise\nmuse-spark-1.3\nmuse-wonder-1.0"); sys.exit()
g=lambda k:a[a.index(k)+1] if k in a else None
mode=open(F+"/mode").read().strip(); p=open(g("--prompt-file")).read()
with open(F+"/calls.jsonl","a") as f: f.write(json.dumps({"args":a,"prompt":p,"env":[k for k in os.environ if k.startswith("DEVTRACK")]},ensure_ascii=False)+"\n")
ws=g("--workspace"); sid=g("--session-id")
os.makedirs(os.environ["XDG_DATA_HOME"]+"/muse/sessions/2026/12/22/"+sid,exist_ok=True)
import glob
import re
out=ws+"/.devtrack-out/"+re.search(r"T-\d+",p).group()
def ev(t,**p): print(json.dumps({"payload_type":t,"payload":p},ensure_ascii=False),flush=True)
if mode=="fail": print("boom on stderr",file=sys.stderr); sys.exit(3)
if mode=="hang": time.sleep(20)
if mode=="files":
    open(out+"/report.md","w").write("# R\n"+p[:20]); open(out+"/notes.md","w").write("## 결론\n- x"); os.makedirs(out+"/sub",exist_ok=True); open(out+"/sub/t.csv","w").write("a,b\n1,2")
    if not os.path.lexists(out+"/evil.txt"): os.symlink("/etc/hostname",out+"/evil.txt")
if mode=="failwrite": open(out+"/partial.md","w").write("# partial"); open(ws+"/a.txt","a").write("half\n"); print("died",file=sys.stderr); sys.exit(3)
if mode=="collide":
    os.makedirs(out+"/fig",exist_ok=True); open(out+"/fig/table.csv","w").write("1"); open(out+"/fig_table.csv","w").write("2")
if mode=="hard": os.link(F+"/secret.txt",out+"/hard.txt"); open(out+"/ok.md","w").write("# ok")
if mode=="swap":  # 결과물 폴더의 윗단계를 밖을 가리키는 링크로
    os.rename(ws+"/.devtrack-out",ws+"/moved"); os.symlink(F+"/fakeout",ws+"/.devtrack-out")
if mode=="cancelfast":
    import subprocess; subprocess.run([sys.executable,os.environ["FAKE_DT"],"--data",open(F+"/data").read().strip(),"--as","user","cancel",os.path.basename(out)],stdout=subprocess.DEVNULL)
if mode=="edit": open(ws+"/a.txt","a").write("muse\n")
if mode=="race":  # 취소하고 바로 재개한 뒤 답한다
    import subprocess
    for c in ("cancel","resume"): subprocess.run([sys.executable,os.environ["FAKE_DT"],"--data",open(F+"/data").read().strip(),"--as","user",c,os.path.basename(out)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    open(out+"/late.md","w").write("# late")
if mode=="slow": time.sleep(6); open(out+"/slow.md","w").write("# slow")
if mode=="clash":
    import hashlib; os.makedirs(out+"/fig",exist_ok=True); open(out+"/fig/t.csv","w").write("1"); open(out+"/fig_t-"+hashlib.sha1(b"fig/t.csv").hexdigest()[:8]+".csv","w").write("2")
st={"ask":"상태: 확인 필요","askfiles":"상태: 확인 필요","nostatus":""}.get(mode,"상태: 완료")
u="muse-other-9" if mode=="wrong" else "none" if mode=="unk" else (g("--model") or "muse-wonder-1.0")
ev("run.usage",models=[] if mode=="unk" else [{"model":u,"input_tokens":1000,"cached_tokens":400,"output_tokens":100,"calls":2}]+([{"model":"muse-other-9","input_tokens":5,"output_tokens":5,"calls":1}] if mode=="mixed" else []),allowance={"window":{"used_percent":100 if mode=="limit" else 27,"resets_at_ms":1797970233000},"weekly":{"used_percent":9}})
if mode=="limit": ev("run.terminal.failed",terminal="failed",text="",reason="usage limit"); sys.exit(1)
ev("run.terminal.completed",terminal="completed",text="답입니다.\n"+st,reason=None)
