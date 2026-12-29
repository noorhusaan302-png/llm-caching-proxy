"""Local mixed-load benchmark. Use --real only with a running local Ollama."""
import argparse, concurrent.futures, json, os, socket, statistics, subprocess, tempfile, time, uuid
from client import request
from mock_ollama import MockOllama
p=argparse.ArgumentParser(); p.add_argument('--real',action='store_true'); p.add_argument('--model',default='qwen2.5-coder:1.5b'); p.add_argument('--upstream-port',type=int,default=11435); p.add_argument('--count',type=int,default=40); p.add_argument('--workers',type=int,default=4); p.add_argument('--prompt-length',type=int,default=0); a=p.parse_args()
if a.count < 4 or a.workers < 1: p.error('count >= 4 and workers >= 1 required')
def freeport():
 with socket.socket() as s: s.bind(('127.0.0.1',0)); return s.getsockname()[1]
up=a.upstream_port if a.real else freeport(); port=freeport(); mock=None if a.real else MockOllama(delay=.05,port=up)
with tempfile.TemporaryDirectory() as d:
 binary=d+'/proxy'; subprocess.run(['cc','-O2','-pthread','-o',binary,'main.c'],check=True)
 proc=subprocess.Popen([binary],env={**os.environ, "CACHE_TRUSTED_LOCAL": "1",'PROXY_PORT':str(port),'UPSTREAM':f'127.0.0.1:{up}'},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
 try:
  for i in range(100):
   try:
    with socket.create_connection(('127.0.0.1',port),timeout=.2): break
   except OSError: time.sleep(.05)
  run=uuid.uuid4().hex
  padding = 'x' * a.prompt_length
  def call(prompt):
   payload={'model':a.model,'prompt':prompt,'stream':False,'options':{'num_predict':8,'temperature':0}}
   ms,status,h,body=request('/api/generate',payload,port=port)
   if '200' not in status: raise RuntimeError(status+' '+body[:200])
   return ms,h.get('x-cache'),json.loads(body)
  for ratio in (0,.5,1):
   warm=f'mixed-{run}-{ratio}-warm: reply OK {padding}'; _,state,reference=call(warm)
   if state!='MISS': raise RuntimeError('warmup was not a miss')
   count_hits=round(a.count*ratio); prompts=[warm]*count_hits+[f'mixed-{run}-{ratio}-{i}: reply OK {padding}' for i in range(a.count-count_hits)]
   start=time.perf_counter()
   with concurrent.futures.ThreadPoolExecutor(a.workers) as pool: rows=list(pool.map(call,prompts))
   elapsed=time.perf_counter()-start
   for i,row in enumerate(rows):
    if row[1] != ('HIT' if i<count_hits else 'MISS'): raise RuntimeError('unexpected cache result '+str(row[1]))
    if i<count_hits and row[2]!=reference: raise RuntimeError('cached response differs')
   def stats(vals):
    if not vals:return None
    vals=sorted(vals); return {'n':len(vals),'median_ms':statistics.median(vals),'p95_ms':vals[(95*len(vals)+99)//100-1]}
   # Sample proxy RSS after the workload, outside the timed interval.
   rss = subprocess.run(['ps', '-o', 'rss=', '-p', str(proc.pid)], capture_output=True, text=True)
   rss_kib = int(rss.stdout.strip()) if rss.returncode == 0 and rss.stdout.strip().isdigit() else None
   print(json.dumps({'proxy_rss_kib':rss_kib,'mode':'real_local' if a.real else 'mock','requested_hit_ratio':ratio,'actual_hit_ratio':sum(r[1]=='HIT' for r in rows)/len(rows),'workers':a.workers,'prompt_padding_characters':a.prompt_length,'errors':0,'requests':len(rows),'requests_per_second':len(rows)/elapsed,'hits':stats([r[0] for r in rows if r[1]=='HIT']),'misses':stats([r[0] for r in rows if r[1]=='MISS'])}),flush=True)
 finally:
  proc.terminate(); proc.wait(timeout=5)
  if mock: mock.stop()
