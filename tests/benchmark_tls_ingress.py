"""Compare fresh and reused TLS connections against a local mock stack.

Run: python3 tests/benchmark_tls_ingress.py
Requires Docker, openssl, and free localhost ports 8443 and 18080.
This uses temporary certificates and keys; it does not contact a real model.
"""
import argparse, os, sys, tempfile, subprocess, pathlib, ssl, http.client, time, threading, collections, json, statistics, concurrent.futures
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from mock_ollama import MockOllama
from tls_integration import docker_mock_host, make_ca, run
from secrets import token_hex
root=pathlib.Path(__file__).resolve().parent.parent; os.chdir(root)
parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('--duration', type=float, default=10, help='seconds per trial')
parser.add_argument('--trials', type=int, default=2, help='repetitions per workload')
parser.add_argument('--targets', nargs='+', choices=('mock','proxy','tls'), default=['tls'])
options=parser.parse_args()
if options.duration <= 0 or options.trials <= 0:
 parser.error('duration and trials must be positive')
keys=[token_hex(32) for _ in range(4)]
mock=MockOllama(delay=0.001,port=0,vary_by_call=False,host=docker_mock_host())
with tempfile.TemporaryDirectory(prefix='tls-isolate-') as d:
 os.chmod(d,0o755); make_ca(d,'ca')
 pathlib.Path(d,'ext').write_text('subjectAltName=DNS:localhost\nbasicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nauthorityKeyIdentifier=keyid\nsubjectKeyIdentifier=hash\n')
 run('openssl','req','-newkey','rsa:2048','-nodes','-subj','/CN=localhost','-keyout',d+'/privkey.pem','-out',d+'/server.csr')
 run('openssl','x509','-req','-in',d+'/server.csr','-CA',d+'/ca.pem','-CAkey',d+'/ca.key','-CAcreateserial','-days','2','-extfile',d+'/ext','-out',d+'/fullchain.pem')
 os.chmod(d+'/privkey.pem',0o644)
 override=d+'/override.yml'; pathlib.Path(override).write_text('services:\n  proxy:\n    ports:\n      - "127.0.0.1:18080:8080"\n')
 env={**os.environ,'TLS_CERT_DIR':d,'PROXY_TENANT_KEYS':','.join(keys),'UPSTREAM':'host.docker.internal:'+str(mock.server.server_port),'LOG_REQUESTS':'0'}
 project='proxy-tls-probe-'+token_hex(4)
 dc=['docker','compose','-p',project,'-f','compose.tls.yaml','-f',override]
 context=ssl.create_default_context(cafile=d+'/ca.pem')
 failed=False
 def experiment(target,mode,pace=0,duration=options.duration):
  start=time.monotonic(); deadline=start+duration
  def worker(i):
   cnt=collections.Counter(); lat=[]; conn=None
   while time.monotonic()<deadline:
    if pace: time.sleep(pace)
    stage='connect'; t=time.monotonic()
    try:
     if conn is None or conn.sock is None:
      if target=='tls': conn=http.client.HTTPSConnection('localhost',8443,context=context,timeout=3)
      elif target=='proxy': conn=http.client.HTTPConnection('127.0.0.1',18080,timeout=3)
      else: conn=http.client.HTTPConnection(mock.server.server_address[0],mock.server.server_port,timeout=3)
      conn.connect(); cnt['connected']+=1
     else: cnt['reused']+=1
     stage='send'; body=json.dumps({'model':'m','prompt':'same','stream':False}); conn.request('POST','/api/generate',body,{'Content-Type':'application/json','X-Proxy-Tenant-Key':keys[i]})
     stage='headers'; resp=conn.getresponse(); stage='body'; data=resp.read(); cnt['http_'+str(resp.status)]+=1
     if resp.status==200 and json.loads(data).get('response')!='[m] He said "hi" to same': cnt['wrong_body']+=1
     lat.append((time.monotonic()-t)*1000)
    except Exception as e:
     cnt['error_'+stage+'_'+type(e).__name__+'_'+str(getattr(e,'errno',None))]+=1
     if conn: conn.close()
     conn=None
    if mode=='fresh' and conn: conn.close(); conn=None
   if conn: conn.close()
   return cnt,lat
  with concurrent.futures.ThreadPoolExecutor(4) as p: rows=list(p.map(worker,range(4)))
  c=collections.Counter(); l=[]
  for n,v in rows:c.update(n); l+=v
  l.sort(); return {'target':target,'mode':mode,'pace':pace,'duration':round(time.monotonic()-start,2),'counts':dict(c),'p50_ms':round(statistics.median(l),2) if l else None,'p95_ms':round(l[int(.95*(len(l)-1))],2) if l else None}
 try:
  run(*dc,'up','-d','--build','--wait','--wait-timeout','120',env=env)
  for t in options.targets:
   for mode,pace in [('fresh',0),('fresh',.2),('reuse',0)]:
    for iteration in range(options.trials):
     time.sleep(2)
     result=experiment(t,mode,pace); result['iteration']=iteration+1
     if any((key.startswith('error_') or key == 'wrong_body' or
             (key.startswith('http_') and key not in ('http_200','http_503'))) and value
            for key,value in result['counts'].items()): failed=True
     print(json.dumps(result),flush=True)
     print('STATS',run('docker','stats','--no-stream','--format','{{.Name}} {{.CPUPerc}} {{.MemUsage}}',project+'-tls-1',project+'-proxy-1',env=env).strip(),flush=True)
  logs=run(*dc,'logs','--no-color','--tail','10000',env=env)
  print('LOG_COUNTS',json.dumps({'rate_limited':logs.count('limiting requests'),'connections_limited':logs.count('limiting connections'),'upstream_errors':logs.count('upstream prematurely closed'),'worker_connections':logs.count('worker_connections are not enough'),'open_files':logs.count('Too many open files')}),flush=True)
 finally:
  subprocess.run(dc+['down'],env=env,capture_output=True); mock.stop()
 if failed: raise SystemExit(1)
