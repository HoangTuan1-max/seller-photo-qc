const TOKEN = 'spqc:access';
const PENDING = 'spqc:pkce';
const REGION = 'ap-southeast-2';

export class RequestError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

function read(key) {
  try { return JSON.parse(sessionStorage.getItem(key)); }
  catch { return null; }
}

export function accessToken() {
  const token = read(TOKEN);
  if (token?.value && token.expiresAt > Date.now()) return token.value;
  sessionStorage.removeItem(TOKEN);
  return null;
}

export function clearAuth() {
  sessionStorage.removeItem(TOKEN);
  sessionStorage.removeItem(PENDING);
}

async function timedFetch(url, { signal: parent, ...options }, timeout, readBody) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (parent?.aborted) cancel();
  else parent?.addEventListener('abort', cancel, { once: true });
  const timer = setTimeout(cancel, timeout);
  try {
    const response = await fetch(url, { ...options, signal: controller.signal });
    const data = readBody ? await readBody(response, controller.signal) : undefined;
    return { response, data };
  } finally {
    clearTimeout(timer);
    parent?.removeEventListener('abort', cancel);
  }
}

function readJson(response, signal) {
  return response.json().catch(error => {
    if (signal.aborted) throw error;
    return null;
  });
}

export async function loadConfig() {
  const { response, data: config } = await timedFetch('./config.json', { cache: 'no-store' }, 10000, readJson);
  if (!response.ok || !config) throw new Error('Thiếu cấu hình triển khai.');
  if (config.region !== REGION || config.redirectUri !== `${location.origin}/` ||
      !/^https:\/\/[a-z0-9-]+\.execute-api\.ap-southeast-2\.amazonaws\.com$/.test(config.apiUrl) ||
      !/^https:\/\/[a-z0-9-]+\.auth\.ap-southeast-2\.amazoncognito\.com$/.test(config.cognitoDomain) ||
      !/^[a-z0-9-]+$/.test(config.imagesBucket) || !/^[a-z0-9]+$/.test(config.clientId)) {
    throw new Error('Cấu hình triển khai không hợp lệ.');
  }
  config.uploadUrl = `https://${config.imagesBucket}.s3.${REGION}.amazonaws.com/`;
  return config;
}

function base64url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

export async function loginUrl(config, signUp = false) {
  const verifier = base64url(crypto.getRandomValues(new Uint8Array(32)));
  const state = base64url(crypto.getRandomValues(new Uint8Array(32)));
  const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
  sessionStorage.setItem(PENDING, JSON.stringify({ state, verifier, createdAt: Date.now() }));
  const query = new URLSearchParams({ client_id: config.clientId, response_type: 'code',
    scope: 'openid', redirect_uri: config.redirectUri, state, code_challenge_method: 'S256',
    code_challenge: base64url(new Uint8Array(hash)) });
  const endpoint = signUp ? '/signup' : '/oauth2/authorize';
  return `${config.cognitoDomain}${endpoint}?${query}`;
}

export function takeCallback() {
  const query = new URLSearchParams(location.search);
  if (!['code', 'state', 'error'].some(key => query.has(key))) return null;
  history.replaceState(null, '', location.pathname);
  return query;
}

export async function finishLogin(config, query) {
  const pending = read(PENDING);
  clearAuth();
  if (!pending || query.getAll('state').length !== 1 || query.get('state') !== pending.state ||
      Date.now() - pending.createdAt > 10 * 60 * 1000 || query.has('error') ||
      query.getAll('code').length !== 1 || !query.get('code')) {
    throw new Error('Phiên đăng nhập không hợp lệ hoặc đã hết hạn. Hãy đăng nhập lại.');
  }
  const { response, data: token } = await timedFetch(`${config.cognitoDomain}/oauth2/token`, {
    method: 'POST', redirect: 'error',
    body: new URLSearchParams({ grant_type: 'authorization_code', client_id: config.clientId,
      redirect_uri: config.redirectUri, code: query.get('code'), code_verifier: pending.verifier }),
  }, 15000, readJson);
  if (!response.ok) throw new Error('Cognito không hoàn tất đăng nhập. Hãy thử lại.');
  if (typeof token?.access_token !== 'string' || !token.access_token ||
      !Number.isFinite(token.expires_in) || token.expires_in <= 0) {
    throw new Error('Cognito không trả về phiên đăng nhập hợp lệ.');
  }
  sessionStorage.setItem(TOKEN, JSON.stringify({ value: token.access_token,
    expiresAt: Date.now() + token.expires_in * 1000 }));
}

export function logoutUrl(config) {
  const query = new URLSearchParams({ client_id: config.clientId, logout_uri: config.redirectUri });
  return `${config.cognitoDomain}/logout?${query}`;
}

export async function api(config, path, signal, data, method = data ? 'POST' : 'GET') {
  const token = accessToken();
  if (!token) throw new RequestError(401, 'Phiên đăng nhập đã hết hạn.');
  const headers = { Authorization: `Bearer ${token}` };
  if (data) headers['Content-Type'] = 'application/json';
  const { response, data: result } = await timedFetch(`${config.apiUrl}${path}`, {
    method, headers, body: data ? JSON.stringify(data) : undefined,
    signal, redirect: 'error', cache: 'no-store',
  }, 15000, readJson);
  if (response.ok && result) return result;
  const messages = { 400: result?.message, 401: 'Phiên đăng nhập đã hết hạn.',
    403: 'Tài khoản chưa có quyền dùng API.', 404: 'Không tìm thấy phiên kiểm ảnh.',
    409: result?.message || 'Kết quả vừa được cập nhật. Hãy thử lại.',
    429: 'Đang có nhiều yêu cầu. Hãy đợi một chút rồi thử lại.' };
  throw new RequestError(response.status, messages[response.status] || 'API chưa trả kết quả. Hãy thử lại.');
}

export async function uploadImage(config, upload, file, signal) {
  if (upload.url !== config.uploadUrl || !upload.fields) throw new Error('Địa chỉ tải ảnh không hợp lệ.');
  const form = new FormData();
  for (const [name, value] of Object.entries(upload.fields)) form.append(name, value);
  // S3 yêu cầu trường file nằm cuối form đã ký.
  form.append('file', file);
  const { response } = await timedFetch(upload.url,
    { method: 'POST', body: form, redirect: 'error', signal }, 60000);
  if (!response.ok) throw new Error('Tải ảnh lên S3 thất bại.');
}

export async function fetchFixedJpeg(url, signal) {
  const { response, data } = await timedFetch(url, { signal, redirect: 'error', cache: 'no-store' }, 20000,
    res => res.ok ? res.blob() : null);
  if ([403, 404, 410].includes(response.status)) {
    throw new RequestError(response.status, 'Bản sửa đã hết hạn hoặc không còn tải được.');
  }
  if (!response.ok || data?.type !== 'image/jpeg' || !data.size) {
    throw new Error('Không xem trước được JPEG. Hãy thử mở lại bản sửa.');
  }
  return data;
}
