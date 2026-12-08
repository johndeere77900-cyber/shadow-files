/**
 * Shadow Files — Cloudflare publishing Worker.
 *
 * Scope: this Worker is the secure delivery and integration layer for manual
 * publishing mode. It stores a completed publishing package (video,
 * thumbnail, metadata) in the dedicated R2 bucket, issues time-limited signed
 * download links, and hands the package to the owner's Telegram chat. It
 * never renders video, never runs FFmpeg/Piper and never uploads to YouTube.
 *
 * Guarantees enforced here:
 *
 * - every management request is authenticated with an HMAC signature over
 *   method + path + timestamp + body hash, and rejected when the timestamp is
 *   stale (replay window);
 * - a package is scoped to exactly one channel; a channel can never read,
 *   deliver or download another channel's package;
 * - a duplicate delivery attempt never re-sends a part Telegram already
 *   confirmed with a `message_id`;
 * - delivery is only reported as successful when Telegram answers `ok: true`
 *   with a numeric `message_id`;
 * - tokens are never echoed in a response, an error or a log line;
 * - autonomous publication is refused here as well as in the platform.
 */

const SERVICE = 'shadow-files-publishing';
const WORKER_VERSION = '1.0.0';
const AUTH_WINDOW_SECONDS = 300;

const KINDS = {
  video: {
    contentTypes: ['video/mp4', 'application/octet-stream'],
    field: 'document',
  },
  thumbnail: {
    contentTypes: ['image/png', 'image/jpeg', 'image/webp'],
    field: 'photo',
  },
};

class HttpError extends Error {
  constructor(status, code, extra = {}) {
    super(code);
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

/* ------------------------------------------------------------------ utils */

function json(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      'content-type': 'application/json; charset=utf-8',
      'cache-control': 'no-store',
      ...headers,
    },
  });
}

function fail(status, code, extra = {}) {
  return json({ ok: false, error: code, ...extra }, status);
}

function hex(buffer) {
  return [...new Uint8Array(buffer)]
    .map((byte) => byte.toString(16).padStart(2, '0'))
    .join('');
}

async function sha256Hex(bytes) {
  return hex(await crypto.subtle.digest('SHA-256', bytes));
}

function textBytes(value) {
  return new TextEncoder().encode(value);
}

async function hmacHex(secret, message) {
  const key = await crypto.subtle.importKey(
    'raw',
    textBytes(secret),
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign'],
  );
  const signature = await crypto.subtle.sign('HMAC', key, textBytes(message));
  return hex(signature);
}

function timingSafeEqual(a, b) {
  if (typeof a !== 'string' || typeof b !== 'string' || a.length !== b.length) {
    return false;
  }
  let diff = 0;
  for (let index = 0; index < a.length; index += 1) {
    diff |= a.charCodeAt(index) ^ b.charCodeAt(index);
  }
  return diff === 0;
}

function linkSecret(env) {
  // A dedicated secret is preferred; otherwise derive one from the Worker
  // secret so an operator only has to manage a single value.
  return env.SHADOW_LINK_SECRET || `shadow-files-link::${env.SHADOW_WORKER_SECRET}`;
}

