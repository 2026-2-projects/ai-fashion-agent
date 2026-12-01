/** The last verified recommendation can survive a reload in THIS TAB, for THIS account.
 * No credentials/CSRF/passwords are stored. Validation is rerun on every restore.
 */
import { validateRecommendation, validateLookImages } from "./recommendation-model.js";

const PREFIX = "clomori:last-recommendation:v1:";
const SHOPPING_MATCH_VERSION = 3;
const CONFIRMATION_MARKER = "\n[사용자가 확정한 정보 — 앞선 문장보다 우선] ";
const CONFIRMATION_LABEL = /^(?:장소|날짜|시간|여행·활동 지역|행사 종류): [^\s]/u;

function isConfirmedMessage(original, resolved) {
  if (!original || typeof resolved !== "string" || Array.from(resolved).length > 1000) return false;
  const prefix = original.trim() + CONFIRMATION_MARKER;
  return resolved.startsWith(prefix) && CONFIRMATION_LABEL.test(resolved.slice(prefix.length));
}

function copyExampleUndo(draft) {
  const undo = draft?.beforeExample;
  if (typeof undo?.message === "string" && Array.from(undo.message).length <= 1000
      && typeof undo.include_weather === "boolean") {
    return { beforeExample: { message: undo.message, include_weather: undo.include_weather } };
  }
  return {};
}

// The editable form draft can change while the previous result is still on screen.
// Keep only the visit fields from the request that produced that result.
function copyResultVisit(visit) {
  if (!visit || typeof visit !== "object") return null;
  const place = typeof visit.place === "string" && Array.from(visit.place).length <= 100 ? visit.place.trim() : "";
  const date = typeof visit.date === "string" && /^\d{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])$/.test(visit.date) ? visit.date : "";
  const time = typeof visit.time === "string" && /^(?:[01]\d|2[0-3]):[0-5]\d$/.test(visit.time) ? visit.time : "";
  return place || date || time ? { place, date, time } : null;
}

const TTL_MS = 24 * 60 * 60 * 1000;
const MAX_BYTES = 160_000;
const key = ownerId => PREFIX + ownerId;
const validId = value => Number.isSafeInteger(value) && value > 0;
function storage() { try { return window.sessionStorage; } catch { return null; } }

export function clearRecommendationSnapshots() {
  const s = storage();
  if (!s) return;
  try {
    for (let i = s.length - 1; i >= 0; i--) {
      const entry = s.key(i);
      if (entry?.startsWith(PREFIX)) s.removeItem(entry);
    }
  } catch { /* Browsers can disable storage. The app still works without caching. */ }
}

export function clearRecommendationSnapshot(ownerId) {
  if (!validId(ownerId)) return;
  try { storage()?.removeItem(key(ownerId)); } catch { /* optional cache */ }
}

export function saveRecommendationSnapshot(ownerId, memory) {
  if (!validId(ownerId) || memory?.ownerId !== ownerId || (!memory.result && !memory.draft)) return false;
  const s = storage();
  if (!s) return false;
  try {
    const result = memory.result ? validateRecommendation(memory.result) : null;
    const images = [];
    for (const [lookId, record] of memory.images instanceof Map ? memory.images : []) {
      if (record?.phase !== "ready" || !record.data) continue;
      const look = result?.looks.find(x => x.look_id === lookId);
      if (!look) continue;
      validateLookImages(record.data, result.recommendation_id, look);
      images.push({ lookId, data: record.data, expanded: Boolean(record.expanded) });
    }
    // Before the first recommendation, remember only the weather preference across reloads.
    const draft = { include_weather: memory.draft?.include_weather !== false, ...copyExampleUndo(result && memory.draft) };
    for (const field of ["message", "place", "date", "time"]) {
      const value = result ? memory.draft?.[field] : "";
      draft[field] = typeof value === "string" ? Array.from(value).slice(0, field === "message" ? 1000 : 100).join("") : "";
    }
    if (result && isConfirmedMessage(draft.message, memory.draft?.confirmedMessage)) {
      draft.confirmedMessage = memory.draft.confirmedMessage;
    }
    const resultVisit = result ? copyResultVisit(memory.resultVisit) : null;
    const value = JSON.stringify({ v: 2, shoppingMatchVersion: SHOPPING_MATCH_VERSION, ownerId, at: Date.now(), draft, result, resultVisit, images });
    if (value.length > MAX_BYTES) return false;
    s.setItem(key(ownerId), value);
    return true;
  } catch { return false; }
}

export function loadRecommendationSnapshot(ownerId) {
  if (!validId(ownerId)) return null;
  const s = storage();
  if (!s) return null;
  try {
    const raw = s.getItem(key(ownerId));
    if (!raw || raw.length > MAX_BYTES) return null;
    const cached = JSON.parse(raw);
    if (![1, 2].includes(cached.v) || cached.ownerId !== ownerId || !Number.isFinite(cached.at)
        || cached.at > Date.now() + 60_000 || Date.now() - cached.at > TTL_MS) {
      clearRecommendationSnapshot(ownerId);
      return null;
    }
    const result = cached.result === null ? null : validateRecommendation(cached.result);
    const images = new Map();
    if (!Array.isArray(cached.images) || cached.images.length > 5) throw Error("Invalid cached image records");
    if (new Set(cached.images.map(entry => entry.lookId)).size !== cached.images.length) throw Error("Duplicate look id");
    for (const entry of cached.images) {
      const look = result?.looks.find(x => x.look_id === entry.lookId);
      if (!look) throw Error("Unknown look");
      validateLookImages(entry.data, result.recommendation_id, look);
      // Keep the outfit when shopping matches need refreshing for a new matching policy.
      if (look.look_id <= 3 && cached.shoppingMatchVersion !== SHOPPING_MATCH_VERSION) continue;
      // A reload after enabling shopping search must allow the user to request photos again.
      if (entry.data.items.some(item => item.status === "provider_disabled")) continue;
      images.set(entry.lookId, { phase: "ready", expanded: entry.expanded === true,
        data: entry.data, error: "" });
    }
    const draft = { include_weather: cached.draft?.include_weather !== false, ...copyExampleUndo(result && cached.draft) };
    for (const field of ["message", "place", "date", "time"]) {
      if (typeof cached.draft?.[field] !== "string") throw Error("Invalid draft");
      draft[field] = Array.from(cached.draft[field]).slice(0, field === "message" ? 1000 : 100).join("");
    }
    if (cached.v === 1) {
      // Older releases wrote this exact server-generated suffix into the visible field.
      const markerAt = draft.message.indexOf(CONFIRMATION_MARKER);
      const original = markerAt > 0 ? draft.message.slice(0, markerAt) : "";
      if (isConfirmedMessage(original, draft.message)) {
        draft.confirmedMessage = draft.message;
        draft.message = original;
      }
    } else if (isConfirmedMessage(draft.message, cached.draft.confirmedMessage)) {
      draft.confirmedMessage = cached.draft.confirmedMessage;
    }
    return { ownerId, draft, result, resultVisit: result ? copyResultVisit(cached.resultVisit) : null, images };
  } catch {
    clearRecommendationSnapshot(ownerId);
    return null;
  }
}
