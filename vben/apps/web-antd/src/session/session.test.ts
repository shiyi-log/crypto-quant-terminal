import { describe, expect, it, vi } from 'vitest';

import { createSession, sessionTokenKey } from './session';

function fixture(token?: string) {
  const items = new Map(token ? [[sessionTokenKey, token]] : []);
  const storage = {
    getItem: (key: string) => items.get(key) ?? null,
    setItem: (key: string, value: string) => void items.set(key, value),
    removeItem: (key: string) => void items.delete(key),
  };
  const fetcher = vi.fn<typeof fetch>();
  return { fetcher, items, session: createSession(storage, fetcher) };
}

describe('量化终端会话', () => {
  it('登录后只保存会话令牌，并从认证代理取登录身份', async () => {
    const { fetcher, items, session } = fixture();
    fetcher.mockResolvedValue(Response.json({ access_token: 'test-token', username: 'desk' }));

    expect(await session.signIn(' desk ', 'test-password')).toBe(true);
    expect(fetcher).toHaveBeenCalledWith('/auth/login', expect.objectContaining({
      method: 'POST',
      body: JSON.stringify({ username: 'desk', password: 'test-password' }),
      redirect: 'error',
    }));
    expect([...items]).toEqual([[sessionTokenKey, 'test-token']]);
    expect(session.state.value).toEqual({ status: 'active', token: 'test-token', username: 'desk' });
  });

  it('错误密码保持未登录，HTTP 200 但身份合同错误时不建立会话', async () => {
    const { fetcher, items, session } = fixture();
    fetcher.mockResolvedValueOnce(new Response(null, { status: 401 }));
    expect(await session.signIn('desk', 'incorrect')).toBe(false);
    expect(session.state.value).toEqual({ status: 'anonymous', message: '用户名或密码错误。' });

    fetcher.mockResolvedValueOnce(Response.json({ accessToken: 'not-the-contract', role: 'admin' }));
    expect(await session.signIn('desk', 'incorrect')).toBe(false);
    expect(session.state.value).toMatchObject({ status: 'anonymous' });
    expect(items.size).toBe(0);
  });

  it('重新加载时服务不可用不删除令牌，重试验证成功后才展示工作台', async () => {
    const { fetcher, items, session } = fixture('recoverable-token');
    fetcher.mockRejectedValueOnce(new TypeError('offline'));
    await session.restore();

    expect(session.state.value).toMatchObject({ status: 'unavailable' });
    expect(items.get(sessionTokenKey)).toBe('recoverable-token');

    fetcher.mockResolvedValueOnce(Response.json({ username: 'desk' }));
    await session.restore();
    expect(fetcher).toHaveBeenLastCalledWith('/auth/me', expect.objectContaining({
      method: 'GET',
      headers: expect.objectContaining({ Authorization: 'Bearer recoverable-token' }),
    }));
    expect(session.state.value).toEqual({ status: 'active', token: 'recoverable-token', username: 'desk' });
  });

  it('身份验证返回 401 后删除过期令牌，不触发自动登录', async () => {
    const { fetcher, items, session } = fixture('expired-token');
    fetcher.mockResolvedValue(new Response(null, { status: 401 }));
    await session.restore();

    expect(session.state.value).toEqual({ status: 'anonymous', message: '会话已过期，请重新登录。' });
    expect(items.size).toBe(0);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it('退出会取消未完成的身份检查，且服务不可用时也立即删除本地会话', async () => {
    const { fetcher, items, session } = fixture('late-token');
    let resolveIdentity: (response: Response) => void = () => {};
    fetcher.mockImplementationOnce(() => new Promise((resolve) => { resolveIdentity = resolve; }));
    fetcher.mockRejectedValueOnce(new TypeError('offline'));

    const restoring = session.restore();
    const signingOut = session.signOut();
    expect(items.size).toBe(0);
    expect(session.state.value).toEqual({ status: 'anonymous' });
    expect(fetcher).toHaveBeenLastCalledWith('/auth/logout', expect.objectContaining({
      method: 'POST',
      headers: expect.objectContaining({ Authorization: 'Bearer late-token' }),
    }));
    resolveIdentity(Response.json({ username: 'desk' }));
    await Promise.all([restoring, signingOut]);
    expect(session.state.value).toEqual({ status: 'anonymous' });
  });
});