function intEnv(value, fallback) {
  const parsed = Number.parseInt(value, 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

/* -------------------------------------------------------------- validation */

const CHANNEL_RE = /^[a-z0-9][a-z0-9-]{1,63}$/;
const PACKAGE_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{7,127}$/;

function requireChannel(value) {
  if (typeof value !== 'string' || !CHANNEL_RE.test(value)) {
    throw new HttpError(400, 'invalid_channel');
  }
  return value;
}

function requirePackageId(value) {
  if (typeof value !== 'string' || !PACKAGE_RE.test(value)) {
    throw new HttpError(400, 'invalid_package_id');
  }
  return value;
}

function safeFilename(value, fallback) {
  const candidate = typeof value === 'string' ? value.split('/').pop() : '';
  const cleaned = (candidate || '').replace(/[^\w.\- ]+/g, '_').trim();
  return cleaned || fallback;
}

function metadataKey(channel, packageId) {
  return `packages/${channel}/${packageId}/metadata.json`;
}

function fileKey(channel, packageId, kind, filename) {
  return `packages/${channel}/${packageId}/${kind}/${filename}`;
}

/* ---------------------------------------------------------- authentication */

async function authenticate(request, env, bodyBytes) {
  if (!env.SHADOW_WORKER_SECRET) {
    throw new HttpError(503, 'worker_secret_not_configured');
  }

  const timestamp = request.headers.get('x-shadow-timestamp');
  const signature = request.headers.get('x-shadow-signature');
  if (!timestamp || !signature) {
    throw new HttpError(401, 'missing_signature');
  }

  const seconds = Number.parseInt(timestamp, 10);
  if (!Number.isFinite(seconds)) {
    throw new HttpError(401, 'invalid_timestamp');
  }
  const now = Math.floor(Date.now() / 1000);
  if (Math.abs(now - seconds) > AUTH_WINDOW_SECONDS) {
    throw new HttpError(401, 'stale_timestamp');
  }

  const url = new URL(request.url);
  const bodyHash = await sha256Hex(bodyBytes);
  const canonical = [
    request.method.toUpperCase(),
    url.pathname,
    timestamp,
    bodyHash,
  ].join('\n');
  const expected = await hmacHex(env.SHADOW_WORKER_SECRET, canonical);

  if (!timingSafeEqual(expected, signature.trim().toLowerCase())) {
    throw new HttpError(401, 'invalid_signature');
  }
}

/* -------------------------------------------------------------------- R2 IO */

async function readMetadata(env, channel, packageId) {
  const object = await env.PUBLISHING_BUCKET.get(metadataKey(channel, packageId));
  if (!object) {
    return null;
  }
  return JSON.parse(await object.text());
}

async function writeMetadata(env, channel, packageId, metadata) {
  metadata.updated_at = new Date().toISOString();
  await env.PUBLISHING_BUCKET.put(
    metadataKey(channel, packageId),
    JSON.stringify(metadata, null, 2),
    {
      httpMetadata: { contentType: 'application/json' },
      customMetadata: {
        channel,
        package_id: packageId,
        status: metadata.delivery?.status ?? 'PACKAGE_READY',
      },
    },
  );
  return metadata;
}

/* ------------------------------------------------------------------ routes */

async function health(env) {
  return json({
    ok: true,
    service: SERVICE,
    version: WORKER_VERSION,
    mode: 'manual',
    autonomous_publishing: false,
    bucket_bound: Boolean(env.PUBLISHING_BUCKET),
    telegram_configured: Boolean(env.TELEGRAM_TOKEN && env.TELEGRAM_CHAT_ID),
    worker_secret_configured: Boolean(env.SHADOW_WORKER_SECRET),
  });
}

async function createPackage(request, env, bodyBytes) {
  let body;
  try {
    body = JSON.parse(new TextDecoder().decode(bodyBytes));
  } catch {
    throw new HttpError(400, 'invalid_json');
  }

  const channelSlug = requireChannel(body.channel?.slug);
  const packageId = requirePackageId(body.package?.package_id);

  if (!body.channel?.id || !body.channel?.name) {
    throw new HttpError(400, 'missing_channel_identity');
  }
  if (!body.package?.project_id || !body.package?.publication_id) {
    throw new HttpError(400, 'missing_package_identity');
  }
  if (body.package.channel_slug && body.package.channel_slug !== channelSlug) {
    throw new HttpError(409, 'channel_mismatch');
  }
  if (typeof body.telegram_text !== 'string' || !body.telegram_text.trim()) {
    throw new HttpError(400, 'missing_telegram_text');
  }

  const existing = await readMetadata(env, channelSlug, packageId);
  const now = new Date().toISOString();
  const metadata = {
    package_id: packageId,
    channel: {
      id: String(body.channel.id),
      slug: channelSlug,
      name: String(body.channel.name),
    },
    project_id: String(body.package.project_id),
    publication_id: String(body.package.publication_id),
    intended_channel: String(body.package.intended_channel || body.channel.name),
    metadata: {
      title: String(body.package.title || ''),
      description: String(body.package.description || ''),
      hashtags: body.package.hashtags || [],
      tags: body.package.tags || [],
      category_id: String(body.package.category_id || ''),
      category_name: String(body.package.category_name || ''),
      playlist: String(body.package.playlist || ''),
      recommended_publish_at: body.package.recommended_publish_at || null,
      sources: body.package.sources || [],
      disclosures: body.package.disclosures || [],
      duration_seconds: body.package.duration_seconds ?? null,
      resolution: body.package.resolution || null,
    },
    telegram_text: body.telegram_text,
    files: existing?.files ?? {},
    delivery: existing?.delivery ?? {
      status: 'PACKAGE_READY',
      attempts: 0,
      parts: {},
      delivered_at: null,
      error: null,
    },
    created_at: existing?.created_at ?? now,
    updated_at: now,
  };

  await writeMetadata(env, channelSlug, packageId, metadata);

  return json(
    {
      ok: true,
      created: !existing,
      duplicate: Boolean(existing),
      package_id: packageId,
      channel: channelSlug,
      status: metadata.delivery.status,
      files: Object.fromEntries(
        Object.entries(metadata.files).map(([kind, file]) => [kind, {
          bytes: file.bytes,
          sha256: file.sha256,
          filename: file.filename,
        }]),
      ),
    },
    existing ? 200 : 201,
  );
}

async function getPackage(request, env) {
  const url = new URL(request.url);
  const channel = requireChannel(url.searchParams.get('channel'));
  const packageId = requirePackageId(url.searchParams.get('package_id'));
  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) {
    throw new HttpError(404, 'package_not_found');
  }
  const links = await signedLinks(request, env, metadata);
  return json({
    ok: true,
    package_id: packageId,
    channel,
    status: metadata.delivery.status,
    attempts: metadata.delivery.attempts,
    error: metadata.delivery.error,
    delivered_at: metadata.delivery.delivered_at,
    parts: metadata.delivery.parts,
    files: Object.fromEntries(
      Object.entries(metadata.files).map(([kind, file]) => [kind, {
        bytes: file.bytes,
        sha256: file.sha256,
        filename: file.filename,
      }]),
    ),
    links,
  });
}

async function uploadFile(request, env, bodyBytes) {
  const url = new URL(request.url);
  const channel = requireChannel(url.searchParams.get('channel'));
  const packageId = requirePackageId(url.pathname.split('/')[3]);
  const kind = url.pathname.split('/').pop();
  const spec = KINDS[kind];
  if (!spec) {
    throw new HttpError(400, 'invalid_file_kind');
  }

  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) {
    throw new HttpError(404, 'package_not_found');
  }

  const maxBytes = intEnv(env.MAX_UPLOAD_BYTES, 100 * 1024 * 1024);
  if (bodyBytes.byteLength === 0) {
    throw new HttpError(400, 'empty_file');
  }
  if (bodyBytes.byteLength > maxBytes) {
    throw new HttpError(413, 'file_too_large', { max_bytes: maxBytes });
  }

  const contentType = (request.headers.get('content-type') || '').split(';')[0].trim();
  if (contentType && !spec.contentTypes.includes(contentType)) {
    throw new HttpError(415, 'unsupported_content_type', { kind });
  }

  const declared = (request.headers.get('x-shadow-sha256') || '').trim().toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(declared)) {
    throw new HttpError(400, 'missing_checksum');
  }
  const actual = await sha256Hex(bodyBytes);
  if (!timingSafeEqual(actual, declared)) {
    throw new HttpError(422, 'checksum_mismatch');
  }

  const filename = safeFilename(
    url.searchParams.get('filename'),
    kind === 'video' ? 'video.mp4' : 'thumbnail.png',
  );
  if (kind === 'video' && !filename.toLowerCase().endsWith('.mp4')) {
    throw new HttpError(400, 'invalid_video_filename');
  }
  if (
    kind === 'thumbnail' &&
    !/\.(png|jpe?g|webp)$/i.test(filename)
  ) {
    throw new HttpError(400, 'invalid_thumbnail_filename');
  }

  const key = fileKey(channel, packageId, kind, filename);
  await env.PUBLISHING_BUCKET.put(key, bodyBytes, {
    httpMetadata: { contentType: contentType || spec.contentTypes[0] },
    customMetadata: {
      channel,
      package_id: packageId,
      kind,
      original_filename: filename,
    },
  });

  metadata.files[kind] = {
    key,
    filename,
    bytes: bodyBytes.byteLength,
    sha256: actual,
    content_type: contentType || spec.contentTypes[0],
    uploaded_at: new Date().toISOString(),
  };
  await writeMetadata(env, channel, packageId, metadata);

  return json({
    ok: true,
    channel,
    package_id: packageId,
    kind,
    filename,
    bytes: bodyBytes.byteLength,
    sha256: actual,
  });
}

