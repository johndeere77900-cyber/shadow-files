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
const WORKER_VERSION = '1.1.0';
const AUTH_WINDOW_SECONDS = 300;
const RETENTION_DAYS = 7;
const WARNING_DAYS = 30;
const CLEANUP_STATUSES = new Set(['none', 'pending', 'complete', 'failed']);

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
  const retentionDeadline = new Date(Date.now() + RETENTION_DAYS * 24 * 3600 * 1000).toISOString();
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
    retention_deadline: existing?.retention_deadline ?? retentionDeadline,
    cleanup: existing?.cleanup ?? {
      status: 'none',
      attempts: 0,
      error: null,
      completed_at: null,
      last_attempt_at: null,
      last_warning_at: null,
      warning_level: null,
      confirmed_at: null,
      confirmed_by: null,
      confirmed_chat_id: null,
      confirmed_message_id: null,
      processed_callbacks: [],
    },
    delivery: existing?.delivery ?? {
      status: 'PACKAGE_READY',
      attempts: 0,
      parts: {},
      delivered_at: null,
      error: null,
    },
    uploads: existing?.uploads ?? {},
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
  const cleanup = metadata.cleanup || {};
  const ageMs = Date.now() - new Date(metadata.created_at).getTime();
  const ageDays = Math.floor(ageMs / (24 * 3600 * 1000));
  const mediaBytes = Object.values(metadata.files || {}).reduce(
    (sum, file) => sum + (Number(file?.bytes) || 0),
    0,
  );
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
    retention_deadline: metadata.retention_deadline,
    cleanup_status: cleanup.status || 'none',
    cleanup_pending: cleanup.status === 'pending' || cleanup.status === 'failed',
    cleanup_complete: cleanup.status === 'complete',
    cleanup_error: cleanup.error || null,
    cleanup_attempts: cleanup.attempts || 0,
    last_warning_at: cleanup.last_warning_at || null,
    warning_level: cleanup.warning_level || null,
    confirmed_at: cleanup.confirmed_at || null,
    confirmed_by: cleanup.confirmed_by || null,
    package_age_days: ageDays,
    media_bytes: mediaBytes,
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
      const chunks = splitText(metadata.telegram_text);
      const replyMarkup = JSON.stringify({
        inline_keyboard: [
          [
            {
              text: 'Confirm manual publication',
              callback_data: `confirm:${channel}:${packageId}`,
            },
          ],
        ],
      });
      for (let index = 0; index < chunks.length; index += 1) {
        const fields = {
          chat_id: chatId,
          text: chunks[index],
          disable_web_page_preview: 'true',
        };
        if (index === chunks.length - 1) {
          fields.reply_markup = replyMarkup;
        }
        ids.push(await telegramCall(env, 'sendMessage', fields));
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

/* ------------------------------------------------------------------ cleanup */

async function cleanupPackage(request, env, bodyBytes) {
  let body = {};
  try {
    body = bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)) : {};
  } catch {
    throw new HttpError(400, 'invalid_json');
  }

  const url = new URL(request.url);
  const channel = requireChannel(url.searchParams.get('channel') || body.channel);
  const packageId = requirePackageId(url.searchParams.get('package_id') || body.package_id || url.pathname.split('/')[3]);

  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) {
    throw new HttpError(404, 'package_not_found');
  }

  metadata.cleanup ??= {
    status: 'none',
    attempts: 0,
    error: null,
    completed_at: null,
    last_attempt_at: null,
    last_warning_at: null,
    warning_level: null,
    confirmed_at: null,
    confirmed_by: null,
    confirmed_chat_id: null,
    confirmed_message_id: null,
    processed_callbacks: [],
  };

  const cleanup = metadata.cleanup;
  if (cleanup.status === 'complete') {
    return json({
      ok: true,
      duplicate: true,
      channel,
      package_id: packageId,
      cleanup_status: 'complete',
      cleanup_complete: true,
      attempts: cleanup.attempts || 0,
    });
  }

  // Deletion is only ever permitted after explicit owner confirmation.
  // There is no force override: an unconfirmed package must never lose
  // its media through this endpoint.
  if (!cleanup.confirmed_at) {
    throw new HttpError(409, 'publication_not_confirmed');
  }

  cleanup.status = 'pending';
  cleanup.attempts = (cleanup.attempts || 0) + 1;
  cleanup.last_attempt_at = new Date().toISOString();
  cleanup.error = null;
  await writeMetadata(env, channel, packageId, metadata);

  const targets = [];
  if (metadata.files?.video?.key) targets.push(['video', metadata.files.video.key]);
  if (metadata.files?.thumbnail?.key) targets.push(['thumbnail', metadata.files.thumbnail.key]);

  const results = { video: null, thumbnail: null };
  let failed = null;
  for (const [kind, key] of targets) {
    if (metadata.files?.[kind]?.deleted_at) {
      results[kind] = 'already_deleted';
      continue;
    }
    try {
      await env.PUBLISHING_BUCKET.delete(key);
      results[kind] = 'deleted';
      if (metadata.files?.[kind]) {
        metadata.files[kind].deleted_at = new Date().toISOString();
        metadata.files[kind].deleted_key = key;
      }
    } catch (error) {
      failed = kind;
      results[kind] = 'failed';
      cleanup.error = String(error?.message || error).slice(0, 200);
      break;
    }
    await writeMetadata(env, channel, packageId, metadata);
  }

  if (failed) {
    cleanup.status = 'failed';
    await writeMetadata(env, channel, packageId, metadata);
    return json(
      {
        ok: false,
        error: 'cleanup_failed',
        channel,
        package_id: packageId,
        cleanup_status: 'failed',
        cleanup_pending: true,
        cleanup_complete: false,
        failed_kind: failed,
        results,
        attempts: cleanup.attempts,
      },
      502,
    );
  }

  cleanup.status = 'complete';
  cleanup.completed_at = new Date().toISOString();
  cleanup.error = null;
  await writeMetadata(env, channel, packageId, metadata);

  return json({
    ok: true,
    channel,
    package_id: packageId,
    cleanup_status: 'complete',
    cleanup_pending: false,
    cleanup_complete: true,
    results,
    attempts: cleanup.attempts,
  });
}

/* ------------------------------------------------------------------ webhook */

const UPDATE_DEDUP_BY_ENV = new WeakMap();

function processedUpdates(env) {
  let set = UPDATE_DEDUP_BY_ENV.get(env);
  if (!set) {
    set = new Set();
    UPDATE_DEDUP_BY_ENV.set(env, set);
  }
  return set;
}

function aiServiceSecret(env) {
  return (
    env.SHADOW_AI_SERVICE_SECRET ||
    env.SHADOW_CLOUDFLARE_AI_SECRET ||
    env.SHADOW_AI_SECRET ||
    env.AI_SERVICE_SECRET ||
    env.SHADOW_WORKER_SECRET ||
    ''
  ).trim();
}

function aiServiceBase(env) {
  return (
    env.SHADOW_AI_SERVICE_URL ||
    env.SHADOW_CLOUDFLARE_AI_URL ||
    env.SHADOW_AI_URL ||
    env.AI_SERVICE_URL ||
    ''
  )
    .trim()
    .replace(/\/+$/, '');
}

async function callAiService(env, bodyObj) {
  const secret = aiServiceSecret(env);
  if (!secret) {
    throw new HttpError(503, 'ai_service_not_configured');
  }
  const path = '/v1/ai/chat';
  const bodyBytes = textBytes(JSON.stringify(bodyObj));
  const timestamp = String(Math.floor(Date.now() / 1000));
  const bodyHash = await sha256Hex(bodyBytes);
  const canonical = ['POST', path, timestamp, bodyHash].join('\n');
  const signature = await hmacHex(secret, canonical);
  const headers = {
    'content-type': 'application/json',
    'x-shadow-timestamp': timestamp,
    'x-shadow-signature': signature,
  };

  let response;
  try {
    if (env.AI_SERVICE && typeof env.AI_SERVICE.fetch === 'function') {
      response = await env.AI_SERVICE.fetch(
        new Request(`https://shadow-files-ai${path}`, {
          method: 'POST',
          headers,
          body: bodyBytes,
        }),
      );
    } else {
      const base = aiServiceBase(env);
      if (!base) {
        throw new HttpError(503, 'ai_service_not_configured');
      }
      response = await fetch(`${base}${path}`, {
        method: 'POST',
        headers,
        body: bodyBytes,
      });
    }
  } catch (error) {
    if (error instanceof HttpError) throw error;
    throw new HttpError(502, 'ai_service_unreachable');
  }

  let payload = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }

  if (!response.ok || !payload || payload.ok !== true) {
    const code =
      response.status === 401 || response.status === 403
        ? 'ai_service_unauthorized'
        : response.status === 429
          ? 'ai_service_rate_limited'
          : 'ai_service_error';
    throw new HttpError(502, code);
  }

  const answer = typeof payload.answer === 'string' ? payload.answer : '';
  const sources = Array.isArray(payload.sources) ? payload.sources : [];
  const actions = Array.isArray(payload.actions) ? payload.actions : [];
  const requiresConfirmation = payload.requires_confirmation === true;
  const conversationId =
    typeof payload.conversation_id === 'string' && payload.conversation_id
      ? payload.conversation_id
      : bodyObj.conversation_id;

  return { answer, sources, actions, requiresConfirmation, conversationId };
}

function formatAiAnswer(result) {
  let answer = (result.answer || '').trim();
  if (!answer) {
    answer = 'I could not generate a useful answer. Please try again.';
  }
  if (Array.isArray(result.sources) && result.sources.length) {
    const lines = ['', 'Sources:'];
    for (const source of result.sources.slice(0, 10)) {
      const label =
        (source && (source.title || source.identifier || source.id)) || 'source';
      const reference = source && source.reference ? ` (${source.reference})` : '';
      lines.push(`- ${label}${reference}`);
    }
    answer = `${answer}\n${lines.join('\n')}`;
  }
  if (Array.isArray(result.actions) && result.actions.length) {
    const lines = ['', 'Available actions (require confirmation):'];
    for (const action of result.actions.slice(0, 10)) {
      const name = action && action.name ? action.name : 'action';
      const description = action && action.description ? action.description : '';
      lines.push(`- ${name}: ${description}`);
    }
    answer = `${answer}\n${lines.join('\n')}`;
  }
  if (result.requiresConfirmation) {
    answer = `${answer}\n\nConfirmation is required before any state change.`;
  }
  return answer;
}

