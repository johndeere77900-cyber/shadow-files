import { test } from 'node:test';
import assert from 'node:assert/strict';

import worker from '../src/index.js';

/* ---------------------------------------------------------- test doubles */

class MemoryMultipartUpload {
  constructor(bucket, key, options) {
    this.bucket = bucket;
    this.key = key;
    this.options = options || {};
    this.uploadId = `mpu-${Math.random().toString(36).slice(2)}`;
    this.parts = new Map();
    this.aborted = false;
    bucket._multipart.set(this.uploadId, this);
  }
  async uploadPart(partNumber, value) {
    if (this.aborted) throw new Error('aborted');
    const bytes = value instanceof Uint8Array ? value : new Uint8Array(value);
    const etag = `etag-${partNumber}-${bytes.byteLength}`;
    this.parts.set(partNumber, { partNumber, etag, bytes });
    return { partNumber, etag };
  }
  async complete(parts) {
    if (this.aborted) throw new Error('aborted');
    const sorted = [...parts].sort((a, b) => a.partNumber - b.partNumber);
    const chunks = [];
    let total = 0;
    for (const p of sorted) {
      const rec = this.parts.get(p.partNumber);
      if (!rec || rec.etag !== p.etag) throw new Error('etag mismatch');
      chunks.push(rec.bytes);
      total += rec.bytes.byteLength;
    }
    const out = new Uint8Array(total);
    let off = 0;
    for (const c of chunks) {
      out.set(c, off);
      off += c.byteLength;
    }
    await this.bucket.put(this.key, out, this.options);
    this.bucket._multipart.delete(this.uploadId);
    return { key: this.key, size: total };
  }
  async abort() {
    this.aborted = true;
    this.bucket._multipart.delete(this.uploadId);
  }
}

class MemoryBucket {
  constructor() {
    this.objects = new Map();
    this._multipart = new Map();
  }

  async createMultipartUpload(key, options = {}) {
    return new MemoryMultipartUpload(this, key, options);
  }

  resumeMultipartUpload(key, uploadId) {
    const upload = this._multipart.get(uploadId);
    if (!upload || upload.key !== key) {
      // Return a stub that throws on operations.
      return {
        uploadId,
        key,
        async uploadPart() { throw new Error('unknown upload'); },
        async complete() { throw new Error('unknown upload'); },
        async abort() {},
      };
    }
    return upload;
  }

  async put(key, value, options = {}) {
    const bytes =
      typeof value === 'string' ? new TextEncoder().encode(value) : new Uint8Array(value);
    this.objects.set(key, {
      bytes,
      httpMetadata: options.httpMetadata ?? {},
      customMetadata: options.customMetadata ?? {},
    });
    return { key, size: bytes.byteLength };
  }

  async get(key) {
    const stored = this.objects.get(key);
    if (!stored) return null;
    const bytes = stored.bytes;
    return {
      key,
      size: bytes.byteLength,
      httpMetadata: stored.httpMetadata,
      customMetadata: stored.customMetadata,
      body: new Response(bytes).body,
      text: async () => new TextDecoder().decode(bytes),
      arrayBuffer: async () => bytes.slice().buffer,
    };
  }

  async head(key) {
    const stored = this.objects.get(key);
    if (!stored) return null;
    return { key, size: stored.bytes.byteLength };
  }

  async delete(key) {
    this.objects.delete(key);
  }

  keys() {
    return [...this.objects.keys()].sort();
  }
}

const SECRET = 'test-worker-secret';

function makeEnv(overrides = {}) {
  return {
    PUBLISHING_BUCKET: new MemoryBucket(),
    SHADOW_WORKER_SECRET: SECRET,
    TELEGRAM_TOKEN: '123456:TEST-TOKEN-DO-NOT-LEAK',
    TELEGRAM_CHAT_ID: '424242',
    TELEGRAM_API_BASE: 'https://telegram.test',
    MAX_UPLOAD_BYTES: '104857600',
    LINK_TTL_SECONDS: '3600',
    TELEGRAM_MAX_DOCUMENT_BYTES: '52428800',
    ...overrides,
  };
}

const encoder = new TextEncoder();

function hex(buffer) {
  return [...new Uint8Array(buffer)]
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('');
}

async function sha256(bytes) {
  return hex(await crypto.subtle.digest('SHA-256', bytes));
}

async function hmac(secret, message) {
  const key = await crypto.subtle.importKey(
    'raw',
    encoder.encode(secret),
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign'],
  );
  return hex(await crypto.subtle.sign('HMAC', key, encoder.encode(message)));
}

async function signedRequest(method, path, { body, secret = SECRET, timestamp } = {}) {
  const bytes =
    body === undefined
      ? new Uint8Array(0)
      : body instanceof Uint8Array
        ? body
        : encoder.encode(JSON.stringify(body));
  const ts = timestamp ?? String(Math.floor(Date.now() / 1000));
  const digest = await sha256(bytes);
  const pathname = path.split('?')[0];
  const signature = await hmac(secret, [method, pathname, ts, digest].join('\n'));
  const headers = {
    'x-shadow-timestamp': ts,
    'x-shadow-signature': signature,
  };
  if (body !== undefined) {
    headers['content-type'] = 'application/json';
  }
  return new Request(`https://worker.test${path}`, {
    method,
    headers,
    body: method === 'GET' ? undefined : bytes,
  });
}

async function setupPackage(env, { channelSlug = 'shadow-files', packageId = 'pkg-0001-aaaa' } = {}) {
  const response = await worker.fetch(
    await signedRequest('POST', '/v1/packages', {
      body: {
        channel: { id: `chan-${channelSlug}`, slug: channelSlug, name: 'Shadow Files' },
        package: {
          package_id: packageId,
          project_id: 'project-1',
          publication_id: 'publication-1',
          channel_slug: channelSlug,
          title: 'The Odessa File',
          description: 'A documentary.',
          hashtags: ['#ShadowFiles'],
          tags: ['odessa'],
          category_id: '24',
          category_name: 'Entertainment',
          playlist: 'Shadow Files — Investigations',
          recommended_publish_at: '2026-12-09T18:00:00+00:00',
          sources: [{ title: 'Source', publisher: 'Publisher', uri: 'https://example.test' }],
          disclosures: ['Produced automatically.'],
          duration_seconds: 83.6,
          resolution: '1920x1080',
        },
        telegram_text: 'SHADOW FILES — MANUAL PUBLISHING PACKAGE\n\ntitle etc',
      },
    }),
    env,
  );
  return response;
}