/* --------------------------------------------------------------- Telegram */

function telegramSettings(env) {
  if (!env.TELEGRAM_TOKEN || !env.TELEGRAM_CHAT_ID) {
    throw new HttpError(503, 'telegram_not_configured');
  }
  return {
    token: env.TELEGRAM_TOKEN,
    chatId: String(env.TELEGRAM_CHAT_ID),
    apiBase: (env.TELEGRAM_API_BASE || 'https://api.telegram.org').replace(/\/+$/, ''),
  };
}

async function telegramCall(env, method, fields, file) {
  const { token, apiBase } = telegramSettings(env);
  const form = new FormData();
  for (const [name, value] of Object.entries(fields)) {
    form.append(name, String(value));
  }
  if (file) {
    form.append(
      file.field,
      new File([file.bytes], file.filename, { type: file.contentType }),
      file.filename,
    );
  }

  let response;
  try {
    response = await fetch(`${apiBase}/bot${token}/${method}`, {
      method: 'POST',
      body: form,
    });
  } catch {
    // Never surface the URL: it contains the bot token.
    throw new HttpError(502, 'telegram_unreachable');
  }

  let payload = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }

  if (!payload || payload.ok !== true) {
    const description =
      payload && typeof payload.description === 'string'
        ? payload.description.slice(0, 200)
        : 'no description';
    throw new HttpError(502, 'telegram_refused', {
      telegram_status: response.status,
      telegram_description: description,
    });
  }

  const messageId = payload.result?.message_id;
  if (!Number.isInteger(messageId)) {
    throw new HttpError(502, 'telegram_unconfirmed');
  }
  return messageId;
}