/* ------------------------------------------------ channel intent routing */

const PRODUCTION_REQUEST_PHRASES = [
  'make a video',
  'make video',
  'create a video',
  'create video',
  'produce a video',
  'produce video',
  'render a video',
  'new video',
  'video about',
  'documentary about',
  'want a video',
  'need a video',
  'a video for',
  'video for',
];

const CHANNEL_NAMES = {
  'shadow-files': 'Shadow Files',
  football: 'Shadow Files Football',
};

const PRODUCTION_CHANNEL_CLARIFICATION =
  'Which channel should I use: Shadow Files or Shadow Files Football?';

// Most specific phrase first. A topic mention alone is not a channel choice.
const CHANNEL_INTENT_RULES = [
  [
    'football',
    [
      /\bshadow\s*files\s+football\b/,
      /\bfootball\s+odessa\b/,
      /\bodessa\s+football\b/,
      /\bfor\s+(the\s+)?football(\s+(channel|video|one))?\b/,
      /\b(football|soccer)\s+(channel|video)\b/,
      /\b(create|make)\s+a\s+(football|soccer)\s+video\b/,
      /\bthe\s+football\s+channel\b/,
    ],
  ],
  [
    'shadow-files',
    [
      /\bshadow\s*files\b(?!\s+football)/,
      /\b(my\s+)?main\s+channel\b/,
      /\b(the\s+)?general\s+channel\b/,
      /\b(the\s+)?documentary\s+channel\b/,
    ],
  ],
];

function isProductionRequest(text) {
  const lowered = String(text || '').toLowerCase();
  return PRODUCTION_REQUEST_PHRASES.some((phrase) => lowered.includes(phrase));
}

function resolveChannelIntent(text, remembered) {
  const normalized = String(text || '').toLowerCase().replace(/\s+/g, ' ').trim();
  for (const [slug, patterns] of CHANNEL_INTENT_RULES) {
    for (const pattern of patterns) {
      const found = normalized.match(pattern);
      if (found) {
        return { slug, reason: 'explicit', matched: found[0] };
      }
    }
  }
  if (remembered === 'shadow-files' || remembered === 'football') {
    return { slug: remembered, reason: 'remembered', matched: null };
  }
  return { slug: null, reason: 'none', matched: null };
}

const CHANNEL_ANSWER_ALIASES = {
  football: 'football',
  soccer: 'football',
  'shadow files football': 'football',
  'football odessa': 'football',
  'the football channel': 'football',
  'shadow files': 'shadow-files',
  main: 'shadow-files',
  general: 'shadow-files',
  'main channel': 'shadow-files',
  'the main channel': 'shadow-files',
  shadow: 'shadow-files',
};

function clarificationChoice(text) {
  const normalized = String(text || '')
    .toLowerCase()
    .replace(/\s+/g, ' ')
    .replace(/[.!?]+$/, '')
    .trim();
  return CHANNEL_ANSWER_ALIASES[normalized] || null;
}

function channelName(slug) {
  return CHANNEL_NAMES[slug] || slug;
}

function productionChannelKey(chatId, userId) {
  return `production/channel/${chatId}/${userId}.json`;
}

function productionPendingKey(chatId, userId) {
  return `production/pending/${chatId}/${userId}.json`;
}

async function readJsonObject(env, key) {
  if (!env.PUBLISHING_BUCKET) return null;
  const object = await env.PUBLISHING_BUCKET.get(key);
  if (!object) return null;
  try {
    return JSON.parse(await object.text());
  } catch {
    return null;
  }
}

async function writeJsonObject(env, key, value) {
  if (!env.PUBLISHING_BUCKET) return;
  await env.PUBLISHING_BUCKET.put(key, JSON.stringify(value), {
    httpMetadata: { contentType: 'application/json' },
  });
}

async function deleteJsonObject(env, key) {
  if (!env.PUBLISHING_BUCKET) return;
  try {
    await env.PUBLISHING_BUCKET.delete(key);
  } catch {
    // Best effort: a stale pending record only asks for a channel again.
  }
}

async function handleAssistantMessage(env, message, updateId) {
  const chatId = String(message?.chat?.id ?? '');
  const userId = String(message?.from?.id ?? chatId);
  const messageId = message?.message_id;
  const text = typeof message?.text === 'string' ? message.text.trim() : '';
  const expectedChatId = String(env.TELEGRAM_CHAT_ID || '');

  if (!expectedChatId || chatId !== expectedChatId) {
    return json({ ok: true, accepted: false, reason: 'wrong_chat' });
  }

  if (!text) {
    const chunks = splitText('Please send a text message.');
    for (const chunk of chunks) {
      await telegramCall(env, 'sendMessage', { chat_id: chatId, text: chunk });
    }
    return json({ ok: true, accepted: true, handled: 'empty' });
  }

  const lowered = text.toLowerCase();
  if (lowered.startsWith('/start')) {
    const reply =
      'Shadow Files assistant is ready.\n' +
      'Ask me about packages, uploads, publishing status or documentation.\n' +
      'Publishing remains manual and requires explicit confirmation.';
    const chunks = splitText(reply);
    for (let i = 0; i < chunks.length; i += 1) {
      const fields = { chat_id: chatId, text: chunks[i] };
      if (i === 0 && Number.isInteger(messageId)) fields.reply_to_message_id = messageId;
      await telegramCall(env, 'sendMessage', fields);
    }
    return json({ ok: true, accepted: true, handled: 'start' });
  }
  if (lowered.startsWith('/help')) {
    const reply =
      'Available commands:\n' +
      '/start - start the assistant\n' +
      '/help - show this help\n\n' +
      'You can also send ordinary questions. I will answer using the ' +
      'configured Shadow Files knowledge service. Sensitive data is ' +
      'never stored in conversation memory.';
    const chunks = splitText(reply);
    for (const chunk of chunks) {
      await telegramCall(env, 'sendMessage', { chat_id: chatId, text: chunk });
    }
    return json({ ok: true, accepted: true, handled: 'help' });
  }

  // Production is routed deterministically before the language model, so the
  // same words always select the same channel and an unrelated topic mention
  // never silently changes it.
  const updateIdText = Number.isFinite(updateId) ? String(updateId) : '';
  const channelKey = productionChannelKey(chatId, userId);
  const pendingKey = productionPendingKey(chatId, userId);
  const pending = await readJsonObject(env, pendingKey);
  let productionText = '';
  let productionChannel = '';

  if (pending && typeof pending.message === 'string') {
    const answer = clarificationChoice(text) || resolveChannelIntent(text, null).slug;
    if (answer) {
      productionText = pending.message.slice(0, 4000);
      productionChannel = answer;
      await deleteJsonObject(env, pendingKey);
    }
  }

  if (!productionText && isProductionRequest(text)) {
    productionText = text;
    await deleteJsonObject(env, pendingKey);
    const remembered = await readJsonObject(env, channelKey);
    const intent = resolveChannelIntent(text, remembered?.channel ?? null);
    if (!intent.slug) {
      await writeJsonObject(env, pendingKey, {
        message: text.slice(0, 4000),
        update_id: updateIdText,
        chat_id: chatId,
        user_id: userId,
        created_at: new Date().toISOString(),
      });
      for (const chunk of splitText(PRODUCTION_CHANNEL_CLARIFICATION)) {
        await telegramCall(env, 'sendMessage', { chat_id: chatId, text: chunk });
      }
      return json({ ok: true, accepted: true, handled: 'channel_clarification' });
    }
    productionChannel = intent.slug;
  }

  if (productionText) {
    await writeJsonObject(env, channelKey, {
      channel: productionChannel,
      chat_id: chatId,
      user_id: userId,
      updated_at: new Date().toISOString(),
    });
    const requestId = updateIdText
      ? `tg-${chatId}-${updateIdText}`
      : `tg-${chatId}-${crypto.randomUUID()}`;
    try {
      const outcome = await dispatchProductionRequest(env, {
        request_id: requestId,
        telegram_update_id: updateIdText,
        chat_id: chatId,
        user_id: userId,
        conversation_id: `telegram:${chatId}:${userId}`,
        message: productionText,
        operation: 'produce',
        channel: productionChannel,
      });
      const payload = outcome.payload || {};
      let reply;
      if (payload.duplicate) {
        reply =
          `This request was already accepted (request ${payload.request_id}). ` +
          'No second production job was started.';
      } else if (payload.in_progress) {
        reply = `This request is already running (request ${payload.request_id}).`;
      } else {
        reply =
          `Production request accepted (request ${payload.request_id}) ` +
          `for ${channelName(productionChannel)}.\n` +
          'The video will be produced and a review package will be sent ' +
          'when ready. No publication has been performed.';
      }
      for (const chunk of splitText(reply)) {
        await telegramCall(env, 'sendMessage', { chat_id: chatId, text: chunk });
      }
      return json({
        ok: true,
        accepted: payload.accepted === true,
        handled: 'production',
        request_id: payload.request_id,
        channel: productionChannel,
      });
    } catch (error) {
      const code = error instanceof HttpError ? error.code : 'production_dispatch_failed';
      for (const chunk of splitText(
        `I could not start the production workflow (${code}). ` +
          'The request was recorded with the exact GitHub status for the operator.',
      )) {
        await telegramCall(env, 'sendMessage', { chat_id: chatId, text: chunk });
      }
      throw error;
    }
  }

  const conversationId = `telegram:${chatId}:${userId}`;
  let result;
  try {
    result = await callAiService(env, {
      conversation_id: conversationId,
      message: text,
      history: [],
      metadata: {
        update_id: updateId ?? null,
        chat_id: chatId,
      },
    });
  } catch (error) {
    const code = error instanceof HttpError ? error.code : 'ai_service_error';
    const fallback =
      code === 'ai_service_unreachable' || code === 'ai_service_error'
        ? 'I could not reach the AI service right now. Please try again later.'
        : code === 'ai_service_rate_limited'
          ? 'The AI service is busy. Please try again shortly.'
          : code === 'ai_service_unauthorized'
            ? 'The AI service is temporarily unavailable. Please contact the operator.'
            : 'I could not reach the AI service right now. Please try again later.';
    const chunks = splitText(fallback);
    for (const chunk of chunks) {
      await telegramCall(env, 'sendMessage', { chat_id: chatId, text: chunk });
    }
    throw error;
  }

  const answer = formatAiAnswer(result);
  const chunks = splitText(answer);
  for (let index = 0; index < chunks.length; index += 1) {
    const fields = { chat_id: chatId, text: chunks[index] };
    if (index === 0 && Number.isInteger(messageId)) {
      fields.reply_to_message_id = messageId;
    }
    await telegramCall(env, 'sendMessage', fields);
  }

  return json({ ok: true, accepted: true, handled: 'assistant', conversation_id: conversationId });
}

