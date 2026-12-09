const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm');
const fs=require('node:fs');
const path=require('node:path');
const crypto=require('node:crypto');
const ts=require('typescript');

function identityFixture(){
  const credentials=new Map(), listeners=new Set(), calls=[];
  let time=Date.now();
  const exports={};
  const fetch=async(url,init)=>{
    calls.push({url,init});
    const body=init.body?JSON.parse(init.body):{};
    if(url.endsWith('/v2/config'))return {ok:true,json:async()=>({enabled:true})};
    if(url.endsWith('/v2/oauth/token'))return {ok:true,json:async()=>({access_token:'access-'+calls.length,refresh_token:'cir_refresh-'+calls.length,expires_in:900})};
    if(url.endsWith('/v2/servers'))return {ok:true,json:async()=>({servers:[{id:'one',url:'https://storage.example',name:'Home',online:true}]})};
    if(url.endsWith('/ticket'))return {ok:true,json:async()=>({ticket:'renewed-ticket',server_url:'https://storage.example'})};
    throw Error('Unexpected request '+url+' '+body.grant_type);
  };
  let opened='';
  const Linking={addEventListener:(_,callback)=>{listeners.add(callback);return {remove:()=>listeners.delete(callback)};},openURL:async url=>{opened=url;}};
  const code=ts.transpileModule(fs.readFileSync(path.join(__dirname,'../src/identity.ts'),'utf8'),{compilerOptions:{module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2022}}).outputText;
  vm.runInNewContext(code,{exports,URL,URLSearchParams,fetch,setTimeout,clearTimeout,atob,Date:{now:()=>time},require(name){
    if(name==='react-native')return {Linking};
    if(name==='expo-secure-store')return {getItemAsync:async key=>credentials.get(key),setItemAsync:async(key,value)=>credentials.set(key,value)};
    if(name==='expo-crypto')return {getRandomBytesAsync:async size=>new Uint8Array(crypto.randomBytes(size)),digestStringAsync:async(_,value)=>crypto.createHash('sha256').update(value).digest('base64'),CryptoDigestAlgorithm:{SHA256:'sha256'},CryptoEncoding:{BASE64:'base64'}};
    throw Error(name);
  }});
  return {exports,calls,listeners,opened:()=>opened,advance:()=>{time+=901000;},emit:url=>{for(const listener of listeners)listener({url});},credentials};
}
test('browser login validates state and redirect before exchanging the one-use PKCE code',async()=>{
  const f=identityFixture();
  const pending=f.exports.identityLogin();
  while(!f.opened())await new Promise(resolve=>setImmediate(resolve));
  const params=new URLSearchParams(new URL(f.opened()).hash.slice(1));
  assert.equal(params.get('client_id'),'android');
  assert.match(params.get('code_challenge'),/^[A-Za-z0-9_-]{43}$/);
  f.emit('cloudstorage://oauth/callback?state=wrong&code=stolen');
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(f.calls.filter(call=>call.url.endsWith('/token')).length,0);
  f.emit('cloudstorage://oauth/callback?state='+params.get('state')+'&code=approved');
  const rows=await pending;
  assert.equal(rows[0].id,'one');
  const exchange=JSON.parse(f.calls.find(call=>call.url.endsWith('/token')).init.body);
  assert.equal(exchange.code,'approved');
  assert.equal(crypto.createHash('sha256').update(exchange.code_verifier).digest('base64url'),params.get('code_challenge'));
  assert.equal(f.listeners.size,0);
  assert.equal(f.credentials.size,1);
});
test('concurrent renewal rotates the global refresh credential only once',async()=>{
  const f=identityFixture();
  f.credentials.set('cloud-storage-identity-refresh-v2','cir_existing');
  await f.exports.identityLogin();
  f.advance();
  const claims=Buffer.from(JSON.stringify({iss:f.exports.IDENTITY_ORIGIN,aud:'one',exp:1})).toString('base64url');
  const ticket='csi_'+claims+'.signature';
  const results=await Promise.all([f.exports.refreshIdentityTicket(ticket,'https://storage.example'),f.exports.refreshIdentityTicket(ticket,'https://storage.example')]);
  assert.deepEqual(results,['csi_renewed-ticket','csi_renewed-ticket']);
  assert.equal(f.calls.filter(call=>call.url.endsWith('/token')).length,2);
  assert.notEqual(f.credentials.get('cloud-storage-identity-refresh-v2'),'cir_existing');
});
test('a ticket for an unknown account authority is never sent for renewal',async()=>{
  const f=identityFixture();
  const claims=Buffer.from(JSON.stringify({iss:'https://evil.example',aud:'one',exp:1})).toString('base64url');
  await assert.rejects(f.exports.refreshIdentityTicket('csi_'+claims+'.x','https://storage.example'),/Неизвестная/);
  assert.equal(f.calls.length,0);
});