function splitText(text, limit = 4096) {
  if (text.length <= limit) {
    return [text];
  }
  const chunks = [];
  let current = '';
  for (const line of text.split('\n')) {
    if ((current + '\n' + line).length > limit) {
      if (current) chunks.push(current);
      current = line.slice(0, limit);
    } else {
      current = current ? `${current}\n${line}` : line;
    }
  }
  if (current) chunks.push(current);
  return chunks;
}

/* ------------------------------------------------------------ signed links */

async function signFile(env, channel, packageId, kind, expires) {
  return hmacHex(linkSecret(env), `${channel}:${packageId}:${kind}:${expires}`);
}

async function signedLinks(request, env, metadata) {
  const ttl = intEnv(env.LINK_TTL_SECONDS, 7 * 24 * 3600);
  const expires = Math.floor(Date.now() / 1000) + ttl;
  const base = new URL(request.url).origin;
  const links = {};
  for (const kind of Object.keys(metadata.files)) {
    const signature = await signFile(
      env,
      metadata.channel.slug,
      metadata.package_id,
      kind,
      expires,
    );
    links[kind] =
      `${base}/v1/packages/${metadata.package_id}/files/${kind}` +
      `?channel=${encodeURIComponent(metadata.channel.slug)}` +
      `&expires=${expires}&sig=${signature}`;
  }
  return links;
}

async function downloadFile(request, env) {
  const url = new URL(request.url);
  const channel = requireChannel(url.searchParams.get('channel'));
  const expires = Number.parseInt(url.searchParams.get('expires') || '', 10);
  const signature = (url.searchParams.get('sig') || '').toLowerCase();
  const kind = url.pathname.split('/').pop();

  if (!KINDS[kind]) {
    throw new HttpError(400, 'invalid_file_kind');
  }
  if (!Number.isFinite(expires) || !signature) {
    throw new HttpError(403, 'invalid_link');
  }
  if (expires < Math.floor(Date.now() / 1000)) {
    throw new HttpError(403, 'link_expired');
  }

  const packageId = requirePackageId(url.pathname.split('/')[3]);
  const expected = await signFile(env, channel, packageId, kind, expires);
  if (!timingSafeEqual(expected, signature)) {
    throw new HttpError(403, 'invalid_link');
  }

  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata || !metadata.files[kind]) {
    throw new HttpError(404, 'file_not_found');
  }

  const object = await env.PUBLISHING_BUCKET.get(metadata.files[kind].key);
  if (!object) {
    throw new HttpError(404, 'file_not_found');
  }

  return new Response(object.body, {
    status: 200,
    headers: {
      'content-type': metadata.files[kind].content_type,
      'content-length': String(metadata.files[kind].bytes),
      'content-disposition': `attachment; filename="${metadata.files[kind].filename}"`,
      'cache-control': 'private, max-age=0, no-store',
    },
  });
}