async function telegramWebhook(request, env, bodyBytes) {
  // Telegram sends a secret token in this header when the webhook is
  // registered with a secret_token. We never trust the body alone.
  const expectedSecret = env.TELEGRAM_WEBHOOK_SECRET;
  if (!expectedSecret) {
    throw new HttpError(503, 'webhook_secret_not_configured');
  }
  const provided = request.headers.get('x-telegram-bot-api-secret-token') || '';
  if (!timingSafeEqual(provided, expectedSecret)) {
    throw new HttpError(401, 'invalid_webhook_secret');
  }

  let update;
  try {
    update = JSON.parse(new TextDecoder().decode(bodyBytes));
  } catch {
    throw new HttpError(400, 'invalid_json');
  }

  const seen = processedUpdates(env);
  const updateId =
    typeof update?.update_id === 'number' ? update.update_id : null;
  if (updateId !== null && seen.has(updateId)) {
    return json({ ok: true, duplicate: true });
  }

  const callback = update?.callback_query;
  if (callback && typeof callback.id === 'string') {
    const chatId = String(callback.message?.chat?.id ?? '');
    const messageId = callback.message?.message_id;
    const data = String(callback.data || '');
    const expectedChatId = String(env.TELEGRAM_CHAT_ID || '');
    if (!expectedChatId || chatId !== expectedChatId) {
      await answerCallback(env, callback.id, 'Unauthorised chat.');
      if (updateId !== null) seen.add(updateId);
      return json({ ok: true, accepted: false, reason: 'wrong_chat' });
    }

    const parts = data.split(':');
    if (parts.length !== 3 || parts[0] !== 'confirm') {
      await answerCallback(env, callback.id, 'Unknown action.');
      if (updateId !== null) seen.add(updateId);
      return json({ ok: true, accepted: false, reason: 'unknown_action' });
    }
    const channel = parts[1];
    const packageId = parts[2];

    let channelValid = false;
    let packageValid = false;
    try {
      requireChannel(channel);
      channelValid = true;
      requirePackageId(packageId);
      packageValid = true;
    } catch {
      channelValid = false;
      packageValid = false;
    }

    if (!channelValid || !packageValid) {
      await answerCallback(env, callback.id, 'Invalid package reference.');
      if (updateId !== null) seen.add(updateId);
      return json({ ok: true, accepted: false, reason: 'invalid_reference' });
    }

    const metadata = await readMetadata(env, channel, packageId);
    if (!metadata) {
      await answerCallback(env, callback.id, 'Package not found.');
      if (updateId !== null) seen.add(updateId);
      return json({ ok: true, accepted: false, reason: 'package_not_found' });
    }

    const delivery = metadata.delivery || {};
    const knownMessageIds = new Set();
    for (const part of Object.values(delivery.parts || {})) {
      if (part && Number.isInteger(part.message_id)) knownMessageIds.add(part.message_id);
      if (Array.isArray(part?.message_ids)) {
        for (const id of part.message_ids) if (Number.isInteger(id)) knownMessageIds.add(id);
      }
    }
    if (!Number.isInteger(messageId) || !knownMessageIds.has(messageId)) {
      await answerCallback(env, callback.id, 'Message mismatch.');
      if (updateId !== null) seen.add(updateId);
      return json({ ok: true, accepted: false, reason: 'message_mismatch' });
    }

    metadata.cleanup ??= {
      status: 'none',
      attempts: 0,
      error: null,
      completed_at: null,
      last_attempt_at: null,
      last_warning_at: null,
      warning_level: null,
      confirmed_at: null,
      confirmed_by: null,
      confirmed_chat_id: null,
      confirmed_message_id: null,
      processed_callbacks: [],
    };
    const cleanup = metadata.cleanup;
    cleanup.processed_callbacks ??= [];

    if (cleanup.processed_callbacks.includes(callback.id)) {
      await answerCallback(env, callback.id, 'Already processed.');
      if (updateId !== null) seen.add(updateId);
      return json({ ok: true, accepted: true, duplicate: true, channel, package_id: packageId });
    }

    const now = new Date().toISOString();
    cleanup.confirmed_at = cleanup.confirmed_at || now;
    cleanup.confirmed_by = cleanup.confirmed_by || 'telegram_owner';
    cleanup.confirmed_chat_id = chatId;
    cleanup.confirmed_message_id = messageId;
    cleanup.processed_callbacks.push(callback.id);
    if (cleanup.processed_callbacks.length > 1000) {
      cleanup.processed_callbacks = cleanup.processed_callbacks.slice(-500);
    }
    await writeMetadata(env, channel, packageId, metadata);

    await answerCallback(env, callback.id, 'Publication confirmed. Cleaning up temporary media...');

    try {
      await cleanupPackageInternal(env, channel, packageId, metadata);
    } catch (error) {
      // Cleanup failure is recorded; scheduled retries will handle it.
    }

    if (updateId !== null) seen.add(updateId);
    return json({
      ok: true,
      accepted: true,
      channel,
      package_id: packageId,
      confirmed_at: cleanup.confirmed_at,
      cleanup_status: cleanup.status,
    });
  }

  // Ordinary messages and edited messages.
  const message = update?.message || update?.edited_message;
  if (!message || typeof message !== 'object') {
    if (updateId !== null) seen.add(updateId);
    return json({ ok: true, ignored: true });
  }

  let result;
  try {
    result = await handleAssistantMessage(env, message, updateId);
  } catch (error) {
    // Release the dedup key so a retry can process the update again.
    if (updateId !== null) seen.delete(updateId);
    if (error instanceof HttpError) {
      return fail(error.status, error.code, error.extra);
    }
    return fail(500, 'assistant_failed');
  }

  if (updateId !== null) seen.add(updateId);
  return result;
}

async function answerCallback(env, callbackId, text) {
  try {
    const { token, apiBase } = telegramSettings(env);
    await fetch(`${apiBase}/bot${token}/answerCallbackQuery`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ callback_query_id: callbackId, text: String(text).slice(0, 200) }),
    });
  } catch {
    // Best effort only.
  }
}

// Internal cleanup helper used by the webhook and the scheduler.
async function cleanupPackageInternal(env, channel, packageId, existingMetadata) {
  const metadata = existingMetadata || (await readMetadata(env, channel, packageId));
  if (!metadata) return;
  metadata.cleanup ??= {
    status: 'none',
    attempts: 0,
    error: null,
    completed_at: null,
    last_attempt_at: null,
    last_warning_at: null,
    warning_level: null,
    confirmed_at: null,
    confirmed_by: null,
    confirmed_chat_id: null,
    confirmed_message_id: null,
    processed_callbacks: [],
  };
  const cleanup = metadata.cleanup;
  if (cleanup.status === 'complete') return;
  if (!cleanup.confirmed_at) return;

  cleanup.status = 'pending';
  cleanup.attempts = (cleanup.attempts || 0) + 1;
  cleanup.last_attempt_at = new Date().toISOString();
  cleanup.error = null;
  await writeMetadata(env, channel, packageId, metadata);

  const targets = [];
  if (metadata.files?.video?.key && !metadata.files.video.deleted_at) targets.push(['video', metadata.files.video.key]);
  if (metadata.files?.thumbnail?.key && !metadata.files.thumbnail.deleted_at) targets.push(['thumbnail', metadata.files.thumbnail.key]);

  let failed = null;
  for (const [kind, key] of targets) {
    try {
      await env.PUBLISHING_BUCKET.delete(key);
      if (metadata.files?.[kind]) {
        metadata.files[kind].deleted_at = new Date().toISOString();
      }
    } catch (error) {
      failed = kind;
      cleanup.error = String(error?.message || error).slice(0, 200);
      break;
    }
    await writeMetadata(env, channel, packageId, metadata);
  }

  if (failed) {
    cleanup.status = 'failed';
  } else {
    cleanup.status = 'complete';
    cleanup.completed_at = new Date().toISOString();
    cleanup.error = null;
  }
  await writeMetadata(env, channel, packageId, metadata);
}

/* ---------------------------------------------------------- multipart uploads */

const MULTIPART_MIN_PART = 5 * 1024 * 1024;
const MULTIPART_DEFAULT_PART = 32 * 1024 * 1024;

function uploadState(metadata) {
  metadata.uploads ??= {};
  return metadata.uploads;
}

