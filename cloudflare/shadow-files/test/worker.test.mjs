import { test } from 'node:test';
import assert from 'node:assert/strict';

import worker from '../src/index.js';

/* ---------------------------------------------------------- test doubles */

class MemoryBucket {
  constructor() {
    this.objects = new Map();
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