/* ------------------------------------------------------------------ deliver */

async function deliverPackage(request, env, bodyBytes) {
  let body = {};
  try {
    body = bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)) : {};
  } catch {
    throw new HttpError(400, 'invalid_json');
  }

  const force = body.force === true;
  const url = new URL(request.url);
  const channel = requireChannel(url.searchParams.get('channel'));
  const packageId = requirePackageId(url.pathname.split('/')[3]);

  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) {
    throw new HttpError(404, 'package_not_found');
  }
  if (!metadata.files.video) {
    throw new HttpError(409, 'video_not_uploaded');
  }

  const delivery = metadata.delivery;
  if (
    !force &&
    ['TELEGRAM_DELIVERED', 'MANUAL_PUBLICATION_PENDING'].includes(delivery.status)
  ) {
    return json({
      ok: true,
      duplicate: true,
      channel,
      package_id: packageId,
      status: delivery.status,
      parts: delivery.parts,
      links: await signedLinks(request, env, metadata),
    });
  }

  delivery.status = 'TELEGRAM_DELIVERY_PENDING';
  delivery.attempts = (delivery.attempts || 0) + 1;
  delivery.error = null;
  delivery.parts ??= {};
  await writeMetadata(env, channel, packageId, metadata);

  const maxDocument = intEnv(env.TELEGRAM_MAX_DOCUMENT_BYTES, 50 * 1024 * 1024);
  const chatId = telegramSettings(env).chatId;

  try {
    // 1. the video, as a document when Telegram accepts the size
    if (!delivery.parts.video) {
      const video = metadata.files.video;
      if (video.bytes <= maxDocument) {
        const bytes = new Uint8Array(
          await (await env.PUBLISHING_BUCKET.get(video.key)).arrayBuffer(),
        );
        const messageId = await telegramCall(
          env,
          'sendDocument',
          {
            chat_id: chatId,
            caption: `${metadata.metadata.title} — ${metadata.channel.name}`.slice(0, 1024),
          },
          {
            field: 'document',
            bytes,
            filename: video.filename,
            contentType: video.content_type || 'video/mp4',
          },
        );
        delivery.parts.video = { message_id: messageId, method: 'document' };
        delivery.method = 'document';
      } else {
        const links = await signedLinks(request, env, metadata);
        const expires = new URL(links.video).searchParams.get('expires');
        const message = [
          `${metadata.metadata.title} — ${metadata.channel.name}`,
          '',
          `The video is ${metadata.files.video.bytes} bytes, above Telegram's ` +
            `${maxDocument}-byte document limit. Download it from the signed links below.`,
          '',
          `Video: ${links.video}`,
          links.thumbnail ? `Thumbnail: ${links.thumbnail}` : '',
          '',
          `Links expire at ${new Date(Number(expires) * 1000).toISOString()}.`,
        ]
          .filter(Boolean)
          .join('\n');
        const messageId = await telegramCall(env, 'sendMessage', {
          chat_id: chatId,
          text: message,
          disable_web_page_preview: 'true',
        });
        delivery.parts.video = { message_id: messageId, method: 'link' };
        delivery.method = 'link';
        delivery.links = links;
      }
      await writeMetadata(env, channel, packageId, metadata);
    }

    // 2. the thumbnail: as an image and as the original document
    if (metadata.files.thumbnail && !delivery.parts.thumbnail_photo) {
      const thumbnail = metadata.files.thumbnail;
      const bytes = new Uint8Array(
        await (await env.PUBLISHING_BUCKET.get(thumbnail.key)).arrayBuffer(),
      );
      const messageId = await telegramCall(
        env,
        'sendPhoto',
        { chat_id: chatId },
        {
          field: 'photo',
          bytes,
          filename: thumbnail.filename,
          contentType: thumbnail.content_type || 'image/png',
        },
      );
      delivery.parts.thumbnail_photo = { message_id: messageId };
      await writeMetadata(env, channel, packageId, metadata);
    }
    if (metadata.files.thumbnail && !delivery.parts.thumbnail_document) {
      const thumbnail = metadata.files.thumbnail;
      const bytes = new Uint8Array(
        await (await env.PUBLISHING_BUCKET.get(thumbnail.key)).arrayBuffer(),
      );
      const messageId = await telegramCall(
        env,
        'sendDocument',
        {
          chat_id: chatId,
          caption: `Thumbnail — ${metadata.channel.name}`.slice(0, 1024),
        },
        {
          field: 'document',
          bytes,
          filename: thumbnail.filename,
          contentType: thumbnail.content_type || 'image/png',
        },
      );
      delivery.parts.thumbnail_document = { message_id: messageId };
      await writeMetadata(env, channel, packageId, metadata);
    }

    // 3. the metadata package itself
    if (!delivery.parts.metadata) {
      const ids = [];
      for (const chunk of splitText(metadata.telegram_text)) {
        ids.push(
          await telegramCall(env, 'sendMessage', {
            chat_id: chatId,
            text: chunk,
            disable_web_page_preview: 'true',
          }),
        );
      }
      delivery.parts.metadata = { message_ids: ids };
      await writeMetadata(env, channel, packageId, metadata);
    }
  } catch (error) {
    const code = error instanceof HttpError ? error.code : 'delivery_failed';
    delivery.status = 'TELEGRAM_DELIVERY_FAILED';
    delivery.error = code;
    await writeMetadata(env, channel, packageId, metadata);
    return json(
      {
        ok: false,
        error: code,
        channel,
        package_id: packageId,
        status: delivery.status,
        attempts: delivery.attempts,
        parts: delivery.parts,
        telegram_description:
          error instanceof HttpError ? error.extra.telegram_description : undefined,
      },
      502,
    );
  }

  delivery.status = 'MANUAL_PUBLICATION_PENDING';
  delivery.delivered_at = new Date().toISOString();
  delivery.error = null;
  await writeMetadata(env, channel, packageId, metadata);

  return json({
    ok: true,
    channel,
    package_id: packageId,
    status: delivery.status,
    attempts: delivery.attempts,
    parts: delivery.parts,
    delivered_at: delivery.delivered_at,
    links: await signedLinks(request, env, metadata),
    published_to_youtube: false,
  });
}