async function initMultipartUpload(request, env, bodyBytes, channel, packageId, kind) {
  if (!KINDS[kind]) throw new HttpError(400, 'invalid_file_kind');
  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) throw new HttpError(404, 'package_not_found');

  let body = {};
  try { body = bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)) : {}; }
  catch { throw new HttpError(400, 'invalid_json'); }

  const uploads = uploadState(metadata);
  const existing = uploads[kind];
  if (existing && existing.status !== 'complete' && existing.uploadId) {
    // Idempotent re-init: resume the in-flight upload.
    return json({
      ok: true,
      duplicate: true,
      upload_id: existing.uploadId,
      key: existing.key,
      part_size: existing.partSize,
      parts: Object.values(existing.parts || {}),
      channel,
      package_id: packageId,
      kind,
    });
  }

  const partSize = Math.max(
    MULTIPART_MIN_PART,
    intEnv(body.part_size, MULTIPART_DEFAULT_PART),
  );
  const filename = safeFilename(
    body.filename || (kind === 'video' ? 'video.mp4' : 'thumbnail.png'),
    kind === 'video' ? 'video.mp4' : 'thumbnail.png',
  );
  if (kind === 'video' && !filename.toLowerCase().endsWith('.mp4')) {
    throw new HttpError(400, 'invalid_video_filename');
  }
  if (kind === 'thumbnail' && !/\.(png|jpe?g|webp)$/i.test(filename)) {
    throw new HttpError(400, 'invalid_thumbnail_filename');
  }
  const key = fileKey(channel, packageId, kind, filename);
  const contentType = (body.content_type || '').trim() || KINDS[kind].contentTypes[0];

  const r2Upload = await env.PUBLISHING_BUCKET.createMultipartUpload(key, {
    httpMetadata: { contentType },
    customMetadata: { channel, package_id: packageId, kind, original_filename: filename },
  });

  uploads[kind] = {
    uploadId: r2Upload.uploadId,
    key,
    filename,
    contentType,
    partSize,
    parts: {},
    status: 'in_progress',
    created_at: new Date().toISOString(),
    total_bytes: body.total_bytes ?? null,
    final_sha256: body.sha256 ?? null,
  };
  await writeMetadata(env, channel, packageId, metadata);

  return json({
    ok: true,
    created: true,
    upload_id: r2Upload.uploadId,
    key,
    part_size: partSize,
    parts: [],
    channel,
    package_id: packageId,
    kind,
  }, 201);
}

async function uploadMultipartPart(request, env, bodyBytes, channel, packageId, kind, partNumber) {
  if (!KINDS[kind]) throw new HttpError(400, 'invalid_file_kind');
  const url = new URL(request.url);
  const uploadId = url.searchParams.get('upload_id');
  if (!uploadId) throw new HttpError(400, 'missing_upload_id');
  if (!Number.isInteger(partNumber) || partNumber < 1) throw new HttpError(400, 'invalid_part_number');

  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) throw new HttpError(404, 'package_not_found');
  const uploads = uploadState(metadata);
  const state = uploads[kind];
  if (!state || state.uploadId !== uploadId) throw new HttpError(409, 'unknown_upload');
  if (state.status === 'complete') throw new HttpError(409, 'upload_already_complete');

  const maxBytes = intEnv(env.MAX_UPLOAD_BYTES, 100 * 1024 * 1024);
  if (bodyBytes.byteLength === 0) throw new HttpError(400, 'empty_part');
  if (bodyBytes.byteLength > maxBytes) throw new HttpError(413, 'part_too_large', { max_bytes: maxBytes });

  const declared = (request.headers.get('x-shadow-sha256') || '').trim().toLowerCase();
  if (!/^[0-9a-f]{64}$/.test(declared)) throw new HttpError(400, 'missing_checksum');
  const actual = await sha256Hex(bodyBytes);
  if (!timingSafeEqual(actual, declared)) throw new HttpError(422, 'checksum_mismatch');

  // Idempotent part re-upload: if already recorded with same checksum, skip.
  const existingPart = state.parts?.[String(partNumber)];
  if (existingPart && existingPart.sha256 === actual) {
    return json({
      ok: true,
      duplicate: true,
      channel,
      package_id: packageId,
      kind,
      part_number: partNumber,
      etag: existingPart.etag,
      bytes: existingPart.bytes,
      sha256: actual,
    });
  }

  const r2Upload = env.PUBLISHING_BUCKET.resumeMultipartUpload(state.key, uploadId);
  const part = await r2Upload.uploadPart(partNumber, bodyBytes);
  const etag = part?.etag;
  if (!etag) throw new HttpError(502, 'r2_part_failed');

  state.parts ??= {};
  state.parts[String(partNumber)] = {
    partNumber,
    etag,
    bytes: bodyBytes.byteLength,
    sha256: actual,
    uploaded_at: new Date().toISOString(),
  };
  await writeMetadata(env, channel, packageId, metadata);

  return json({
    ok: true,
    channel,
    package_id: packageId,
    kind,
    part_number: partNumber,
    etag,
    bytes: bodyBytes.byteLength,
    sha256: actual,
  });
}

async function listMultipartParts(env, channel, packageId, kind, uploadId) {
  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) throw new HttpError(404, 'package_not_found');
  const state = (metadata.uploads || {})[kind];
  if (!state || state.uploadId !== uploadId) throw new HttpError(409, 'unknown_upload');
  return json({
    ok: true,
    upload_id: uploadId,
    key: state.key,
    parts: Object.values(state.parts || {}),
    part_size: state.partSize,
    status: state.status,
  });
}

async function completeMultipartUpload(request, env, bodyBytes, channel, packageId, kind) {
  let body;
  try { body = bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)) : {}; }
  catch { throw new HttpError(400, 'invalid_json'); }

  const uploadId = body.upload_id;
  const parts = Array.isArray(body.parts) ? body.parts : [];
  if (!uploadId) throw new HttpError(400, 'missing_upload_id');
  if (parts.length === 0) throw new HttpError(400, 'missing_parts');

  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) throw new HttpError(404, 'package_not_found');
  const uploads = uploadState(metadata);
  const state = uploads[kind];
  if (!state || state.uploadId !== uploadId) throw new HttpError(409, 'unknown_upload');
  if (state.status === 'complete') {
    return json({ ok: true, duplicate: true, channel, package_id: packageId, kind, status: 'complete' });
  }

  // Build the parts list from server-recorded state to avoid trusting the client.
  const recorded = state.parts || {};
  const r2Parts = [];
  let totalBytes = 0;
  for (const p of parts) {
    const pn = Number(p.partNumber);
    const rec = recorded[String(pn)];
    if (!rec) throw new HttpError(409, 'unknown_part');
    if (p.etag && p.etag !== rec.etag) throw new HttpError(409, 'etag_mismatch');
    r2Parts.push({ partNumber: pn, etag: rec.etag });
    totalBytes += rec.bytes;
  }
  // Ensure all recorded parts are included.
  const recordedNums = Object.keys(recorded).map(Number).sort((a, b) => a - b);
  if (r2Parts.length !== recordedNums.length) {
    throw new HttpError(400, 'incomplete_part_set');
  }

  const r2Upload = env.PUBLISHING_BUCKET.resumeMultipartUpload(state.key, uploadId);
  await r2Upload.complete(r2Parts);

  const finalSha = body.final_sha256 || state.final_sha256 || null;
  metadata.files[kind] = {
    key: state.key,
    filename: state.filename,
    bytes: totalBytes,
    sha256: finalSha,
    content_type: state.contentType,
    uploaded_at: new Date().toISOString(),
    multipart: true,
  };
  state.status = 'complete';
  state.completed_at = new Date().toISOString();
  delete uploads[kind];
  await writeMetadata(env, channel, packageId, metadata);

  return json({
    ok: true,
    channel,
    package_id: packageId,
    kind,
    filename: state.filename,
    bytes: totalBytes,
    sha256: finalSha,
    status: 'complete',
  });
}

async function abortMultipartUpload(request, env, bodyBytes, channel, packageId, kind) {
  let body;
  try { body = bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)) : {}; }
  catch { throw new HttpError(400, 'invalid_json'); }
  const uploadId = body.upload_id;
  if (!uploadId) throw new HttpError(400, 'missing_upload_id');

  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) throw new HttpError(404, 'package_not_found');
  const uploads = uploadState(metadata);
  const state = uploads[kind];
  if (!state || state.uploadId !== uploadId) {
    // Nothing to abort locally; still try R2.
  }
  try {
    const r2Upload = env.PUBLISHING_BUCKET.resumeMultipartUpload(
      state?.key || fileKey(channel, packageId, kind, 'placeholder'),
      uploadId,
    );
    await r2Upload.abort();
  } catch {
    // Best effort.
  }
  if (state) delete uploads[kind];
  await writeMetadata(env, channel, packageId, metadata);
  return json({ ok: true, channel, package_id: packageId, kind, aborted: true });
}

/* ---------------------------------------------------------------- scheduled */

