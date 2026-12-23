// Finish a draft only when its original installer passed the normal release workflow.
const fs = require('node:fs');
const path = require('node:path');
const crypto = require('node:crypto');
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const { pipeline } = require('node:stream/promises');
const { Readable } = require('node:stream');
const { setTimeout: sleep } = require('node:timers/promises');

const root = process.cwd();
const repo = process.env.GITHUB_REPOSITORY;
const token = process.env.GITHUB_TOKEN;
const api = 'https://api.github.com/repos/' + repo;
const headers = {
  Authorization: 'Bearer ' + token,
  Accept: 'application/vnd.github+json',
  'X-GitHub-Api-Version': '2022-11-28'
};
const json = file => JSON.parse(fs.readFileSync(path.join(root, file), 'utf8'));
const sha256 = bytes => crypto.createHash('sha256').update(bytes).digest('hex');
const assetsMatch = (asset, expected) => asset?.state === 'uploaded' &&
  asset.size === expected.size && asset.digest === expected.digest;
const run = (exe, args) => execFileSync(exe, args, { cwd: root, stdio: 'inherit', windowsHide: true });

async function request(method, url, body, extraHeaders = {}) {
  const response = await fetch(url, {
    method, headers: { ...headers, ...extraHeaders },
    body, signal: AbortSignal.timeout(120000), redirect: 'error'
  });
  if (!response.ok) throw Error(method + ' GitHub API: HTTP ' + response.status);
  return response.status === 204 ? null : response.json();
}

async function get(url) {
  for (let attempt = 0; ; attempt++) {
    try { return await request('GET', url); }
    catch (error) {
      if (attempt === 3) throw error;
      await sleep(2000 * (attempt + 1));
    }
  }
}

async function originalBuild(draft) {
  assert.match(draft.target_commitish, /^[a-f0-9]{40}$/);
  const { workflow_runs: runs } = await get(api + '/actions/runs?head_sha=' + draft.target_commitish);
  for (const build of runs) {
    if (build.name !== 'Build and publish StarTranslator' || build.conclusion !== 'failure' ||
        build.head_branch !== 'main' || build.head_sha !== draft.target_commitish) continue;
    const { jobs } = await get(api + '/actions/runs/' + build.id + '/jobs');
    const job = jobs.find(value => value.name === 'windows');
    const steps = job?.steps || [];
    const publish = steps.findIndex(step => step.name === 'Publish verified release');
    const required = ['Backend regression checks', 'Installation and update regression checks',
      'Build exact source version', 'Verify extracted installer images and complete payload',
      'Build and apply verified small updates from recent releases'];
    if (publish > 0 && steps[publish].conclusion === 'failure' &&
        steps.slice(0, publish).every(step => step.conclusion === 'success') &&
        required.every(name => steps.some(step => step.name === name && step.conclusion === 'success'))) {
      return build.id;
    }
  }
  throw Error('No original build with passing validation and an upload-only failure.');
}

async function downloadInstaller(asset, file) {
  for (let attempt = 0; ; attempt++) {
    try {
      let response = await fetch(api + '/releases/assets/' + asset.id, {
        headers: { ...headers, Accept: 'application/octet-stream' }, redirect: 'manual',
        signal: AbortSignal.timeout(180000)
      });
      if (response.status >= 300 && response.status < 400) {
        const url = new URL(response.headers.get('location'));
        assert(url.protocol === 'https:' &&
          ['release-assets.githubusercontent.com', 'objects.githubusercontent.com',
           'github-releases.githubusercontent.com'].includes(url.hostname));
        response = await fetch(url, { redirect: 'error', signal: AbortSignal.timeout(180000) });
      }
      assert(response.ok, 'Draft installer download failed');
      await pipeline(Readable.fromWeb(response.body), fs.createWriteStream(file));
      assert.equal(fs.statSync(file).size, asset.size);
      const digest = crypto.createHash('sha256');
      for await (const chunk of fs.createReadStream(file)) digest.update(chunk);
      assert.equal('sha256:' + digest.digest('hex'), asset.digest);
      return;
    } catch (error) {
      fs.rmSync(file, { force: true });
      if (attempt === 2) throw error;
      await sleep(3000 * (attempt + 1));
    }
  }
}

async function uploadMissing(draft, name, bytes) {
  const expected = { size: bytes.length, digest: 'sha256:' + sha256(bytes) };
  const endpoint = api + '/releases/' + draft.id;
  const uploadUrl = new URL(draft.upload_url.split('{')[0]);
  assert.equal(uploadUrl.origin, 'https://uploads.github.com');
  uploadUrl.searchParams.set('name', name);
  for (let attempt = 0; attempt < 4; attempt++) {
    const release = await get(endpoint);
    assert(release.draft && release.target_commitish === draft.target_commitish);
    const matches = release.assets.filter(asset => asset.name === name);
    assert(matches.length <= 1, 'Duplicate release asset: ' + name);
    const previous = matches[0];
    if (assetsMatch(previous, expected)) return;
    if (previous) {
      assert.equal(previous.state, 'starter', 'Uploaded asset differs: ' + name);
      await request('DELETE', api + '/releases/assets/' + previous.id);
    }
    try {
      const uploaded = await request('POST', uploadUrl.href, bytes, {
        'Content-Type': 'application/octet-stream', 'Content-Length': String(bytes.length)
      });
      assert(assetsMatch(uploaded, expected), 'Uploaded asset checksum differs: ' + name);
      return;
    } catch (error) {
      // A connection can break after GitHub has registered the asset.
      // Re-read the draft before every retry instead of deleting a good file.
      if (attempt === 3) throw error;
      console.log('Retrying attachment after checking the draft: ' + name);
      await sleep(3000 * (attempt + 1));
    }
  }
}