async function upload(env, kind, bytes, { channelSlug = 'shadow-files', packageId = 'pkg-0001-aaaa', contentType = 'video/mp4', filename = 'video.mp4', sha } = {}) {
  const path = `/v1/packages/${packageId}/files/${kind}?channel=${channelSlug}&filename=${encodeURIComponent(filename)}`;
  const digest = sha ?? (await sha256(bytes));
  // Sign with the binary body hash the Worker will compute.
  const ts = String(Math.floor(Date.now() / 1000));
  const signature = await hmac(
    SECRET,
    ['PUT', `/v1/packages/${packageId}/files/${kind}`, ts, await sha256(bytes)].join('\n'),
  );
  const request = new Request(`https://worker.test${path}`, {
    method: 'PUT',
    headers: {
      'content-type': contentType,
      'x-shadow-sha256': digest,
      'x-shadow-timestamp': ts,
      'x-shadow-signature': signature,
    },
    body: bytes,
  });
  return worker.fetch(request, env);
}

function installTelegram({ failOn } = {}) {
  const calls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const method = String(url).split('/').pop();
    const form = init?.body;
    const fields = {};
    const files = {};
    for (const [name, value] of form.entries()) {
      if (typeof value === 'string') fields[name] = value;
      else files[name] = { size: value.size, name: value.name };
    }
    calls.push({ method, fields, files });
    if (failOn && failOn === calls.length) {
      return new Response(
        JSON.stringify({ ok: false, description: 'Bad Request: test failure' }),
        { status: 400 },
      );
    }
    return new Response(
      JSON.stringify({
        ok: true,
        result: { message_id: 1000 + calls.length },
      }),
      { status: 200, headers: { 'content-type': 'application/json' } },
    );
  };
  return {
    calls,
    restore() {
      globalThis.fetch = original;
    },
  };
}

/* ------------------------------------------------------------------ tests */

test('health reports manual mode and never exposes secrets', async () => {
  const env = makeEnv();
  const response = await worker.fetch(new Request('https://worker.test/health'), env);
  assert.equal(response.status, 200);
  const body = await response.json();
  assert.equal(body.ok, true);
  assert.equal(body.mode, 'manual');
  assert.equal(body.autonomous_publishing, false);
  assert.equal(body.bucket_bound, true);
  const text = JSON.stringify(body);
  assert.ok(!text.includes('TEST-TOKEN'));
  assert.ok(!text.includes(SECRET));
});

test('unauthenticated and badly signed requests are rejected', async () => {
  const env = makeEnv();
  const unsigned = await worker.fetch(new Request('https://worker.test/v1/packages'), env);
  assert.equal(unsigned.status, 401);
  assert.equal((await unsigned.json()).error, 'missing_signature');

  const wrongSecret = await worker.fetch(
    await signedRequest('GET', '/v1/packages', { secret: 'other-secret' }),
    env,
  );
  assert.equal(wrongSecret.status, 401);
  assert.equal((await wrongSecret.json()).error, 'invalid_signature');

  const stale = await worker.fetch(
    await signedRequest('GET', '/v1/packages', {
      timestamp: String(Math.floor(Date.now() / 1000) - 4000),
    }),
    env,
  );
  assert.equal(stale.status, 401);
  assert.equal((await stale.json()).error, 'stale_timestamp');
});

test('package creation is authenticated and idempotent per channel', async () => {
  const env = makeEnv();
  const created = await setupPackage(env);
  assert.equal(created.status, 201);
  const body = await created.json();
  assert.equal(body.created, true);
  assert.equal(body.channel, 'shadow-files');
  assert.equal(body.status, 'PACKAGE_READY');
  assert.deepEqual(env.PUBLISHING_BUCKET.keys(), [
    'packages/shadow-files/pkg-0001-aaaa/metadata.json',
  ]);

  const duplicate = await setupPackage(env);
  assert.equal(duplicate.status, 200);
  const duplicateBody = await duplicate.json();
  assert.equal(duplicateBody.duplicate, true);
  assert.equal(duplicateBody.created, false);
});

test('channel identity is validated on creation', async () => {
  const env = makeEnv();
  const mismatch = await worker.fetch(
    await signedRequest('POST', '/v1/packages', {
      body: {
        channel: { id: 'c1', slug: 'shadow-files', name: 'Shadow Files' },
        package: {
          package_id: 'pkg-mismatch',
          project_id: 'p',
          publication_id: 'pub',
          channel_slug: 'shadow-files-football',
        },
        telegram_text: 'x',
      },
    }),
    env,
  );
  assert.equal(mismatch.status, 409);
  assert.equal((await mismatch.json()).error, 'channel_mismatch');

  const badSlug = await worker.fetch(
    await signedRequest('POST', '/v1/packages', {
      body: {
        channel: { id: 'c1', slug: '../etc', name: 'x' },
        package: { package_id: 'pkg-2', project_id: 'p', publication_id: 'pub' },
        telegram_text: 'x',
      },
    }),
    env,
  );
  assert.equal(badSlug.status, 400);
  assert.equal((await badSlug.json()).error, 'invalid_channel');
});

test('video and thumbnail uploads are checksum-verified and stored under channel-scoped keys', async () => {
  const env = makeEnv();
  await setupPackage(env);

  const video = new Uint8Array(1024).fill(7);
  const uploaded = await upload(env, 'video', video);
  assert.equal(uploaded.status, 200);
  const body = await uploaded.json();
  assert.equal(body.bytes, 1024);
  assert.equal(body.sha256, await sha256(video));

  const thumbnail = new Uint8Array(64).fill(3);
  const photo = await upload(env, 'thumbnail', thumbnail, {
    contentType: 'image/png',
    filename: 'thumbnail.png',
  });
  assert.equal(photo.status, 200);

  assert.deepEqual(env.PUBLISHING_BUCKET.keys(), [
    'packages/shadow-files/pkg-0001-aaaa/metadata.json',
    'packages/shadow-files/pkg-0001-aaaa/thumbnail/thumbnail.png',
    'packages/shadow-files/pkg-0001-aaaa/video/video.mp4',
  ]);

  const corrupt = await upload(env, 'video', video, {
    sha: 'a'.repeat(64),
  });
  assert.equal(corrupt.status, 422);
  assert.equal((await corrupt.json()).error, 'checksum_mismatch');
});