async function scheduledHandler(event, env, ctx) {
  // Enumerate all package metadata objects in R2.
  let cursor;
  const metadataKeys = [];
  do {
    const listed = await env.PUBLISHING_BUCKET.list({
      prefix: 'packages/',
      cursor,
      limit: 1000,
    });
    for (const obj of listed.objects || []) {
      if (obj.key.endsWith('/metadata.json')) metadataKeys.push(obj.key);
    }
    cursor = listed.truncated ? listed.cursor : undefined;
  } while (cursor);

  for (const key of metadataKeys) {
    // key: packages/<channel>/<package>/metadata.json
    const parts = key.split('/');
    if (parts.length < 4) continue;
    const channel = parts[1];
    const packageId = parts[2];
    let metadata;
    try {
      metadata = await readMetadata(env, channel, packageId);
    } catch {
      continue;
    }
    if (!metadata) continue;
    metadata.cleanup ??= {
      status: 'none',
      attempts: 0,
      error: null,
      completed_at: null,
      last_attempt_at: null,
      last_warning_at: null,
      warning_level: null,
      confirmed_at: null,
      confirmed_by: null,
      confirmed_chat_id: null,
      confirmed_message_id: null,
      processed_callbacks: [],
    };
    const cleanup = metadata.cleanup;
    const createdAt = new Date(metadata.created_at).getTime();
    const ageDays = Math.floor((Date.now() - createdAt) / (24 * 3600 * 1000));
    const confirmed = Boolean(cleanup.confirmed_at);

    // Retry failed/pending cleanups for confirmed packages.
    if (confirmed && cleanup.status !== 'complete') {
      try {
        await cleanupPackageInternal(env, channel, packageId, metadata);
      } catch {
        // recorded inside
      }
      // reload
      try {
        metadata = await readMetadata(env, channel, packageId);
      } catch {
        continue;
      }
    }

    // Abort abandoned multipart uploads (older than 1 day).
    const uploads = metadata.uploads || {};
    for (const [kind, state] of Object.entries(uploads)) {
      if (!state || state.status === 'complete') continue;
      const created = new Date(state.created_at || 0).getTime();
      if (Date.now() - created < 24 * 3600 * 1000) continue;
      try {
        if (state.uploadId && state.key) {
          const r2 = env.PUBLISHING_BUCKET.resumeMultipartUpload(state.key, state.uploadId);
          await r2.abort();
        }
      } catch { /* best effort */ }
      delete uploads[kind];
      await writeMetadata(env, channel, packageId, metadata);
    }

    if (confirmed) continue;

    // Retention warnings for unconfirmed packages.
    const lastWarning = cleanup.last_warning_at ? new Date(cleanup.last_warning_at).getTime() : 0;
    const oneDay = 24 * 3600 * 1000;
    // 7-day notice
    if (ageDays >= 7 && ageDays < 30 && cleanup.warning_level !== 'day7' && (!lastWarning || Date.now() - lastWarning > 6 * oneDay)) {
      await sendRetentionWarning(env, metadata, 'day7', ageDays);
      cleanup.warning_level = 'day7';
      cleanup.last_warning_at = new Date().toISOString();
      await writeMetadata(env, channel, packageId, metadata);
    }
    // 30-day warning
    if (ageDays >= 30 && cleanup.warning_level !== 'day30' && (!lastWarning || Date.now() - lastWarning > 6 * oneDay)) {
      await sendRetentionWarning(env, metadata, 'day30', ageDays);
      cleanup.warning_level = 'day30';
      cleanup.last_warning_at = new Date().toISOString();
      await writeMetadata(env, channel, packageId, metadata);
    }
  }
}

async function sendRetentionWarning(env, metadata, level, ageDays) {
  try {
    const { token, apiBase } = telegramSettings(env);
    const chatId = env.TELEGRAM_CHAT_ID;
    const title = metadata?.metadata?.title || metadata.package_id;
    const channel = metadata?.channel?.slug || 'unknown';
    const text =
      level === 'day7'
        ? `Shadow Files retention notice: package ${metadata.package_id} (${channel}) has been in temporary R2 storage for ${ageDays} days. It still needs manual publication or an explicit retain/delete decision.`
        : `Shadow Files WARNING: package ${metadata.package_id} (${channel}) has been in temporary R2 storage for ${ageDays} days without publication confirmation. No automatic deletion will occur; confirm publication or choose to retain/delete.`;
    await fetch(`${apiBase}/bot${token}/sendMessage`, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ chat_id: chatId, text }),
    });
  } catch {
    // Best effort.
  }
}

/* ------------------------------------------------------- production dispatch */

function githubSettings(env) {
  const owner = (env.GITHUB_OWNER || '').trim();
  const repo = (env.GITHUB_REPO || '').trim();
  const token = (env.GITHUB_TOKEN || '').trim();
  const workflow = (env.GITHUB_WORKFLOW || 'telegram_production.yml').trim();
  const ref = (env.GITHUB_REF || 'main').trim();
  return { owner, repo, token, workflow, ref };
}

// GitHub can report the same rejection for different reasons. Keep the real
// upstream status and a distinct code so the durable request record and the
// operator see the actual cause instead of a generic "rejected".
const GITHUB_DISPATCH_ERRORS = {
  400: 'github_dispatch_bad_request',
  401: 'github_dispatch_unauthorized',
  403: 'github_dispatch_forbidden',
  404: 'github_dispatch_workflow_not_found',
  422: 'github_dispatch_invalid_ref_or_inputs',
  429: 'github_dispatch_rate_limited',
};

function githubHeaders(token) {
  return {
    'Accept': 'application/vnd.github+json',
    'Authorization': `Bearer ${token}`,
    'X-GitHub-Api-Version': '2022-11-28',
    'User-Agent': 'shadow-files-worker',
  };
}

function normalizeWorkflow(value) {
  // The dispatch endpoint wants the workflow file name (or its numeric id),
  // not a repository path. A configured path is reduced to its file name.
  const trimmed = String(value || '').trim();
  if (!trimmed) return 'telegram_production.yml';
  if (/^\d+$/.test(trimmed)) return trimmed;
  return trimmed.split('/').filter(Boolean).pop() || 'telegram_production.yml';
}

async function readGithubMessage(response) {
  let message = '';
  try {
    const payload = await response.json();
    if (payload && typeof payload.message === 'string') {
      message = payload.message.slice(0, 300);
    }
  } catch {
    message = '';
  }
  return message;
}

async function dispatchProductionWorkflow(env, inputs) {
  const { owner, repo, token } = githubSettings(env);
  const workflow = normalizeWorkflow(env.GITHUB_WORKFLOW);
  const ref = (env.GITHUB_REF || 'main').trim() || 'main';
  if (!owner || !repo || !token) {
    throw new HttpError(503, 'github_dispatch_not_configured');
  }
  const url = `https://api.github.com/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}/actions/workflows/${encodeURIComponent(workflow)}/dispatches`;
  const body = JSON.stringify({ ref, inputs });
  let response;
  try {
    response = await fetch(url, {
      method: 'POST',
      headers: {
        ...githubHeaders(token),
        'Content-Type': 'application/json',
      },
      body,
    });
  } catch {
    throw new HttpError(502, 'github_dispatch_unreachable', {
      workflow,
      ref,
    });
  }
  if (response.status === 204) {
    return { accepted: true, workflow, ref };
  }
  const detail = await readGithubMessage(response);
  const code = GITHUB_DISPATCH_ERRORS[response.status] || 'github_dispatch_failed';
  // Preserve the upstream status; a permission or configuration fault must
  // not look like a temporary integration outage.
  const passthrough = [400, 401, 403, 404, 409, 422, 429].includes(response.status)
    ? response.status
    : 502;
  throw new HttpError(passthrough, code, {
    github_status: response.status,
    detail,
    workflow,
    ref,
  });
}

const PRODUCTION_CALLBACK_DEDUP_BY_ENV = new WeakMap();

function processedCallbacks(env) {
  let set = PRODUCTION_CALLBACK_DEDUP_BY_ENV.get(env);
  if (!set) {
    set = new Set();
    PRODUCTION_CALLBACK_DEDUP_BY_ENV.set(env, set);
  }
  return set;
}

function callbackSecret(env) {
  return (
    env.SHADOW_CALLBACK_SECRET ||
    env.SHADOW_WORKER_SECRET ||
    ''
  ).trim();
}

async function verifyCallback(request, env, bodyBytes) {
  const secret = callbackSecret(env);
  if (!secret) throw new HttpError(503, 'callback_secret_not_configured');
  const timestamp = request.headers.get('x-shadow-timestamp');
  const signature = request.headers.get('x-shadow-signature');
  if (!timestamp || !signature) throw new HttpError(401, 'missing_signature');
  const seconds = Number.parseInt(timestamp, 10);
  if (!Number.isFinite(seconds)) throw new HttpError(401, 'invalid_timestamp');
  const now = Math.floor(Date.now() / 1000);
  if (Math.abs(now - seconds) > AUTH_WINDOW_SECONDS) throw new HttpError(401, 'stale_timestamp');
  const url = new URL(request.url);
  const bodyHash = await sha256Hex(bodyBytes);
  const canonical = [request.method.toUpperCase(), url.pathname, timestamp, bodyHash].join('\n');
  const expected = await hmacHex(secret, canonical);
  if (!timingSafeEqual(expected, signature.trim().toLowerCase())) {
    throw new HttpError(401, 'invalid_signature');
  }
}

const PRODUCTION_EVENTS = new Set(['progress', 'completed', 'failed']);
const PRODUCTION_TERMINAL = new Set(['completed', 'failed']);
const PRODUCTION_REQUEST_LEASE_SECONDS = 95 * 60;
const PRODUCTION_REVIEW_STATUSES = new Set([
  'TELEGRAM_DELIVERED',
  'MANUAL_PUBLICATION_PENDING',
]);

function productionStateKey(requestId) {
  return `production/${requestId}.json`;
}

// Durable request-level state. It is separate from the event log so a claim
// never competes with a callback for the same object.
function productionRequestKey(requestId) {
  return `production/${requestId}/request.json`;
}

function productionUpdateKey(chatId, updateId) {
  return `production/updates/${chatId}/${updateId}.json`;
}

async function readProductionRequest(env, requestId) {
  if (!env.PUBLISHING_BUCKET) return null;
  const object = await env.PUBLISHING_BUCKET.get(productionRequestKey(requestId));
  if (!object) return null;
  try {
    return JSON.parse(await object.text());
  } catch {
    return null;
  }
}

async function writeProductionRequest(env, requestId, state) {
  if (!env.PUBLISHING_BUCKET) {
    throw new HttpError(503, 'production_state_unavailable');
  }
  state.request_id = requestId;
  state.updated_at = new Date().toISOString();
  await env.PUBLISHING_BUCKET.put(
    productionRequestKey(requestId),
    JSON.stringify(state, null, 2),
    {
      httpMetadata: { contentType: 'application/json' },
      customMetadata: { request_id: requestId, status: state.status || 'unknown' },
    },
  );
}

function productionLeaseActive(state) {
  if (!state || !state.lease_expires_at) return false;
  const expires = new Date(state.lease_expires_at).getTime();
  return Number.isFinite(expires) && expires > Date.now();
}

