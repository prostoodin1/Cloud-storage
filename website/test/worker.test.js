import assert from 'node:assert/strict';
import {test} from 'node:test';
import worker from '../src/index.js';

const origin = 'https://cloud-storage-site.example';
const backend = 'https://cloud-storage.prosto-v-odin1.workers.dev';
const captchaConfig = {TURNSTILE_SECRET:'unit-test-secret',TURNSTILE_SITE_KEY:'unit-test-public-key'};
test('identity stays opt-in and does not fall back to a storage password endpoint',async()=>{
  let called=false;
  const response=await worker.fetch(new Request(origin+'/v2/config'),{STORAGE_SERVER:{fetch:async()=>{called=true;return Response.json({});}}});
  assert.equal(response.status,503);
  assert.equal(called,false);
});
test('identity storage gateway streams bodies and never forwards central credentials to storage',async t=>{
  let observed;
  t.mock.method(globalThis,'fetch',async request=>{observed=request;return Response.json({received_bytes:4});});
  const response=await worker.fetch(new Request(origin+'/v2/storage/server1/uploads/upload1',{
    method:'PATCH',headers:{Origin:origin,Cookie:'cs_identity=global_cookie; unrelated=private',Authorization:'Bearer global_native','X-CSRF-Token':'csrf','Content-Type':'application/offset+octet-stream','Upload-Offset':'0'},body:new Uint8Array([1,2,3,4]),duplex:'half',
  }),{IDENTITY_STORAGE_ORIGINS:'https://storage.example',IDENTITY:{fetch:async request=>{
    assert.equal(request.headers.get('Cookie'),'cs_identity=global_cookie');
    assert.equal(request.headers.get('X-CSRF-Token'),'csrf');
    return Response.json({ticket:'server_only_ticket',server_url:'https://storage.example'});
  }}});
  assert.equal(response.status,200);
  assert.equal(observed.url,'https://storage.example/v1/uploads/upload1');
  assert.equal(observed.headers.get('Authorization'),'Bearer csi_server_only_ticket');
  assert.equal(observed.headers.get('Cookie'),null);
  assert.equal(observed.headers.get('X-CSRF-Token'),null);
  assert.deepEqual([...new Uint8Array(await observed.arrayBuffer())],[1,2,3,4]);
});
test('identity gateway rejects unapproved storage origins and foreign-site mutations',async()=>{
  const env={IDENTITY_STORAGE_ORIGINS:'https://storage.example',IDENTITY:{fetch:async()=>Response.json({ticket:'x',server_url:'https://evil.example'})}};
  assert.equal((await worker.fetch(new Request(origin+'/v2/storage/id/spaces'),env)).status,503);
  assert.equal((await worker.fetch(new Request(origin+'/v2/accounts',{method:'POST',headers:{Origin:'https://evil.example'},body:'{}'}),env)).status,403);
});
test('live status reports an unreachable storage server without taking the website down', async () => {
  const result = await worker.fetch(new Request(origin+'/v1/site/servers'), {STORAGE_SERVER:{fetch:async()=>{throw Error('offline');}}});
  const data = await result.json();
  assert.equal(result.status,200);
  assert.equal(data.servers[0].online,false);
  assert.equal(data.servers[0].registration,'unavailable');
  assert.ok(Date.parse(data.checked_at));
});
test('live status uses health for own server and labels peer heartbeat status separately', async () => {
  const result = await worker.fetch(new Request(origin+'/v1/site/servers'), {STORAGE_SERVER:{fetch:async request=>{
    if(new URL(request.url).pathname==='/v1/health')return Response.json({status:'ok',version:'0.10.8b14'});
    return Response.json({servers:[{url:backend,name:'Own',online:false,registration:'open',storage_ready:true,quota_gib:100},{url:'https://peer.example',name:'Peer',online:true}]});
  }}});
  const data=await result.json();
  assert.equal(data.servers[0].online,true);
  assert.equal(data.servers[0].url,origin);
  assert.equal(data.servers[0].storage_ready,true);
  assert.equal(data.servers[1].status_source,'heartbeat');
});
function passingCaptcha(t, action) { t.mock.method(globalThis,'fetch',async () => Response.json({success:true,hostname:'cloud-storage-site.example',action})); }