test('upload rejects oversized and unsupported files', async () => {
  const env = makeEnv({ MAX_UPLOAD_BYTES: '16' });
  await setupPackage(env);
  const tooLarge = await upload(env, 'video', new Uint8Array(64).fill(1));
  assert.equal(tooLarge.status, 413);
  assert.equal((await tooLarge.json()).error, 'file_too_large');

  const env2 = makeEnv();
  await setupPackage(env2);
  const wrongType = await upload(env2, 'video', new Uint8Array(8).fill(1), {
    contentType: 'text/html',
  });
  assert.equal(wrongType.status, 415);
});

test('delivery sends every part once and records confirmed message ids', async () => {
  const env = makeEnv();
  await setupPackage(env);
  await upload(env, 'video', new Uint8Array(2048).fill(5));
  await upload(env, 'thumbnail', new Uint8Array(128).fill(9), {
    contentType: 'image/png',
    filename: 'thumbnail.png',
  });

  const telegram = installTelegram();
  try {
    const first = await worker.fetch(
      await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/deliver?channel=shadow-files', {
        body: {},
      }),
      env,
    );
    assert.equal(first.status, 200);
    const body = await first.json();
    assert.equal(body.status, 'MANUAL_PUBLICATION_PENDING');
    assert.equal(body.published_to_youtube, false);
    assert.deepEqual(
      telegram.calls.map((call) => call.method),
      ['sendDocument', 'sendPhoto', 'sendDocument', 'sendMessage'],
    );
    assert.equal(telegram.calls[0].files.document.name, 'video.mp4');

    const stored = JSON.parse(
      await (await env.PUBLISHING_BUCKET.get('packages/shadow-files/pkg-0001-aaaa/metadata.json')).text(),
    );
    assert.equal(stored.delivery.parts.video.message_id, 1001);
    assert.equal(stored.delivery.parts.thumbnail_photo.message_id, 1002);
    assert.equal(stored.delivery.parts.thumbnail_document.message_id, 1003);
    assert.deepEqual(stored.delivery.parts.metadata.message_ids, [1004]);

    // A second delivery must not resend anything.
    const second = await worker.fetch(
      await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/deliver?channel=shadow-files', {
        body: {},
      }),
      env,
    );
    assert.equal(second.status, 200);
    const secondBody = await second.json();
    assert.equal(secondBody.duplicate, true);
    assert.equal(telegram.calls.length, 4);
  } finally {
    telegram.restore();
  }
});

test('a failed part keeps confirmed parts and a retry sends only the rest', async () => {
  const env = makeEnv();
  await setupPackage(env);
  await upload(env, 'video', new Uint8Array(2048).fill(5));
  await upload(env, 'thumbnail', new Uint8Array(128).fill(9), {
    contentType: 'image/png',
    filename: 'thumbnail.png',
  });

  const failing = installTelegram({ failOn: 2 });
  try {
    const failed = await worker.fetch(
      await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/deliver?channel=shadow-files', {
        body: {},
      }),
      env,
    );
    assert.equal(failed.status, 502);
    const body = await failed.json();
    assert.equal(body.status, 'TELEGRAM_DELIVERY_FAILED');
    assert.equal(body.error, 'telegram_refused');
    assert.equal(body.parts.video.message_id, 1001);
    assert.equal(body.parts.thumbnail_photo, undefined);
    // The token never appears in an error payload.
    assert.ok(!JSON.stringify(body).includes('TEST-TOKEN'));
  } finally {
    failing.restore();
  }

  const retry = installTelegram();
  try {
    const response = await worker.fetch(
      await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/deliver?channel=shadow-files', {
        body: {},
      }),
      env,
    );
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.equal(body.status, 'MANUAL_PUBLICATION_PENDING');
    // video was already confirmed: only photo, thumbnail document, metadata
    assert.deepEqual(
      retry.calls.map((call) => call.method),
      ['sendPhoto', 'sendDocument', 'sendMessage'],
    );
  } finally {
    retry.restore();
  }
});

test('signed links download the stored object and enforce expiry and signature', async () => {
  const env = makeEnv();
  await setupPackage(env);
  const video = new Uint8Array(256).fill(11);
  await upload(env, 'video', video);

  const telegram = installTelegram();
  let links;
  try {
    const response = await worker.fetch(
      await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/deliver?channel=shadow-files', {
        body: {},
      }),
      env,
    );
    links = (await response.json()).links;
  } finally {
    telegram.restore();
  }

  assert.ok(links.video.includes('/v1/packages/pkg-0001-aaaa/files/video'));
  const download = await worker.fetch(new Request(links.video), env);
  assert.equal(download.status, 200);
  assert.equal(
    (await download.arrayBuffer()).byteLength,
    video.byteLength,
  );

  const tampered = new Request(links.video.replace(/sig=[0-9a-f]+/, `sig=${'b'.repeat(64)}`));
  const badSig = await worker.fetch(tampered, env);
  assert.equal(badSig.status, 403);
  assert.equal((await badSig.json()).error, 'invalid_link');

  const expired = new Request(links.video.replace(/expires=\d+/, 'expires=1'));
  const expiredResponse = await worker.fetch(expired, env);
  assert.equal(expiredResponse.status, 403);

  const crossChannel = new Request(links.video.replace('channel=shadow-files', 'channel=shadow-files-football'));
  const crossResponse = await worker.fetch(crossChannel, env);
  assert.equal(crossResponse.status, 403);
});

