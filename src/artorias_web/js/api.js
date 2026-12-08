let token;
let cloud = false;

export async function bootstrap() {
  const response = await fetch('/bootstrap');
  if (!response.ok) throw Error(await response.text());
  const settings = await response.json();
  token = settings.token;
  cloud = settings.deployment === 'cloud';
  return settings;
}

export function setAccountToken(value) { token = value; }
export function isCloud() { return cloud; }

export function headers() {
  const auth = cloud ? (token ? { Authorization: 'Bearer ' + token } : {}) : { 'x-artorias-token': token };
  return { ...auth, 'Content-Type': 'application/json' };
}

export async function api(path, body, signal, method = body === undefined ? 'GET' : 'POST') {
  const response = await fetch('/api/' + path, {
    method,
    headers: headers(), signal,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    if (response.status === 401 && cloud && token && !path.startsWith('auth/')) {
      window.dispatchEvent(new Event('artorias-account-expired'));
    }
    const message = await response.text();
    let detail;
    try { detail = JSON.parse(message).detail; } catch { /* Non-JSON response */ }
    const error = Error(typeof detail === 'string' ? detail : `请求失败（HTTP ${response.status}）`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}