test('homepage stays available when the storage computer is offline', async () => {
  const result = await worker.fetch(new Request(origin), {
    ASSETS: {fetch: async () => new Response('<h1>Cloud Storage</h1>', {headers: {'Content-Type':'text/html'}})},
    STORAGE_SERVER: {fetch: async () => { throw Error('offline'); }},
  });
  assert.equal(result.status, 200);
  assert.match(await result.text(), /Cloud Storage/);
  assert.equal(result.headers.get('Cache-Control'), 'no-store');
});

test('admin paths and foreign-origin mutations cannot reach the server', async () => {
  let calls = 0;
  const env = {STORAGE_SERVER: {fetch: async () => { calls++; return Response.json({}); }}};
  assert.equal((await worker.fetch(new Request(origin+'/v1/admin/users'), env)).status, 404);
  assert.equal((await worker.fetch(new Request(origin+'/v1/web/login', {
    method:'POST', headers:{Origin:'https://foreign.example'}, body:'{}',
  }), env)).status, 403);
  assert.equal(calls, 0);
});

test('same-origin login forwards credentials only to the fixed backend and filters unrelated cookies', async t => {
  passingCaptcha(t,'login');
  let observed;
  const response = await worker.fetch(new Request(origin+'/v1/web/login', {
    method:'POST', headers:{Origin:origin, 'Content-Type':'application/json', Cookie:'analytics=private; cloud_storage_session=qa_token; other=private'},
    body:JSON.stringify({username:'qauser',password:'synthetic-password',captcha_token:'valid-token'}),
  }), {...captchaConfig,STORAGE_SERVER:{fetch:async request => {
    observed={url:request.url,origin:request.headers.get('Origin'),cookie:request.headers.get('Cookie'),body:await request.json()};
    return Response.json({csrf:'qa-csrf'}, {headers:{'Set-Cookie':'cloud_storage_session=new_token; HttpOnly; Secure; SameSite=Strict; Path=/'}});
  }}});
  assert.equal(response.status,200);
  assert.equal(observed.url,backend+'/v1/web/login');
  assert.equal(observed.origin,backend);
  assert.equal(observed.cookie,'cloud_storage_session=qa_token');
  assert.equal(observed.body.password,'synthetic-password');
  assert.equal(observed.body.captcha_token,undefined);
  assert.match(response.headers.get('Set-Cookie'), /HttpOnly/);
});

test('catalog retains this website URL instead of sending visitors back to the API hostname', async () => {
  const result = await worker.fetch(new Request(origin+'/v1/public/servers'), {STORAGE_SERVER:{fetch:async () => Response.json({servers:[
    {url:backend,name:'Home'}, {url:'https://other.example',name:'Other'},
  ]})}});
  const data = await result.json();
  assert.equal(data.servers[0].url,origin);
  assert.equal(data.servers[1].url,'https://other.example');
});

test('old server is identified honestly and registration is disabled until b14 is installed', async t => {
  passingCaptcha(t,'signup');
  const env = {...captchaConfig,STORAGE_SERVER:{fetch:async request => request.url.endsWith('/v1/health')
    ? Response.json({status:'ok',version:'0.10.8b13',server_name:'Home'}) : Response.json({detail:'not found'},{status:404})}};
  const result = await worker.fetch(new Request(origin+'/v1/public/servers'),env);
  const data = await result.json();
  assert.equal(data.servers[0].registration,'upgrade-required');
  assert.equal(data.servers[0].quota_gib,null);
  const signup = await worker.fetch(new Request(origin+'/v1/web/signup',{method:'POST',headers:{Origin:origin},body:JSON.stringify({captcha_token:'valid-token'})}),env);
  assert.equal(signup.status,503);
  assert.match((await signup.json()).detail,/b14/);
});