async function main() {
  assert(token && repo, 'GitHub Actions release context is required');
  const version = json('package.json').version;
  const tag = 'v' + version;
  const releases = await get(api + '/releases?per_page=100');
  const draft = releases.find(release => release.tag_name === tag && release.draft);
  const installerName = 'StarTranslator-Setup-' + version + '.exe';
  const installer = draft?.assets.find(asset => asset.name === installerName);
  if (!installer || installer.state !== 'uploaded' || !/^sha256:[a-f0-9]{64}$/.test(installer.digest || '')) {
    console.log('No verified uploaded installer to recover.');
    return;
  }
  const build = await originalBuild(draft);
  console.log('Recovering the immutable installer from validated workflow ' + build);
  run('git', ['checkout', '--detach', draft.target_commitish]);
  assert.equal(json('package.json').version, version);
  const target = path.join(root, 'dist', 'qa', 'recovered-installer');
  const output = path.join(root, 'dist', 'incremental');
  const sourceFile = path.join(root, 'dist', installerName);
  fs.mkdirSync(target, { recursive: true });
  fs.mkdirSync(output, { recursive: true });
  const incrementalQA = path.join(root, 'dist', 'qa', 'incremental');
  fs.mkdirSync(incrementalQA, { recursive: true });
  await downloadInstaller(installer, sourceFile);
  run(path.join(process.env.ProgramFiles, '7-Zip', '7z.exe'), ['x', sourceFile, '-y', '-o' + target, '-xr!$PLUGINSDIR', '-bso0']);
  const manifest = JSON.parse(fs.readFileSync(path.join(target, 'resources', 'install-manifest.json'), 'utf8'));
  const integrity = await require(path.join(root, 'lib/install-integrity')).verifyInstallation(target, manifest, version);
  assert(integrity.complete, 'Recovered installer payload integrity failed');
  fs.writeFileSync(path.join(incrementalQA, 'target.json'), JSON.stringify({ folder: target }));
  run(process.execPath, ['tools/build-patch-helper.cjs']);
  run(process.execPath, ['tools/build-incremental.cjs']);

  const index = json('dist/incremental/incremental.json');
  require(path.join(root, 'lib/incremental-source')).validateIndex(index, version);
  const latest = releases.filter(r => !r.draft && !r.prerelease &&
    /^v\d+\.\d+\.\d+$/.test(r.tag_name) &&
    require(path.join(root, 'lib/github-updates')).newer(version, r.tag_name))
    .sort((a,b) => require(path.join(root, 'lib/github-updates')).newer(a.tag_name,b.tag_name) ? -1 : 1)[0];
  assert(index.patches.some(patch => patch.from === latest?.tag_name.slice(1)), 'Latest release needs a verified incremental update');
  const metadata = {
    schema: 1, version, platform: 'win32', architecture: 'x64',
    filename: installerName, size: installer.size, sha256: installer.digest.slice(7)
  };
  const files = [
    ['update.json', Buffer.from(JSON.stringify(metadata, null, 2) + '\n')],
    ['SHA256SUMS.txt', Buffer.from(metadata.sha256 + '  ' + installerName + '\n')]
  ];
  for (const item of [...index.patches, ...json('dist/incremental/small-updaters.json').updates]) {
    const bytes = fs.readFileSync(path.join(output, item.filename));
    assert.equal(bytes.length, item.size);
    assert.equal(sha256(bytes), item.sha256);
    files.push([item.filename, bytes]);
  }
  for (const name of ['incremental.json', 'SHA256SUMS.incremental.txt', 'small-updaters.json']) {
    files.push([name, fs.readFileSync(path.join(output, name))]);
  }
  const languageAssets = json('build/offline-release-assets.json')[version] || [];
  for (const expected of languageAssets) {
    assert(assetsMatch(draft.assets.find(asset => asset.name === expected.name), {
      size: expected.size, digest: 'sha256:' + expected.sha256
    }), 'Draft language pack differs: ' + expected.name);
  }
  for (const [name, bytes] of files) {
    await uploadMissing(draft, name, bytes);
    console.log('Verified attachment: ' + name);
  }

  const endpoint = api + '/releases/' + draft.id;
  const ready = await get(endpoint);
  assert(ready.draft && ready.target_commitish === draft.target_commitish);
  assert(assetsMatch(ready.assets.find(a => a.name === installerName), installer));
  for (const [name, bytes] of files) {
    assert(assetsMatch(ready.assets.find(a => a.name === name), {
      size: bytes.length, digest: 'sha256:' + sha256(bytes)
    }), 'Missing release attachment: ' + name);
  }
  const notes = [draft.body, ...languageAssets.map(asset =>
    '- [' + asset.name + '](https://github.com/' + repo + '/releases/download/' + tag + '/' + asset.name + ')')].join('\n\n');
  const published = await request('PATCH', endpoint, JSON.stringify({
    draft: false, make_latest: 'true', body: notes, target_commitish: draft.target_commitish
  }), { 'Content-Type': 'application/json' });
  assert.equal(published.draft, false);
  assert.equal(published.tag_name, tag);
  fs.appendFileSync(process.env.GITHUB_OUTPUT, 'published=true\n');
  console.log('Recovered and published ' + tag + ' without rebuilding its installer.');
}

main().catch(error => { console.error(error.message); process.exitCode = 1; });
