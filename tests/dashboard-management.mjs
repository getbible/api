// Browser -> real dashboard Unix HTTP -> peer-checked broker -> prefixed CLI.
// Only the trusted TLS proxy and external Telegram delivery are substituted.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import http from 'node:http';
import {createInterface} from 'node:readline';
import {fileURLToPath, pathToFileURL} from 'node:url';
import {once} from 'node:events';

const {chromium} = await import(pathToFileURL(process.env.PLAYWRIGHT_MODULE).href);
const browser = await chromium.launch({headless: true, ...(process.env.CHROMIUM_EXECUTABLE_PATH ?
  {executablePath: process.env.CHROMIUM_EXECUTABLE_PATH, args: ['--disable-dev-shm-usage']} : {})});
const fixture = spawn('python3', [fileURLToPath(new URL('integration/dashboard-fixture.py', import.meta.url))],
  {stdio: ['pipe', 'pipe', 'inherit']});
const closed = once(fixture, 'close');
const lines = createInterface({input: fixture.stdout})[Symbol.asyncIterator]();
async function control(command) {
  if (command) fixture.stdin.write(command + '\n');
  const line = await lines.next();
  assert.ok(!line.done, 'Dashboard fixture exited prematurely');
  return JSON.parse(line.value);
}
const origin = 'https://dashboard.example.test';
const page = await browser.newPage();
page.setDefaultTimeout(30000);
const button = name => page.getByRole('button', {name, exact: typeof name === 'string'});
const manage = () => page.getByRole('navigation', {name: 'Main navigation'}).getByRole('button', {name: 'Manage', exact: true}).click();
const errors = [];
page.on('pageerror', err => errors.push(err.message));
try {
  const socketPath = await control();
  // The browser still supplies the origin, secure cookie and CSRF header.
  await page.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== origin) return route.abort();
    const headers = {...await request.allHeaders(), host: url.host, 'x-getbible-client-ip': '192.0.2.9', connection: 'close'};
    for (const key of Object.keys(headers)) if (key.startsWith(':')) delete headers[key];
    const response = await new Promise((resolve, reject) => {
      const req = http.request({socketPath, path: url.pathname + url.search, method: request.method(), headers}, resolve);
      req.on('error', reject);
      req.end(request.postDataBuffer());
    });
    const chunks = [];
    for await (const chunk of response) chunks.push(chunk);
    const outgoing = {...response.headers};
    if (outgoing['set-cookie']) outgoing['set-cookie'] = outgoing['set-cookie'][0];
    await route.fulfill({status: response.statusCode, headers: outgoing, body: Buffer.concat(chunks)});
  });
  await page.goto(origin);
  await page.getByLabel('Password', {exact: true}).fill('Synthetic test password only');
  await button('Continue with Telegram').click();
  const code = page.getByLabel('Telegram code', {exact: true});
  await code.waitFor();
  await code.fill(String(await control('code')));
  await button('Verify and open dashboard').click();

  async function overview() {
    await page.getByText('2 unique IPs', {exact: true}).waitFor();
    const values = await page.locator('.metric strong').allTextContents();
    assert.equal(values[0], '3');
    assert.equal(values[4], '1');
    return values;
  }
  const before = await overview();
  await page.getByText('getBible dashboard 3.7.1', {exact: true}).waitFor();
  await page.getByText('Management available', {exact: true}).waitFor();
  await page.getByText('Review pending changes', {exact: true}).waitFor();
  async function run(value, expected = 'succeeded', locked = false) {
    await manage();
    await button(/^Settings Environment/).click();
    await button(/^Environment and defaults/).click();
    await button(value === undefined ? /^Show effective settings/ : /^Set a system configuration value/).click();
    if (value !== undefined) {
      await page.getByLabel('Key', {exact: true}).selectOption('ALERT_HOLD_SECONDS');
      await page.getByLabel('Value', {exact: true}).fill(value);
    }
    await button('Review operation').click();
    if (locked) await control('lock');
    const submission = page.waitForResponse(r => r.url() === origin + '/api/actions');
    const poll = status => page.waitForResponse(async r => r.url().startsWith(origin + '/api/jobs/') &&
      (await r.json()).status === status, {timeout: 120000});
    const first = poll(locked ? 'waiting' : expected);
    await button('Run operation').click();
    const job = await (await submission).json();
    assert.equal(job.status, 'queued');
    let result = await (await first).json();
    if (locked) {
      assert.equal(result.id, job.job_id);
      await page.getByText(/waiting for another management command/i).first().waitFor();
      const complete = poll(expected);
      await control('unlock');
      result = await (await complete).json();
    }
    assert.equal(result.id, job.job_id);
    assert.equal(result.operation, value === undefined ? 'settings.show' : 'settings.set');
    assert.equal(result.exit_code === 0, expected === 'succeeded');
    await button('Close details').click();
    await button('Back to overview').click();
    await page.reload();
    assert.deepEqual(await overview(), before);
    console.log(result.operation, result.status);
  }
  await run();
  const original = await control('setting');
  assert.notEqual(original, '75');
  await run('75', 'succeeded', true);
  assert.equal(await control('setting'), '75');
  await run('invalid', 'failed');
  assert.equal(await control('setting'), '75');
  await run(original);
  assert.equal(await control('setting'), original);
  await control('offline');
  await page.reload();
  assert.deepEqual(await overview(), before);
  await page.getByText('Management unavailable', {exact: true}).waitFor();
  await page.getByText('getBible dashboard 3.7.1', {exact: true}).waitFor();
  await manage();
  await page.getByText(/management actions could not be loaded|management service is unavailable/i).first().waitFor();
  await control('online');
  await button('Refresh all').click();
  await button(/^Settings Environment/).waitFor();
  await page.getByText('Management available', {exact: true}).waitFor();
  // The journal reader reports its actual label even without systemd under
  // the disposable prefix. A missing argument would enumerate both siblings.
  await button('Back to overview').click();
  await page.getByLabel('Time range', {exact: true}).selectOption('7 days');
  await page.getByLabel('API domain', {exact: true}).selectOption('query.example.test');
  await page.getByLabel('API endpoint', {exact: true}).selectOption('v3');
  await overview();
  const selected = await page.evaluate(() => history.state.getBible);
  await button('View errors').click();
  const failed = page.getByRole('row').filter({has: page.getByRole('cell', {name: '503', exact: true})});
  await failed.getByRole('button').first().click();
  await button('Manage this target').click();
  await button(/^View service journal/).click();
  await button('Review operation').click();
  await page.getByRole('dialog').getByText('query.example.test/v3/', {exact: true}).waitFor();
  const result = page.waitForResponse(async response => response.url().startsWith(origin + '/api/jobs/') &&
    (await response.json()).status === 'succeeded');
  await button('Run operation').click();
  const checked = await (await result).json();
  assert.equal(checked.operation, 'logs.view');
  assert.equal(checked.arguments.endpoint, 'v3');
  assert.equal(checked.arguments.kind, 'journal');
  assert.match(checked.output, /== query\.example\.test v3 ==/);
  assert.doesNotMatch(checked.output, / v2 /);
  await button('Close details').click();
  await button('Back to overview').click();
  assert.deepEqual(await overview(), before);
  assert.deepEqual(await page.evaluate(() => history.state.getBible), selected);
  assert.deepEqual(errors, []);
  console.log('Management recovered. Reporting stable.');
} catch (error) {
  console.error((await page.locator('body').innerText()).slice(-1300));
  throw error;
} finally {
  fixture.stdin.end();
  await browser.close();
  assert.equal((await closed)[0], 0);
}