function productionLeaseExpiry(seconds = PRODUCTION_REQUEST_LEASE_SECONDS) {
  return new Date(Date.now() + seconds * 1000).toISOString();
}

function runnerIdentity(body) {
  const chatId = typeof body?.chat_id === 'string' ? body.chat_id.trim() : '';
  const userId = typeof body?.user_id === 'string' ? body.user_id.trim() : '';
  const conversationId =
    typeof body?.conversation_id === 'string' ? body.conversation_id.trim() : '';
  if (!chatId || !userId || !conversationId) {
    throw new HttpError(400, 'missing_identity');
  }
  if (conversationId !== `telegram:${chatId}:${userId}`) {
    throw new HttpError(400, 'invalid_conversation_id');
  }
  return { chatId, userId, conversationId };
}

async function readProductionState(env, requestId) {
  if (!env.PUBLISHING_BUCKET) return null;
  const object = await env.PUBLISHING_BUCKET.get(productionStateKey(requestId));
  if (!object) return null;
  try {
    return JSON.parse(await object.text());
  } catch {
    return null;
  }
}

async function writeProductionState(env, requestId, state) {
  if (!env.PUBLISHING_BUCKET) return;
  state.updated_at = new Date().toISOString();
  await env.PUBLISHING_BUCKET.put(
    productionStateKey(requestId),
    JSON.stringify(state, null, 2),
    {
      httpMetadata: { contentType: 'application/json' },
      customMetadata: { request_id: requestId, status: state.status || 'unknown' },
    },
  );
}

async function verifyCompletedPackage(env, request, result) {
  if (!env.PUBLISHING_BUCKET) {
    throw new HttpError(503, 'production_state_unavailable');
  }
  const channel = typeof result?.channel === 'string' ? result.channel.trim() : '';
  const packageId =
    typeof result?.package_id === 'string' ? result.package_id.trim() : '';
  if (!channel || !packageId) {
    throw new HttpError(422, 'missing_package_identity');
  }
  if (!CHANNEL_RE.test(channel) || !PACKAGE_RE.test(packageId)) {
    throw new HttpError(422, 'invalid_package_identity');
  }
  if (request.channel && request.channel !== channel) {
    throw new HttpError(409, 'channel_mismatch');
  }
  if (request.package_id && request.package_id !== packageId) {
    throw new HttpError(409, 'package_mismatch');
  }

  const metadata = await readMetadata(env, channel, packageId);
  if (!metadata) throw new HttpError(422, 'package_not_found');
  if (metadata.package_id !== packageId) {
    throw new HttpError(422, 'package_metadata_mismatch');
  }
  if (!metadata.channel || metadata.channel.slug !== channel) {
    throw new HttpError(422, 'package_channel_mismatch');
  }

  const projectId =
    typeof metadata.project_id === 'string' ? metadata.project_id.trim() : '';
  if (!projectId) throw new HttpError(422, 'package_project_missing');
  if (request.project_id && request.project_id !== projectId) {
    throw new HttpError(409, 'project_mismatch');
  }
  const reportedProject =
    typeof result?.project_id === 'string' ? result.project_id.trim() : '';
  if (reportedProject && reportedProject !== projectId) {
    throw new HttpError(409, 'project_mismatch');
  }
  if (!metadata.publication_id) {
    throw new HttpError(422, 'package_publication_missing');
  }

  const delivery = metadata.delivery || {};
  const packageStatus = String(delivery.status || '');
  // A review package must be delivered: a package that is only stored is not
  // ready for the owner to review.
  if (!PRODUCTION_REVIEW_STATUSES.has(packageStatus)) {
    throw new HttpError(422, 'package_not_review_ready');
  }

  for (const kind of ['video', 'thumbnail']) {
    const file = (metadata.files || {})[kind];
    if (!file || file.deleted_at || !file.key) {
      throw new HttpError(422, `package_${kind}_missing`);
    }
    if (!/^[0-9a-f]{64}$/.test(String(file.sha256 || '').toLowerCase())) {
      throw new HttpError(422, `package_${kind}_unhashed`);
    }
    if (!(Number(file.bytes) > 0)) {
      throw new HttpError(422, `package_${kind}_empty`);
    }
    const object = await env.PUBLISHING_BUCKET.head(file.key);
    if (!object) {
      throw new HttpError(422, `package_${kind}_not_stored`);
    }
    if (Number(object.size) !== Number(file.bytes)) {
      throw new HttpError(422, `package_${kind}_size_mismatch`);
    }
  }

  return { channel, packageId, projectId, packageStatus };
}

async function handleProductionCallback(request, env, bodyBytes) {
  await verifyCallback(request, env, bodyBytes);
  let body;
  try {
    body = JSON.parse(new TextDecoder().decode(bodyBytes));
  } catch {
    throw new HttpError(400, 'invalid_json');
  }

  const event = typeof body?.event === 'string' ? body.event.trim().toLowerCase() : '';
  if (!PRODUCTION_EVENTS.has(event)) {
    throw new HttpError(400, 'invalid_event');
  }
  const requestId = typeof body?.request_id === 'string' ? body.request_id.trim() : '';
  if (!requestId) throw new HttpError(400, 'missing_request_id');

  const chatId = typeof body?.chat_id === 'string' ? body.chat_id.trim() : '';
  const userId = typeof body?.user_id === 'string' ? body.user_id.trim() : '';
  const conversationId = typeof body?.conversation_id === 'string' ? body.conversation_id.trim() : '';
  const detail = typeof body?.detail === 'string' ? body.detail.slice(0, 500) : '';

  // Identity validation and authorization.
  if (conversationId && chatId && userId && conversationId !== `telegram:${chatId}:${userId}`) {
    throw new HttpError(400, 'invalid_conversation_id');
  }
  const expectedChatId = String(env.TELEGRAM_CHAT_ID || '');
  if (expectedChatId && chatId && chatId !== expectedChatId) {
    throw new HttpError(403, 'unauthorized_chat');
  }

  // The callback must belong to a request that was durably dispatched. A
  // callback for an unknown request or another owner is refused.
  const requestState = await readProductionRequest(env, requestId);
  if (!requestState) {
    throw new HttpError(409, 'unknown_request');
  }
  if (String(requestState.chat_id) !== chatId || String(requestState.user_id) !== userId) {
    throw new HttpError(403, 'request_identity_mismatch');
  }
  if (
    requestState.conversation_id &&
    conversationId &&
    requestState.conversation_id !== conversationId
  ) {
    throw new HttpError(403, 'request_identity_mismatch');
  }

  const result = body?.result && typeof body.result === 'object' ? body.result : {};
  const progress = body?.progress && typeof body.progress === 'object' ? body.progress : null;

  const priorStatus = String(requestState.status || 'unknown');
  if (priorStatus === 'completed') {
    // A completed request is final. Later events are recorded as ignored and
    // never move the request backwards or notify again.
    return json({
      ok: true,
      duplicate: true,
      ignored: true,
      event,
      request_id: requestId,
      status: 'completed',
    });
  }
  if (priorStatus === 'failed') {
    if (event === 'completed') {
      throw new HttpError(409, 'terminal_state_conflict');
    }
    return json({
      ok: true,
      duplicate: true,
      ignored: true,
      event,
      request_id: requestId,
      status: 'failed',
    });
  }

  // Completion is verified from the durable R2 package, never from a flag the
  // caller sends.
  let verifiedPackage = null;
  if (event === 'completed') {
    verifiedPackage = await verifyCompletedPackage(env, requestState, result);
  }

  // Durable, idempotent event record.
  const bodyHash = await sha256Hex(bodyBytes);
  const eventKey = `${event}:${bodyHash}`;
  const seen = processedCallbacks(env);
  if (seen.has(eventKey)) {
    return json({ ok: true, duplicate: true, event, request_id: requestId });
  }
  let state = await readProductionState(env, requestId);
  if (!state) {
    state = { request_id: requestId, status: 'unknown', events: [] };
  }
  state.events = Array.isArray(state.events) ? state.events : [];
  const duplicate = state.events.some((entry) => entry && entry.key === eventKey);
  if (duplicate) {
    seen.add(eventKey);
    return json({ ok: true, duplicate: true, event, request_id: requestId });
  }
  state.events.push({
    key: eventKey,
    event,
    at: new Date().toISOString(),
    detail,
  });
  if (state.events.length > 200) {
    state.events = state.events.slice(-100);
  }
  if (event === 'completed') state.status = 'completed';
  else if (event === 'failed') state.status = 'failed';
  else if (state.status === 'unknown') state.status = 'progress';
  if (result && Object.keys(result).length) {
    state.result = result;
  }
  await writeProductionState(env, requestId, state);
  seen.add(eventKey);

  // Update the durable request state. Forward-only: a callback can move a
  // request to a terminal state but never back out of one.
  if (event === 'completed') {
    requestState.status = 'completed';
    requestState.channel = verifiedPackage.channel;
    requestState.project_id = requestState.project_id || verifiedPackage.projectId;
    requestState.package_id = verifiedPackage.packageId;
    requestState.package_status = verifiedPackage.packageStatus;
    requestState.terminal_at = new Date().toISOString();
    requestState.lease_expires_at = null;
    requestState.result = {
      channel: verifiedPackage.channel,
      project_id: requestState.project_id,
      package_id: verifiedPackage.packageId,
      package_status: verifiedPackage.packageStatus,
      detail,
    };
  } else if (event === 'failed') {
    requestState.status = 'failed';
    requestState.terminal_at = new Date().toISOString();
    requestState.lease_expires_at = null;
    requestState.error = detail;
  } else {
    if (!requestState.status || requestState.status === 'dispatched') {
      requestState.status = 'in_progress';
    }
    requestState.lease_expires_at = productionLeaseExpiry();
    requestState.last_progress = progress || { detail };
  }
  requestState.last_event_at = new Date().toISOString();
  await writeProductionRequest(env, requestId, requestState);

  // Notify Telegram for terminal events only (best effort; no secrets).
  if (event === 'completed' || event === 'failed') {
    try {
      const title =
        event === 'completed'
          ? `Production complete. Review package is ready (request ${requestId}).`
          : `Production failed (request ${requestId}).`;
      const text = [title, detail].filter(Boolean).join('\n').slice(0, 4000);
      await telegramCall(env, 'sendMessage', { chat_id: chatId || expectedChatId, text });
    } catch {
      // Notification failure must not fail the callback.
    }
  }

  return json({
    ok: true,
    accepted: true,
    event,
    request_id: requestId,
    status: state.status,
    progress: progress || undefined,
  });
}