test('a channel cannot read or deliver another channel package', async () => {
  const env = makeEnv();
  await setupPackage(env, { channelSlug: 'shadow-files', packageId: 'pkg-doc-0001' });
  await setupPackage(env, { channelSlug: 'shadow-files-football', packageId: 'pkg-ball-0001' });
  await upload(env, 'video', new Uint8Array(32).fill(1), {
    channelSlug: 'shadow-files-football',
    packageId: 'pkg-ball-0001',
  });

  const wrongChannel = await worker.fetch(
    await signedRequest('GET', '/v1/packages?channel=shadow-files&package_id=pkg-ball-0001'),
    env,
  );
  assert.equal(wrongChannel.status, 404);
  assert.equal((await wrongChannel.json()).error, 'package_not_found');

  const correct = await worker.fetch(
    await signedRequest(
      'GET',
      '/v1/packages?channel=shadow-files-football&package_id=pkg-ball-0001',
    ),
    env,
  );
  assert.equal(correct.status, 200);
  const body = await correct.json();
  assert.equal(body.channel, 'shadow-files-football');
  assert.equal(body.files.video.bytes, 32);
});

test('oversized video is delivered as signed links instead of a document', async () => {
  const env = makeEnv({ TELEGRAM_MAX_DOCUMENT_BYTES: '16' });
  await setupPackage(env);
  await upload(env, 'video', new Uint8Array(64).fill(2));

  const telegram = installTelegram();
  try {
    const response = await worker.fetch(
      await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/deliver?channel=shadow-files', {
        body: {},
      }),
      env,
    );
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.equal(body.status, 'MANUAL_PUBLICATION_PENDING');
    assert.equal(telegram.calls[0].method, 'sendMessage');
    assert.ok(telegram.calls[0].fields.text.includes('expires'));
    assert.ok(body.links.video.includes('sig='));
  } finally {
    telegram.restore();
  }
});

test('autonomous publication is refused explicitly', async () => {
  const env = makeEnv();
  const response = await worker.fetch(
    new Request('https://worker.test/v1/publish', { method: 'POST' }),
    env,
  );
  assert.equal(response.status, 403);
  const body = await response.json();
  assert.equal(body.error, 'autonomous_publishing_disabled');
  assert.equal(body.mode, 'manual');
});

test('missing bucket binding is reported without crashing', async () => {
  const env = makeEnv({ PUBLISHING_BUCKET: undefined });
  const response = await worker.fetch(
    await signedRequest('GET', '/v1/packages?channel=shadow-files&package_id=pkg-0001-aaaa'),
    env,
  );
  assert.equal(response.status, 503);
  assert.equal((await response.json()).error, 'bucket_not_bound');
});

test('multipart upload initiates, uploads parts, completes and stores object', async () => {
  const env = makeEnv();
  await setupPackage(env);
  const ts = String(Math.floor(Date.now() / 1000));
  const sig = async (method, path, bodyBytes) => {
    const digest = await sha256(bodyBytes);
    return hmac(SECRET, [method, path, ts, digest].join('\n'));
  };
  // init
  const initBody = { channel: 'shadow-files', filename: 'video.mp4', content_type: 'video/mp4', part_size: 5 * 1024 * 1024 };
  const initBytes = encoder.encode(JSON.stringify(initBody));
  const initReq = new Request('https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/init?channel=shadow-files', {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-shadow-timestamp': ts, 'x-shadow-signature': await sig('POST', '/v1/packages/pkg-0001-aaaa/uploads/video/init', initBytes) },
    body: initBytes,
  });
  const initRes = await worker.fetch(initReq, env);
  assert.equal(initRes.status, 201);
  const initJson = await initRes.json();
  const uploadId = initJson.upload_id;
  assert.ok(uploadId);

  // part 1
  const part1 = new Uint8Array(5 * 1024 * 1024).fill(1);
  const d1 = await sha256(part1);
  const p1Req = new Request(`https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/parts/1?channel=shadow-files&upload_id=${uploadId}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/octet-stream', 'x-shadow-sha256': d1, 'x-shadow-timestamp': ts, 'x-shadow-signature': await hmac(SECRET, ['PUT', '/v1/packages/pkg-0001-aaaa/uploads/video/parts/1', ts, d1].join('\n')) },
    body: part1,
  });
  const p1Res = await worker.fetch(p1Req, env);
  assert.equal(p1Res.status, 200);
  const p1Json = await p1Res.json();
  const etag1 = p1Json.etag;

  // part 2 (smaller, last)
  const part2 = new Uint8Array(1024).fill(2);
  const d2 = await sha256(part2);
  const p2Req = new Request(`https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/parts/2?channel=shadow-files&upload_id=${uploadId}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/octet-stream', 'x-shadow-sha256': d2, 'x-shadow-timestamp': ts, 'x-shadow-signature': await hmac(SECRET, ['PUT', '/v1/packages/pkg-0001-aaaa/uploads/video/parts/2', ts, d2].join('\n')) },
    body: part2,
  });
  const p2Res = await worker.fetch(p2Req, env);
  assert.equal(p2Res.status, 200);
  const p2Json = await p2Res.json();
  const etag2 = p2Json.etag;

  // complete
  const completeBody = { channel: 'shadow-files', upload_id: uploadId, parts: [{ partNumber: 1, etag: etag1 }, { partNumber: 2, etag: etag2 }], final_sha256: 'final' };
  const completeBytes = encoder.encode(JSON.stringify(completeBody));
  const completeReq = new Request('https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/complete?channel=shadow-files', {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-shadow-timestamp': ts, 'x-shadow-signature': await sig('POST', '/v1/packages/pkg-0001-aaaa/uploads/video/complete', completeBytes) },
    body: completeBytes,
  });
  const completeRes = await worker.fetch(completeReq, env);
  assert.equal(completeRes.status, 200);
  const completeJson = await completeRes.json();
  assert.equal(completeJson.status, 'complete');
  assert.equal(completeJson.bytes, part1.byteLength + part2.byteLength);

  // verify stored object
  const obj = await env.PUBLISHING_BUCKET.get('packages/shadow-files/pkg-0001-aaaa/video/video.mp4');
  assert.ok(obj);
  assert.equal(obj.size, part1.byteLength + part2.byteLength);
});

