import assert from 'node:assert/strict';
import test from 'node:test';
import { requestJson, postJson } from './httpClient.js';

test('JSON transport preserves Headers, signal and request payload', async (t) => {
    const signal = new AbortController().signal;
    t.mock.method(globalThis, 'fetch', async (url, options) => {
        assert.equal(url, '/test');
        assert.equal(options.signal, signal);
        assert.equal(options.headers.get('X-Test'), 'yes');
        assert.equal(options.headers.get('Accept'), 'application/json');
        assert.equal(options.headers.get('Content-Type'), 'application/json');
        assert.equal(options.method, 'POST');
        assert.deepEqual(JSON.parse(options.body), { value: 1 });
        return Response.json({ saved: true });
    });
    assert.deepEqual(await postJson('/test', { value: 1 }, { signal, headers: new Headers({ 'X-Test': 'yes' }) }), { saved: true });
});

test('empty and non-JSON responses use explicit fallback', async (t) => {
    for (const response of [new Response(null, { status: 204 }), new Response('not JSON')]) {
        t.mock.method(globalThis, 'fetch', async () => response);
        assert.deepEqual(await requestJson('/test', {}, { fallback: [] }), []);
    }
});

test('structured and null errors retain metadata without masking the HTTP failure', async (t) => {
    for (const detail of [null, { message: 'Unavailable', code: 'offline', retryable: true }]) {
        t.mock.method(globalThis, 'fetch', async () => Response.json({ title: 'Service failure', detail }, { status: 503 }));
        await assert.rejects(requestJson('/test'), (error) => {
            assert.equal(error.status, 503);
            assert.equal(error.message, detail?.message || 'Service failure');
            assert.equal(error.retryable, Boolean(detail));
            assert.deepEqual(error.details, detail);
            return true;
        });
    }
});

test('transport preserves abort failures', async (t) => {
    const failure = new DOMException('Aborted', 'AbortError');
    t.mock.method(globalThis, 'fetch', async () => { throw failure; });
    await assert.rejects(requestJson('/test'), error => error === failure);
});

test('cluster credential errors do not expire the Lens session', async (t) => {
    const events = [];
    const originalWindow = globalThis.window;
    globalThis.window = { dispatchEvent: event => events.push(event.type) };
    t.after(() => {
        if (originalWindow === undefined) delete globalThis.window;
        else globalThis.window = originalWindow;
    });
    for (const [payload, expectedCount] of [
        [{ code: 'cluster_unauthenticated' }, 0],
        [{ detail: { code: 'kubeconfig_unauthorized' } }, 0],
        [{ code: 'session_expired' }, 1],
        [{ code: 'unauthenticated' }, 2],
    ]) {
        t.mock.method(globalThis, 'fetch', async () => Response.json(payload, { status: 401 }));
        await assert.rejects(requestJson('/test'), { status: 401 });
        assert.deepEqual(events, Array(expectedCount).fill('prism:auth-expired'));
    }
});

test('strict JSON clients reject malformed success but retain domain HTTP errors', async (t) => {
    t.mock.method(globalThis, 'fetch', async () => new Response('not JSON'));
    await assert.rejects(requestJson('/test', {}, {strictJson:true}), SyntaxError);
    t.mock.method(globalThis, 'fetch', async () => new Response('not JSON',{status:503}));
    await assert.rejects(requestJson('/test', {}, {strictJson:true,errorFactory:()=>new Error('Domain failure')}), /Domain failure/);
});

test('unstructured upstream failures give recovery guidance without displaying a proxy page', async (t) => {
    for (const status of [500, 502, 503, 504]) {
        t.mock.method(globalThis, 'fetch', async () => new Response('<html>private upstream details</html>', {
            status, headers: { 'X-Request-ID': 'trace-42' },
        }));
        await assert.rejects(requestJson('/api/v1/auth/login'), error => {
            assert.equal(error.status, status);
            assert.match(error.message, /Lens/);
            assert.match(error.message, new RegExp(String(status)));
            assert.match(error.message, /ref trace-42/);
            assert.doesNotMatch(error.message, /private upstream/);
            return true;
        });
    }
});

test('structured problems keep the server explanation and reference', async (t) => {
    t.mock.method(globalThis, 'fetch', async () => Response.json(
        { detail: 'Check the cluster configuration.', requestId: 'server-42' },
        { status: 503, headers: { 'X-Request-ID': 'proxy-42' } },
    ));
    await assert.rejects(requestJson('/test'), { message: 'Check the cluster configuration. (ref server-42)' });
});