async function handleProductionDispatch(request, env, bodyBytes) {
  // Authenticated by the platform HMAC (same as other management routes).
  await authenticate(request, env, bodyBytes);
  let body;
  try {
    body = bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)) : {};
  } catch {
    throw new HttpError(400, 'invalid_json');
  }
  const outcome = await dispatchProductionRequest(env, body);
  return json(outcome.payload, outcome.status);
}

async function dispatchProductionRequest(env, body) {
  const requestId = typeof body?.request_id === 'string' ? body.request_id.trim() : '';
  const chatId = typeof body?.chat_id === 'string' ? body.chat_id.trim() : '';
  const userId = typeof body?.user_id === 'string' ? body.user_id.trim() : '';
  const conversationId = typeof body?.conversation_id === 'string' ? body.conversation_id.trim() : '';
  const message = typeof body?.message === 'string' ? body.message.trim() : '';
  const operation = typeof body?.operation === 'string' ? body.operation.trim() : 'produce';
  const updateId = body?.telegram_update_id;
  const rawChannel = typeof body?.channel === 'string' ? body.channel.trim() : '';
  const channel = rawChannel ? requireChannel(rawChannel) : '';

  if (!requestId) throw new HttpError(400, 'missing_request_id');
  if (!chatId) throw new HttpError(400, 'missing_chat_id');
  if (!userId) throw new HttpError(400, 'missing_user_id');
  if (!message) throw new HttpError(400, 'missing_message');
  if (operation !== 'produce' && operation !== 'status') throw new HttpError(400, 'invalid_operation');
  if (conversationId && conversationId !== `telegram:${chatId}:${userId}`) {
    throw new HttpError(400, 'invalid_conversation_id');
  }

  // A repeated Telegram update must never start a second production run, even
  // if the caller generated a new request id for it.
  const updateIdText = updateId != null ? String(updateId).trim() : '';
  if (updateIdText && env.PUBLISHING_BUCKET) {
    const marker = await env.PUBLISHING_BUCKET.get(
      productionUpdateKey(chatId, updateIdText),
    );
    if (marker) {
      let prior = null;
      try {
        prior = JSON.parse(await marker.text());
      } catch {
        prior = null;
      }
      const priorRequestId =
        prior && typeof prior.request_id === 'string' ? prior.request_id : '';
      if (priorRequestId) {
        return {
          status: 200,
          payload: {
            ok: true,
            accepted: false,
            duplicate: true,
            request_id: priorRequestId,
          },
        };
      }
    }
  }

  // Fail closed on authorization: the Worker must know the owner chat.
  const authorizedChatId = String(env.TELEGRAM_CHAT_ID || '').trim();
  if (!authorizedChatId) {
    throw new HttpError(503, 'authorization_not_configured');
  }
  if (chatId !== authorizedChatId) {
    throw new HttpError(403, 'unauthorized_chat');
  }
  const authorizedUserId = String(env.TELEGRAM_AUTHORIZED_USER_ID || '').trim();
  if (authorizedUserId) {
    const allowed = authorizedUserId.split(',').map((value) => value.trim()).filter(Boolean);
    if (!allowed.includes(userId)) {
      throw new HttpError(403, 'unauthorized_user');
    }
  }

  // Durable request-level idempotency. The record is written before the
  // GitHub dispatch, so a crash leaves a resumable request, not a lost one.
  let requestState = await readProductionRequest(env, requestId);
  if (requestState) {
    if (String(requestState.chat_id) !== chatId || String(requestState.user_id) !== userId) {
      throw new HttpError(409, 'request_identity_mismatch');
    }
    if (requestState.channel && channel && requestState.channel !== channel) {
      throw new HttpError(409, 'channel_mismatch');
    }
    if (PRODUCTION_TERMINAL.has(requestState.status)) {
      return {
        status: 200,
        payload: {
          ok: true,
          accepted: false,
          duplicate: true,
          request_id: requestId,
          status: requestState.status,
          channel: requestState.channel ?? null,
        },
      };
    }
    if (
      (requestState.status === 'dispatched' || requestState.status === 'in_progress') &&
      productionLeaseActive(requestState)
    ) {
      return {
        status: 200,
        payload: {
          ok: true,
          accepted: false,
          in_progress: true,
          request_id: requestId,
          status: requestState.status,
          channel: requestState.channel ?? null,
        },
      };
    }
    requestState.status = 'dispatched';
    requestState.attempts = Number(requestState.attempts || 0) + 1;
    requestState.lease_expires_at = productionLeaseExpiry();
    requestState.operation = operation;
    requestState.channel = channel || requestState.channel || null;
    requestState.error = null;
    requestState.error_detail = null;
    requestState.github_status = null;
    if (updateIdText) requestState.telegram_update_id = updateIdText;
  } else {
    requestState = {
      request_id: requestId,
      status: 'dispatched',
      chat_id: chatId,
      user_id: userId,
      conversation_id: conversationId || `telegram:${chatId}:${userId}`,
      telegram_update_id: updateIdText,
      operation,
      channel: channel || null,
      project_id: null,
      package_id: null,
      package_status: null,
      attempts: 1,
      lease_expires_at: productionLeaseExpiry(),
      claimed_at: null,
      terminal_at: null,
      created_at: new Date().toISOString(),
    };
  }
  await writeProductionRequest(env, requestId, requestState);

  const inputs = {
    request_id: requestId,
    telegram_update_id: updateIdText,
    chat_id: chatId,
    user_id: userId,
    conversation_id: conversationId || `telegram:${chatId}:${userId}`,
    message: message.slice(0, 4000),
    operation,
    channel,
  };

  let result;
  try {
    result = await dispatchProductionWorkflow(env, inputs);
  } catch (error) {
    const current = await readProductionRequest(env, requestId);
    if (current && !PRODUCTION_TERMINAL.has(current.status)) {
      current.status = 'dispatch_failed';
      current.lease_expires_at = null;
      // Keep the real reason: code, upstream status and GitHub's own message.
      current.error = String(error?.code || error?.message || error).slice(0, 200);
      current.error_detail = String(error?.extra?.detail || '').slice(0, 300);
      current.github_status = error?.extra?.github_status ?? null;
      current.github_workflow = error?.extra?.workflow ?? null;
      current.github_ref = error?.extra?.ref ?? null;
      await writeProductionRequest(env, requestId, current);
    }
    throw error;
  }

  if (updateIdText && env.PUBLISHING_BUCKET) {
    await env.PUBLISHING_BUCKET.put(
      productionUpdateKey(chatId, updateIdText),
      JSON.stringify({ request_id: requestId, chat_id: chatId, update_id: updateIdText }),
      { httpMetadata: { contentType: 'application/json' } },
    );
  }

  return {
    status: 200,
    payload: {
      ok: true,
      accepted: result.accepted === true,
      request_id: requestId,
      channel: requestState.channel ?? null,
      status: 'dispatched',
    },
  };
}

async function handleProductionRequestRead(request, env, requestId) {
  await verifyCallback(request, env, new Uint8Array(0));
  const state = await readProductionRequest(env, requestId);
  if (!state) throw new HttpError(404, 'unknown_request');
  return json({ ok: true, ...state, lease_active: productionLeaseActive(state) });
}

async function handleProductionRequestClaim(request, env, bodyBytes, requestId) {
  await verifyCallback(request, env, bodyBytes);
  let body;
  try {
    body = bodyBytes.byteLength
      ? JSON.parse(new TextDecoder().decode(bodyBytes))
      : {};
  } catch {
    throw new HttpError(400, 'invalid_json');
  }
  const { chatId, userId, conversationId } = runnerIdentity(body);
  const state = await readProductionRequest(env, requestId);
  if (!state) throw new HttpError(409, 'unknown_request');
  if (String(state.chat_id) !== chatId || String(state.user_id) !== userId) {
    throw new HttpError(409, 'request_identity_mismatch');
  }
  if (state.conversation_id && state.conversation_id !== conversationId) {
    throw new HttpError(409, 'request_identity_mismatch');
  }

  const summary = {
    request_id: requestId,
    channel: state.channel ?? null,
    project_id: state.project_id ?? null,
    package_id: state.package_id ?? null,
    package_status: state.package_status ?? null,
    status: state.status,
  };

  if (PRODUCTION_TERMINAL.has(String(state.status))) {
    return json({ ok: true, action: 'skip', ...summary });
  }
  if (state.status === 'in_progress' && productionLeaseActive(state)) {
    return json({ ok: true, action: 'skip', ...summary, status: 'in_progress' });
  }

  const resume = state.status === 'in_progress' || Boolean(state.project_id);
  state.status = 'in_progress';
  state.attempts = Number(state.attempts || 0) + 1;
  state.lease_expires_at = productionLeaseExpiry();
  state.claimed_at = new Date().toISOString();
  state.operation = typeof body.operation === 'string' && body.operation.trim()
    ? body.operation.trim()
    : state.operation;
  await writeProductionRequest(env, requestId, state);
  return json({
    ok: true,
    action: resume ? 'resume' : 'proceed',
    ...summary,
    status: 'in_progress',
    attempts: state.attempts,
  });
}