test('telegram webhook rejects invalid secret tokens', async () => {
  const env = makeEnv({ TELEGRAM_WEBHOOK_SECRET: 'webhook-secret' });
  await setupPackage(env);
  const body = JSON.stringify({
    callback_query: {
      id: 'cb-1',
      data: 'confirm:shadow-files:pkg-0001-aaaa',
      message: { chat: { id: 424242 }, message_id: 9999 },
    },
  });
  const bytes = encoder.encode(body);
  const wrong = await worker.fetch(
    new Request('https://worker.test/v1/telegram/webhook', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-telegram-bot-api-secret-token': 'wrong' },
      body: bytes,
    }),
    env,
  );
  assert.equal(wrong.status, 401);
  assert.equal((await wrong.json()).error, 'invalid_webhook_secret');

  const missing = await worker.fetch(
    new Request('https://worker.test/v1/telegram/webhook', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: bytes,
    }),
    env,
  );
  assert.equal(missing.status, 401);
});

test('cleanup requires owner confirmation and is idempotent', async () => {
  const env = makeEnv();
  await setupPackage(env);
  await upload(env, 'video', new Uint8Array(32).fill(1));
  // unconfirmed -> 409
  const unconfirmed = await worker.fetch(
    await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/cleanup?channel=shadow-files&package_id=pkg-0001-aaaa', { body: {} }),
    env,
  );
  assert.equal(unconfirmed.status, 409);
  assert.equal((await unconfirmed.json()).error, 'publication_not_confirmed');

  // confirm via direct metadata manipulation is not allowed through this endpoint;
  // instead verify completed cleanup is idempotent after confirmation through webhook.
  const env2 = makeEnv({ TELEGRAM_WEBHOOK_SECRET: 'whsec' });
  await setupPackage(env2);
  await upload(env2, 'video', new Uint8Array(32).fill(1));
  // deliver to get message ids
  const tg = installTelegram();
  let msgId;
  try {
    const r = await worker.fetch(
      await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/deliver?channel=shadow-files', { body: {} }),
      env2,
    );
    msgId = (await r.json()).parts.video.message_id;
  } finally {
    tg.restore();
  }
  // confirm via webhook
  const cbBody = JSON.stringify({
    callback_query: {
      id: 'cb-confirm-1',
      data: 'confirm:shadow-files:pkg-0001-aaaa',
      message: { chat: { id: 424242 }, message_id: msgId },
    },
  });
  const cbBytes = encoder.encode(cbBody);
  const cbRes = await worker.fetch(
    new Request('https://worker.test/v1/telegram/webhook', {
      method: 'POST',
      headers: { 'content-type': 'application/json', 'x-telegram-bot-api-secret-token': 'whsec' },
      body: cbBytes,
    }),
    env2,
  );
  assert.equal(cbRes.status, 200);
  assert.equal((await cbRes.json()).accepted, true);

  // cleanup now succeeds
  const cleanup = await worker.fetch(
    await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/cleanup?channel=shadow-files&package_id=pkg-0001-aaaa', { body: {} }),
    env2,
  );
  assert.equal(cleanup.status, 200);
  assert.equal((await cleanup.json()).cleanup_status, 'complete');

  // idempotent retry
  const retry = await worker.fetch(
    await signedRequest('POST', '/v1/packages/pkg-0001-aaaa/cleanup?channel=shadow-files&package_id=pkg-0001-aaaa', { body: {} }),
    env2,
  );
  assert.equal(retry.status, 200);
  assert.equal((await retry.json()).duplicate, true);
});

