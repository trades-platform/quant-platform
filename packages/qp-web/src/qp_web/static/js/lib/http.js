// Same-origin JSON helpers. Writes always carry X-QP-Web: 1 and Content-Type: application/json.
export async function postJson(path, body, { signal } = {}) {
  let resp;
  try {
    resp = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-QP-Web': '1', Accept: 'application/json' },
      body: JSON.stringify(body),
      cache: 'no-store',
      signal,
    });
  } catch {
    return { status: 0, body: null };
  }
  let parsed = null;
  try {
    parsed = await resp.json();
  } catch {
    parsed = null;
  }
  return { status: resp.status, body: parsed };
}

export async function getJson(path, { signal } = {}) {
  let resp;
  try {
    resp = await fetch(path, { cache: 'no-store', headers: { Accept: 'application/json' }, signal });
  } catch {
    return { status: 0, body: null };
  }
  let parsed = null;
  try {
    parsed = await resp.json();
  } catch {
    parsed = null;
  }
  return { status: resp.status, body: parsed };
}