async function handleProductionRequestProgress(request, env, bodyBytes, requestId) {
  await verifyCallback(request, env, bodyBytes);
  let body;
  try {
    body = bodyBytes.byteLength
      ? JSON.parse(new TextDecoder().decode(bodyBytes))
      : {};
  } catch {
    throw new HttpError(400, 'invalid_json');
  }
  const { chatId, userId, conversationId } = runnerIdentity(body);
  const state = await readProductionRequest(env, requestId);
  if (!state) throw new HttpError(409, 'unknown_request');
  if (String(state.chat_id) !== chatId || String(state.user_id) !== userId) {
    throw new HttpError(409, 'request_identity_mismatch');
  }
  if (state.conversation_id && state.conversation_id !== conversationId) {
    throw new HttpError(409, 'request_identity_mismatch');
  }
  if (PRODUCTION_TERMINAL.has(String(state.status))) {
    throw new HttpError(409, 'terminal_state_conflict');
  }

  const channel = typeof body.channel === 'string' ? body.channel.trim() : '';
  if (channel) {
    if (!CHANNEL_RE.test(channel)) throw new HttpError(400, 'invalid_channel');
    if (state.channel && state.channel !== channel) {
      throw new HttpError(409, 'channel_mismatch');
    }
    state.channel = channel;
  }
  const projectId = typeof body.project_id === 'string' ? body.project_id.trim() : '';
  if (projectId) {
    if (state.project_id && state.project_id !== projectId) {
      throw new HttpError(409, 'project_mismatch');
    }
    state.project_id = projectId;
  }
  const packageId = typeof body.package_id === 'string' ? body.package_id.trim() : '';
  if (packageId) {
    if (!PACKAGE_RE.test(packageId)) throw new HttpError(400, 'invalid_package_id');
    if (state.package_id && state.package_id !== packageId) {
      throw new HttpError(409, 'package_mismatch');
    }
    state.package_id = packageId;
  }
  if (typeof body.package_status === 'string' && body.package_status.trim()) {
    state.package_status = body.package_status.trim().slice(0, 64);
  }

  if (!state.status || state.status === 'dispatched') state.status = 'in_progress';
  state.lease_expires_at = productionLeaseExpiry();
  state.last_progress = {
    stage: typeof body.stage === 'string' ? body.stage.slice(0, 64) : 'production',
    percent: Number.isFinite(body.percent) ? body.percent : null,
  };
  await writeProductionRequest(env, requestId, state);
  return json({
    ok: true,
    request_id: requestId,
    status: state.status,
    channel: state.channel ?? null,
    project_id: state.project_id ?? null,
    package_id: state.package_id ?? null,
    package_status: state.package_status ?? null,
  });
}

/* -------------------------------------------------------- diagnostics */

// Read-only report of the dispatch configuration. It never returns a secret:
// only booleans, status codes, scope names and GitHub's public metadata.
async function handleProductionDiagnostics(request, env) {
  await verifyCallback(request, env, new Uint8Array(0));
  const { owner, repo, token } = githubSettings(env);
  const workflow = normalizeWorkflow(env.GITHUB_WORKFLOW);
  const ref = (env.GITHUB_REF || 'main').trim() || 'main';
  const report = {
    ok: true,
    configured: {
      owner: Boolean(owner),
      repo: Boolean(repo),
      token: Boolean(token),
      workflow,
      ref,
    },
    bucket_bound: Boolean(env.PUBLISHING_BUCKET),
    callback_secret_configured: Boolean(callbackSecret(env)),
    telegram_configured: Boolean(env.TELEGRAM_TOKEN && env.TELEGRAM_CHAT_ID),
    github: null,
  };
  if (!owner || !repo || !token) {
    return json(report);
  }
  const headers = githubHeaders(token);
  const checks = {};
  try {
    const repository = await fetch(
      `https://api.github.com/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}`,
      { headers },
    );
    checks.repository = {
      status: repository.status,
      accepted: repository.ok,
      // Scope names are not secret; they show whether Actions write exists.
      token_scopes: repository.headers.get('x-oauth-scopes') || '',
    };
    const workflowResponse = await fetch(
      `https://api.github.com/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}` +
        `/actions/workflows/${encodeURIComponent(workflow)}`,
      { headers },
    );
    let workflowBody = {};
    try {
      workflowBody = await workflowResponse.json();
    } catch {
      workflowBody = {};
    }
    checks.workflow = {
      status: workflowResponse.status,
      accepted: workflowResponse.ok,
      id: workflowBody?.id ?? null,
      path: workflowBody?.path ?? null,
      state: workflowBody?.state ?? null,
    };
    const refResponse = await fetch(
      `https://api.github.com/repos/${encodeURIComponent(owner)}/${encodeURIComponent(repo)}` +
        `/git/ref/heads/${encodeURIComponent(ref)}`,
      { headers },
    );
    checks.ref = { status: refResponse.status, accepted: refResponse.ok };
    report.dispatch_permission_ok = Boolean(
      checks.repository.accepted && checks.workflow.accepted,
    );
  } catch {
    checks.error = 'github_unreachable';
  }
  report.github = checks;
  return json(report);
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

  const bodyBytes =
    request.method === 'GET' || request.method === 'HEAD'
      ? new Uint8Array(0)
      : new Uint8Array(await request.arrayBuffer());

  // Telegram inbound webhook is authenticated by its secret token, not by
  // the platform HMAC signature. It is handled before the R2 bucket check so
  // that assistant-only updates do not require a bucket binding.
  if (request.method === 'POST' && path === '/v1/telegram/webhook') {
    return telegramWebhook(request, env, bodyBytes);
  }

  const productionRequestMatch = path.match(
    /^\/v1\/production\/requests\/([A-Za-z0-9][A-Za-z0-9._-]{0,127})$/,
  );
  if (productionRequestMatch && request.method === 'GET') {
    return handleProductionRequestRead(request, env, productionRequestMatch[1]);
  }
  const productionClaimMatch = path.match(
    /^\/v1\/production\/requests\/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\/claim$/,
  );
  if (productionClaimMatch && request.method === 'POST') {
    return handleProductionRequestClaim(
      request,
      env,
      bodyBytes,
      productionClaimMatch[1],
    );
  }
  const productionProgressMatch = path.match(
    /^\/v1\/production\/requests\/([A-Za-z0-9][A-Za-z0-9._-]{0,127})\/progress$/,
  );
  if (productionProgressMatch && request.method === 'POST') {
    return handleProductionRequestProgress(
      request,
      env,
      bodyBytes,
      productionProgressMatch[1],
    );
  }
  if (request.method === 'GET' && path === '/v1/production/diagnostics') {
    return handleProductionDiagnostics(request, env);
  }
  if (request.method === 'POST' && path === '/v1/production/dispatch') {
    return handleProductionDispatch(request, env, bodyBytes);
  }
  if (request.method === 'POST' && path === '/v1/production/callback') {
    return handleProductionCallback(request, env, bodyBytes);
  }

  if (!env.PUBLISHING_BUCKET) {
    return fail(503, 'bucket_not_bound');
  }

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
  if (request.method === 'POST' && path.endsWith('/cleanup')) {
    return cleanupPackage(request, env, bodyBytes);
  }

  // Multipart upload routes.
  const initMatch = path.match(/^\/v1\/packages\/([^/]+)\/uploads\/(video|thumbnail)\/init$/);
  if (request.method === 'POST' && initMatch) {
    const packageId = requirePackageId(initMatch[1]);
    const kind = initMatch[2];
    const channel = requireChannel(new URL(request.url).searchParams.get('channel') || (bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)).channel : null));
    return initMultipartUpload(request, env, bodyBytes, channel, packageId, kind);
  }
  const partMatch = path.match(/^\/v1\/packages\/([^/]+)\/uploads\/(video|thumbnail)\/parts\/(\d+)$/);
  if (request.method === 'PUT' && partMatch) {
    const packageId = requirePackageId(partMatch[1]);
    const kind = partMatch[2];
    const partNumber = Number(partMatch[3]);
    const url = new URL(request.url);
    const channel = requireChannel(url.searchParams.get('channel'));
    return uploadMultipartPart(request, env, bodyBytes, channel, packageId, kind, partNumber);
  }
  const listMatch = path.match(/^\/v1\/packages\/([^/]+)\/uploads\/(video|thumbnail)$/);
  if (request.method === 'GET' && listMatch) {
    const packageId = requirePackageId(listMatch[1]);
    const kind = listMatch[2];
    const url = new URL(request.url);
    const channel = requireChannel(url.searchParams.get('channel'));
    const uploadId = url.searchParams.get('upload_id');
    if (!uploadId) return fail(400, 'missing_upload_id');
    return listMultipartParts(env, channel, packageId, kind, uploadId);
  }
  const completeMatch = path.match(/^\/v1\/packages\/([^/]+)\/uploads\/(video|thumbnail)\/complete$/);
  if (request.method === 'POST' && completeMatch) {
    const packageId = requirePackageId(completeMatch[1]);
    const kind = completeMatch[2];
    const url = new URL(request.url);
    const channel = requireChannel(url.searchParams.get('channel') || (bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)).channel : null));
    return completeMultipartUpload(request, env, bodyBytes, channel, packageId, kind);
  }
  const abortMatch = path.match(/^\/v1\/packages\/([^/]+)\/uploads\/(video|thumbnail)\/abort$/);
  if (request.method === 'POST' && abortMatch) {
    const packageId = requirePackageId(abortMatch[1]);
    const kind = abortMatch[2];
    const url = new URL(request.url);
    const channel = requireChannel(url.searchParams.get('channel') || (bodyBytes.byteLength ? JSON.parse(new TextDecoder().decode(bodyBytes)).channel : null));
    return abortMultipartUpload(request, env, bodyBytes, channel, packageId, kind);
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
  async scheduled(event, env, ctx) {
    if (ctx && typeof ctx.waitUntil === 'function') {
      ctx.waitUntil(scheduledHandler(event, env, ctx));
    } else {
      await scheduledHandler(event, env, ctx);
    }
  },
};
