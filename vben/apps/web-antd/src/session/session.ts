import { readonly, shallowRef } from 'vue';

export const sessionTokenKey = 'quant-terminal.session.v1';

export type SessionState =
  | { status: 'checking' }
  | { status: 'signing-in' }
  | { status: 'active'; token: string; username: string }
  | { status: 'anonymous'; message?: string }
  | { status: 'unavailable'; message: string };

type SessionStorage = Pick<Storage, 'getItem' | 'removeItem' | 'setItem'>;

function readString(body: unknown, field: string): string | undefined {
  if (typeof body !== 'object' || body === null) return;
  const value = (body as Record<string, unknown>)[field];
  return typeof value === 'string' && value.trim() ? value : undefined;
}

export function createSession(storage?: SessionStorage, fetcher: typeof fetch = fetch) {
  let token = '';
  try {
    token = storage?.getItem(sessionTokenKey) ?? '';
  } catch {
    // 浏览器禁用会话存储时，允许在当前页面使用内存会话。
  }
  const state = shallowRef<SessionState>({ status: token ? 'checking' : 'anonymous' });
  let request: AbortController | undefined;

  function saveToken(next: string) {
    token = next;
    try {
      if (next) storage?.setItem(sessionTokenKey, next);
      else storage?.removeItem(sessionTokenKey);
    } catch {
      // 存储不可用时不影响当前页面的登录或退出。
    }
  }

  function expire(message = '会话已过期，请重新登录。') {
    request?.abort();
    request = undefined;
    saveToken('');
    state.value = message ? { status: 'anonymous', message } : { status: 'anonymous' };
  }

  function begin() {
    request?.abort();
    request = new AbortController();
    return request;
  }

  async function send(path: '/auth/login' | '/auth/logout' | '/auth/me', init: RequestInit, signal?: AbortSignal) {
    // 禁止跨源重定向，防止表单或会话跟随代理的错误重定向。
    const timeout = AbortSignal.timeout(12_000);
    return fetcher(path, {
      ...init,
      cache: 'no-store',
      credentials: 'same-origin',
      redirect: 'error',
      signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    });
  }

  async function restore() {
    if (!token) return;
    const controller = begin();
    const currentToken = token;
    state.value = { status: 'checking' };
    try {
      const response = await send('/auth/me', {
        method: 'GET',
        headers: { Authorization: 'Bearer ' + currentToken },
      }, controller.signal);
      if (request !== controller) return;
      if (response.status === 401) {
        expire();
        return;
      }
      if (!response.ok) throw new Error('session unavailable');
      const username = readString(await response.json(), 'username');
      if (!username) throw new Error('invalid identity');
      if (request === controller) state.value = { status: 'active', token: currentToken, username };
    } catch {
      if (request === controller) {
        state.value = { status: 'unavailable', message: '暂时无法验证会话，请检查认证服务后重试。' };
      }
    } finally {
      if (request === controller) request = undefined;
    }
  }

  async function signIn(username: string, password: string): Promise<boolean> {
    if (state.value.status !== 'anonymous' || !username.trim() || !password) return false;
    const controller = begin();
    state.value = { status: 'signing-in' };
    try {
      const response = await send('/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username.trim(), password }),
      }, controller.signal);
      if (request !== controller) return false;
      if (response.status === 401) {
        state.value = { status: 'anonymous', message: '用户名或密码错误。' };
        return false;
      }
      if (!response.ok) throw new Error('login unavailable');
      const body: unknown = await response.json();
      const accessToken = readString(body, 'access_token');
      const authenticatedUser = readString(body, 'username');
      if (!accessToken || !authenticatedUser) throw new Error('invalid login');
      if (request !== controller) return false;
      saveToken(accessToken);
      state.value = { status: 'active', token: accessToken, username: authenticatedUser };
      return true;
    } catch {
      if (request === controller) {
        state.value = { status: 'anonymous', message: '暂时无法登录，请检查认证服务后重试。' };
      }
      return false;
    } finally {
      if (request === controller) request = undefined;
    }
  }

  async function signOut() {
    const previousToken = token;
    expire('');
    if (!previousToken) return;
    try {
      await send('/auth/logout', {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + previousToken },
      });
    } catch {
      // 本地状态已经清除；认证服务故障不会阻止退出。
    }
  }

  return { expire, restore, signIn, signOut, state: readonly(state) };
}
