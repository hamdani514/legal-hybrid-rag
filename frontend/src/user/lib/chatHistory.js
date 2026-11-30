/**
 * Chat history client (POST/GET /api/chat/sessions...).
 *
 * Every call fails soft and returns a neutral value instead of throwing.
 * History is a convenience: if the server cannot store a conversation, the
 * research screen must still answer the question in front of the user.
 *
 * The server knows whose conversations these are from the bearer token, so no
 * user id is ever sent: a conversation always belongs to the signed-in user.
 */

import apiFetch from '../../lib/api';

const BASE = '/api/chat/sessions';

const readJson = async (response) => {
  try {
    return await response.json();
  } catch {
    return null;
  }
};

const postJson = (url, body) =>
  apiFetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });

/** Fetch conversations with status so callers can tell empty from failed. */
export async function fetchSessionsResult() {
  try {
    const res = await apiFetch(BASE);
    if (!res.ok) return { ok: false, sessions: [] };
    const data = await readJson(res);
    return { ok: true, sessions: Array.isArray(data?.sessions) ? data.sessions : [] };
  } catch {
    return { ok: false, sessions: [] };
  }
}

/** Every conversation this user has, newest first. [] on any failure. */
export async function listSessions() {
  const { sessions } = await fetchSessionsResult();
  return sessions;
}

/** Start a conversation; returns its id, or null if history is unavailable. */
export async function createSession(title) {
  try {
    const res = await postJson(BASE, { title: title || '' });
    if (!res.ok) return null;
    const data = await readJson(res);
    return data?.session_id || null;
  } catch {
    return null;
  }
}

/** One conversation's messages, exactly as they were on screen. null if gone. */
export async function loadSession(sessionId) {
  try {
    const res = await apiFetch(`${BASE}/${encodeURIComponent(sessionId)}`);
    if (!res.ok) return null;
    const data = await readJson(res);
    return Array.isArray(data?.messages) ? data : null;
  } catch {
    return null;
  }
}

/** Append messages to a conversation. Returns true when stored. */
export async function appendMessages(sessionId, messages) {
  if (!sessionId || !messages?.length) return false;
  try {
    const res = await postJson(`${BASE}/${encodeURIComponent(sessionId)}/messages`, {
      messages,
    });
    return res.ok;
  } catch {
    return false;
  }
}

const patchSession = async (sessionId, fields) => {
  try {
    const res = await apiFetch(`${BASE}/${encodeURIComponent(sessionId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...fields }),
    });
    return res.ok;
  } catch {
    return false;
  }
};

/** Rename a conversation. Returns true on success. */
export const renameSession = (sessionId, title) =>
  patchSession(sessionId, { title });

/** Pin a conversation to the top of the list (or unpin it). */
export const setPinned = (sessionId, pinned) =>
  patchSession(sessionId, { pinned: !!pinned });

/** Delete one conversation. Returns true on success. */
export async function deleteSession(sessionId) {
  try {
    const res = await apiFetch(`${BASE}/${encodeURIComponent(sessionId)}`, {
      method: 'DELETE',
    });
    return res.ok;
  } catch {
    return false;
  }
}

/** Delete every conversation this user has. Returns true on success. */
export async function clearSessions() {
  try {
    const res = await apiFetch(BASE, { method: 'DELETE' });
    return res.ok;
  } catch {
    return false;
  }
}

/** "3 mins ago" for a server timestamp (stored UTC, serialised without a 'Z'). */
export const relativeTime = (value) => {
  if (!value) return '';
  const needsZ = typeof value === 'string' && !/[zZ]|[+-]\d{2}:?\d{2}$/.test(value);
  const then = new Date(needsZ ? `${value}Z` : value).getTime();
  if (Number.isNaN(then)) return '';
  const secs = Math.round((Date.now() - then) / 1000);
  if (secs < 60) return 'just now';
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins} min${mins > 1 ? 's' : ''} ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours} hour${hours > 1 ? 's' : ''} ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days} day${days > 1 ? 's' : ''} ago`;
  return new Date(then).toLocaleDateString();
};