test('multipart part checksum is enforced and duplicate parts are idempotent', async () => {
  const env = makeEnv();
  await setupPackage(env);
  const ts = String(Math.floor(Date.now() / 1000));
  const initBody = { channel: 'shadow-files', filename: 'video.mp4', content_type: 'video/mp4', part_size: 5 * 1024 * 1024 };
  const initBytes = encoder.encode(JSON.stringify(initBody));
  const initReq = new Request('https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/init?channel=shadow-files', {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-shadow-timestamp': ts, 'x-shadow-signature': await hmac(SECRET, ['POST', '/v1/packages/pkg-0001-aaaa/uploads/video/init', ts, await sha256(initBytes)].join('\n')) },
    body: initBytes,
  });
  const initRes = await worker.fetch(initReq, env);
  const uploadId = (await initRes.json()).upload_id;

  const part1 = new Uint8Array(1024).fill(7);
  const d1 = await sha256(part1);
  const p1Req = new Request(`https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/parts/1?channel=shadow-files&upload_id=${uploadId}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/octet-stream', 'x-shadow-sha256': d1, 'x-shadow-timestamp': ts, 'x-shadow-signature': await hmac(SECRET, ['PUT', '/v1/packages/pkg-0001-aaaa/uploads/video/parts/1', ts, d1].join('\n')) },
    body: part1,
  });
  assert.equal((await worker.fetch(p1Req, env)).status, 200);

  // duplicate part with same checksum is idempotent
  const p1Dup = new Request(`https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/parts/1?channel=shadow-files&upload_id=${uploadId}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/octet-stream', 'x-shadow-sha256': d1, 'x-shadow-timestamp': ts, 'x-shadow-signature': await hmac(SECRET, ['PUT', '/v1/packages/pkg-0001-aaaa/uploads/video/parts/1', ts, d1].join('\n')) },
    body: part1,
  });
  const dupRes = await worker.fetch(p1Dup, env);
  assert.equal(dupRes.status, 200);
  assert.equal((await dupRes.json()).duplicate, true);

  // wrong checksum rejected
  const bad = new Request(`https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/parts/2?channel=shadow-files&upload_id=${uploadId}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/octet-stream', 'x-shadow-sha256': 'a'.repeat(64), 'x-shadow-timestamp': ts, 'x-shadow-signature': await hmac(SECRET, ['PUT', '/v1/packages/pkg-0001-aaaa/uploads/video/parts/2', ts, await sha256(part1)].join('\n')) },
    body: part1,
  });
  // fix signature to match actual body
  const bad2 = new Request(`https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/parts/2?channel=shadow-files&upload_id=${uploadId}`, {
    method: 'PUT',
    headers: { 'content-type': 'application/octet-stream', 'x-shadow-sha256': 'a'.repeat(64), 'x-shadow-timestamp': ts, 'x-shadow-signature': await hmac(SECRET, ['PUT', '/v1/packages/pkg-0001-aaaa/uploads/video/parts/2', ts, await sha256(part1)].join('\n')) },
    body: part1,
  });
  const badRes = await worker.fetch(bad2, env);
  assert.equal(badRes.status, 422);
  assert.equal((await badRes.json()).error, 'checksum_mismatch');

  // abort
  const abortBody = JSON.stringify({ channel: 'shadow-files', upload_id: uploadId });
  const abortBytes = encoder.encode(abortBody);
  const abortReq = new Request('https://worker.test/v1/packages/pkg-0001-aaaa/uploads/video/abort?channel=shadow-files', {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'x-shadow-timestamp': ts, 'x-shadow-signature': await hmac(SECRET, ['POST', '/v1/packages/pkg-0001-aaaa/uploads/video/abort', ts, await sha256(abortBytes)].join('\n')) },
    body: abortBytes,
  });
  const abortRes = await worker.fetch(abortReq, env);
  assert.equal(abortRes.status, 200);
  assert.equal((await abortRes.json()).aborted, true);
});

/* ------------------------------------------------ production request state */

const CHAT = '424242';
const USER = '777';
const CONVERSATION = `telegram:${CHAT}:${USER}`;
const REQUEST_KEY = 'production/req-9/request.json';
const METADATA_KEY = 'packages/shadow-files/pkg-0001-aaaa/metadata.json';

function installGitHub({ status = 204, message = '', scopes = '' } = {}) {
  const calls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init = {}) => {
    if (String(url).startsWith('https://api.github.com/')) {
      calls.push({ url: String(url), body: init.body });
      return new Response(message ? JSON.stringify({ message }) : null, {
        status,
        headers: scopes ? { 'x-oauth-scopes': scopes } : {},
      });
    }
    return original(url, init);
  };
  return {
    calls,
    restore: () => {
      globalThis.fetch = original;
    },
  };
}

// One mock for both GitHub and Telegram so nesting is not required.
function installNetwork({ githubStatus = 204, githubMessage = '', scopes = '' } = {}) {
  const githubCalls = [];
  const telegramCalls = [];
  const original = globalThis.fetch;
  globalThis.fetch = async (url, init = {}) => {
    const text = String(url);
    if (text.startsWith('https://api.github.com/')) {
      githubCalls.push({ url: text, body: init.body });
      return new Response(githubMessage ? JSON.stringify({ message: githubMessage }) : null, {
        status: githubStatus,
        headers: scopes ? { 'x-oauth-scopes': scopes } : {},
      });
    }
    if (text.startsWith('https://telegram.test/')) {
      const method = text.split('/').pop();
      const fields = {};
      if (init.body instanceof FormData) {
        for (const [name, value] of init.body.entries()) {
          if (typeof value === 'string') fields[name] = value;
        }
      } else if (typeof init.body === 'string') {
        try {
          Object.assign(fields, JSON.parse(init.body));
        } catch {
          fields.raw = init.body;
        }
      }
      telegramCalls.push({ method, fields });
      return new Response(
        JSON.stringify({ ok: true, result: { message_id: 2000 + telegramCalls.length } }),
        { status: 200, headers: { 'content-type': 'application/json' } },
      );
    }
    return original(url, init);
  };
  return {
    githubCalls,
    telegramCalls,
    restore: () => {
      globalThis.fetch = original;
    },
  };
}

function telegramUpdate(text, updateId) {
  return {
    update_id: updateId,
    message: {
      message_id: updateId,
      date: Math.floor(Date.now() / 1000),
      chat: { id: Number(CHAT), type: 'private' },
      from: { id: Number(USER) },
      text,
    },
  };
}

function webhookRequest(update) {
  return new Request('https://worker.test/v1/telegram/webhook', {
    method: 'POST',
    headers: {
      'content-type': 'application/json',
      'x-telegram-bot-api-secret-token': 'hook-secret',
    },
    body: JSON.stringify(update),
  });
}

function webhookEnv(overrides = {}) {
  return makeEnv({
    TELEGRAM_WEBHOOK_SECRET: 'hook-secret',
    GITHUB_OWNER: 'owner',
    GITHUB_REPO: 'repo',
    GITHUB_TOKEN: 'ghp_TEST_TOKEN_DO_NOT_LEAK',
    ...overrides,
  });
}

function dispatchInputs(network, index = 0) {
  return JSON.parse(network.githubCalls[index].body).inputs;
}

function readObject(env, key) {
  const stored = env.PUBLISHING_BUCKET.objects.get(key);
  if (!stored) return null;
  return JSON.parse(new TextDecoder().decode(stored.bytes));
}

function writeObject(env, key, value) {
  env.PUBLISHING_BUCKET.objects.set(key, {
    bytes: new TextEncoder().encode(JSON.stringify(value)),
    httpMetadata: { contentType: 'application/json' },
    customMetadata: {},
  });
}

async function seedProductionRequest(env, overrides = {}) {
  const state = {
    request_id: 'req-9',
    status: 'in_progress',
    chat_id: CHAT,
    user_id: USER,
    conversation_id: CONVERSATION,
    telegram_update_id: '',
    operation: 'produce',
    channel: 'shadow-files',
    project_id: 'project-1',
    package_id: null,
    package_status: null,
    attempts: 1,
    lease_expires_at: new Date(Date.now() + 60_000).toISOString(),
    created_at: new Date().toISOString(),
    ...overrides,
  };
  writeObject(env, REQUEST_KEY, state);
  return state;
}

function callbackBody(overrides = {}) {
  return {
    event: 'completed',
    request_id: 'req-9',
    telegram_update_id: '',
    conversation_id: CONVERSATION,
    chat_id: CHAT,
    user_id: USER,
    detail: 'production complete',
    result: {
      project_id: 'project-1',
      package_id: 'pkg-0001-aaaa',
      package_status: 'MANUAL_PUBLICATION_PENDING',
      channel: 'shadow-files',
    },
    ...overrides,
  };
}

function dispatchBody(overrides = {}) {
  return {
    request_id: 'req-2',
    telegram_update_id: '9001',
    chat_id: CHAT,
    user_id: USER,
    conversation_id: CONVERSATION,
    message: 'make a video about a cold case',
    operation: 'produce',
    ...overrides,
  };
}

async function prepareReviewPackage(env, { status = 'MANUAL_PUBLICATION_PENDING' } = {}) {
  await setupPackage(env);
  await upload(env, 'video', new Uint8Array(64).fill(3));
  await upload(env, 'thumbnail', new Uint8Array(32).fill(4), {
    contentType: 'image/png',
    filename: 'thumbnail.png',
  });
  const metadata = readObject(env, METADATA_KEY);
  metadata.delivery.status = status;
  writeObject(env, METADATA_KEY, metadata);
  return metadata;
}

test('production dispatch is durably idempotent per request and per Telegram update', async () => {
  const env = makeEnv({ GITHUB_OWNER: 'owner', GITHUB_REPO: 'repo', GITHUB_TOKEN: 'token' });
  const github = installGitHub();
  try {
    const first = await worker.fetch(
      await signedRequest('POST', '/v1/production/dispatch', { body: dispatchBody() }),
      env,
    );
    assert.equal(first.status, 200);
    assert.equal((await first.json()).accepted, true);

    const second = await worker.fetch(
      await signedRequest('POST', '/v1/production/dispatch', { body: dispatchBody() }),
      env,
    );
    const secondBody = await second.json();
    assert.equal(secondBody.accepted, false);
    assert.equal(secondBody.duplicate, true);

    // A new request id for the same Telegram update is still a duplicate.
    const third = await worker.fetch(
      await signedRequest('POST', '/v1/production/dispatch', {
        body: dispatchBody({ request_id: 'req-3' }),
      }),
      env,
    );
    assert.equal((await third.json()).duplicate, true);
    assert.equal(github.calls.length, 1);
  } finally {
    github.restore();
  }
});

test('production claim serializes concurrent runs and resumes a stale lease', async () => {
  const env = makeEnv();
  await seedProductionRequest(env, { status: 'dispatched', project_id: null });
  const body = { chat_id: CHAT, user_id: USER, conversation_id: CONVERSATION };

  const first = await worker.fetch(
    await signedRequest('POST', '/v1/production/requests/req-9/claim', { body }),
    env,
  );
  assert.equal(first.status, 200);
  assert.equal((await first.json()).action, 'proceed');

  const second = await worker.fetch(
    await signedRequest('POST', '/v1/production/requests/req-9/claim', { body }),
    env,
  );
  const secondBody = await second.json();
  assert.equal(secondBody.action, 'skip');
  assert.equal(secondBody.status, 'in_progress');

  const state = readObject(env, REQUEST_KEY);
  state.lease_expires_at = new Date(Date.now() - 60_000).toISOString();
  state.project_id = 'project-1';
  writeObject(env, REQUEST_KEY, state);

  const resume = await worker.fetch(
    await signedRequest('POST', '/v1/production/requests/req-9/claim', { body }),
    env,
  );
  const resumeBody = await resume.json();
  assert.equal(resumeBody.action, 'resume');
  assert.equal(resumeBody.project_id, 'project-1');
});

test('completed verifies the stored package and ignores result.verified', async () => {
  const env = makeEnv();
  await prepareReviewPackage(env);
  await seedProductionRequest(env);
  const telegram = installTelegram();
  try {
    const response = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', { body: callbackBody() }),
      env,
    );
    assert.equal(response.status, 200);
    const body = await response.json();
    assert.equal(body.accepted, true);
    assert.equal(body.status, 'completed');

    const state = readObject(env, REQUEST_KEY);
    assert.equal(state.status, 'completed');
    assert.equal(state.package_id, 'pkg-0001-aaaa');
    assert.equal(state.package_status, 'MANUAL_PUBLICATION_PENDING');
    assert.equal(telegram.calls.length, 1);

    // A repeat is a duplicate and sends no second notification.
    const repeat = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', { body: callbackBody() }),
      env,
    );
    assert.equal((await repeat.json()).duplicate, true);
    assert.equal(telegram.calls.length, 1);
  } finally {
    telegram.restore();
  }
});

test('completed is refused when an artifact is missing or the package is not delivered', async () => {
  const env = makeEnv();
  const metadata = await prepareReviewPackage(env);
  await seedProductionRequest(env);
  const telegram = installTelegram();
  try {
    delete metadata.files.thumbnail;
    writeObject(env, METADATA_KEY, metadata);
    const missing = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', { body: callbackBody() }),
      env,
    );
    assert.equal(missing.status, 422);
    assert.equal((await missing.json()).error, 'package_thumbnail_missing');

    metadata.files.thumbnail = {
      key: 'packages/shadow-files/pkg-0001-aaaa/thumbnail/thumbnail.png',
      filename: 'thumbnail.png',
      bytes: 32,
      sha256: 'f'.repeat(64),
      content_type: 'image/png',
    };
    metadata.delivery.status = 'PACKAGE_READY';
    writeObject(env, METADATA_KEY, metadata);
    const notReady = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', { body: callbackBody() }),
      env,
    );
    assert.equal(notReady.status, 422);
    assert.equal((await notReady.json()).error, 'package_not_review_ready');

    const state = readObject(env, REQUEST_KEY);
    assert.equal(state.status, 'in_progress');
  } finally {
    telegram.restore();
  }
});

test('a completed callback must match the durable request identity', async () => {
  const env = makeEnv();
  await prepareReviewPackage(env);
  await seedProductionRequest(env, { package_id: 'pkg-0001-aaaa' });
  const telegram = installTelegram();
  try {
    const wrongUser = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', {
        body: callbackBody({
          user_id: '888',
          conversation_id: `telegram:${CHAT}:888`,
        }),
      }),
      env,
    );
    assert.equal(wrongUser.status, 403);
    assert.equal((await wrongUser.json()).error, 'request_identity_mismatch');

    const wrongPackage = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', {
        body: callbackBody({
          result: { ...callbackBody().result, package_id: 'pkg-9999-bbbb' },
        }),
      }),
      env,
    );
    assert.equal(wrongPackage.status, 409);
    assert.equal((await wrongPackage.json()).error, 'package_mismatch');
  } finally {
    telegram.restore();
  }
});

test('terminal request states never move backwards', async () => {
  const env = makeEnv();
  const telegram = installTelegram();
  try {
    await seedProductionRequest(env, { status: 'failed', lease_expires_at: null });
    const conflict = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', { body: callbackBody() }),
      env,
    );
    assert.equal(conflict.status, 409);
    assert.equal((await conflict.json()).error, 'terminal_state_conflict');

    const progress = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', {
        body: callbackBody({ event: 'progress', result: {} }),
      }),
      env,
    );
    const progressBody = await progress.json();
    assert.equal(progressBody.ignored, true);
    assert.equal(progressBody.status, 'failed');

    await seedProductionRequest(env, {
      status: 'completed',
      lease_expires_at: null,
      package_id: 'pkg-0001-aaaa',
    });
    const late = await worker.fetch(
      await signedRequest('POST', '/v1/production/callback', {
        body: callbackBody({ event: 'failed', result: {} }),
      }),
      env,
    );
    const lateBody = await late.json();
    assert.equal(lateBody.ignored, true);
    assert.equal(lateBody.status, 'completed');
    assert.equal(telegram.calls.length, 0);
  } finally {
    telegram.restore();
  }
});

test('callbacks for unknown requests are refused', async () => {
  const env = makeEnv();
  const response = await worker.fetch(
    await signedRequest('POST', '/v1/production/callback', { body: callbackBody() }),
    env,
  );
  assert.equal(response.status, 409);
  assert.equal((await response.json()).error, 'unknown_request');
});

test('telegram production requests select the channel from ordinary language', async () => {
  const env = webhookEnv();
  const network = installNetwork();
  try {
    const first = await worker.fetch(
      webhookRequest(telegramUpdate('Make a video for Shadow Files about AI.', 1001)),
      env,
    );
    assert.equal(first.status, 200);
    assert.equal((await first.json()).handled, 'production');
    assert.equal(dispatchInputs(network, 0).channel, 'shadow-files');

    await worker.fetch(
      webhookRequest(
        telegramUpdate('Now make a video for football about the latest news.', 1002),
      ),
      env,
    );
    assert.equal(dispatchInputs(network, 1).channel, 'football');

    // An explicit basketball... football topic must not override Shadow Files.
    await worker.fetch(
      webhookRequest(
        telegramUpdate('Make a video for Shadow Files about the history of football.', 1003),
      ),
      env,
    );
    assert.equal(dispatchInputs(network, 2).channel, 'shadow-files');
    assert.equal(network.githubCalls.length, 3);
    assert.ok(
      network.telegramCalls.some((call) =>
        String(call.fields.text || '').includes('Shadow Files Football'),
      ),
    );
  } finally {
    network.restore();
  }
});

test('an unclear production request asks once and uses the answer', async () => {
  const env = webhookEnv();
  const network = installNetwork();
  try {
    await worker.fetch(
      webhookRequest(telegramUpdate('Make a video about a cold case.', 2001)),
      env,
    );
    assert.equal(network.githubCalls.length, 0);
    assert.ok(
      network.telegramCalls.some((call) =>
        String(call.fields.text || '').includes('Which channel'),
      ),
    );

    await worker.fetch(webhookRequest(telegramUpdate('football', 2002)), env);
    assert.equal(network.githubCalls.length, 1);
    const inputs = dispatchInputs(network, 0);
    assert.equal(inputs.channel, 'football');
    assert.equal(inputs.message, 'Make a video about a cold case.');
  } finally {
    network.restore();
  }
});

test('a rejected dispatch keeps the GitHub status and message', async () => {
  const env = webhookEnv();
  const network = installNetwork({
    githubStatus: 403,
    githubMessage: 'Resource not accessible by integration',
  });
  try {
    const response = await worker.fetch(
      await signedRequest('POST', '/v1/production/dispatch', {
        body: dispatchBody({ request_id: 'req-rejected', channel: 'football' }),
      }),
      env,
    );
    assert.equal(response.status, 403);
    const body = await response.json();
    assert.equal(body.error, 'github_dispatch_forbidden');
    assert.equal(body.github_status, 403);
    assert.equal(body.detail, 'Resource not accessible by integration');
    assert.ok(!JSON.stringify(body).includes('ghp_TEST_TOKEN'));

    const state = readObject(env, 'production/req-rejected/request.json');
    assert.equal(state.status, 'dispatch_failed');
    assert.equal(state.error, 'github_dispatch_forbidden');
    assert.equal(state.github_status, 403);
    assert.equal(state.error_detail, 'Resource not accessible by integration');

    // A retry of the same request is allowed and does not look terminal.
    assert.equal(state.lease_expires_at, null);
  } finally {
    network.restore();
  }
});

test('a workflow path is reduced to its file name before dispatch', async () => {
  const env = makeEnv({
    GITHUB_OWNER: 'owner',
    GITHUB_REPO: 'repo',
    GITHUB_TOKEN: 'token',
    GITHUB_WORKFLOW: '.github/workflows/telegram_production.yml',
    GITHUB_REF: 'main',
  });
  const github = installGitHub();
  try {
    const response = await worker.fetch(
      await signedRequest('POST', '/v1/production/dispatch', { body: dispatchBody() }),
      env,
    );
    assert.equal(response.status, 200);
    assert.ok(
      github.calls[0].url.endsWith('/actions/workflows/telegram_production.yml/dispatches'),
    );
  } finally {
    github.restore();
  }
});

test('diagnostics report configuration without secrets', async () => {
  const env = makeEnv({
    GITHUB_OWNER: 'owner',
    GITHUB_REPO: 'repo',
    GITHUB_TOKEN: 'ghp_TEST_TOKEN_DO_NOT_LEAK',
    SHADOW_CALLBACK_SECRET: 'callback-secret',
  });
  const network = installNetwork({ githubStatus: 200, scopes: 'repo, workflow' });
  try {
    const request = await signedRequest('GET', '/v1/production/diagnostics', {
      secret: 'callback-secret',
    });
    const response = await worker.fetch(request, env);
    assert.equal(response.status, 200);
    const text = await response.clone().text();
    assert.ok(!text.includes('ghp_TEST_TOKEN'));
    assert.ok(!text.includes('callback-secret'));
    const body = JSON.parse(text);
    assert.equal(body.configured.token, true);
    assert.equal(body.github.repository.status, 200);
    assert.equal(body.github.repository.token_scopes, 'repo, workflow');
  } finally {
    network.restore();
  }
});