/* ------------------------------------------------------------------ router */

async function route(request, env) {
  const url = new URL(request.url);
  const path = url.pathname.replace(/\/+$/, '') || '/';

  if (request.method === 'GET' && path === '/health') {
    return health(env);
  }
  if (request.method === 'GET' && path === '/') {
    return json({ ok: true, service: SERVICE, mode: 'manual' });
  }
  // A single, explicit refusal: this Worker can never publish to YouTube.
  if (path.startsWith('/v1/publish')) {
    return fail(403, 'autonomous_publishing_disabled', {
      mode: 'manual',
      detail:
        'YouTube publication is manual. This Worker only stores packages and ' +
        'hands them to Telegram.',
    });
  }

  const download = path.match(/^\/v1\/packages\/([^/]+)\/files\/(video|thumbnail)$/);
  if (request.method === 'GET' && download) {
    return downloadFile(request, env);
  }

  if (!env.PUBLISHING_BUCKET) {
    return fail(503, 'bucket_not_bound');
  }

  const bodyBytes =
    request.method === 'GET' || request.method === 'HEAD'
      ? new Uint8Array(0)
      : new Uint8Array(await request.arrayBuffer());

  await authenticate(request, env, bodyBytes);

  if (request.method === 'POST' && path === '/v1/packages') {
    return createPackage(request, env, bodyBytes);
  }
  if (request.method === 'GET' && path === '/v1/packages') {
    return getPackage(request, env);
  }
  if (request.method === 'PUT' && path.endsWith('/files/video')) {
    return uploadFile(request, env, bodyBytes);
  }
  if (request.method === 'PUT' && path.endsWith('/files/thumbnail')) {
    return uploadFile(request, env, bodyBytes);
  }
  if (request.method === 'POST' && path.endsWith('/deliver')) {
    return deliverPackage(request, env, bodyBytes);
  }

  return fail(404, 'not_found');
}

export default {
  async fetch(request, env) {
    try {
      return await route(request, env);
    } catch (error) {
      if (error instanceof HttpError) {
        return fail(error.status, error.code, error.extra);
      }
      // Never leak a stack, a URL or a token to the caller.
      console.error('shadow-files-worker: unhandled error', {
        name: error?.name,
        message: String(error?.message || '').slice(0, 200),
      });
      return fail(500, 'internal_error');
    }
  },
};