test('file bodies are passed through as streams without buffering the complete upload', async () => {
  const payload = new Uint8Array(1024 * 1024).fill(42);
  let received;
  const response = await worker.fetch(new Request(origin+'/v1/uploads/session', {
    method:'PATCH',headers:{Origin:origin,'Content-Type':'application/offset+octet-stream'},body:payload,
  }),{STORAGE_SERVER:{fetch:async request => {received=new Uint8Array(await request.arrayBuffer());return Response.json({received_bytes:received.length});}}});
  assert.equal(response.status,200);
  assert.deepEqual(received,payload);
});


test('all authentication forms reject missing captcha without calling the backend', async () => {
  let calls=0;
  const env={...captchaConfig,STORAGE_SERVER:{fetch:async()=>{calls++;return Response.json({});}}};
  for(const path of ['signup','login','pair']) {
    const response=await worker.fetch(new Request(origin+'/v1/web/'+path,{method:'POST',headers:{Origin:origin},body:'{}'}),env);
    assert.equal(response.status,422);
  }
  assert.equal(calls,0);
});

test('invalid, expired, wrong-host and wrong-action captcha never create an account', async t => {
  let verification={success:false};let calls=0;
  t.mock.method(globalThis,'fetch',async()=>Response.json(verification));
  const env={...captchaConfig,STORAGE_SERVER:{fetch:async()=>{calls++;return Response.json({});}}};
  for(const value of [
    {success:false,'error-codes':['invalid-input-response']},
    {success:false,'error-codes':['timeout-or-duplicate']},
    {success:true,hostname:'foreign.example',action:'signup'},
    {success:true,hostname:'cloud-storage-site.example',action:'login'},
  ]) {
    verification=value;
    const response=await worker.fetch(new Request(origin+'/v1/web/signup',{method:'POST',headers:{Origin:origin},body:JSON.stringify({captcha_token:'token'})}),env);
    assert.equal(response.status,403);
  }
  assert.equal(calls,0);
});

test('captcha failures and oversized requests fail closed and public config never returns the secret', async t => {
  t.mock.method(globalThis,'fetch',async()=>{throw Error('network unavailable');});
  const env={...captchaConfig,STORAGE_SERVER:{fetch:async()=>{throw Error('backend must not be called');}}};
  const request=body=>new Request(origin+'/v1/web/signup',{method:'POST',headers:{Origin:origin},body:JSON.stringify(body)});
  assert.equal((await worker.fetch(request({captcha_token:'token'}),env)).status,503);
  assert.equal((await worker.fetch(request({captcha_token:'token',padding:'x'.repeat(17000)}),env)).status,413);
  assert.equal((await worker.fetch(request({captcha_token:'token'}),{...env,TURNSTILE_SECRET:''})).status,503);
  const config=await worker.fetch(new Request(origin+'/v1/site/captcha'),env);
  assert.deepEqual(await config.json(),{enabled:true,sitekey:'unit-test-public-key'});
});

test('reusing a redeemed token is rejected before the second backend request', async t => {
  const used=new Set();let backendCalls=0;
  t.mock.method(globalThis,'fetch',async(url,init)=>{
    assert.equal(url,'https://challenges.cloudflare.com/turnstile/v0/siteverify');
    const token=init.body.get('response');
    const success=!used.has(token);used.add(token);
    return Response.json({success,hostname:'cloud-storage-site.example',action:'signup'});
  });
  const env={...captchaConfig,STORAGE_SERVER:{fetch:async()=>{backendCalls++;return Response.json({username:'qa'});}}};
  const request=()=>new Request(origin+'/v1/web/signup',{method:'POST',headers:{Origin:origin},body:JSON.stringify({captcha_token:'one-use-token',username:'qa',password:'synthetic-password'})});
  assert.equal((await worker.fetch(request(),env)).status,200);
  assert.equal((await worker.fetch(request(),env)).status,403);
  assert.equal(backendCalls,1);
});
