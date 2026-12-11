// Auth stays in headers, including the fetch-based SSE connection.
export async function requestJson(baseUrl, path, { token = '', ...options } = {}) {
  const headers = new Headers(options.headers || {});
  headers.set('Accept', 'application/json');
  if (options.body) headers.set('Content-Type', 'application/json');
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const response = await fetch(`${baseUrl.replace(/\/$/, '')}${path}`, { ...options, headers });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(payload.message || payload.detail || payload.error || `请求失败 (${response.status})`);
    error.code = payload.error || payload.code; error.status = response.status;
    throw error;
  }
  return payload;
}

export function createSSEParser(onEvent, initialCursor = 0) {
  let buffer = '', data = [], eventId = '', eventType = 'message', cursor = Number(initialCursor) || 0;
  const lineBreak = /\r\n|\n|\r(?!$)/g;
  const dispatch = () => {
    if (data.length) {
      const parsed = JSON.parse(data.join('\n'));
      const id = Number(eventId || parsed.sequence || parsed.id) || 0;
      if (!id || id > cursor) { onEvent({ ...parsed, sequence: id || parsed.sequence, type: parsed.type || parsed.event_type || eventType }, String(id || '')); cursor = Math.max(cursor, id); }
    }
    data = []; eventId = ''; eventType = 'message';
  };
  return {
    push(chunk) {
      buffer += chunk;
      // CRLF may arrive split across network chunks. Leave the final CR buffered.
      lineBreak.lastIndex = 0;
      let start = 0, match;
      while ((match = lineBreak.exec(buffer))) {
        const line = buffer.slice(start, match.index);
        start = match.index + match[0].length;
        if (!line) { dispatch(); continue; }
        if (line.startsWith(':')) continue;
        const colon = line.indexOf(':');
        const field = colon < 0 ? line : line.slice(0, colon);
        let value = colon < 0 ? '' : line.slice(colon + 1);
        if (value.startsWith(' ')) value = value.slice(1);
        if (field === 'data') data.push(value);
        else if (field === 'id' && !value.includes('\0')) eventId = value;
        else if (field === 'event') eventType = value;
      }
      if (start > 0) buffer = buffer.slice(start);
    },
    get cursor() { return cursor; },
  };
}

function cursorExpired(error) {
  const code = String(error?.code || '').toLowerCase().replaceAll('-', '_');
  return [409, 410].includes(error?.status) && code === 'cursor_expired';
}

// onReset rebuilds snapshots before returning their resume boundary. It must
// honor signal; expired history must never be retried with the original cursor.
export function subscribeEvents(baseUrl, runId, after, onEvent, onError, token = '', onConnection = () => {}, onReset) {
  const controller = new AbortController();
  let cursor = Number(after) || 0, timer = null, activeReader = null, delay = 1000, resetAttempts = 0;
  const connect = async () => {
    timer = null;
    if (controller.signal.aborted) return;
    onConnection('connecting');
    const headers = { Accept: 'text/event-stream' };
    if (token) headers.Authorization = `Bearer ${token}`;
    if (cursor) headers['Last-Event-ID'] = String(cursor);
    const params = new URLSearchParams({ after: String(cursor), stream: '1' });
    let reader, fatal = false;
    try {
      const response = await fetch(`${baseUrl.replace(/\/$/, '')}/api/runs/${encodeURIComponent(runId)}/events?${params}`, { headers, signal: controller.signal });
      if (controller.signal.aborted) { await response.body?.cancel(); return; }
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        if (controller.signal.aborted) return;
        const error = new Error(payload.message || payload.detail || payload.error || `事件连接失败 (${response.status})`);
        error.code = payload.error || payload.code; error.status = response.status;
        error.oldest = Number(payload.oldest) || null; error.newest = Number(payload.newest) || null;
        if (!cursorExpired(error) || typeof onReset !== 'function') throw error;
        fatal = true;
        if (resetAttempts >= 2) throw Object.assign(new Error('事件游标连续过期，已停止自动恢复。请刷新运行以重试。'), { status: response.status, code: error.code });
        resetAttempts++;
        onConnection('resetting');
        const nextCursor = Number(await onReset(error, { signal: controller.signal }));
        if (controller.signal.aborted) return;
        if (!Number.isSafeInteger(nextCursor) || nextCursor <= cursor) {
          throw Object.assign(new Error('运行快照未提供可继续订阅的事件游标。'), { status: response.status, code: error.code });
        }
        cursor = nextCursor; fatal = false;
      } else {
        if (!response.body) throw new Error('浏览器不支持流式事件');
        reader = response.body.getReader(); activeReader = reader;
        onConnection('connected');
        const parser = createSSEParser((event, id) => {
          if (controller.signal.aborted) return;
          onEvent(event, id); cursor = Math.max(cursor, Number(id) || 0);
          delay = 1000; resetAttempts = 0;
        }, cursor);
        const decoder = new TextDecoder();
        while (!controller.signal.aborted) {
          const { value, done } = await reader.read();
          if (controller.signal.aborted) break;
          if (done) { parser.push(decoder.decode()); break; }
          // Heartbeats also prove liveness; headers followed by immediate EOF
          // do not, and must keep backing off instead of spinning forever.
          if (value?.byteLength) delay = 1000;
          parser.push(decoder.decode(value, { stream: true }));
        }
      }
    } catch (error) {
      if (!controller.signal.aborted) {
        onError?.(error);
        if (fatal || [401, 403, 404, 409, 410].includes(error.status)) { controller.abort(); onConnection('error'); return; }
      }
    } finally {
      try { await reader?.cancel(); } catch {}
      try { reader?.releaseLock(); } catch {}
      if (activeReader === reader) activeReader = null;
    }
    if (!controller.signal.aborted) {
      onConnection('reconnecting'); timer = setTimeout(connect, delay);
      delay = Math.min(delay * 2, 15000);
    }
  };
  void connect();
  return () => {
    if (controller.signal.aborted) return;
    controller.abort(); clearTimeout(timer); timer = null;
    // Also unblock read() for streams whose source does not implement abort.
    void activeReader?.cancel().catch(() => {});
    onConnection('closed');
  };
}

export const paths = {
  runs: () => '/api/runs',
  run: id => `/api/runs/${encodeURIComponent(id)}`,
  topology: (id, after = '') => `/api/runs/${encodeURIComponent(id)}/topology?limit=500${after ? `&after=${encodeURIComponent(after)}` : ''}`,
  node: (runId, nodeId) => `/api/nodes/${encodeURIComponent(runId)}/${encodeURIComponent(nodeId)}`,
  librarySearch: (query, language = '') => `/api/library/search?q=${encodeURIComponent(query)}${language ? `&language=${encodeURIComponent(language)}` : ''}`,
  libraryBody: id => `/api/library/items/${encodeURIComponent(id)}/body`,
};
