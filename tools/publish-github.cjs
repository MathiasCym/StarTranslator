// Run in GitHub Actions with its repository-scoped token; never ship that token.
const fs=require('node:fs'),path=require('node:path'),crypto=require('node:crypto')
const root=path.resolve(__dirname,'..'),pkg=JSON.parse(fs.readFileSync(path.join(root,'package.json'))),repository=process.env.GITHUB_REPOSITORY||'MathiasCym/StarTranslator',token=process.env.GITHUB_TOKEN
if(!token)throw Error('GitHub Actions publishing token is required')
const tag='v'+pkg.version,api='https://api.github.com/repos/'+repository
async function call(method,url,body,headers={}){const response=await fetch(url,{method,headers:{Accept:'application/vnd.github+json',Authorization:'Bearer '+token,'X-GitHub-Api-Version':'2022-11-28',...headers},body:body===undefined?undefined:Buffer.isBuffer(body)?body:JSON.stringify(body)});if(response.status===404)return null;if(!response.ok)throw Error('GitHub publishing failed: HTTP '+response.status);return response.status===204?null:response.json()}
;(async()=>{
 const offlineAssets=require('../build/offline-release-assets.json')[pkg.version]||[]
 const existing=await call('GET',api+'/releases/tags/'+tag)||
  (offlineAssets.length ? (await call('GET',api+'/releases?per_page=30')).find(release=>release.tag_name===tag) : null)
 const {repairPlan,preserveRelease}=require('./release-repair.cjs'),repair=repairPlan(existing,pkg.version,JSON.parse(fs.readFileSync(path.join(root,'build/release-repairs.json'))))
 if(existing&&!existing.draft&&!repair){console.log('Version already published; existing assets retained.');return}
 for(const expected of offlineAssets){
  const asset=existing?.assets.find(item=>item.name===expected.name)
  if(asset?.state!=='uploaded'||asset.size!==expected.size||asset.digest!=='sha256:'+expected.sha256){
   throw Error('Missing or invalid draft language pack: '+expected.name)
  }
 }
 if(repair){
  const previous=await call('GET',api+'/git/ref/tags/'+tag)
  if(previous?.object.type!=='commit'||!existing.draft&&previous.object.sha!==repair.sourceCommit)throw Error('Release repair tag changed; previous release retained')
  if(!existing.draft)await preserveRelease(existing,path.join(root,'dist/qa/release-200/preserved-first-release'))
  const backup=await call('GET',api+'/git/ref/tags/'+repair.backupTag)
  if(backup&&backup.object.sha!==repair.sourceCommit)throw Error('Release backup tag differs')
  if(!backup)await call('POST',api+'/git/refs',{ref:'refs/tags/'+repair.backupTag,sha:repair.sourceCommit},{'Content-Type':'application/json'})
  await call('PATCH',api+'/releases/'+existing.id,{draft:true},{'Content-Type':'application/json'})
  if(previous.object.sha!==process.env.GITHUB_SHA)await call('PATCH',api+'/git/refs/tags/'+tag,{sha:process.env.GITHUB_SHA,force:false},{'Content-Type':'application/json'})
 }
 const match=fs.readFileSync(path.join(root,'CHANGELOG.md'),'utf8').match(new RegExp('## \\['+pkg.version.replaceAll('.','\\.')+'\\] - [^\\n]+\\n([\\s\\S]*?)(?=\\n## |$)'))
 const release=existing||await call('POST',api+'/releases',{tag_name:tag,target_commitish:process.env.GITHUB_SHA,name:'星译官 '+tag,body:match?.[1].trim()||'',draft:true,prerelease:false},{'Content-Type':'application/json'})
 const installer=fs.readFileSync(path.join(root,'dist/星译官 Setup '+pkg.version+'.exe'))
 const name='StarTranslator-Setup-'+pkg.version+'.exe',sha=crypto.createHash('sha256').update(installer).digest('hex')
 const metadata={schema:1,version:pkg.version,platform:'win32',architecture:'x64',filename:name,size:installer.length,sha256:sha}
 const files=[[name,installer],['update.json',Buffer.from(JSON.stringify(metadata,null,2)+'\n')],['SHA256SUMS.txt',Buffer.from(sha+'  '+name+'\n')]]
 const incremental=JSON.parse(fs.readFileSync(path.join(root,'dist/incremental/incremental.json'),'utf8'))
 require('../lib/incremental-source').validateIndex(incremental,pkg.version)
 for(const item of incremental.patches){const bytes=fs.readFileSync(path.join(root,'dist/incremental',item.filename));if(bytes.length!==item.size||crypto.createHash('sha256').update(bytes).digest('hex')!==item.sha256)throw Error('Incremental release asset mismatch');files.push([item.filename,bytes])}
 for(const filename of ['incremental.json','SHA256SUMS.incremental.txt'])files.push([filename,fs.readFileSync(path.join(root,'dist/incremental',filename))])
 const small=JSON.parse(fs.readFileSync(path.join(root,'dist/incremental/small-updaters.json'),'utf8'))
 for(const item of small.updates){
  const bytes=fs.readFileSync(path.join(root,'dist/incremental',item.filename))
  if(item.filename!==`StarTranslator-SmallUpdate-${item.from}-to-${pkg.version}.exe`||bytes.length!==item.size||crypto.createHash('sha256').update(bytes).digest('hex')!==item.sha256)throw Error('Small updater release asset mismatch')
  files.push([item.filename,bytes])
 }
 files.push(['small-updaters.json',Buffer.from(JSON.stringify(small,null,2)+'\n')])
 for(const [filename,bytes] of files){
  const old=(release.assets||[]).find(a=>a.name===filename)
  if(old)await call('DELETE',api+'/releases/assets/'+old.id)
  const asset=await call('POST',release.upload_url.split('{')[0]+'?name='+encodeURIComponent(filename),bytes,{'Content-Type':'application/octet-stream','Content-Length':String(bytes.length)})
  if(asset.size!==bytes.length||asset.digest!=='sha256:'+crypto.createHash('sha256').update(bytes).digest('hex'))throw Error('Uploaded release asset verification failed')
 }
 const notes=[match?.[1].trim(),...offlineAssets.map(asset=>`- [${asset.name}](https://github.com/${repository}/releases/download/${tag}/${asset.name})`)].filter(Boolean).join('\n\n')
 await call('PATCH',api+'/releases/'+release.id,{draft:false,make_latest:'true',body:notes,target_commitish:process.env.GITHUB_SHA},{'Content-Type':'application/json'})
 console.log(JSON.stringify({published:true,version:pkg.version,url:'https://github.com/'+repository+'/releases/tag/'+tag,size:installer.length,sha256:sha}))
})().catch(error=>{console.error(error.message);process.exitCode=1})
